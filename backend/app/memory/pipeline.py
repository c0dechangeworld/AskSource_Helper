"""turn 级异步抽取缓冲。

chat.service 在一轮最终答复落库后调用 `enqueue_turn`；默认累积 3 轮或约 2000 token
再批量抽取，遇到“记住 / 纠正 / 偏好”等强信号立即插队。抽取在独立任务里跑，
不阻塞 SSE 响应。
"""

import asyncio
from dataclasses import dataclass
from typing import Any

from auth.database import AsyncSessionLocal

from .extractor import extract_memories
from .service import create_memory, list_injectable_memories

STRONG_SIGNALS = (
    "记住",
    "请记得",
    "别忘了",
    "我偏好",
    "我喜欢",
    "我一直用",
    "纠正一下",
    "我说错了",
    "不是这样",
)


@dataclass
class BufferedTurn:
    agent_id: int | None
    user_id: int
    session_id: int | None
    turn_id: int | None
    text: str
    tokens: int
    model: Any


def has_strong_signal(text: str) -> bool:
    normalized = (text or "").lower()
    return any(signal in normalized for signal in STRONG_SIGNALS)


class MemoryPipeline:
    def __init__(self, *, max_turns: int = 3, max_tokens: int = 2000) -> None:
        self.max_turns = max(1, max_turns)
        self.max_tokens = max(1, max_tokens)
        self._buffers: dict[tuple[int, int], list[BufferedTurn]] = {}
        self._tasks: set[asyncio.Task] = set()

    async def enqueue_turn(self, turn: BufferedTurn, *, force: bool = False) -> None:
        if turn.agent_id is None or not turn.text.strip():
            return
        key = (turn.agent_id, turn.user_id)
        bucket = self._buffers.setdefault(key, [])
        bucket.append(turn)
        token_total = sum(item.tokens for item in bucket)
        should_flush = (
            force
            or has_strong_signal(turn.text)
            or len(bucket) >= self.max_turns
            or token_total >= self.max_tokens
        )
        if not should_flush:
            return

        pending = list(bucket)
        bucket.clear()
        task = asyncio.create_task(self._flush(key, pending))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _flush(self, key: tuple[int, int], turns: list[BufferedTurn]) -> None:
        agent_id, user_id = key
        try:
            async with AsyncSessionLocal() as db:
                existing_rows = await list_injectable_memories(db, agent_id, user_id, limit=20)
            existing = [row.content for row in existing_rows]

            extracted = await extract_memories(
                turns[-1].model,
                [item.text for item in turns],
                existing,
            )
            if not extracted:
                return
            async with AsyncSessionLocal() as db:
                for item in extracted:
                    item.turn_id = turns[-1].turn_id
                    await create_memory(db, agent_id, user_id, item)
        except Exception:
            # 后台抽取失败不能影响对话；下一轮还会继续尝试
            return

    async def flush_session(self, agent_id: int, user_id: int) -> None:
        """session 结束保底：把未达阈值的尾部轮次也抽掉。"""
        key = (agent_id, user_id)
        pending = self._buffers.pop(key, [])
        if pending:
            await self._flush(key, pending)


pipeline = MemoryPipeline()
