"""数据分析代码代理的受限执行循环：任务书进、信封出。

主 agent 只下发任务书（analyze_data 工具），本模块负责「写代码 → 沙箱执行 →
报错修复」的闭环，预算内收敛到结论；主对话上下文里只留最终信封
（结论 / 结构化结果 / 产物 / 待确认问题），不掺任何代码与报错。

循环是手写的而不是再套一层 create_agent：这里要的就是一个有界的机械循环 ——
模型轮数、代码执行次数、墙钟预算必须精确可控；运行事实（emit 结果、产物、
最后一次错误）由执行钩子直接记录进 CodeAgentResult，不依赖模型复述。
修错纪律写在静态提示词里（prompt.build_system_prompt）；【工具】段由服务端
`list_tools` 的发现结果渲染，客户端不再维护第二份工具说明。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, cast

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from .masking import redact_text
from .prompt import build_brief, build_system_prompt
from .rendering import clip, format_size
from .tools import build_tools, default_hooks

logger = logging.getLogger(__name__)

# 预算：修错是有意义的，但每多一轮都在烧钱与时间；超预算就如实交回部分结果，
# 而不是让循环失控（这正是「闭环关在子代理里」要防的事）。
MAX_MODEL_TURNS = 8       # 模型调用轮数上限
MAX_RUN_CALLS = 5         # run_code 执行次数上限（首轮 + 修复预算）
DEFAULT_DEADLINE_S = 240  # 整个任务的墙钟上限（秒）
ENVELOPE_LIMIT = 8000     # 回给主 agent 的信封长度上限

_RUN_BUDGET_MSG = (
    "%s 执行预算已用尽（最多 %d 次）。不要再调用 %s，"
    "请基于已完成的结果与错误信息直接给出最终回复。"
)

_STOP_LABELS = {
    "run_budget": "代码执行次数用尽",
    "turn_budget": "模型轮次用尽",
    "deadline": "任务超时",
    "model_error": "模型调用失败",
}


@dataclass
class CodeAgentResult:
    """一次代码代理运行的全部事实；render_result 由此拼信封。"""

    answer: str = ""            # 模型最终回复（可能含【待确认】问题）
    turns: int = 0              # 模型调用轮数
    run_calls: int = 0          # run 类工具（kind=run）实际执行次数
    helper_calls: int = 0       # 其余辅助工具（表结构等）调用次数
    failed_runs: int = 0        # 其中报错的执行次数
    runs: list = field(default_factory=list)  # RunResult 原样留档
    exhausted: bool = False     # 预算耗尽 / 异常终止（结论可能不完整）
    stop_reason: str = "done"   # done | run_budget | turn_budget | deadline | model_error
    last_error: str = ""
    elapsed_ms: int = 0


def _text_of(content: Any) -> str:
    """消息 content 容错取值：str 或分块 list（推理模型的多模态形状）"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts)
    return ""


def _artifact_url(session_id: str, run_id: str, name: str) -> str:
    """信封里的下载链接；前端拦截后带 Bearer 取 Blob（普通 <a> 不带鉴权头）。"""
    from urllib.parse import quote

    return "/artifacts/download?session_id=%s&run_id=%s&name=%s" % (
        quote(str(session_id), safe=""),
        quote(str(run_id), safe=""),
        quote(str(name), safe=""),
    )


def render_result(result: CodeAgentResult, *, session_id: str | None = None) -> str:
    """把运行结果压成主 agent 能读的信封：结论、结构化结果、产物、最后错误。

    结论取模型最终回复；数字与产物取自执行钩子记录的运行事实（不信模型复述）。
    正文统一过脱敏与长度截断；产物链接单独拼在末尾，避免 URL 里的长数字串
    被兜底打码规则改坏。
    """
    parts: list[str] = []
    parts.append("【结论】\n%s" % (result.answer.strip() or "（数据分析子代理未给出结论）"))

    summary = "模型 %d 轮、代码执行 %d 次（其中 %d 次报错）" % (
        result.turns,
        result.run_calls,
        result.failed_runs,
    )
    if result.helper_calls:
        summary += "、辅助查询 %d 次" % result.helper_calls
    summary += "，耗时 %.1fs" % (result.elapsed_ms / 1000.0)
    if result.exhausted:
        summary += "；%s，以下为已完成部分" % _STOP_LABELS.get(result.stop_reason, result.stop_reason)
    parts.append("【执行摘要】\n%s" % summary)

    stats = next(
        (
            run.get("result")
            for run in reversed(result.runs)
            if run.get("ok") and run.get("result")
        ),
        None,
    )
    if stats:
        parts.append("【结构化结果】\n%s" % json.dumps(stats, ensure_ascii=False, indent=2, default=str))

    if result.last_error:
        parts.append("【最后一次错误】\n%s" % result.last_error)

    text = redact_text("\n\n".join(parts))

    artifacts: list[tuple[dict[str, Any], str]] = []
    seen: set[str] = set()
    for run in reversed(result.runs):
        run_id = str(run.get("run_id") or "")
        for item in run.get("artifacts") or []:
            name = str(item.get("name") or "")
            if name and name not in seen:
                seen.add(name)
                artifacts.append((item, run_id))
    if artifacts:
        lines = ["【产物】"]
        for item, run_id in artifacts:
            name = str(item.get("name") or "")
            label = redact_text("%s（%s）" % (name, format_size(int(item.get("size_bytes") or 0))))
            if session_id and run_id:
                label = "[%s](%s)" % (label, _artifact_url(session_id, run_id, name))
            lines.append("- " + label)
        if session_id:
            lines.append("以上下载链接请原样呈现给用户，不要改写或省略。")
        text += "\n\n" + "\n".join(lines)

    return clip(text, ENVELOPE_LIMIT)


def _trace_config(callbacks: Any, session_id: str | None) -> RunnableConfig:
    """子代理的模型/工具调用共用的 RunnableConfig（RunnableConfig 只用来做观测）。

    callbacks 原样透传：它是主图 runtime.config 里的那份（可能是带 parent_run_id 的
    manager）。重新按 list 建一个 manager 会丢掉父 run，Langfuse 里就挂不回
    analyze_data 下面了。metadata 带上会话归属：万一父链断开、子 span 成了独立 trace，
    仍能按会话/用户检索到这次代码代理。
    """
    config: RunnableConfig = {}
    if callbacks:
        config["callbacks"] = callbacks
    metadata: dict[str, Any] = {"langfuse_trace_name": "code_agent"}
    if session_id:
        metadata["langfuse_session_id"] = str(session_id)
    config["metadata"] = metadata
    return config


def _tool_config(run_config: RunnableConfig, name: str, attempt: int) -> RunnableConfig:
    """在共用配置上补工具维度：span 名字已经是工具名，metadata 用于按次检索。"""
    # dict 推导只能得到 dict[str, object]，RunnableConfig 是 TypedDict：
    # 键原样来自 run_config 且只剔掉 metadata，这里的 cast 是类型层收窄，不改行为。
    config = cast(
        RunnableConfig, {key: value for key, value in run_config.items() if key != "metadata"}
    )
    metadata = dict(run_config.get("metadata") or {})
    metadata["code_agent_tool"] = name
    metadata["code_agent_attempt"] = attempt
    config["metadata"] = metadata
    return config


async def run_task(
    goal: str,
    background: str = "",
    deliverable: str = "",
    *,
    model: Any,
    callbacks: Any = None,
    session_id: str | None = None,
    max_turns: int = MAX_MODEL_TURNS,
    max_run_calls: int = MAX_RUN_CALLS,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> CodeAgentResult:
    """跑完一轮「生成 → 执行 → 报错修复」闭环，返回带全部运行事实的结果。

    model：驱动闭环的 chat 模型（由 analyze_data 工具从图上下文取本轮对话的模型）；
    callbacks：主图的观测回调（Langfuse），同时挂到子代理的模型调用与工具调用上，
    这样「第几轮模型、调了几次 run_code、每次的代码与渲染结果」都在 trace 里；
    执行面固定由 default_hooks(session_id) 装配（容器里的 codereact MCP），调用方
    无从插手：单测要换执行面就 monkeypatch runner.default_hooks，不要往调用契约里加口子；
    session_id：透给执行面做产物会话隔离，并用于信封里的下载链接；
    max_turns / max_run_calls / deadline_s：三道预算，任一耗尽就停止并如实交回部分结果。
    本函数不抛异常路径上的业务错误（错误进 CodeAgentResult），但入参编程错误不在其列。
    """
    result = CodeAgentResult()
    started = time.perf_counter()
    deadline = time.monotonic() + max(0.0, float(deadline_s))

    def record(run: Any) -> None:
        result.runs.append(run)
        if not run.get("ok"):
            result.failed_runs += 1
            result.last_error = str(run.get("error") or "")[:2000]

    hooks = default_hooks(session_id)
    run_tool = hooks.run_tool
    tools = build_tools(hooks, on_run=record)
    by_name = {t.name: t for t in tools}
    bound = model.bind_tools(tools)
    messages: list[Any] = [
        SystemMessage(content=build_system_prompt(hooks.tools)),
        HumanMessage(content=build_brief(goal, background, deliverable)),
    ]
    run_config = _trace_config(callbacks, session_id)

    run_budget_hit = False
    for _ in range(max_turns):
        if time.monotonic() > deadline:
            result.stop_reason = "deadline"
            break
        result.turns += 1
        try:
            ai = await bound.ainvoke(messages, config=run_config)
        except Exception as exc:  # 上游抖动不该把异常裸抛给主 agent
            result.stop_reason = "model_error"
            result.last_error = "模型调用失败：%s" % exc
            break
        messages.append(ai)
        calls = list(getattr(ai, "tool_calls", None) or [])
        if not calls:
            result.answer = _text_of(getattr(ai, "content", ""))
            result.stop_reason = "done"
            break
        for call in calls:
            name = str(call.get("name") or "")
            args = dict(call.get("args") or {})
            call_id = str(call.get("id") or name)
            entry = by_name.get(name)
            if entry is None:
                messages.append(ToolMessage("未知工具 %s" % name, tool_call_id=call_id))
                continue
            if run_tool and name == run_tool and result.run_calls >= max_run_calls:
                run_budget_hit = True
                messages.append(
                    ToolMessage(
                        _RUN_BUDGET_MSG % (run_tool, max_run_calls, run_tool),
                        tool_call_id=call_id,
                    )
                )
                continue
            if time.monotonic() > deadline:
                result.stop_reason = "deadline"
                messages.append(ToolMessage("任务超时，停止执行。", tool_call_id=call_id))
                break
            if run_tool and name == run_tool:
                result.run_calls += 1
                attempt = result.run_calls
            else:
                result.helper_calls += 1
                attempt = result.helper_calls
            try:
                # 带配置调用：工具 span 才进得去 trace，且 output 里就是渲染后的运行事实
                output = await entry.ainvoke(args, config=_tool_config(run_config, name, attempt))
            except Exception as exc:  # 工具层已兜底，这里再兜一层防假实现/环境异常
                output = "执行出错：%s" % exc
            messages.append(ToolMessage(str(output), tool_call_id=call_id))
        if result.stop_reason == "deadline":
            break
    else:
        result.stop_reason = "run_budget" if run_budget_hit else "turn_budget"

    if result.stop_reason != "done":
        result.exhausted = True
    result.elapsed_ms = round((time.perf_counter() - started) * 1000)
    return result
