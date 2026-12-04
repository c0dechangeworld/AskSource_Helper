"""请求级的记忆上下文。

工具是模型池里的无参单例，不能从构造参数拿 user_id / agent_id；
由 chat.service 在每轮开始时写入 ContextVar，工具执行时再读取。
user_id / agent_id 由框架注入，绝不接受模型传入。
"""

from contextvars import ContextVar

_current_user_id: ContextVar[int] = ContextVar("memory_current_user_id", default=0)
_current_agent_id: ContextVar[int | None] = ContextVar("memory_current_agent_id", default=None)
_current_session_id: ContextVar[int | None] = ContextVar("memory_current_session_id", default=None)
_current_turn_id: ContextVar[int | None] = ContextVar("memory_current_turn_id", default=None)


def set_memory_context(
    *,
    user_id: int | None = None,
    agent_id: int | None = None,
    session_id: int | None = None,
    turn_id: int | None = None,
) -> None:
    """只覆盖显式传入的字段；未传的沿用当前请求上下文。"""
    if user_id is not None:
        _current_user_id.set(user_id)
    if agent_id is not None:
        _current_agent_id.set(agent_id)
    if session_id is not None:
        _current_session_id.set(session_id)
    if turn_id is not None:
        _current_turn_id.set(turn_id)


def memory_context_ids() -> tuple[int, int | None, int | None, int | None]:
    """返回 (user_id, agent_id, session_id, turn_id)。"""
    return (
        _current_user_id.get(),
        _current_agent_id.get(),
        _current_session_id.get(),
        _current_turn_id.get(),
    )
