"""数据分析委托工具：把任务书交给代码代理，主 agent 不写代码、不看报错。

分工（docs/wms-codereact-scenarios.md §五）：
- 主 agent 只做意图理解 → 写任务书（目标/背景口径/期望产出）→ 解释结论与追问；
- 「生成代码 → 沙箱执行 → 报错修复」的闭环全部关在 app/codeagent 里（runner.run_task），
  修错过程不进主对话上下文，这里只回一个信封（结论/结构化结果/产物/待确认问题）。

模型与观测回调经 ToolRuntime 注入：本轮用哪个模型由 ModelAgent.astream 写进图上下文
（app.codeagent.CODE_MODEL_CONTEXT_KEY），本工具从 runtime.context 读出后交给
run_task，避免工具在构造期绑定任何运行时依赖（模型池要求工具是无参单例）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar

from langchain_core.tools import BaseTool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field

from app.codeagent import (
    CODE_MODEL_CONTEXT_KEY,
    CODE_SESSION_CONTEXT_KEY,
    available as code_agent_available,
)
from app.codeagent.runner import render_result, run_task
from app.graph.tools import ToolCategory, register_tool

logger = logging.getLogger(__name__)


class AnalyzeDataArgs(BaseModel):
    """工具入参：任务书三要素。runtime 由 ToolNode 注入，对模型不可见。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    goal: str = Field(description="分析目标：要回答的业务问题，自包含、可独立执行")
    background: str = Field(
        default="",
        description="已知信息：涉及的表/字段、统计口径、时间范围、过滤条件、用户原话要点。"
        "必须把用户给过的口径写进来，子代理看不到对话历史",
    )
    deliverable: str = Field(
        default="",
        description="期望产出，如「结论+分月汇总 xlsx」；默认「结论与关键数字」",
    )
    runtime: ToolRuntime = Field(default=None)  # 运行时注入：本轮模型与观测回调


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "code"],
    icon="code",
    label="数据分析",
    max_calls=2,
    example=(
        'analyze_data(goal="近 6 个月各店铺销售额与环比", '
        'background="用户问的是含税销售额，按付款时间口径", '
        'deliverable="结论+分月汇总 xlsx")'
    ),
)
class AnalyzeDataTool(BaseTool):
    """把完整的数据分析/多步取数计算任务整体交给数据分析子代理执行"""

    name: str = "analyze_data"
    description: str = (
        "把一个完整的数据分析/多步取数计算任务整体交给数据分析子代理：你只写任务书"
        "（goal 目标 / background 背景口径 / deliverable 期望产出），子代理自己完成"
        "「写代码 → 沙箱执行 → 报错修复」，返回结论、结构化结果、产物与待澄清问题。"
        "适用场景：多步取数、跨表对账、递推/匹配算法、分组聚合后再加工、出 Excel/图表等"
        "单条 SQL 表达不了或要写多条 SQL 组合的分析；一句话能答的简单单表查询请直接用 "
        "texttosql_query，不必调用本工具。"
        "任务书必须自包含：用户原话里的口径（时间范围、店铺、含税与否等）要写进 background。"
        "拿到结果后向用户解释结论；结果里有【待确认】的问题必须先问用户，不要替用户做业务假设。"
        "结果里的产物下载链接必须原样写进回答，不要改写、省略或编造文件名。"
    )
    args_schema: ClassVar[Any] = AnalyzeDataArgs

    @classmethod
    def available(cls) -> bool:
        """codereact 执行面没就绪（缺依赖或目标库没配）就不挂进图：调了只会拿回报错"""
        return code_agent_available()

    async def _arun(  # type: ignore[override]
        self,
        goal: str,
        background: str = "",
        deliverable: str = "",
        runtime: Any = None,
    ) -> str:
        goal = (goal or "").strip()
        if not goal:
            return "请提供分析目标（goal）：把要回答的业务问题说清楚，才能下发给数据分析子代理。"

        model = None
        callbacks = None
        session_id = None
        context = getattr(runtime, "context", None)
        if isinstance(context, Mapping):
            model = context.get(CODE_MODEL_CONTEXT_KEY)
            raw_session = context.get(CODE_SESSION_CONTEXT_KEY)
            session_id = str(raw_session) if raw_session not in (None, "") else None
            config = getattr(runtime, "config", None)
            if isinstance(config, Mapping):
                callbacks = config.get("callbacks")
        if model is None:
            return (
                "本轮未挂载数据分析模型上下文，无法启动数据分析子代理；"
                "请改用 texttosql_* 工具逐步取数，或联系管理员检查工具挂载。"
            )

        try:
            result = await run_task(
                goal,
                background or "",
                deliverable or "",
                model=model,
                callbacks=callbacks,
                session_id=session_id,
            )
        except Exception as exc:  # 工具内绝不抛异常：抛出去会作废整轮回答
            logger.exception("analyze_data 执行失败")
            return "数据分析失败：%s" % exc
        return render_result(result, session_id=session_id)

    def _run(  # type: ignore[override]
        self,
        goal: str,
        background: str = "",
        deliverable: str = "",
        runtime: Any = None,
    ) -> str:
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"
