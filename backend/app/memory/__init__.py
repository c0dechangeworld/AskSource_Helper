"""长期记忆模块。

写入：save_memory 工具 + turn 级异步抽取；读取：自动注入 + search_memory 兜底。
存储复用 `agent_memories` 表，粒度为 `agent_id + user_id`。
"""

from .context import memory_context_ids, set_memory_context
from .models import AgentMemory
from .schemas import MemoryCreate, MemoryOut, MemorySearchHit, MemoryUpdate
from .service import (
    MemoryNotFound,
    create_memory,
    delete_memory,
    list_injectable_memories,
    search_memories,
    update_memory,
)

__all__ = [
    "AgentMemory",
    "MemoryCreate",
    "MemoryNotFound",
    "MemoryOut",
    "MemorySearchHit",
    "MemoryUpdate",
    "create_memory",
    "delete_memory",
    "list_injectable_memories",
    "memory_context_ids",
    "search_memories",
    "set_memory_context",
    "update_memory",
]
