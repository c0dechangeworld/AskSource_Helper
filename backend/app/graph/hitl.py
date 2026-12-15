"""HITL 策略与中间件工厂：一张图服务所有 agent，暂停策略按请求上下文动态判定。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain.agents.middleware import HumanInTheLoopMiddleware, InterruptOnConfig

from app.config import get_app_settings
from app.graph.tools import all_tool_names, iter_tool_specs

# 全局策略：本期不按 agent 配 mode / allowed_decisions（那需要每个 agent 一张图）
DEFAULT_ALLOWED = ["approve", "edit", "reject"]


def default_gated_tools() -> tuple[str, ...]:
    """默认审批面：注册表里声明了 requires_approval 的工具。"""
    return tuple(name for name, spec in iter_tool_specs() if spec.requires_approval)


def gated_tool_names(context: Mapping[str, Any]) -> tuple[str, ...]:
    """本请求生效的审批名单：上下文点名优先，否则用注册表默认。

    上下文里 hitl_tools=[] 表示「本轮不暂停任何工具」（显式关闭），
    None/缺省表示「按默认策略」——与 tool_names 的三态语义保持一致。
    """
    raw = context.get("hitl_tools")
    if raw is None:
        return default_gated_tools()
    return tuple(str(name) for name in raw if str(name))


def _when(request: Any) -> bool:
    """middleware 的 when 回调：同一张图里按本次请求的上下文决定拦不拦。

    没有 context 时按空字典处理（fail-closed）：走注册表默认名单，
    避免遗漏传 context 的调用路径静默跳过默认 gated 工具。
    """
    context = getattr(request.runtime, "context", None)
    if not isinstance(context, Mapping):
        context = {}
    name = str((request.tool_call or {}).get("name") or "")
    return name in gated_tool_names(context)


def build_middleware() -> HumanInTheLoopMiddleware:
    """整池共用一份：interrupt_on 的键是全量工具，具体拦谁由 when 决定。

    键必须覆盖注册表全部工具，不能只写默认名单：agent 级 hitl_json 可能临时
    指定一个新工具，名单外的工具中间件根本不会看 when。
    """
    import app.tools  # noqa: F401  确保注册表已由工具包导入填充（独立导入/单测也安全）

    interrupt_on: dict[str, bool | InterruptOnConfig] = {  # pyright: ignore[reportAssignmentType]
        name: {"allowed_decisions": list(DEFAULT_ALLOWED), "when": _when}
        for name in all_tool_names()
    }
    return HumanInTheLoopMiddleware(interrupt_on=interrupt_on, interrupt_mode="batched")


def hitl_enabled() -> bool:
    return bool(get_app_settings().hitl_enabled)


def thread_id_of(session_id: int, turn_id: int | None) -> str:
    """一轮一个 thread：跨轮复用会把上一轮 messages 叠进来，历史已经在 DB 里。"""
    if turn_id is None:
        raise ValueError("turn_id 不能为空：HITL 的 thread_id 依赖它")
    return f"{session_id}:{turn_id}"
