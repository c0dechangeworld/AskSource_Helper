"""Plan-ReAct 编排器的状态与数据契约。

一次编排 = 一份计划（plan）+ 逐步执行（sql / code）+ 条件性重规划（replan）。
计划是「数据」不是「对话」：每一步有 kind / goal / status / attempt，
节点只改自己那一步的字段，路由只看这些字段，不解析自然语言结论。

为什么不在每步之后重规划：重规划等于再问一次模型要完整计划，复杂问题（场景 1~6）
有 3~8 步，每步一规划就是 8 次额外模型调用，而且后一步的细节依赖前一步的真实数据，
提前规划只会写出更空的步骤。只在三种「计划已经失效」的信号上重规划：
- 缺数据：检索不到表 / 字段不存在 / 查询为空（insufficient_data）；
- 逻辑反转：真实数据与步骤前提相反（contradiction）；
- 报错超限：同一步重试次数、连续失败数或执行预算用尽（error）。

状态字段说明见 OrchestratorState 的注释。
"""

from __future__ import annotations

import json
import operator
import os
from typing import Annotated, Any, NotRequired, TypedDict

__all__ = [
    "STEP_SQL",
    "STEP_CODE",
    "STATUS_PENDING",
    "STATUS_OK",
    "STATUS_INSUFFICIENT",
    "STATUS_CONTRADICTION",
    "STATUS_ERROR",
    "STATUS_DEADLINE",
    "MAX_STEPS",
    "MAX_REPLANS",
    "MAX_STEP_ATTEMPTS",
    "MAX_ERROR_STREAK",
    "MAX_SQL_TURNS",
    "MAX_SQL_TOOL_CALLS",
    "MAX_TOTAL_STEPS",
    "RECURSION_LIMIT",
    "PlanStep",
    "OrchestratorState",
    "text_of",
    "extract_json_object",
    "parse_plan",
    "parse_step_verdict",
    "new_step",
]

# 步骤类型：sql = 用 texttosql 工具集做单步取数；code = 交给代码沙箱闭环
STEP_SQL = "sql"
STEP_CODE = "code"

# 步骤终态。pending 是计划刚生成时的状态
STATUS_PENDING = "pending"
STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient_data"   # 缺数据 → 需要重规划
STATUS_CONTRADICTION = "contradiction"      # 逻辑反转 → 需要重规划
STATUS_ERROR = "error"                      # 执行报错；未超限时原步重试
STATUS_DEADLINE = "deadline"                # 超时 / 全程步数预算用尽，直接收尾


def _env_positive_int(name: str, default: int) -> int:
    """读取正整数环境变量；缺失/非法/非正数回落到默认值（部署期可调预算）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# 预算：单份计划步数、重规划次数、单步重试次数、连续失败数、单步 SQL 轮数
MAX_STEPS = 8
MAX_REPLANS = 2
MAX_STEP_ATTEMPTS = 2
MAX_ERROR_STREAK = 3
MAX_SQL_TURNS = _env_positive_int("SQLCODE_MAX_SQL_TURNS", 6)
# 单步 SQL 允许执行的工具调用总次数（一轮可并行多条，按轮次计数拦不住扇出）
MAX_SQL_TOOL_CALLS = _env_positive_int("SQLCODE_MAX_SQL_TOOL_CALLS", 10)
# 全程执行次数上限（含重试与重规划后的新步骤）：每份计划各自 8 步 × 重规划 2 次，
# 最坏能跑到 24 步以上，光靠 MAX_STEPS 管不住，必须有一个跨计划的硬上限。
MAX_TOTAL_STEPS = 16

# 图递归上限：plan(1) + 执行(≤MAX_TOTAL_STEPS) + replan(≤MAX_REPLANS) + answer(1)，
# 40 有余量；真正的边界由 MAX_TOTAL_STEPS 守，不靠递归上限兜底。
RECURSION_LIMIT = 40


class PlanStep(TypedDict):
    """计划中的一步。

    id / kind / goal / status / attempt 由 new_step 一次性给全（四个执行字段决定路由），
    tables / note / result / error / artifacts 按其用途由 plan 或执行节点补充。
    """

    id: int
    kind: str          # STEP_SQL | STEP_CODE
    goal: str          # 自包含的执行目标（表名、字段、口径、时间范围）
    status: str        # STATUS_*
    attempt: int       # 已尝试次数，从 1 开始
    tables: NotRequired[list[str]]  # 涉及的表，供 code 步写进任务书背景
    note: NotRequired[str]          # 依赖关系或口径说明
    result: NotRequired[str]        # 给上级看的结论（已脱敏）
    error: NotRequired[str]
    partial: NotRequired[str]       # 失败前已取得的有效工具结果，重试时复用
    artifacts: NotRequired[list[dict[str, Any]]]


class OrchestratorState(TypedDict, total=False):
    """图状态。所有字段可选，节点只返回自己改动的键。

    question / context / deliverable：入口参数（用户问题、已知口径、期望产出）；
    plan：**尚未执行**的步骤；cursor 指向当前步；
    history：已终结的步骤（ok / insufficient / contradiction / error），重规划后仍保留；
    replans / replan_reason：重规划次数与最近一次原因；
    last_status：最近一步的结果，路由只看它 + retry_pending + plan/cursor/replans；
    retry_pending：最近一步「原地重试」，路由据此回到同一个执行节点而不是重新规划；
    error_streak：连续失败步数，达到 MAX_ERROR_STREAK 直接重规划；
    executed：全程已执行次数（含重试与重规划后的步骤），由 operator.add 聚合，
              达到 MAX_TOTAL_STEPS 后不再发起新执行；
    last_error：最近一次错误文本，供 replan / answer 引用；
    final_answer / stop_reason：收尾结果；
    deadline_ts：整次编排的墙钟上限（time.monotonic），超时后不再发起新步骤；
    trace：每一步的执行轨迹，只用于排查与信封里的「执行过程」。
    """

    question: str
    context: str
    deliverable: str
    plan: list[PlanStep]
    cursor: int
    history: list[PlanStep]
    replans: int
    replan_reason: str
    last_status: str
    retry_pending: bool
    error_streak: int
    executed: Annotated[int, operator.add]
    last_error: str
    final_answer: str
    stop_reason: str
    deadline_ts: float
    trace: list[str]


def text_of(content: Any) -> str:
    """消息 content 容错取值：str 或分块 list（推理模型的多模态形状）。"""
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


def extract_json_object(text: str) -> dict[str, Any]:
    """从模型回复里取出第一个合法 JSON 对象。

    不用「第一个 { 到最后一个 }」的切片：模型常在 JSON 后面补一句解释，
    或把 JSON 包在 ```json 围栏里，切片法会把尾巴一起吃进去失败。
    raw_decode 从每个 { 依次试，遇到第一个能完整解析的对象就返回。
    """
    raw = text or ""
    start = raw.find("{")
    while start != -1:
        try:
            value, _ = json.JSONDecoder().raw_decode(raw[start:])
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict):
            return value
        start = raw.find("{", start + 1)
    return {}


# kind 缺失时的兜底判断：出现这些词多半是单步能出的聚合/筛选，走 SQL 更省
_SQL_HINTS = (
    "查询", "统计", "汇总", "筛选", "列出", "多少", "数量", "金额", "占比",
    "明细", "总数", "平均", "select", "count", "sum", "avg",
)


def _guess_kind(goal: str) -> str:
    lowered = goal.lower()
    return STEP_SQL if any(word in lowered for word in _SQL_HINTS) else STEP_CODE


def new_step(
    *,
    step_id: int,
    kind: str,
    goal: str,
    tables: list[str] | None = None,
    note: str = "",
) -> PlanStep:
    """构造一个待执行步骤（字段齐全，避免下游到处 get 默认值）。"""
    return PlanStep(
        id=step_id,
        kind=kind if kind in (STEP_SQL, STEP_CODE) else _guess_kind(goal),
        goal=goal,
        tables=list(tables or []),
        note=note,
        status=STATUS_PENDING,
        attempt=1,
        result="",
        error="",
        artifacts=[],
    )


def parse_plan(text: str, *, start_id: int = 1) -> list[PlanStep]:
    """把 plan / replan 节点的回复解析成步骤列表；解析不出时返回空列表。

    接受两种形状：{"steps": [...]} 与 {"plan": [...]}；kind 缺失按关键词兜底，
    空 goal 的步骤直接丢弃 —— 空目标是「凑数」，执行节点只会白烧一轮。
    """
    data = extract_json_object(text)
    raw_steps = data.get("steps") or data.get("plan") or []
    if not isinstance(raw_steps, list):
        return []

    steps: list[PlanStep] = []
    for index, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            continue
        goal = str(item.get("goal") or item.get("task") or "").strip()
        if not goal:
            continue
        kind = str(item.get("kind") or item.get("type") or "").strip().lower()
        tables = item.get("tables")
        steps.append(
            new_step(
                step_id=start_id + len(steps),
                kind=kind,
                goal=goal,
                tables=[str(t) for t in tables] if isinstance(tables, list) else [],
                note=str(item.get("note") or item.get("depends_on") or "").strip(),
            )
        )
        if len(steps) >= MAX_STEPS:
            break
    return steps


_VERDICT_PATTERN = r"status\s*[:：]\s*(ok|insufficient_data|contradiction)"


def parse_step_verdict(text: str) -> tuple[str, str]:
    """从 SQL 步的最终回复里取状态标记，返回 (status, 去掉标记后的正文)。

    SQL 节点不能靠猜语义判断「缺数据/逻辑反转」，所以在提示词里约定最后一行写
    `STATUS: ok|insufficient_data|contradiction`。标记缺失按 ok 处理：宁可少一次
    重规划，也不能把正常结论误判成失败而反复执行。
    """
    import re

    body = (text or "").strip()
    match = None
    for match in re.finditer(_VERDICT_PATTERN, body, flags=re.I):
        pass  # 取最后一处：正文里可能引用过这个词
    if match is None:
        return STATUS_OK, body
    status = match.group(1).lower()
    cleaned = (body[: match.start()] + body[match.end():]).strip()
    return status, cleaned
