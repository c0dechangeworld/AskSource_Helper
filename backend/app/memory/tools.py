"""长期记忆工具：add / update / delete / search。

user_id / agent_id 从 ContextVar 读取，绝不由模型传入；工具只接受记忆正文和元数据。
"""

import asyncio
from typing import Any, ClassVar, Literal

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from auth.database import AsyncSessionLocal

from app.graph.tools import ToolCategory, register_tool

from .context import memory_context_ids
from .schemas import MemoryCreate, MemoryUpdate
from .service import MemoryNotFound, create_memory, delete_memory, search_memories, update_memory


class SaveMemoryArgs(BaseModel):
    content: str = Field(min_length=1, max_length=20000, description="要记住的内容")
    type: Literal["preference", "fact", "event"] = Field(default="fact", description="偏好 / 事实 / 事件")
    importance: float = Field(default=0.7, ge=0, le=1, description="重要程度 0~1")


@register_tool(
    category=ToolCategory.CORE,
    icon="bookmark",
    label="记住信息",
    max_calls=5,
    example='save_memory(content="用户偏好 Python 3.12", type="preference")',
)
class SaveMemoryTool(BaseTool):
    name: str = "save_memory"
    description: str = (
        "把用户明确要求记住的信息、稳定偏好或纠正写进长期记忆。"
        "用户说“记住/别忘了/我偏好…”或纠正你之前的说法时必须调用；不要传 user_id。"
    )
    args_schema: ClassVar[Any] = SaveMemoryArgs

    async def _arun(
        self,
        content: str,
        type: Literal["preference", "fact", "event"] = "fact",
        importance: float = 0.7,
    ) -> str:
        user_id, agent_id, _session, _turn = memory_context_ids()
        if agent_id is None or user_id == 0:
            return "记忆上下文缺失，未能写入；请稍后重试。"
        async with AsyncSessionLocal() as db:
            row = await create_memory(
                db,
                agent_id,
                user_id,
                MemoryCreate(
                    content=content,
                    type=type,
                    importance=importance,
                    source="tool",
                ),
            )
        return f"已记录：{row.content}（{row.type}， importance={row.importance}）"

    def _run(self, *args: Any, **kwargs: Any) -> str:
        return asyncio.run(self._arun(*args, **kwargs))


class UpdateMemoryArgs(BaseModel):
    memory_id: int = Field(ge=1, description="要修改的记忆 id")
    content: str | None = Field(default=None, max_length=20000, description="新内容")
    importance: float | None = Field(default=None, ge=0, le=1, description="新重要程度")


@register_tool(
    category=ToolCategory.CORE,
    icon="pencil",
    label="更新记忆",
    max_calls=3,
    example='update_memory(memory_id=12, content="用户改用 Python 3.12")',
)
class UpdateMemoryTool(BaseTool):
    name: str = "update_memory"
    description: str = "修改已记录的长期记忆。用户说“刚才记错了 / 改成…”时调用；不要传 user_id。"
    args_schema: ClassVar[Any] = UpdateMemoryArgs

    async def _arun(
        self,
        memory_id: int,
        content: str | None = None,
        importance: float | None = None,
    ) -> str:
        user_id, agent_id, _session, _turn = memory_context_ids()
        if agent_id is None or user_id == 0:
            return "记忆上下文缺失，未能更新；请稍后重试。"
        async with AsyncSessionLocal() as db:
            try:
                row = await update_memory(
                    db,
                    agent_id,
                    user_id,
                    memory_id,
                    MemoryUpdate(content=content, importance=importance),
                )
            except MemoryNotFound:
                return f"没有找到 id={memory_id} 的长期记忆。"
        return f"已更新：{row.content}"

    def _run(self, *args: Any, **kwargs: Any) -> str:
        return asyncio.run(self._arun(*args, **kwargs))


class DeleteMemoryArgs(BaseModel):
    memory_id: int = Field(ge=1, description="要删除的记忆 id")


@register_tool(
    category=ToolCategory.CORE,
    icon="trash",
    label="删除记忆",
    max_calls=3,
    example="delete_memory(memory_id=12)",
)
class DeleteMemoryTool(BaseTool):
    name: str = "delete_memory"
    description: str = "删除一条错误的或已过期的长期记忆。用户明确说“忘掉这条”时调用。"
    args_schema: ClassVar[Any] = DeleteMemoryArgs

    async def _arun(self, memory_id: int) -> str:
        user_id, agent_id, _session, _turn = memory_context_ids()
        if agent_id is None or user_id == 0:
            return "记忆上下文缺失，未能删除；请稍后重试。"
        async with AsyncSessionLocal() as db:
            try:
                await delete_memory(db, agent_id, user_id, memory_id)
            except MemoryNotFound:
                return f"没有找到 id={memory_id} 的长期记忆。"
        return f"已删除记忆 {memory_id}。"

    def _run(self, *args: Any, **kwargs: Any) -> str:
        return asyncio.run(self._arun(*args, **kwargs))


class SearchMemoryArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="要检索的记忆线索")


@register_tool(
    category=ToolCategory.CORE,
    icon="search",
    label="检索记忆",
    max_calls=3,
    example='search_memory(query="用户的 Python 版本偏好")',
)
class SearchMemoryTool(BaseTool):
    name: str = "search_memory"
    description: str = (
        "当回答明显依赖用户过去说过、但当前上下文里没有的信息时调用。"
        "不要因为好奇而调用；高重要度记忆已经自动注入，无需重复确认。"
    )
    args_schema: ClassVar[Any] = SearchMemoryArgs

    async def _arun(self, query: str) -> str:
        user_id, agent_id, _session, _turn = memory_context_ids()
        if agent_id is None or user_id == 0:
            return "记忆上下文缺失，未能检索；请稍后重试。"
        async with AsyncSessionLocal() as db:
            hits = await search_memories(db, agent_id, user_id, query, limit=5)
        if not hits:
            return "没有找到相关记忆。"
        return "\n".join(
            f"- [{hit.type} · {hit.score:.2f}] {hit.content}" for hit in hits
        )

    def _run(self, *args: Any, **kwargs: Any) -> str:
        return asyncio.run(self._arun(*args, **kwargs))
