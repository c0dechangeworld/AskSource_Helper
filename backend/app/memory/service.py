"""长期记忆的读写、去重与召回。

写入：工具/抽取器共用，先精确 hash 去重，再近似文本去重；同一 type 的高相似内容走 update。
读取：自动注入取全局 + 当前用户的高重要度记忆；检索用轻量文本相似度 + importance 加权。
"""

from datetime import datetime
from difflib import SequenceMatcher

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import AgentMemory
from .schemas import MemoryCreate, MemoryOut, MemorySearchHit, MemoryUpdate

DUPLICATE_THRESHOLD = 0.9
SEARCH_THRESHOLD = 0.2


class MemoryNotFound(Exception):
    """记忆不存在或不属于当前用户"""


def content_hash(content: str) -> str:
    import hashlib

    return hashlib.sha256((content or "").strip().encode("utf-8")).hexdigest()


def _normalize(text: str) -> str:
    return "".join((text or "").split()).lower()


def similarity(left: str, right: str) -> float:
    a, b = _normalize(left), _normalize(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


async def create_memory(
    db: AsyncSession,
    agent_id: int,
    user_id: int,
    payload: MemoryCreate,
) -> AgentMemory:
    """新增或合并一条记忆；返回落库后的行。"""
    text = payload.content.strip()
    digest = content_hash(text)

    existing = await db.scalar(
        select(AgentMemory).where(
            AgentMemory.agent_id == agent_id,
            AgentMemory.user_id == user_id,
            AgentMemory.type == payload.type,
            AgentMemory.hash == digest,
        )
    )
    if existing is not None:
        return existing

    candidates = (
        await db.scalars(
            select(AgentMemory).where(
                AgentMemory.agent_id == agent_id,
                AgentMemory.user_id == user_id,
                AgentMemory.type == payload.type,
                AgentMemory.enabled.is_(True),
            )
        )
    ).all()
    for row in candidates:
        if similarity(row.content, text) >= DUPLICATE_THRESHOLD:
            row.content = text
            row.importance = max(row.importance or 0, payload.importance)
            row.source = payload.source
            row.turn_id = payload.turn_id
            row.hash = digest
            row.ttl = payload.ttl
            await db.commit()
            await db.refresh(row)
            return row

    row = AgentMemory(
        agent_id=agent_id,
        user_id=user_id,
        type=payload.type,
        content=text,
        importance=payload.importance,
        source=payload.source,
        turn_id=payload.turn_id,
        hash=digest,
        enabled=True,
        ttl=payload.ttl,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def update_memory(
    db: AsyncSession,
    agent_id: int,
    user_id: int,
    memory_id: int,
    payload: MemoryUpdate,
) -> AgentMemory:
    row = await db.get(AgentMemory, memory_id)
    if row is None or row.agent_id != agent_id or row.user_id != user_id:
        raise MemoryNotFound(f"长期记忆 {memory_id} 不存在")

    fields = payload.model_dump(exclude_unset=True)
    content = fields.pop("content", None)
    for key, value in fields.items():
        setattr(row, key, value)
    if content is not None:
        row.content = content.strip()
        row.hash = content_hash(row.content)
    await db.commit()
    await db.refresh(row)
    return row


async def delete_memory(
    db: AsyncSession, agent_id: int, user_id: int, memory_id: int
) -> None:
    row = await db.get(AgentMemory, memory_id)
    if row is None or row.agent_id != agent_id or row.user_id != user_id:
        raise MemoryNotFound(f"长期记忆 {memory_id} 不存在")
    await db.delete(row)
    await db.commit()


async def list_injectable_memories(
    db: AsyncSession,
    agent_id: int,
    user_id: int,
    *,
    limit: int = 20,
) -> list[AgentMemory]:
    """自动注入用：全局 + 当前用户，启用且未过期，按 importance 排序。"""
    now = datetime.now()
    rows = (
        await db.scalars(
            select(AgentMemory)
            .where(
                AgentMemory.agent_id == agent_id,
                or_(AgentMemory.user_id == 0, AgentMemory.user_id == user_id),
                AgentMemory.enabled.is_(True),
                or_(AgentMemory.ttl.is_(None), AgentMemory.ttl > now),
            )
            .order_by(AgentMemory.importance.desc(), AgentMemory.updated_at.desc())
            .limit(max(0, limit))
        )
    ).all()
    return list(rows)


async def search_memories(
    db: AsyncSession,
    agent_id: int,
    user_id: int,
    query: str,
    *,
    limit: int = 5,
) -> list[MemorySearchHit]:
    """检索兜底：轻量文本相似度 + importance 加权，不依赖向量库。"""
    candidates = await list_injectable_memories(db, agent_id, user_id, limit=200)
    hits: list[MemorySearchHit] = []
    for row in candidates:
        score = 0.7 * similarity(query, row.content) + 0.3 * float(row.importance or 0)
        if score >= SEARCH_THRESHOLD:
            hits.append(
                MemorySearchHit(
                    id=row.id,
                    content=row.content,
                    type=row.type,
                    importance=float(row.importance or 0),
                    score=round(score, 4),
                )
            )
    hits.sort(key=lambda item: item.score, reverse=True)
    return hits[: max(0, limit)]


def to_out(row: AgentMemory) -> MemoryOut:
    return MemoryOut.model_validate(row)
