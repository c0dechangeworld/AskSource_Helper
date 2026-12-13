import asyncio
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.memory.models import AgentMemory
from app.memory.pipeline import has_strong_signal
from app.memory.schemas import MemoryCreate
from app.memory.service import content_hash, create_memory, similarity


def _as_session(db: Any) -> AsyncSession:
    """FakeDb 只实现被调到的方法，cast 让类型检查通过，运行期仍是替身。"""
    return cast(AsyncSession, db)


def test_agent_memory_has_planned_columns():
    columns = set(AgentMemory.__table__.columns.keys())
    assert {
        "agent_id",
        "user_id",
        "type",
        "content",
        "importance",
        "source",
        "turn_id",
        "hash",
        "enabled",
        "ttl",
    } <= columns


def test_content_hash_and_similarity():
    assert content_hash(" 用户偏好 Python  ") == content_hash("用户偏好 Python")
    assert similarity("用户偏好 Python 3.12", "用户偏好Python3.12") > 0.9
    assert similarity("完全无关", "另一句话") < 0.3


def test_strong_signal_detection():
    assert has_strong_signal("请记住我用中文回答")
    assert has_strong_signal("纠正一下，我不用 3.11")
    assert not has_strong_signal("今天天气不错")


def test_parse_extracted_handles_code_fence():
    from app.memory.extractor import parse_extracted

    content = """```json
[
  {"type": "preference", "content": "用户偏好中文回答", "importance": 0.9},
  {"type": "event", "content": "下周上线", "importance": 0.7, "ttl_hours": 72},
  {"type": "unknown", "content": ""}
]
```"""
    items = parse_extracted(content)
    assert len(items) == 2
    assert items[0].type == "preference"
    assert items[0].source == "extractor"
    assert items[1].type == "event"
    assert items[1].ttl is not None


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeDb:
    def __init__(self, *, scalar_row=None, rows=None):
        self.scalar_row = scalar_row
        self.rows = rows or []
        self.added = []
        self.commits = 0

    async def scalar(self, _stmt):
        return self.scalar_row

    async def scalars(self, _stmt):
        return FakeResult(self.rows)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.commits += 1

    async def refresh(self, _row):
        pass


def test_create_memory_exact_duplicate_returns_existing():
    existing = AgentMemory(
        id=9,
        agent_id=1,
        user_id=2,
        type="fact",
        content="用户用 Python",
        importance=0.8,
        source="tool",
        hash=content_hash("用户用 Python"),
        enabled=True,
    )
    db = FakeDb(scalar_row=existing)
    row = asyncio.run(
        create_memory(
            _as_session(db),
            1,
            2,
            MemoryCreate(content="用户用 Python", type="fact"),
        )
    )
    assert row is existing
    assert db.added == []


def test_create_memory_near_duplicate_updates_instead_of_add():
    near = AgentMemory(
        id=10,
        agent_id=1,
        user_id=2,
        type="preference",
        content="用户偏好Python 3.12",
        importance=0.6,
        source="tool",
        hash="old",
        enabled=True,
    )
    db = FakeDb(rows=[near])
    row = asyncio.run(
        create_memory(
            _as_session(db),
            1,
            2,
            MemoryCreate(content="用户偏好 Python 3.12", type="preference", importance=0.9),
        )
    )
    assert row is near
    assert row.hash == content_hash("用户偏好 Python 3.12")
    assert row.importance == 0.9
    assert db.added == []


def test_memory_tools_are_registered():
    import app.tools  # noqa: F401
    from app.graph import get_tool_spec

    for name in ("save_memory", "update_memory", "delete_memory", "search_memory"):
        assert get_tool_spec(name) is not None
