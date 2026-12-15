"""HITL 服务层测试：真实 sqlite 内存库 + 假 agent，验证落库、续跑、清理与清扫。

不连 MySQL、不发网络请求；ChatManager.get 与 checkpointer 换成内存替身。
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.database
import app.chat.service as chat_service
from app.agents import service as agent_service
from app.agents.schemas import AgentCreate, AgentUpdate
from app.chat import interrupt_service
from app.chat.chat_manager import ChatManager
from app.chat import router as chat_router
from app.chat.schemas import ChatResumeRequest, HitlDecision
from app.database import Base
from app.memory.context import memory_context_ids
from app.session import router as session_router
from app.session import service as session_service
from app.session.models import (
    ChatInterrupt,
    ChatMessage,
    ChatSession,
    ChatSummary,
    ChatToolCall,
    ChatTurn,
)
from app.agents.models import Agent, AgentPrompt
from app.workspace.models import Workspace
import app.agents.models  # noqa: F401
import app.workspace.models  # noqa: F401

_TABLES = [
    Workspace.__table__,
    Agent.__table__,
    AgentPrompt.__table__,
    ChatSession.__table__,
    ChatTurn.__table__,
    ChatMessage.__table__,
    ChatSummary.__table__,
    ChatToolCall.__table__,
    ChatInterrupt.__table__,
]


class _FakeSaver:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.fail = False

    async def adelete_thread(self, thread_id: str) -> None:
        if self.fail:
            raise RuntimeError("delete failed")
        self.deleted.append(thread_id)


class _FakeAgent:
    platform = "deepseek"
    model_name = "deepseek-chat"
    chat_model = "fake-model"

    def __init__(self) -> None:
        self.stream_scripts: list[list[dict[str, Any]]] = []
        self.pending_scripts: list[list[dict[str, Any]]] = []
        self.astream_calls: list[tuple[list[Any], dict[str, Any]]] = []
        self.pending_calls: list[str] = []

    def effective_thinking(self, thinking: bool | None) -> bool:
        return bool(thinking)

    def descriptor(self, thinking: bool = False) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "model": self.model_name,
            "thinking": bool(thinking),
        }

    async def astream(self, history, **kwargs):
        self.astream_calls.append((list(history), kwargs))
        events = self.stream_scripts.pop(0) if self.stream_scripts else []
        for event in events:
            yield event

    async def pending_interrupts(self, thread_id: str):
        self.pending_calls.append(thread_id)
        return self.pending_scripts.pop(0) if self.pending_scripts else []


def _info(
    interrupt_id: str,
    *,
    name: str = "data_orchestrator",
    args: dict[str, Any] | None = None,
    call_id: str = "call_g",
    all_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    args = args or {"question": "q"}
    calls = all_calls or [{"name": name, "call_id": call_id, "args": args}]
    return {
        "id": interrupt_id,
        "value": {
            "action_requests": [{"name": name, "args": args, "description": "desc"}],
            "review_configs": [
                {"action_name": name, "allowed_decisions": ["approve", "edit", "reject"]}
            ],
        },
        "next": ("HumanInTheLoopMiddleware.after_model",),
        "gated_calls": [{"name": name, "call_id": call_id, "args": args}],
        "all_calls": calls,
    }


async def _setup(monkeypatch, agent: _FakeAgent):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(
        engine, class_=AsyncSession, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(app.database, "AsyncSessionLocal", maker)
    saver = _FakeSaver()
    monkeypatch.setattr(ChatManager, "_checkpointer", saver)
    monkeypatch.setattr(ChatManager, "_hitl", None)

    async def fake_get(_db):
        return SimpleNamespace(pick=lambda **kw: agent)

    monkeypatch.setattr(ChatManager, "get", staticmethod(fake_get))
    turns: list[Any] = []

    async def fake_enqueue(turn, **kw):
        turns.append(turn)

    monkeypatch.setattr(chat_service.memory_pipeline, "enqueue_turn", fake_enqueue)
    return engine, maker, saver, turns


async def _new_session(maker, user_id: int = 1) -> int:
    async with maker() as db:
        session = await session_service.create_session(
            db, user_id=user_id, platform="deepseek", model="deepseek-chat"
        )
        return session.id


async def _pause(
    agent: _FakeAgent,
    sid: int,
    info: dict[str, Any],
    *,
    events: list[dict[str, Any]] | None = None,
    message: str = "问",
    user_id: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    agent.stream_scripts.append(
        events
        if events is not None
        else [
            {"type": "segment_start", "segment_id": 1},
            {"type": "token", "text": "先看"},
        ]
    )
    agent.pending_scripts.append([info])
    collected = [
        e async for e in chat_service.astream_chat(user_id=user_id, message=message, session_id=sid)
    ]
    ev = next(e for e in collected if e["type"] == "interrupt")
    return collected, ev


def test_pause_writes_single_assistant_row_and_no_gated_tool_row(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info = _info("int-pause")
        events = [
            {"type": "segment_start", "segment_id": 1},
            {"type": "token", "text": "先看"},
            {"type": "tool_start", "tool": "current_datetime", "call_id": "call_p", "input": {}},
            {
                "type": "tool_end",
                "tool": "current_datetime",
                "call_id": "call_p",
                "preview": "ok",
                "result": "ok",
                "duration_ms": 5,
            },
            {
                "type": "usage",
                "segment_id": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "input_token_details": {},
                "output_token_details": {},
            },
        ]
        collected, ev = await _pause(agent, sid, info, events=events)
        types = [e["type"] for e in collected]
        assert "interrupt" in types and "done" not in types
        assert ev["message_id"]
        assert ev["action_requests"][0]["call_id"] == "call_g"
        assert ev["status"] == "pending"
        assert ev["expires_at"].endswith("Z")

        async with maker() as db:
            msgs = (
                await db.scalars(
                    select(ChatMessage).where(ChatMessage.session_id == sid).order_by(ChatMessage.id)
                )
            ).all()
            assert len(msgs) == 2
            assistant = msgs[1]
            assert assistant.content == "先看"
            assert assistant.id == ev["message_id"]
            assert assistant.turn_id is not None
            calls = (
                await db.scalars(
                    select(ChatToolCall).where(ChatToolCall.message_id == assistant.id)
                )
            ).all()
            # 暂停前已执行的普通工具行保留；待审 gated 工具没有行
            assert [c.tool_name for c in calls] == ["current_datetime"]
            assert calls[0].status == "done"
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-pause")
            )
            assert row is not None
            assert row.status == "pending"
            assert row.assistant_message_id == assistant.id
            assert row.context_json["segment_id"] == 1
            assert "agent_id" in row.context_json
            assert row.context_json["hitl_tools"] is None
            turn = await db.get(ChatTurn, assistant.turn_id)
            assert turn is not None
            assert turn.input_tokens == 10 and turn.model_calls == 1

        assert saver.deleted == []  # 暂停不删 thread
        assert turns == []  # 暂停不入记忆
        kwargs = agent.astream_calls[-1][1]
        assert kwargs["thread_id"] == f"{sid}:{assistant.turn_id}"
        assert kwargs["hitl_tools"] is None

    asyncio.run(run())


def test_normal_completion_deletes_thread_and_done_has_message_id(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        agent.stream_scripts.append(
            [
                {"type": "segment_start", "segment_id": 1},
                {"type": "token", "text": "回答"},
            ]
        )
        agent.pending_scripts.append([])
        events = [
            e async for e in chat_service.astream_chat(user_id=1, message="问", session_id=sid)
        ]
        assert events[-1]["type"] == "done"
        assert events[-1]["content"] == "回答"
        assert events[-1]["message_id"] is not None
        async with maker() as db:
            msg = await db.get(ChatMessage, events[-1]["message_id"])
            assert msg is not None and msg.turn_id is not None
            assert saver.deleted == [f"{sid}:{msg.turn_id}"]
        assert len(turns) == 1

    asyncio.run(run())


def test_memory_enqueue_failure_does_not_block_done(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, _turns = await _setup(monkeypatch, agent)

        async def boom(turn, **kw):
            raise RuntimeError("memory down")

        monkeypatch.setattr(chat_service.memory_pipeline, "enqueue_turn", boom)
        sid = await _new_session(maker)
        agent.stream_scripts.append([{"type": "token", "text": "回答"}])
        agent.pending_scripts.append([])
        events = [
            e async for e in chat_service.astream_chat(user_id=1, message="问", session_id=sid)
        ]
        assert events[-1]["type"] == "done"
        assert saver.deleted  # 正常路径仍然收尾

    asyncio.run(run())


def test_astream_chat_passes_hitl_tools_three_states(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        current = {"hitl_tools": None}

        async def fake_resolve(_db, _key):
            return agent_service.AgentContext(
                agent_id=1,
                agent_key="chat",
                prompt_version=1,
                system_prompt="sys",
                platform="",
                model="",
                thinking=False,
                tool_names=None,
                hitl_tools=current["hitl_tools"],
                hitl_ttl_seconds=None,
            )

        monkeypatch.setattr(agent_service, "resolve_agent", fake_resolve)
        for value in (None, [], ["x"]):
            current["hitl_tools"] = value
            sid = await _new_session(maker)
            agent.stream_scripts.append([{"type": "token", "text": "ok"}])
            agent.pending_scripts.append([])
            _ = [
                e async for e in chat_service.astream_chat(user_id=1, message="问", session_id=sid)
            ]
            assert agent.astream_calls[-1][1]["hitl_tools"] == value

    asyncio.run(run())


def test_approve_resume_updates_same_row_accumulates_usage_and_segments(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info = _info("int-approve")
        pause_events = [
            {"type": "segment_start", "segment_id": 1},
            {"type": "token", "text": "先看"},
            {
                "type": "usage",
                "segment_id": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "input_token_details": {},
                "output_token_details": {},
            },
        ]
        _collected, ev = await _pause(agent, sid, info, events=pause_events)
        message_id = ev["message_id"]
        thread_id = ev["thread_id"]

        agent.pending_scripts.append([info])  # 步骤 4 检查
        agent.pending_scripts.append([])  # 步骤 9 无新中断
        agent.stream_scripts.append(
            [
                {
                    "type": "tool_start",
                    "tool": "data_orchestrator",
                    "call_id": "call_g",
                    "input": {"question": "q"},
                },
                {
                    "type": "tool_end",
                    "tool": "data_orchestrator",
                    "call_id": "call_g",
                    "preview": "r",
                    "result": "r",
                    "duration_ms": 12,
                },
                {"type": "segment_start", "segment_id": 2},
                {
                    "type": "tool_start",
                    "tool": "current_datetime",
                    "call_id": "call_c",
                    "input": {},
                },
                {
                    "type": "tool_end",
                    "tool": "current_datetime",
                    "call_id": "call_c",
                    "preview": "ok",
                    "result": "ok",
                    "duration_ms": 3,
                },
                {"type": "token", "text": "结果"},
                {
                    "type": "usage",
                    "segment_id": 2,
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "total_tokens": 10,
                    "input_token_details": {},
                    "output_token_details": {},
                },
            ]
        )
        events = [
            e
            async for e in chat_service.astream_resume(
                user_id=1, interrupt_id="int-approve", decisions=[{"type": "approve"}]
            )
        ]
        types = [e["type"] for e in events]
        assert types[:2] == ["meta", "interrupt_resolved"]
        assert types[-1] == "done"
        assert events[-1]["content"] == "先看结果"
        assert events[-1]["message_id"] == message_id
        assert events[1]["decisions"] == [{"index": 0, "type": "approve"}]

        kwargs = agent.astream_calls[-1][1]
        assert kwargs["initial_tool_calls"] == [
            {"name": "data_orchestrator", "call_id": "call_g", "args": {"question": "q"}}
        ]
        assert kwargs["initial_segment_id"] == 1
        assert kwargs["resume"] == {"decisions": [{"type": "approve"}]}
        assert kwargs["thread_id"] == thread_id

        async with maker() as db:
            assistants = (
                await db.scalars(
                    select(ChatMessage).where(
                        ChatMessage.session_id == sid, ChatMessage.role == "assistant"
                    )
                )
            ).all()
            assert len(assistants) == 1
            assert assistants[0].id == message_id
            assert assistants[0].content == "先看结果"
            calls = (
                await db.scalars(
                    select(ChatToolCall)
                    .where(ChatToolCall.message_id == message_id)
                    .order_by(ChatToolCall.seq)
                )
            ).all()
            by_call = {c.call_id: c for c in calls}
            assert len(calls) == 2
            gated = by_call["call_g"]
            assert gated.status == "done" and gated.decision == "approve"
            assert gated.input_json == {"question": "q"}
            assert gated.segment_id == 1
            assert by_call["call_c"].segment_id == 2
            assert by_call["call_c"].decision == ""
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-approve")
            )
            assert row.status == "resumed"
            assert row.thread_deleted_at is not None
            turn = await db.get(ChatTurn, row.turn_id)
            assert turn.input_tokens == 17
            assert turn.output_tokens == 8
            assert turn.total_tokens == 25
            assert turn.model_calls == 2
            assert turn.last_input_tokens == 7
        assert thread_id in saver.deleted
        assert len(turns) == 1
        assert "用户：问" in turns[0].text and "助手：先看结果" in turns[0].text
        # 续跑恢复记忆上下文
        uid, aid, mem_sid, mem_turn = memory_context_ids()
        assert uid == 1 and mem_sid == sid and mem_turn is not None

    asyncio.run(run())


def test_reject_resume_synthesizes_rejected_tool_row(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info = _info("int-reject", args={"question": "q"})
        _collected, ev = await _pause(agent, sid, info, events=[{"type": "segment_start", "segment_id": 1}])
        message_id = ev["message_id"]
        agent.pending_scripts.append([info])
        agent.pending_scripts.append([])
        agent.stream_scripts.append(
            [
                {"type": "segment_start", "segment_id": 2},
                {"type": "token", "text": "好的，不执行"},
            ]
        )
        events = [
            e
            async for e in chat_service.astream_resume(
                user_id=1,
                interrupt_id="int-reject",
                decisions=[{"type": "reject", "message": "别跑"}],
            )
        ]
        assert events[-1]["type"] == "done"
        assert not any(e["type"] == "tool_start" for e in events)
        assert events[-1]["content"] == "好的，不执行"
        assert agent.astream_calls[-1][1]["initial_tool_calls"] == []
        async with maker() as db:
            calls = (
                await db.scalars(
                    select(ChatToolCall).where(ChatToolCall.message_id == message_id)
                )
            ).all()
            assert len(calls) == 1
            row_call = calls[0]
            assert row_call.tool_name == "data_orchestrator"
            assert row_call.call_id == "call_g"
            assert row_call.status == "rejected"
            assert row_call.decision == "reject"
            assert row_call.input_json == {"question": "q"}
            assert row_call.result_text == "别跑"
            assert row_call.segment_id == 1
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-reject")
            )
            assert row.status == "rejected"
            assert row.thread_deleted_at is not None
        assert len(turns) == 1

    asyncio.run(run())


def test_edit_resume_uses_edited_args(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info = _info("int-edit", args={"question": "old"})
        _collected, ev = await _pause(agent, sid, info, events=[{"type": "segment_start", "segment_id": 1}])
        message_id = ev["message_id"]
        agent.pending_scripts.append([info])
        agent.pending_scripts.append([])
        agent.stream_scripts.append(
            [
                {
                    "type": "tool_start",
                    "tool": "data_orchestrator",
                    "call_id": "call_g",
                    "input": {"question": "new"},
                },
                {
                    "type": "tool_end",
                    "tool": "data_orchestrator",
                    "call_id": "call_g",
                    "preview": "r",
                    "result": "r",
                    "duration_ms": 2,
                },
                {"type": "segment_start", "segment_id": 2},
                {"type": "token", "text": "完成"},
            ]
        )
        events = [
            e
            async for e in chat_service.astream_resume(
                user_id=1,
                interrupt_id="int-edit",
                decisions=[
                    {
                        "type": "edit",
                        "edited_action": {
                            "name": "data_orchestrator",
                            "args": {"question": "new"},
                        },
                    }
                ],
            )
        ]
        assert events[-1]["type"] == "done"
        assert agent.astream_calls[-1][1]["initial_tool_calls"] == [
            {"name": "data_orchestrator", "call_id": "call_g", "args": {"question": "new"}}
        ]
        async with maker() as db:
            call = await db.scalar(
                select(ChatToolCall).where(ChatToolCall.message_id == message_id)
            )
            assert call.input_json == {"question": "new"}
            assert call.decision == "edit"
            assert call.status == "done"
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-edit")
            )
            assert row.status == "resumed"

    asyncio.run(run())


def test_second_interrupt_keeps_assistant_row_and_thread(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info1 = _info("int-1", args={"question": "one"}, call_id="call_1")
        _collected, ev = await _pause(agent, sid, info1, events=[{"type": "segment_start", "segment_id": 1}])
        message_id = ev["message_id"]

        info2 = _info("int-2", args={"question": "two"}, call_id="call_2")
        agent.pending_scripts.append([info1])
        agent.pending_scripts.append([info2])
        agent.stream_scripts.append(
            [
                {
                    "type": "tool_start",
                    "tool": "data_orchestrator",
                    "call_id": "call_1",
                    "input": {"question": "one"},
                },
                {
                    "type": "tool_end",
                    "tool": "data_orchestrator",
                    "call_id": "call_1",
                    "preview": "r1",
                    "result": "r1",
                    "duration_ms": 1,
                },
                {"type": "segment_start", "segment_id": 2},
                {"type": "token", "text": "中"},
            ]
        )
        events1 = [
            e
            async for e in chat_service.astream_resume(
                user_id=1, interrupt_id="int-1", decisions=[{"type": "approve"}]
            )
        ]
        assert events1[-1]["type"] == "interrupt"
        assert events1[-1]["interrupt_id"] == "int-2"
        assert events1[-1]["message_id"] == message_id
        assert saver.deleted == []  # 二次中断不删 thread

        async with maker() as db:
            rows = (
                await db.scalars(
                    select(ChatInterrupt).where(ChatInterrupt.session_id == sid).order_by(ChatInterrupt.id)
                )
            ).all()
            assert [r.interrupt_id for r in rows] == ["int-1", "int-2"]
            assert rows[0].status == "resumed"
            assert rows[1].status == "pending"
            assert rows[1].assistant_message_id == message_id
            assert rows[1].context_json["segment_id"] == 2
            assistants = (
                await db.scalars(
                    select(ChatMessage).where(
                        ChatMessage.session_id == sid, ChatMessage.role == "assistant"
                    )
                )
            ).all()
            assert len(assistants) == 1

        agent.pending_scripts.append([info2])
        agent.pending_scripts.append([])
        agent.stream_scripts.append(
            [
                {
                    "type": "tool_start",
                    "tool": "data_orchestrator",
                    "call_id": "call_2",
                    "input": {"question": "two"},
                },
                {
                    "type": "tool_end",
                    "tool": "data_orchestrator",
                    "call_id": "call_2",
                    "preview": "r2",
                    "result": "r2",
                    "duration_ms": 1,
                },
                {"type": "segment_start", "segment_id": 3},
                {"type": "token", "text": "完"},
            ]
        )
        events2 = [
            e
            async for e in chat_service.astream_resume(
                user_id=1, interrupt_id="int-2", decisions=[{"type": "approve"}]
            )
        ]
        assert events2[-1]["type"] == "done"
        assert events2[-1]["content"] == "中完"
        assert saver.deleted
        async with maker() as db:
            rows = (
                await db.scalars(
                    select(ChatInterrupt).where(ChatInterrupt.session_id == sid).order_by(ChatInterrupt.id)
                )
            ).all()
            assert all(r.status == "resumed" for r in rows)
            calls = (
                await db.scalars(
                    select(ChatToolCall)
                    .where(ChatToolCall.message_id == message_id)
                    .order_by(ChatToolCall.seq)
                )
            ).all()
            assert [(c.call_id, c.segment_id) for c in calls] == [
                ("call_1", 1),
                ("call_2", 2),
            ]

    asyncio.run(run())


def test_expired_resume_sets_expired_and_claim_is_committed_immediately(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        async with maker() as db:
            msg = await session_service.append_message(
                db, sid, 1, role="assistant", content="", turn_id=None
            )
            row = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id=f"{sid}:1",
                interrupt=_info("int-exp"),
                actions=[],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
                ttl_seconds=60,
            )
            row.expires_at = interrupt_service._utcnow() - timedelta(seconds=1)
            await db.commit()
        events = [
            e
            async for e in chat_service.astream_resume(
                user_id=1, interrupt_id="int-exp", decisions=[{"type": "approve"}]
            )
        ]
        assert events[-1]["type"] == "error"
        assert "过期" in events[-1]["message"]
        assert f"{sid}:1" in saver.deleted
        async with maker() as db:
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-exp")
            )
            assert row.status == "expired"
            assert row.thread_deleted_at is not None

        # claim 立即提交：另一个会话能立刻看到 resuming；过期行也能先抢到 resuming
        async with maker() as db:
            msg2 = await session_service.append_message(
                db, sid, 1, role="assistant", content="", turn_id=None
            )
            row2 = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id=f"{sid}:2",
                interrupt=_info("int-claim"),
                actions=[],
                assistant_message_id=msg2.id,
                context_json={"segment_id": 1},
            )
            row2.expires_at = interrupt_service._utcnow() - timedelta(seconds=1)
            await db.commit()
        async with maker() as db:
            claimed = await interrupt_service.claim(
                db, interrupt_id="int-claim", user_id=1, decisions=[{"type": "approve"}]
            )
            assert claimed is not None and claimed.status == "resuming"
        async with maker() as db:
            visible = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-claim")
            )
            assert visible.status == "resuming"

    asyncio.run(run())


def test_list_pending_filters_expired_and_commits_lazy_expiry(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        async with maker() as db:
            msg = await session_service.append_message(
                db, sid, 1, role="assistant", content="", turn_id=None
            )
            expired = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id="t-exp",
                interrupt=_info("int-old"),
                actions=[{"name": "data_orchestrator", "args": {}, "call_id": "c1", "allowed_decisions": ["approve"]}],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
            )
            expired.expires_at = interrupt_service._utcnow() - timedelta(seconds=5)
            await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id="t-ok",
                interrupt=_info("int-ok"),
                actions=[{"name": "data_orchestrator", "args": {"question": "q"}, "call_id": "c2", "allowed_decisions": ["approve"]}],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
            )
            await db.commit()

        async with maker() as db:
            out = await chat_router.list_interrupts(
                session_id=sid, current_user=SimpleNamespace(id=1), db=db
            )
            assert [o.interrupt_id for o in out] == ["int-ok"]
            assert out[0].message_id == msg.id
            assert out[0].status == "pending"
            assert out[0].expires_at.endswith("Z")
            assert out[0].action_requests[0]["call_id"] == "c2"
            # 越权查询：别人的 session_id 返回 404
            with pytest.raises(HTTPException) as exc:
                await chat_router.list_interrupts(
                    session_id=sid, current_user=SimpleNamespace(id=2), db=db
                )
            assert exc.value.status_code == 404
        # 惰性过期已提交：关闭会话后重新查仍是 expired
        async with maker() as db:
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-old")
            )
            assert row.status == "expired"

    asyncio.run(run())


def test_delete_session_checks_ownership_and_cleans_terminal_threads(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker, user_id=1)
        async with maker() as db:
            msg = await session_service.append_message(
                db, sid, 1, role="assistant", content="", turn_id=None
            )
            pending = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id="t-pending",
                interrupt=_info("int-p"),
                actions=[],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
            )
            terminal = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id="t-terminal",
                interrupt=_info("int-t"),
                actions=[],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
            )
            terminal.status = "resumed"
            await db.commit()
        # 越权删除：404 且不删 checkpoint / 行
        async with maker() as db:
            with pytest.raises(HTTPException) as exc:
                await session_router.remove_session(
                    session_id=sid, current_user=SimpleNamespace(id=2), db=db
                )
            assert exc.value.status_code == 404
        assert saver.deleted == []
        async with maker() as db:
            assert await db.get(ChatSession, sid) is not None
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-p")
            )
            assert row.status == "pending"
        # 本人删除：覆盖终态未标记删除的行（t-terminal 也返回并 forget）
        async with maker() as db:
            await session_router.remove_session(
                session_id=sid, current_user=SimpleNamespace(id=1), db=db
            )
        assert set(saver.deleted) == {"t-pending", "t-terminal"}
        async with maker() as db:
            assert await db.get(ChatSession, sid) is None

    asyncio.run(run())


def test_expire_idempotent_heartbeat_and_shared_thread_guard(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        now = interrupt_service._utcnow()

        async def seed(interrupt_id: str, thread_id: str, **fields):
            async with maker() as db:
                msg = await session_service.append_message(
                    db, sid, 1, role="assistant", content="", turn_id=None
                )
                row = await interrupt_service.create(
                    db,
                    session_id=sid,
                    turn_id=None,
                    thread_id=thread_id,
                    interrupt=_info(interrupt_id),
                    actions=[],
                    assistant_message_id=msg.id,
                    context_json={"segment_id": 1},
                    ttl_seconds=60,
                )
                for key, value in fields.items():
                    setattr(row, key, value)
                await db.commit()

        await seed(
            "i-exp", "t-exp",
            expires_at=now - timedelta(seconds=5),
        )
        await seed(
            "i-hb", "t-hb",
            status="resuming",
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=60),
        )
        await seed(
            "i-stale", "t-stale",
            status="resuming",
            heartbeat_at=now - timedelta(seconds=1000),
            expires_at=now + timedelta(seconds=60),
        )
        await seed(
            "i-shared-old", "t-shared",
            expires_at=now - timedelta(seconds=5),
        )
        await seed(
            "i-shared-new", "t-shared",
            expires_at=now + timedelta(seconds=600),
        )

        async with maker() as db:
            threads = await interrupt_service.expire(db)
        assert "t-exp" in threads and "t-stale" in threads
        assert "t-hb" not in threads
        assert "t-shared" not in threads  # 同 thread 还有 pending 行，不能删
        async with maker() as db:
            hb = await db.scalar(select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "i-hb"))
            stale = await db.scalar(select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "i-stale"))
            shared_old = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "i-shared-old")
            )
            assert hb.status == "resuming"
            assert stale.status == "expired"
            assert shared_old.status == "expired"

        # 标记已删后不再返回（幂等）
        async with maker() as db:
            await interrupt_service.mark_thread_deleted(db, threads)
            again = await interrupt_service.expire(db)
        assert "t-exp" not in again and "t-stale" not in again

        # 删除失败不标记：终态行下一轮仍会被返回重试
        await seed("i-retry", "t-retry", expires_at=now - timedelta(seconds=5))
        async with maker() as db:
            first = await interrupt_service.expire(db)
            assert "t-retry" in first
        async with maker() as db:
            second = await interrupt_service.expire(db)
            assert "t-retry" in second
        async with maker() as db:
            await interrupt_service.mark_thread_deleted(db, ["t-retry"])
            third = await interrupt_service.expire(db)
            assert "t-retry" not in third

        # 心跳停止超过 grace 才过期
        async with maker() as db:
            hb = await db.scalar(select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "i-hb"))
            hb.heartbeat_at = now - timedelta(seconds=1000)
            await db.commit()
        async with maker() as db:
            threads = await interrupt_service.expire(db)
            assert "t-hb" in threads

    asyncio.run(run())


def test_time_base_is_naive_utc_and_expires_at_iso_ends_with_z(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        async with maker() as db:
            msg = await session_service.append_message(
                db, sid, 1, role="assistant", content="", turn_id=None
            )
            row = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=None,
                thread_id="t-time",
                interrupt=_info("int-time"),
                actions=[],
                assistant_message_id=msg.id,
                context_json={"segment_id": 1},
                ttl_seconds=60,
            )
            await db.commit()
        assert row.created_at.tzinfo is None
        assert row.expires_at.tzinfo is None
        assert abs((row.expires_at - row.created_at).total_seconds() - 60) < 1
        assert row.expires_at_iso.endswith("Z")
        # 与 _utcnow 同基准（naive UTC，不是本地 +08:00）
        assert abs((row.created_at - interrupt_service._utcnow()).total_seconds()) < 5

    asyncio.run(run())


def test_agent_hitl_json_mapping_and_ttl_default_fallback(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        async with maker() as db:
            created = await agent_service.create_agent(
                db, AgentCreate(agent_key="hitl_a", system_prompt="s", hitl={})
            )
            assert created.hitl == {}
            ctx = await agent_service.resolve_agent(db, "hitl_a")
            assert ctx.hitl_tools == [] and ctx.hitl_ttl_seconds is None

            await agent_service.update_agent(
                db, created.id, AgentUpdate(hitl={"tools": ["web_search"], "ttl_seconds": 30})
            )
            ctx = await agent_service.resolve_agent(db, "hitl_a")
            assert ctx.hitl_tools == ["web_search"] and ctx.hitl_ttl_seconds == 30

            await agent_service.update_agent(
                db, created.id, AgentUpdate(hitl={"ttl_seconds": 90})
            )
            ctx = await agent_service.resolve_agent(db, "hitl_a")
            assert ctx.hitl_tools is None and ctx.hitl_ttl_seconds == 90

            await agent_service.update_agent(db, created.id, AgentUpdate(hitl=None))
            ctx = await agent_service.resolve_agent(db, "hitl_a")
            assert ctx.hitl_tools is None and ctx.hitl_ttl_seconds is None

    asyncio.run(run())


def test_resume_pre_stream_failure_rolls_back_and_reemits_interrupt(monkeypatch):
    async def run():
        agent = _FakeAgent()
        _engine, maker, _saver, _turns = await _setup(monkeypatch, agent)
        sid = await _new_session(maker)
        info = _info("int-rollback")
        _collected, ev = await _pause(agent, sid, info, events=[{"type": "segment_start", "segment_id": 1}])
        agent.pending_scripts.append([info])

        async def boom(history, **kwargs):
            if False:
                yield {}
            raise RuntimeError("boom")

        agent.astream = boom  # type: ignore[method-assign]
        events = [
            e
            async for e in chat_service.astream_resume(
                user_id=1, interrupt_id="int-rollback", decisions=[{"type": "approve"}]
            )
        ]
        types = [e["type"] for e in events]
        assert types[0] == "meta"
        assert "interrupt_resolved" in types
        # 重新发出同一 interrupt 让卡片恢复可点，再给 error
        assert types[-2] == "interrupt"
        assert events[-2]["interrupt_id"] == "int-rollback"
        assert events[-2]["expires_at"] == ev["expires_at"]
        assert types[-1] == "error"
        async with maker() as db:
            row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == "int-rollback")
            )
            assert row.status == "pending"
            assert row.decisions_json is None
            assert row.resolved_at is None
            assert row.heartbeat_at is None

    asyncio.run(run())


def test_resume_request_schema_normalizes_decisions():
    payload = ChatResumeRequest(
        interrupt_id="int-1",
        decisions=[HitlDecision(type="approve"), HitlDecision(type="reject", message="no")],
    )
    dumped = [d.model_dump(exclude_none=True) for d in payload.decisions]
    assert dumped == [{"type": "approve", "message": ""}, {"type": "reject", "message": "no"}]
