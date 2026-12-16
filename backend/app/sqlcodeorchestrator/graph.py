"""Plan-ReAct 编排器：把 texttosql 与 codereact 合成为一张 langgraph 图。

图结构（节点 → 条件边）::

    START → plan ─┬→ sql ─┬→ 下一步（sql / code）
                  │       ├→ 原步重试（报错未超限）
                  │       ├→ replan（缺数据 / 逻辑反转 / 报错超限）
                  │       └→ answer
                  ├→ code ─（同上）
                  └→ answer（没有步骤）

    replan → 下一步（sql / code）或 answer
    answer → END

为什么是「条件性重规划」而不是每步重规划：
计划中的后一步往往依赖前一步的真实数据，执行前根本写不准。每完成一步就重规划
等于把整份计划再问一次模型，N 步就是 N 次额外调用，换来的只是更早地把计划写空。
这里只在计划确实失效时重规划，三种信号见 state.py 的注释与 nodes.route_after_step。

与既有模块的分工（结构调整的落点）：
- app/sqlcodeorchestrator/sql/**  仍是「表画像 + 只读查询」的实现，其 tools.py 的四个工具
  变成 sql 节点的工具箱，不再直接挂给主 agent；
- codereact/**（沙箱 MCP）与 app/sqlcodeorchestrator/code/**（代码闭环）变成 code 节点的执行面；
- 主 agent 只看到一个 data_orchestrator 工具，编排细节全部关在本包内。

包名为什么叫 sqlcodeorchestrator：从外部目录一眼要能看出它是两个执行体
（SQL agent = texttosql 工具集，code agent = codeagent 沙箱）的编排器，
而不只是又一个「orchestrator」或「plan」包。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import quote

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from app.graph.stream_protocol import INTERNAL_RUN_TAG

from .code.rendering import format_size

from .journal import RunJournal, logging_enabled
from .nodes import (
    NODE_ANSWER,
    NODE_CODE,
    NODE_PLAN,
    NODE_REPLAN,
    NODE_SQL,
    OrchestratorDeps,
    answer_node,
    code_node,
    plan_node,
    replan_node,
    route_after_plan,
    route_after_step,
    sql_node,
)
from .state import RECURSION_LIMIT, STATUS_OK, OrchestratorState, PlanStep

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_DEADLINE_S",
    "ENVELOPE_LIMIT",
    "OrchestratorResult",
    "OrchestratorRun",
    "build_graph",
    "get_graph",
    "render_result",
    "run_orchestrator",
]

# 整次编排的墙钟上限：一次多步取数 + 代码沙箱已经很长，再拖对用户体验没有收益
DEFAULT_DEADLINE_S = 300.0
# 回给主 agent 的信封长度上限（主对话里每轮都要重发，必须收敛）
ENVELOPE_LIMIT = 9000


@dataclass
class OrchestratorResult:
    """一次编排的全部事实；render_result 据此拼给主 agent 的信封。"""

    answer: str = ""
    history: list[PlanStep] = field(default_factory=list)
    remaining: list[PlanStep] = field(default_factory=list)
    replans: int = 0
    stop_reason: str = "done"
    elapsed_ms: int = 0
    trace: list[str] = field(default_factory=list)
    # 运行日志：run_id 用于串联日志行，log_path 为空表示本次没有落盘（写日志失败或已关闭）
    run_id: str = ""
    log_path: str = ""


def _artifact_url(session_id: str, run_id: str, name: str) -> str:
    """与 app.sqlcodeorchestrator.code.runner 里的下载链接保持同一形状（前端按 Bearer 取 Blob）。"""
    return "/artifacts/download?session_id=%s&run_id=%s&name=%s" % (
        quote(str(session_id), safe=""),
        quote(str(run_id), safe=""),
        quote(str(name), safe=""),
    )


def _clip_lines(text: str, limit: int) -> str:
    """按整行截断：步骤结果里常混着表格/JSON，字符截断会切坏结构。"""
    raw = (text or "").strip()
    if len(raw) <= limit:
        return raw
    kept: list[str] = []
    used = 0
    for line in raw.splitlines():
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept) + "\n…（已截断）"


@dataclass
class OrchestratorRun:
    """一次编排的运行期上下文，经 ainvoke(context=...) 交给节点。

    图只编译一次（见 get_graph），所有随请求变化的东西都放这里：deps 是本轮模型 /
    会话 / 回调，journal 是本轮运行日志。节点因此不持有任何请求级状态。
    """

    deps: OrchestratorDeps
    journal: RunJournal | None = None


def _node_fn(name: str, node: Any) -> Any:
    """把节点接到运行期上下文：deps 与 journal 都在调用时从 runtime.context 取。

    节点签名仍是 (state, *, deps)，这里只做适配；journal 非空时顺带包一层日志，
    记录它看到的完整 state、返回的 update、耗时与异常 —— 节点内部早退分支多，
    包在外层才能保证「任何一条返回路径」都被记录。
    """

    async def wrapped(state: OrchestratorState, runtime: Runtime[OrchestratorRun]) -> dict[str, Any]:
        run = runtime.context
        journal = run.journal
        if journal is None:
            return await node(state, deps=run.deps)
        journal.node_start(name, dict(state))
        started = time.perf_counter()
        try:
            update = await node(state, deps=run.deps)
        except Exception as exc:
            journal.node_error(
                name, "%s: %s" % (type(exc).__name__, exc), round((time.perf_counter() - started) * 1000)
            )
            raise
        journal.node_end(name, dict(update), round((time.perf_counter() - started) * 1000))
        return update

    return wrapped


# 编译产物：状态 OrchestratorState、上下文 OrchestratorRun，输入输出同状态。
# 显式标注（而不写 Any）是为了让 IDE / 类型检查能解析到 ainvoke 等成员。
CompiledOrchestratorGraph = CompiledStateGraph[
    OrchestratorState, OrchestratorRun, OrchestratorState, OrchestratorState
]


def build_graph() -> CompiledOrchestratorGraph:
    """编译 Plan-ReAct 图：只描述拓扑，不绑定任何一次请求的依赖。

    依赖走 ainvoke(context=OrchestratorRun(...)) 注入，所以编译产物可以全局复用；
    内部改用 get_graph 取单例，这个方法只留给「确实要一张独立图」的场景。
    """
    graph = StateGraph(OrchestratorState, context_schema=OrchestratorRun)

    graph.add_node(NODE_PLAN, _node_fn(NODE_PLAN, plan_node))
    graph.add_node(NODE_SQL, _node_fn(NODE_SQL, sql_node))
    graph.add_node(NODE_CODE, _node_fn(NODE_CODE, code_node))
    graph.add_node(NODE_REPLAN, _node_fn(NODE_REPLAN, replan_node))
    graph.add_node(NODE_ANSWER, _node_fn(NODE_ANSWER, answer_node))

    graph.add_edge(START, NODE_PLAN)

    # 条件边的 path_map 形参是 dict[Hashable, str]（dict 键不变型），显式标注才不被判为 dict[str, str]
    entry_map: dict[Hashable, str] = {
        NODE_SQL: NODE_SQL,
        NODE_CODE: NODE_CODE,
        NODE_ANSWER: NODE_ANSWER,
    }
    graph.add_conditional_edges(NODE_PLAN, route_after_plan, entry_map)

    step_map: dict[Hashable, str] = {**entry_map, NODE_REPLAN: NODE_REPLAN}
    graph.add_conditional_edges(NODE_SQL, route_after_step, step_map)
    graph.add_conditional_edges(NODE_CODE, route_after_step, step_map)

    graph.add_conditional_edges(NODE_REPLAN, route_after_plan, entry_map)
    graph.add_edge(NODE_ANSWER, END)
    return cast(CompiledOrchestratorGraph, graph.compile())


_GRAPH: CompiledOrchestratorGraph | None = None


def get_graph() -> CompiledOrchestratorGraph:
    """进程内单例：首次调用编译一次，之后所有请求复用同一张图。

    Pregel 图本身无状态：输入 state、config、context 都由每次 ainvoke 传入，
    并发调用互不干扰；节点闭包里也没有请求级数据（见 _node_fn）。
    """
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


async def run_orchestrator(
    question: str,
    context: str = "",
    deliverable: str = "",
    *,
    deps: OrchestratorDeps,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> OrchestratorResult:
    """跑完一次编排并返回结果（不抛业务异常：失败体现在 stop_reason 与步骤状态里）。

    question 是用户原话的核心问题；context 是已知口径（表名、时间范围、过滤条件等）；
    deliverable 是期望产出。三者会一路带进 plan/sql/code/answer 的提示词。
    """
    started = time.perf_counter()
    initial: OrchestratorState = {
        "question": (question or "").strip(),
        "context": (context or "").strip(),
        "deliverable": (deliverable or "").strip(),
        "plan": [],
        "cursor": 0,
        "history": [],
        "replans": 0,
        "replan_reason": "",
        "last_status": "",
        "retry_pending": False,
        "error_streak": 0,
        "executed": 0,
        "last_error": "",
        "final_answer": "",
        "stop_reason": "",
        "deadline_ts": time.monotonic() + max(1.0, float(deadline_s)),
        "trace": [],
    }

    # 运行日志：默认开启；目录不可写时 RunJournal 内部降级，不影响本次编排
    journal = (
        RunJournal(
            question=initial["question"],
            context=initial["context"],
            deliverable=initial["deliverable"],
            session_id=deps.session_id,
        )
        if logging_enabled()
        else None
    )

    try:
        graph = get_graph()
        try:
            # tags 会沿 config 继承给图内所有 run（含模型调用）：外层 ModelAgent 据此把
            # 编排器自己的模型输出整帧丢掉，否则计划 JSON、步骤结论会漏进回答正文。
            # 这里显式传 config 会断开父 run 链，只靠 parent_ids 判断不住，故必须打 tag。
            # 本次请求的 deps / journal 走 context 注入，图本身全局共用一张。
            state = await graph.ainvoke(
                initial,
                config={
                    "recursion_limit": RECURSION_LIMIT,
                    "tags": [INTERNAL_RUN_TAG],
                },
                context=OrchestratorRun(deps=deps, journal=journal),
            )
        except Exception as exc:
            if journal is not None:
                journal.fail(exc)
            raise

        history = list(state.get("history") or [])
        cursor = int(state.get("cursor") or 0)
        plan = list(state.get("plan") or [])
        result = OrchestratorResult(
            answer=(state.get("final_answer") or "").strip(),
            history=history,
            remaining=plan[cursor:] if cursor < len(plan) else [],
            replans=int(state.get("replans") or 0),
            stop_reason=state.get("stop_reason") or "done",
            elapsed_ms=round((time.perf_counter() - started) * 1000),
            trace=list(state.get("trace") or []),
            run_id=journal.run_id if journal is not None else "",
            log_path=str(journal.path) if journal is not None and journal.path else "",
        )
        if journal is not None:
            journal.finish(
                dict(state),
                stop_reason=result.stop_reason,
                replans=result.replans,
                executed=int(state.get("executed") or 0),
            )
            logger.info(
                "sqlcodeorchestrator run=%s stop=%s log=%s",
                result.run_id,
                result.stop_reason,
                result.log_path or "(未落盘)",
            )
        return result
    finally:
        if journal is not None:
            journal.close()


_STATUS_LABELS = {
    "ok": "完成",
    "insufficient_data": "缺数据",
    "contradiction": "逻辑反转",
    "error": "失败",
}


def render_result(result: OrchestratorResult, *, session_id: str | None = None) -> str:
    """把编排结果压成主 agent 能读的信封：结论、执行摘要、步骤明细、产物、未完成。

    结论取 answer 节点的最终回复；步骤状态与产物取自图状态（不信模型复述），
    因为它决定了「哪些能做、哪些没做成」，主 agent 要向用户如实交代。
    """
    parts: list[str] = []
    parts.append("【结论】\n%s" % (result.answer.strip() or "（编排器没有给出结论）"))

    done = sum(1 for step in result.history if step.get("status") == STATUS_OK)
    summary = "计划执行 %d 步（成功 %d），重规划 %d 次，耗时 %.1fs" % (
        len(result.history),
        done,
        result.replans,
        result.elapsed_ms / 1000.0,
    )
    if result.stop_reason == "partial":
        summary += "；部分步骤未完成"
    elif result.stop_reason == "failed":
        summary += "；未取得可用结果"
    parts.append("【执行摘要】\n%s" % summary)

    if result.history:
        answer_text = result.answer.strip()
        lines = ["【步骤明细】"]
        for step in result.history:
            status = _STATUS_LABELS.get(step.get("status") or "", step.get("status") or "")
            lines.append(
                "- [%s] %s（%s）：%s"
                % (step.get("id"), step.get("kind"), status, step.get("goal") or "")
            )
            body = _clip_lines(step.get("result") or step.get("error") or "", 1200)
            if body and answer_text and (body in answer_text or answer_text in body):
                # 单步 SQL 直接采用步骤结论时，信封里不要再重复整段表格
                lines.append("  （结论见上，不重复展开）")
            elif body:
                lines.append("  " + body.replace("\n", "\n  "))
        parts.append("\n".join(lines))

    if result.remaining:
        lines = ["【未执行步骤】"]
        for step in result.remaining:
            line = "- [%s] %s：%s" % (
                step.get("id"),
                step.get("kind"),
                step.get("goal") or "",
            )
            attempt = int(step.get("attempt") or 1)
            error = (step.get("error") or "").strip()
            if attempt > 1 or error:
                line += "（已尝试 %d 次未完成%s）" % (
                    attempt,
                    "：" + _clip_lines(error, 120) if error else "",
                )
            lines.append(line)
        parts.append("\n".join(lines))

    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for step in result.history:
        for item in step.get("artifacts") or []:
            name = str(item.get("name") or "")
            if name and name not in seen:
                seen.add(name)
                artifacts.append(item)
    if artifacts:
        lines = ["【产物】"]
        for item in artifacts:
            name = str(item.get("name") or "")
            size = format_size(int(item.get("size_bytes") or 0))
            label = "%s（%s）" % (name, size)
            run_id = str(item.get("run_id") or "")
            if session_id and run_id:
                label = "[%s](%s)" % (label, _artifact_url(session_id, run_id, name))
            lines.append("- " + label)
        if session_id:
            lines.append("以上下载链接请原样呈现给用户，不要改写或省略。")
        parts.append("\n".join(lines))

    return _clip_lines("\n\n".join(parts), ENVELOPE_LIMIT)
