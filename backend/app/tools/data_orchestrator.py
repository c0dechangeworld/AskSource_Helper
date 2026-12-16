"""数据编排器工具：主 agent 唯一的数据入口，替代 texttosql_* 与 analyze_data 的分散调用。

分工：
- 主 agent 只负责理解问题 → 写清「问题 + 已知口径 + 期望产出」→ 解释结论；
- 取数用什么方式、要不要多步、失败后怎么调整，全部交给 app.sqlcodeorchestrator：
  简单问题走 SQL 节点（texttosql 工具集），复杂计算走代码节点（codereact 沙箱），
  只有缺数据 / 逻辑反转 / 报错超限时才重规划。

模型与会话经 ToolRuntime 注入（app.sqlcodeorchestrator.code 的两个上下文键），工具本身是无参单例，
符合模型池「工具不能绑定运行时依赖」的约束。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar

from langchain_core.tools import BaseTool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field

from app.sqlcodeorchestrator.code import CODE_MODEL_CONTEXT_KEY, CODE_SESSION_CONTEXT_KEY
from app.graph.runtime_context import ChatRuntimeContext, ORCHESTRATOR_MODEL_CONTEXT_KEY
from app.graph.tools import ToolCategory, register_tool
from app.sqlcodeorchestrator import build_deps, render_result, run_orchestrator
from app.sqlcodeorchestrator.sql.tools import target_database_available

logger = logging.getLogger(__name__)


class DataOrchestratorArgs(BaseModel):
    """工具入参：问题、已知口径、期望产出。runtime 由 ToolNode 注入，对模型不可见。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    question: str = Field(
        description="要回答的业务问题，自包含：问什么指标、什么范围、要什么结论"
    )
    context: str = Field(
        default="",
        description="已知口径与线索：涉及的表/字段、时间范围、店铺/商品范围、含税与否、"
        "统计方式、用户原话里的关键限定。编排器看不到本轮对话，只能读到这段文字；"
        "只写已确认的确定口径：字段名直接写死，不要写「A 或 B」待查；记忆/历史中已确认"
        "不存在或为 0 的检查项直接写明结论，不要再让编排器验证；"
        "口径不清就先问用户，不要用假设填空",
    )
    deliverable: str = Field(
        default="",
        description="期望产出，如「结论+分月汇总 xlsx」；默认「结论与关键数字」",
    )
    # 注入参数：注解必须是裸 ToolRuntime 泛型（联合类型会让注入探测失效、runtime 跑到模型
    # schema 里），默认 None 只是 ToolNode 注入前的占位。
    runtime: ToolRuntime[ChatRuntimeContext, Any] = Field(default=None)  # pyright: ignore[reportAssignmentType]


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "orchestrator"],
    icon="workflow",
    label="数据编排",
    max_calls=3,
    example=(
        'data_orchestrator(question="近 6 个月各店铺销售额与环比", '
        'context="按付款时间口径，含税金额；店铺在 dim_shop", '
        'deliverable="结论+分月汇总 xlsx")'
    ),
)
class DataOrchestratorTool(BaseTool):
    """把数据问题整体交给 Plan-ReAct 编排器：自动规划 SQL/代码步骤并按需重规划"""

    name: str = "data_orchestrator"
    description: str = (
        "数据问题的统一入口：把业务问题整体交给数据编排器。它先规划步骤，再按步骤自动"
        "选择执行方式——单步聚合/筛选走只读 SQL，跨表多步计算、递推/匹配算法、"
        "生成 Excel/图表走代码沙箱；只有缺数据、逻辑反转或报错超限时才重新规划。"
        "返回结论、步骤明细、产物与待确认问题。"
        "调用要点：question 写清要回答什么；context 写全已确认的确定口径（表名、字段、"
        "时间范围、过滤条件、含税与否、用户原话限定），字段名直接写死、不要写「A 或 B」；"
        "只下发用户明确要求的产出，不要擅自加按供应商/仓库等可选拆分；"
        "记忆里已确认不存在或为 0 的检查项直接写结论，不再让编排器验证。"
        "编排器看不到本轮对话，漏写的口径只能被猜。"
        "一句话能直接答的闲聊/常识问题不要调用本工具。"
        "拿到结果后向用户解释结论；结果里的【待确认】必须先问用户，不要替用户做业务假设；"
        "产物下载链接必须原样写进回答，不要改写、省略或编造文件名。"
    )
    args_schema: ClassVar[Any] = DataOrchestratorArgs

    @classmethod
    def available(cls) -> bool:
        """目标库连得上才挂载：规划和代码执行都依赖它，连不上只会白烧一轮 token。"""
        return target_database_available()

    async def _arun(  # type: ignore[override]
        self,
        question: str,
        context: str = "",
        deliverable: str = "",
        runtime: Any = None,
    ) -> str:
        question = (question or "").strip()
        if not question:
            return "请提供要回答的业务问题（question），编排器才能规划步骤。"

        model = None
        callbacks = None
        session_id = None
        raw_context = getattr(runtime, "context", None)
        if isinstance(raw_context, Mapping):
            model = raw_context.get(ORCHESTRATOR_MODEL_CONTEXT_KEY) or raw_context.get(
                CODE_MODEL_CONTEXT_KEY
            )
            raw_session = raw_context.get(CODE_SESSION_CONTEXT_KEY)
            session_id = str(raw_session) if raw_session not in (None, "") else None
            config = getattr(runtime, "config", None)
            if isinstance(config, Mapping):
                callbacks = config.get("callbacks")
        if model is None:
            return (
                "本轮未挂载数据编排器所需的模型上下文，无法启动编排；"
                "请联系管理员检查工具挂载。"
            )

        try:
            # build_deps 也会取 SQL 工具（注册表未加载时抛 KeyError），一并兜住
            deps = build_deps(model, session_id=session_id, callbacks=callbacks)
            result = await run_orchestrator(
                question,
                context or "",
                deliverable or "",
                deps=deps,
            )
        except Exception as exc:  # 工具内绝不抛异常：抛出去会作废整轮回答
            logger.exception("data_orchestrator 执行失败")
            return "数据编排失败：%s" % exc
        return render_result(result, session_id=session_id)

    def _run(  # type: ignore[override]
        self,
        question: str,
        context: str = "",
        deliverable: str = "",
        runtime: Any = None,
    ) -> str:
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"
