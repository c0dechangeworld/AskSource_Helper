"""编排器节点：plan / sql / code / replan / answer。

节点之间只通过 OrchestratorState 通信，每个节点返回自己改动的键：
- plan   问模型要一份 JSON 计划；
- sql    在当前步上用 texttosql 工具集做有界的 ReAct 取数；
- code   把当前步交给 app/sqlcodeorchestrator/code 的 run_task（沙箱「写代码 → 执行 → 修错」闭环）；
- replan 只在缺数据 / 逻辑反转 / 报错超限时被路由到，修订剩余计划；
- answer 汇总已完成的步骤，产出最终结论。

执行能力全部复用现有模块，编排器只负责「什么时候用哪一种、失败后怎么办」：
- SQL 工具 = app/sqlcodeorchestrator/sql/tools.py 的四个工具（表检索、画像、只读查询）；
- 代码执行 = app/sqlcodeorchestrator/code（codereact 沙箱的 MCP 执行面）。

依赖通过 OrchestratorDeps 注入而不是在节点里 import 单例，测试可以只替换
model / sql_tools / run_code_task 就把整条编排链路钉住，不连库也不起沙箱。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from .code import CodeAgentResult, render_result, run_task

from .prompts import (
    ANSWER_SYSTEM,
    CODE_STATUS_INSTRUCTION,
    PLAN_REPAIR,
    PLAN_SYSTEM,
    REPLAN_SYSTEM,
    SQL_STEP_SYSTEM,
)
from .state import (
    MAX_ERROR_STREAK,
    MAX_REPLANS,
    MAX_SQL_TOOL_CALLS,
    MAX_SQL_TURNS,
    MAX_STEP_ATTEMPTS,
    MAX_TOTAL_STEPS,
    STATUS_CONTRADICTION,
    STATUS_DEADLINE,
    STATUS_ERROR,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    STEP_CODE,
    STEP_SQL,
    OrchestratorState,
    PlanStep,
    parse_plan,
    parse_step_verdict,
    new_step,
    text_of,
)

logger = logging.getLogger(__name__)

__all__ = [
    "NODE_PLAN",
    "NODE_SQL",
    "NODE_CODE",
    "NODE_REPLAN",
    "NODE_ANSWER",
    "OrchestratorDeps",
    "answer_node",
    "code_node",
    "plan_node",
    "replan_node",
    "route_after_plan",
    "route_after_step",
    "sql_node",
]

NODE_PLAN = "plan"
NODE_SQL = "sql"
NODE_CODE = "code"
NODE_REPLAN = "replan"
NODE_ANSWER = "answer"

# 单步结果写进下游提示词时的截断长度：多步结果叠加后还要给剩余预算留位置
EVIDENCE_CLIP = 1200
# 信封里每步结果的截断长度
ENVELOPE_STEP_CLIP = 1500


def _clip(text: str, limit: int) -> str:
    raw = (text or "").strip()
    return raw if len(raw) <= limit else raw[:limit] + "\n…（已截断）"


@dataclass
class OrchestratorDeps:
    """一次编排的运行时依赖；全部可替换，节点不持有全局状态。

    model：驱动 plan/replan/sql/answer 的模型实例（由调用方从图上下文取本轮模型）；
    sql_tools：SQL 节点可用的工具（默认取注册表里带 texttosql 标签的四个）；
    run_code_task：代码闭环入口（默认 app.sqlcodeorchestrator.code.run_task，测试可换桩）；
    callbacks：主图的 Langfuse 回调，透传给每次模型调用与代码子代理。
    """

    model: Any = None
    session_id: str | None = None
    callbacks: Any = None
    sql_tools: Sequence[Any] = field(default_factory=tuple)
    run_code_task: Callable[..., Awaitable[CodeAgentResult]] = run_task

    def model_config(self) -> dict[str, Any] | None:
        return {"callbacks": self.callbacks} if self.callbacks else None


def _default_sql_tools() -> list[Any]:
    """从注册表取 texttosql 工具；延迟导入，避免 tools 包在导入期反向依赖编排器。"""
    from app.graph import get_tools

    return list(
        get_tools(
            names=[
                "texttosql_search_docs",
                "texttosql_describe_table",
                "texttosql_list_tables",
                "texttosql_query",
            ]
        )
    )


def build_deps(
    model: Any,
    *,
    session_id: str | None = None,
    callbacks: Any = None,
    sql_tools: Sequence[Any] | None = None,
) -> OrchestratorDeps:
    """装配一次编排的依赖；sql_tools 不传时从注册表现取。"""
    return OrchestratorDeps(
        model=model,
        session_id=session_id,
        callbacks=callbacks,
        sql_tools=list(sql_tools) if sql_tools is not None else _default_sql_tools(),
    )


# ---------------------------------------------------------------- 公共小工具


def _current_step(state: OrchestratorState) -> PlanStep | None:
    plan = state.get("plan") or []
    cursor = int(state.get("cursor") or 0)
    return plan[cursor] if 0 <= cursor < len(plan) else None


def _remaining(state: OrchestratorState) -> list[PlanStep]:
    plan = state.get("plan") or []
    cursor = int(state.get("cursor") or 0)
    return list(plan[cursor:])


def _past_deadline(state: OrchestratorState) -> bool:
    deadline = state.get("deadline_ts")
    return bool(deadline) and time.monotonic() > float(deadline)


def _append_trace(state: OrchestratorState, note: str) -> list[str]:
    return [*(state.get("trace") or []), note]


def _remaining_seconds(state: OrchestratorState) -> float | None:
    """整次编排的剩余墙钟秒数；没有 deadline 时返回 None。"""
    deadline = state.get("deadline_ts")
    if not deadline:
        return None
    return max(0.0, float(deadline) - time.monotonic())


async def _ask(
    deps: OrchestratorDeps,
    system: str,
    user: str,
    *,
    timeout: float | None = None,
) -> str:
    """一次纯文本模型调用；异常向上抛，由节点决定降级方式。

    timeout 按整次编排剩余墙钟设置，避免单次慢模型调用把 300s 预算拖穿。
    """
    coro = deps.model.ainvoke(
        [SystemMessage(content=system), HumanMessage(content=user)],
        config=deps.model_config(),
    )
    if timeout is None:
        ai = await coro
    else:
        ai = await asyncio.wait_for(coro, timeout=max(1.0, float(timeout)))
    return text_of(getattr(ai, "content", ""))


def _evidence(state: OrchestratorState, *, clip: int = EVIDENCE_CLIP) -> str:
    """已完成步骤的摘要，供 sql/code/replan/answer 的提示词引用。"""
    history = state.get("history") or []
    if not history:
        return "（暂无已完成步骤）"
    lines: list[str] = []
    for step in history:
        head = "[%s] %s（%s）" % (step.get("id"), step.get("kind"), step.get("status"))
        body = _clip(step.get("result") or step.get("error") or "", clip)
        lines.append("%s %s\n%s" % (head, step.get("goal") or "", body))
    return "\n\n".join(lines)


def _remaining_text(state: OrchestratorState) -> str:
    steps = _remaining(state)
    if not steps:
        return "（无）"
    return "\n".join(
        "[%s] %s：%s" % (s.get("id"), s.get("kind"), s.get("goal")) for s in steps
    )


def _problem_text(state: OrchestratorState) -> str:
    parts = ["【用户问题】%s" % (state.get("question") or "").strip()]
    context = (state.get("context") or "").strip()
    if context:
        parts.append("【已知信息】%s" % context)
    deliverable = (state.get("deliverable") or "").strip()
    if deliverable:
        parts.append("【期望产出】%s" % deliverable)
    return "\n".join(parts)


def _step_target(step: PlanStep) -> str:
    parts = ["【当前步骤】类型 %s" % step.get("kind"), "目标：%s" % (step.get("goal") or "")]
    tables = step.get("tables") or []
    if tables:
        parts.append("涉及表：%s" % "、".join(tables))
    note = (step.get("note") or "").strip()
    if note:
        parts.append("依赖/口径：%s" % note)
    attempt = int(step.get("attempt") or 1)
    if attempt > 1:
        parts.append(
            "这是第 %d 次尝试；上一次失败原因：%s"
            % (attempt, _clip(step.get("error") or "", 300))
        )
    partial = (step.get("partial") or "").strip()
    if partial:
        parts.append("上一次已取得的有效数据（可直接复用，不要重复查询）：\n%s" % _clip(partial, 1200))
    return "\n".join(parts)


# ---------------------------------------------------------------- 步骤状态更新


def _finish_step(
    state: OrchestratorState,
    step: PlanStep,
    *,
    status: str,
    result: str = "",
    error: str = "",
    artifacts: list[dict[str, Any]] | None = None,
    streak: int | None = None,
    trace_note: str = "",
) -> dict[str, Any]:
    """把当前步写入 history 并推进游标；终态才走这里。"""
    history = list(state.get("history") or [])
    done = dict(step)
    done.update(
        {
            "status": status,
            "result": result,
            "error": error,
            "artifacts": list(artifacts or []),
        }
    )
    history.append(done)  # type: ignore[arg-type]
    streak = (
        streak
        if streak is not None
        else (0 if status == STATUS_OK else int(state.get("error_streak") or 0) + 1)
    )
    return {
        "history": history,
        "cursor": int(state.get("cursor") or 0) + 1,
        "last_status": status,
        "retry_pending": False,
        "error_streak": streak,
        # 成功就清掉旧错误，否则收尾原因会引用几步之前已经修好的报错
        "last_error": error or ("" if status == STATUS_OK else state.get("last_error") or ""),
        "trace": _append_trace(
            state,
            trace_note
            or "[%s] %s → %s" % (step.get("id"), step.get("kind"), status),
        ),
    }


def _retry_step(
    state: OrchestratorState, step: PlanStep, error: str, partial: str = ""
) -> dict[str, Any]:
    """原步重试：游标不动、attempt 加一；是否还能重试由 _error_update 判断。

    partial 是失败前已经拿到的工具结果，写回计划步骤供下一次尝试直接复用。
    """
    plan = list(state.get("plan") or [])
    cursor = int(state.get("cursor") or 0)
    attempt = int(step.get("attempt") or 1) + 1
    plan[cursor] = {  # type: ignore[assignment]
        **step,
        "attempt": attempt,
        "error": error,
        "partial": partial or step.get("partial") or "",
    }
    return {
        "plan": plan,
        "last_status": STATUS_ERROR,
        "retry_pending": True,
        "error_streak": int(state.get("error_streak") or 0) + 1,
        "last_error": error,
        "trace": _append_trace(
            state,
            "[%s] %s 第 %d 次失败，原步重试：%s"
            % (step.get("id"), step.get("kind"), attempt - 1, _clip(error, 120)),
        ),
    }


def _error_update(
    state: OrchestratorState,
    step: PlanStep,
    error: str,
    *,
    result: str = "",
) -> dict[str, Any]:
    """执行失败的分流：重试预算内原地重试，否则终结本步交给 replan 路由。

    result 是失败前已经拿到的部分结论（代码沙箱预算用尽时很常见）：
    终结时必须留在 history 里，否则最终答复只剩一句「预算用尽」，用户拿不到任何数据。
    """
    attempt = int(step.get("attempt") or 1)
    streak = int(state.get("error_streak") or 0) + 1
    if attempt < MAX_STEP_ATTEMPTS and streak < MAX_ERROR_STREAK:
        return _retry_step(state, step, error, result)
    return _finish_step(
        state,
        step,
        status=STATUS_ERROR,
        result=result,
        error=error,
        streak=streak,
        trace_note="[%s] %s 报错超限，交给重规划：%s"
        % (step.get("id"), step.get("kind"), _clip(error, 120)),
    )


def _stop_update(state: OrchestratorState, note: str) -> dict[str, Any]:
    """超时或全程步数用尽：保留游标，让未执行的步骤如实出现在 remaining 里。"""
    return {
        "last_status": STATUS_DEADLINE,
        "retry_pending": False,
        "trace": _append_trace(state, note),
    }


def _counted(update: dict[str, Any]) -> dict[str, Any]:
    """给执行节点的更新补上「执行次数 +1」，由 state.executed 的 reducer 聚合。"""
    update["executed"] = 1
    return update


def _out_of_budget(state: OrchestratorState) -> dict[str, Any] | None:
    """进入执行节点前的总预算检查；超了就不再执行任何一步。"""
    if _past_deadline(state):
        return _stop_update(state, "整体超时，停止发起新步骤")
    executed = int(state.get("executed") or 0)
    if executed >= MAX_TOTAL_STEPS:
        return _stop_update(
            state, "执行次数已达上限 %d 次，停止发起新步骤" % MAX_TOTAL_STEPS
        )
    return None


# ---------------------------------------------------------------- plan


async def plan_node(state: OrchestratorState, deps: OrchestratorDeps) -> dict[str, Any]:
    """把用户问题拆成有序步骤；解析失败时降级为单个 code 步骤。"""
    brief = _problem_text(state)
    try:
        timeout = _remaining_seconds(state)
        reply = await _ask(deps, PLAN_SYSTEM, brief, timeout=timeout)
        steps = parse_plan(reply, start_id=1)
        if not steps:
            # 只补一次格式修复，不做多轮重试：规划失败本身就该尽快降级
            reply = await _ask(
                deps,
                PLAN_SYSTEM + "\n\n" + PLAN_REPAIR,
                brief,
                timeout=_remaining_seconds(state),
            )
            steps = parse_plan(reply, start_id=1)
    except Exception as exc:
        logger.warning("规划节点模型调用失败：%s", exc)
        steps = []

    if not steps:
        # 降级：整件事交给代码沙箱 —— 它能力最全，至少不会因为计划解析失败而空转
        steps = [
            new_step(
                step_id=1,
                kind=STEP_CODE,
                goal=state.get("question") or "回答用户的数据问题",
                note="规划解析失败，降级为代码执行",
            )
        ]
        trace = "规划解析失败，降级为单个 code 步骤"
    else:
        trace = "生成计划：%s" % "；".join(
            "[%s]%s" % (s.get("kind"), _clip(s.get("goal") or "", 60)) for s in steps
        )

    return {
        "plan": steps,
        "cursor": 0,
        "last_status": STATUS_OK,
        "retry_pending": False,
        "trace": _append_trace(state, trace),
    }


# ---------------------------------------------------------------- sql

def _partial_text(successes: Sequence[tuple[str, str, str]]) -> str:
    """把失败前已经成功返回的查询结果压成可复用的部分结果文本。"""
    if not successes:
        return ""
    lines = ["执行中断前已成功返回的查询结果（可直接复用，不要重复查询）："]
    for name, arg, output in successes[-3:]:
        body = _clip(output, 800).replace("\n", "\n  ")
        lines.append("- %s(%s)\n  %s" % (name, _clip(arg, 200), body))
    return _clip("\n".join(lines), 2000)


def _finish_deadline_step(
    state: OrchestratorState, step: PlanStep, partial: str
) -> dict[str, Any]:
    """步骤执行中撞到整次 deadline：把已取得的部分结果写进 history 后直接收尾。"""
    update = _finish_step(
        state,
        step,
        status=STATUS_ERROR,
        result=partial,
        error="整体超时，中断当前 SQL 步",
    )
    update["last_status"] = STATUS_DEADLINE
    update["trace"] = _append_trace(state, "整体超时，中断 SQL 步（保留已取得的部分结果）")
    return update


def _finalize_retry_on_stop(
    state: OrchestratorState, step: PlanStep, stopped: dict[str, Any]
) -> dict[str, Any]:
    """重试被预算拦下时，把上一步尝试的失败与部分结果落进 history，别让它变成「未执行」。"""
    if not state.get("retry_pending"):
        return stopped
    update = _finish_step(
        state,
        step,
        status=STATUS_ERROR,
        result=step.get("partial") or "",
        error=step.get("error") or "执行预算用尽，停止重试",
    )
    update["last_status"] = stopped.get("last_status") or STATUS_DEADLINE
    trace = list(stopped.get("trace") or [])
    trace.append(
        "[%s] %s 停止重试，已保留失败前取得的部分结果" % (step.get("id"), step.get("kind"))
    )
    update["trace"] = trace
    return update


def _sql_token_set(sql: str) -> set[str]:
    """SQL 粗粒度词集合，用于近似重复查询提示（不做语法解析）。"""
    return set(re.findall(r"[a-z_][a-z0-9_]*|\d+|[\u4e00-\u9fff]+", (sql or "").lower()))


def _sql_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


async def sql_node(state: OrchestratorState, deps: OrchestratorDeps) -> dict[str, Any]:
    """在当前 SQL 步上跑一个有界 ReAct 循环，产出带状态标记的结论。"""
    step = _current_step(state)
    if step is None:
        return _stop_update(state, "没有可执行的步骤")
    stopped = _out_of_budget(state)
    if stopped is not None:
        return _finalize_retry_on_stop(state, step, stopped)

    tools = list(deps.sql_tools)
    if not tools:
        # 工具箱为空（注册表没加载）时不能放模型凭记忆作答，直接收尾而不是空转重规划
        return _stop_update(state, "SQL 工具箱为空：未找到 texttosql 工具")
    by_name = {getattr(t, "name", ""): t for t in tools}
    messages: list[Any] = [
        SystemMessage(content=SQL_STEP_SYSTEM),
        HumanMessage(
            content="\n\n".join(
                [
                    _problem_text(state),
                    _step_target(step),
                    "【已完成步骤】\n%s" % _evidence(state),
                    "【剩余步骤】\n%s" % _remaining_text(state),
                ]
            )
        ),
    ]
    successes: list[tuple[str, str, str]] = []
    seen_sql: set[str] = set()
    executed_sqls: list[tuple[str, set[str]]] = []
    tool_calls_used = 0
    try:
        bound = deps.model.bind_tools(tools) if tools else deps.model
        for turn in range(MAX_SQL_TURNS):
            # 每轮都检查墙钟：只在节点入口查的话，一步能跑过 deadline 再继续收尾
            if _past_deadline(state):
                return _counted(_finish_deadline_step(state, step, _partial_text(successes)))
            # 最后一轮或工具预算用尽后不再绑定工具，强制模型基于已有结果写结论
            force_text = (
                turn >= MAX_SQL_TURNS - 1 or tool_calls_used >= MAX_SQL_TOOL_CALLS
            )
            active_model = deps.model if force_text else bound
            remaining = _remaining_seconds(state)
            try:
                if remaining is None:
                    ai = await active_model.ainvoke(messages, config=deps.model_config())
                else:
                    ai = await asyncio.wait_for(
                        active_model.ainvoke(messages, config=deps.model_config()),
                        timeout=max(1.0, remaining),
                    )
            except asyncio.TimeoutError:
                return _counted(
                    _finish_deadline_step(state, step, _partial_text(successes))
                )
            messages.append(ai)
            last_text = text_of(getattr(ai, "content", ""))
            calls = list(getattr(ai, "tool_calls", None) or [])
            if not calls:
                status, body = parse_step_verdict(last_text)
                if not body.strip():
                    return _counted(
                        _error_update(
                            state,
                            step,
                            "SQL 步没有给出结论",
                            result=_partial_text(successes),
                        )
                    )
                return _counted(_finish_step(state, step, status=status, result=body))
            for call in calls:
                name = str(call.get("name") or "")
                args = dict(call.get("args") or {})
                call_id = str(call.get("id") or name)
                tool = by_name.get(name)
                if tool is None:
                    output = "未知工具 %s，可用：%s" % (name, "、".join(by_name))
                elif tool_calls_used >= MAX_SQL_TOOL_CALLS:
                    output = (
                        "本步工具调用预算已用尽，请基于已有结果直接给出结论并写 STATUS 标记。"
                    )
                else:
                    sql_key = ""
                    if name == "texttosql_query":
                        sql_key = re.sub(
                            r"\s+", " ", str(args.get("sql") or "")
                        ).strip().lower()
                    if sql_key and sql_key in seen_sql:
                        output = (
                            "该 SQL 与之前执行过的查询重复，结果已在上文，"
                            "请直接汇总结论，不要重复执行。"
                        )
                    else:
                        if sql_key:
                            seen_sql.add(sql_key)
                        similar_hint = ""
                        if sql_key:
                            tokens = _sql_token_set(sql_key)
                            best = max(
                                (
                                    _sql_similarity(tokens, prev_tokens)
                                    for _, prev_tokens in executed_sqls
                                ),
                                default=0.0,
                            )
                            if best >= 0.85:
                                similar_hint = (
                                    "\n（提示：该 SQL 与之前执行过的查询高度相似，"
                                    "若结论已明确请勿重复查询，直接汇总结论。）"
                                )
                        tool_calls_used += 1
                        try:
                            output = str(await tool.ainvoke(args))
                        except Exception as exc:  # 工具自身已兜底，这里防假实现
                            output = "工具 %s 执行失败：%s" % (name, exc)
                        if sql_key:
                            executed_sqls.append((sql_key, _sql_token_set(sql_key)))
                        ok_query = not output.startswith(
                            ("查询执行失败", "查询超时", "查询被拒绝")
                        )
                        if name == "texttosql_query" and ok_query:
                            successes.append((name, str(args.get("sql") or ""), output))
                        if ok_query and similar_hint:
                            output += similar_hint
                messages.append(ToolMessage(output, tool_call_id=call_id, name=name))
    except Exception as exc:
        logger.warning("SQL 节点执行失败：%s", exc)
        return _counted(
            _error_update(
                state,
                step,
                "SQL 步执行失败：%s" % exc,
                result=_partial_text(successes),
            )
        )

    # 轮数用尽还没有最终回复：保留已拿到的查询结果，按报错处理交给重试/重规划
    return _counted(
        _error_update(
            state,
            step,
            "SQL 步在 %d 轮工具调用内没有给出结论" % MAX_SQL_TURNS,
            result=_partial_text(successes),
        )
    )


# ---------------------------------------------------------------- code


def _collect_artifacts(result: Any) -> list[dict[str, Any]]:
    """从 CodeAgentResult.runs 里收集产物（去重，保留最新一次的文件信息）。"""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for run in reversed(list(getattr(result, "runs", []) or [])):
        run_id = str(run.get("run_id") or "")
        for item in run.get("artifacts") or []:
            name = str(item.get("name") or "")
            if name and name not in seen:
                seen.add(name)
                found.append(
                    {
                        "name": name,
                        "run_id": run_id,
                        "size_bytes": int(item.get("size_bytes") or 0),
                    }
                )
    return found


def _code_background(state: OrchestratorState, step: PlanStep) -> str:
    """代码子代理的任务书背景：它看不到本轮对话，只能读到这段文字。"""
    parts = [
        "【用户问题】%s" % (state.get("question") or "").strip(),
    ]
    context = (state.get("context") or "").strip()
    if context:
        parts.append("【已知信息】%s" % context)
    tables = step.get("tables") or []
    if tables:
        parts.append("【涉及表】%s" % "、".join(tables))
    note = (step.get("note") or "").strip()
    if note:
        parts.append("【本步要求】%s" % note)
    attempt = int(step.get("attempt") or 1)
    if attempt > 1:
        parts.append(
            "【上次失败】第 %d 次尝试失败原因：%s"
            % (attempt, _clip(step.get("error") or "", 300))
        )
    if state.get("history"):
        parts.append("【已完成步骤】\n%s" % _evidence(state))
    return "\n\n".join(parts)


async def code_node(state: OrchestratorState, deps: OrchestratorDeps) -> dict[str, Any]:
    """把当前 code 步交给 sandbox 闭环；结果的 stop_reason 决定重试还是重规划。"""
    step = _current_step(state)
    if step is None:
        return _stop_update(state, "没有可执行的步骤")
    stopped = _out_of_budget(state)
    if stopped is not None:
        return stopped

    goal = (step.get("goal") or "") + CODE_STATUS_INSTRUCTION
    deliverable = (state.get("deliverable") or "").strip() or "结论与关键数字"
    remaining = _remaining_seconds(state)
    code_kwargs: dict[str, Any] = {}
    if remaining is not None:
        code_kwargs["deadline_s"] = max(1.0, min(240.0, remaining))
    try:
        result = await deps.run_code_task(
            goal,
            _code_background(state, step),
            deliverable,
            model=deps.model,
            callbacks=deps.callbacks,
            session_id=deps.session_id,
            **code_kwargs,
        )
    except Exception as exc:
        logger.warning("代码节点执行失败：%s", exc)
        return _counted(_error_update(state, step, "代码步执行失败：%s" % exc))

    answer = text_of(getattr(result, "answer", "") or "")
    status, cleaned = parse_step_verdict(answer)
    error = ""
    if getattr(result, "exhausted", False) and status == STATUS_OK:
        status = STATUS_ERROR
        error = "代码步预算用尽（%s）" % (getattr(result, "stop_reason", "") or "unknown")
    if "【待确认】" in cleaned:
        status = STATUS_INSUFFICIENT
        error = error or "代码步交回【待确认】问题"

    # 信封直接复用 codeagent 的渲染：结论 / 结构化结果 / 产物链接在一处生成。
    # 先把状态标记行从 answer 里摘掉，否则它会原样进【结论】和主对话。
    if isinstance(result, CodeAgentResult):
        result.answer = cleaned
        envelope = render_result(result, session_id=deps.session_id)
    else:
        envelope = cleaned

    if status == STATUS_ERROR:
        return _counted(
            _error_update(
                state,
                step,
                error or "代码步执行失败",
                result=_clip(envelope, EVIDENCE_CLIP * 3),
            )
        )
    return _counted(
        _finish_step(
            state,
            step,
            status=status,
            result=_clip(envelope, EVIDENCE_CLIP * 3),
            error=error,
            artifacts=_collect_artifacts(result),
        )
    )


# ---------------------------------------------------------------- replan


def _replan_reason(state: OrchestratorState) -> str:
    status = state.get("last_status") or ""
    detail = (state.get("last_error") or "").strip()
    labels = {
        STATUS_INSUFFICIENT: "缺数据：检索不到表/字段或结果为空",
        STATUS_CONTRADICTION: "逻辑反转：真实数据与步骤前提相反",
        STATUS_ERROR: "报错超限：重试与连续失败已到上限",
    }
    head = labels.get(status, status)
    return "%s%s" % (head, ("；" + _clip(detail, 300)) if detail else "")


async def replan_node(state: OrchestratorState, deps: OrchestratorDeps) -> dict[str, Any]:
    """修订剩余计划；只在缺数据/逻辑反转/报错超限时被路由到。"""
    if _past_deadline(state):
        return _stop_update(state, "整体超时，停止重规划")
    if int(state.get("executed") or 0) >= MAX_TOTAL_STEPS:
        # 执行次数已经用尽，重规划只会产出一份永远跑不动的计划
        return _stop_update(state, "执行次数已达上限，停止重规划")

    reason = _replan_reason(state)
    known_steps = [*(state.get("history") or []), *(state.get("plan") or [])]
    next_id = max([int(s.get("id") or 0) for s in known_steps] or [0]) + 1

    brief = "\n\n".join(
        [
            _problem_text(state),
            "【触发重规划的原因】%s" % reason,
            "【已完成步骤】\n%s" % _evidence(state),
            "【原计划剩余步骤】\n%s" % _remaining_text(state),
        ]
    )
    try:
        reply = await _ask(
            deps, REPLAN_SYSTEM, brief, timeout=_remaining_seconds(state)
        )
        steps = parse_plan(reply, start_id=next_id)
    except Exception as exc:
        logger.warning("重规划节点模型调用失败：%s", exc)
        steps = []

    replans = int(state.get("replans") or 0) + 1
    update: dict[str, Any] = {
        "plan": steps,
        "cursor": 0,
        "replans": replans,
        "replan_reason": reason,
        "error_streak": 0,
        "retry_pending": False,
    }
    if steps:
        update["trace"] = _append_trace(
            state,
            "第 %d 次重规划（%s）：%s"
            % (
                replans,
                reason.split("；")[0],
                "；".join("[%s]%s" % (s.get("kind"), _clip(s.get("goal") or "", 50)) for s in steps),
            ),
        )
    else:
        update["last_error"] = "重规划未能产出可执行步骤：%s" % reason
        update["trace"] = _append_trace(state, "第 %d 次重规划失败，收尾" % replans)
    return update


# ---------------------------------------------------------------- answer


def _finish_reason(state: OrchestratorState) -> str:
    """收尾原因：预算停止单独成句，其余沿用重规划/最后错误。"""
    if state.get("last_status") == STATUS_DEADLINE:
        return "执行预算用尽（超时或执行次数达到上限）"
    return (
        state.get("replan_reason")
        or state.get("last_error")
        or "计划执行完毕"
    )


def _fallback_answer(state: OrchestratorState) -> str:
    history = state.get("history") or []
    if not history:
        return "未能完成数据查询：%s" % _clip(_finish_reason(state), 500)
    lines = ["【结论】已完成 %d 个步骤，详见各步结果。" % len(history)]
    for step in history:
        body = _clip(step.get("result") or step.get("error") or "", EVIDENCE_CLIP)
        lines.append("\n[%s] %s（%s）\n%s" % (step.get("id"), step.get("goal"), step.get("status"), body))
    return "\n".join(lines)


async def answer_node(state: OrchestratorState, deps: OrchestratorDeps) -> dict[str, Any]:
    """汇总步骤结果；模型不可用时退回逐段拼接，保证结论不丢。"""
    history = state.get("history") or []
    remaining = _remaining(state)
    # 计划走完且最后一步成功才算 done；最后一步失败（重规划也没救回来）是 partial，
    # 一步都没有才是 failed —— 不能因为中间某步曾被 replan 过就判成 partial。
    if not history:
        stop_reason = "failed"
    elif not remaining and history[-1].get("status") == STATUS_OK:
        stop_reason = "done"
    else:
        stop_reason = "partial"

    if not history:
        return {
            "final_answer": _fallback_answer(state),
            "stop_reason": "failed",
            "trace": _append_trace(state, "无可用步骤结果，直接收尾"),
        }

    # 单步 SQL 成功且没有重规划时，步骤结论本身已是完整答复：跳过汇总模型调用，
    # 省一次长延迟和一份重复表格输出（多步/代码步仍走模型汇总）。
    if (
        stop_reason == "done"
        and len(history) == 1
        and history[0].get("kind") == STEP_SQL
        and history[0].get("status") == STATUS_OK
        and int(state.get("replans") or 0) == 0
    ):
        body = (history[0].get("result") or "").strip()
        if body:
            return {
                "final_answer": body,
                "stop_reason": "done",
                "trace": _append_trace(state, "单步 SQL 成功，直接采用步骤结论"),
            }

    brief = "\n\n".join(
        [
            _problem_text(state),
            "【已完成步骤】\n%s" % _evidence(state, clip=ENVELOPE_STEP_CLIP),
            "【未执行步骤】\n%s" % _remaining_text(state),
            "【收尾原因】%s" % _finish_reason(state),
        ]
    )
    try:
        answer = (
            await _ask(deps, ANSWER_SYSTEM, brief, timeout=_remaining_seconds(state))
        ).strip()
    except Exception as exc:
        logger.warning("汇总节点模型调用失败：%s", exc)
        answer = ""
    if not answer:
        answer = _fallback_answer(state)
    return {
        "final_answer": answer,
        "stop_reason": stop_reason,
        "trace": _append_trace(state, "汇总完成：%s" % stop_reason),
    }


# ---------------------------------------------------------------- 路由


def _node_of(step: PlanStep) -> str:
    return NODE_CODE if step.get("kind") == STEP_CODE else NODE_SQL


def route_after_plan(state: OrchestratorState) -> str:
    """计划入口路由：还有步骤就按类型进执行节点，否则直接汇总。"""
    step = _current_step(state)
    return NODE_ANSWER if step is None else _node_of(step)


def route_after_step(state: OrchestratorState) -> str:
    """执行节点之后的路由（sql / code 共用）。

    只有三类情况会去 replan，其余全部是「继续下一步」或「原地重试」：
    - ok：推进游标后的下一步（或收尾）；
    - error 且未超限：回到同一个执行节点重试当前步；
    - insufficient / contradiction / error 且超限：重规划（预算内）或收尾。
    """
    if state.get("last_status") == STATUS_DEADLINE:
        return NODE_ANSWER

    plan = state.get("plan") or []
    cursor = int(state.get("cursor") or 0)
    status = state.get("last_status") or STATUS_ERROR

    if status == STATUS_OK:
        if cursor >= len(plan):
            return NODE_ANSWER
        return _node_of(plan[cursor])

    if status == STATUS_ERROR and state.get("retry_pending"):
        step = plan[cursor] if cursor < len(plan) else None
        return _node_of(step) if step is not None else NODE_ANSWER

    if status in (STATUS_INSUFFICIENT, STATUS_CONTRADICTION, STATUS_ERROR):
        if int(state.get("replans") or 0) < MAX_REPLANS:
            return NODE_REPLAN
    return NODE_ANSWER
