"""图级 HITL 测试：InMemorySaver + 假模型，不连库不发网络。"""

import asyncio
import json

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool
from langgraph.checkpoint.memory import InMemorySaver

import app.chat.chat_manager as chat_manager_module
from app.chat.chat_manager import ModelAgent
from app.graph.hitl import build_middleware


def _make_model(script: list[AIMessage]):
    """按顺序返回 script 里的 AIMessage；记录每次模型调用收到的消息。"""
    state = {"i": 0, "calls": []}

    class ScriptedModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "scripted"

        def bind_tools(self, tools, **kwargs):  # type: ignore[override]
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
            state["calls"].append(list(messages))
            idx = min(state["i"], len(script) - 1)
            msg = script[idx]
            state["i"] += 1
            return ChatResult(generations=[ChatGeneration(message=msg)])

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
            msg = self._generate(messages).generations[0].message
            chunks = [
                {
                    "name": c["name"],
                    "args": json.dumps(c["args"]),
                    "id": c["id"],
                    "index": i,
                    "type": "tool_call_chunk",
                }
                for i, c in enumerate(msg.tool_calls)
            ]
            yield ChatGenerationChunk(
                message=AIMessageChunk(content=msg.content, tool_call_chunks=chunks)
            )

    return ScriptedModel(), state


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _make_tools():
    runs: dict[str, list] = {"analyze_data": [], "current_datetime": []}

    class GatedTool(BaseTool):
        name: str = "analyze_data"
        description: str = "fake gated"

        def _run(self, question: str = "", **kw) -> str:  # type: ignore[override]
            runs["analyze_data"].append(question)
            return f"ran:{question}"

    class PlainTool(BaseTool):
        name: str = "current_datetime"
        description: str = "fake plain"

        def _run(self, **kw) -> str:  # type: ignore[override]
            runs["current_datetime"].append(1)
            return "2026-12-15"

    return [GatedTool(), PlainTool()], runs


def _build_agent(monkeypatch, script: list[AIMessage]):
    model, state = _make_model(script)
    monkeypatch.setattr(chat_manager_module, "build_model", lambda *_a, **_k: model)
    tools, runs = _make_tools()
    agent = ModelAgent(
        "deepseek",
        "deepseek-chat",
        api_key="sk-test",
        tools=tools,
        checkpointer=InMemorySaver(),
        hitl=build_middleware(),
    )
    return agent, runs, state


def test_pause_has_no_tool_start_for_gated_tool(monkeypatch):
    agent, _runs, _state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "hi"}, "call_g"),
            AIMessage(content="完成"),
        ],
    )
    tid = "1:1"
    events = asyncio.run(_collect(agent, tid))
    assert "interrupt" not in [e["type"] for e in events]  # 图级事件不含 service 的 interrupt
    assert not any(e["type"] == "tool_start" and e["tool"] == "analyze_data" for e in events)
    pending = asyncio.run(agent.pending_interrupts(tid))
    assert len(pending) == 1
    info = pending[0]
    assert info["id"]
    assert info["gated_calls"] == [
        {"name": "analyze_data", "call_id": "call_g", "args": {"question": "hi"}}
    ]
    assert [c["name"] for c in info["all_calls"]] == ["analyze_data"]


def test_approve_runs_tool_once_and_emits_complete_tool_events(monkeypatch):
    agent, runs, state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "hi"}, "call_g"),
            AIMessage(content="完成"),
        ],
    )
    tid = "1:2"
    asyncio.run(_collect(agent, tid))
    info = asyncio.run(agent.pending_interrupts(tid))[0]
    events = asyncio.run(
        _collect(
            agent,
            tid,
            resume={"decisions": [{"type": "approve"}]},
            initial_tool_calls=info["all_calls"],
            initial_segment_id=1,
        )
    )
    starts = [e for e in events if e["type"] == "tool_start"]
    ends = [e for e in events if e["type"] == "tool_end"]
    assert len(starts) == 1
    assert starts[0]["call_id"] == "call_g"
    assert starts[0]["input"] == {"question": "hi"}
    assert len(ends) == 1
    assert ends[0]["call_id"] == "call_g"
    assert ends[0]["duration_ms"] is not None
    assert runs["analyze_data"] == ["hi"]
    body = "".join(e["text"] for e in events if e["type"] == "token")
    assert body == "完成"
    # 续跑后的模型调用是段 2（暂停在段 1）
    segs = [e["segment_id"] for e in events if e["type"] == "segment_start"]
    assert segs == [2]
    assert len(state["calls"]) == 2


def test_mixed_gated_and_ungated_calls_both_execute_on_resume(monkeypatch):
    model, _state = _make_model(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "analyze_data", "args": {"question": "hi"}, "id": "call_g", "type": "tool_call"},
                    {"name": "current_datetime", "args": {}, "id": "call_p", "type": "tool_call"},
                ],
            ),
            AIMessage(content="全部完成"),
        ]
    )
    monkeypatch.setattr(chat_manager_module, "build_model", lambda *_a, **_k: model)
    tools, runs = _make_tools()
    agent = ModelAgent(
        "deepseek",
        "deepseek-chat",
        api_key="sk-test",
        tools=tools,
        checkpointer=InMemorySaver(),
        hitl=build_middleware(),
    )
    tid = "1:3"
    asyncio.run(_collect(agent, tid))
    info = asyncio.run(agent.pending_interrupts(tid))[0]
    assert {c["name"] for c in info["all_calls"]} == {"analyze_data", "current_datetime"}
    events = asyncio.run(
        _collect(
            agent,
            tid,
            resume={"decisions": [{"type": "approve"}]},
            initial_tool_calls=info["all_calls"],
            initial_segment_id=1,
        )
    )
    starts = {e["call_id"]: e for e in events if e["type"] == "tool_start"}
    assert set(starts) == {"call_g", "call_p"}
    assert starts["call_g"]["input"] == {"question": "hi"}
    assert starts["call_p"]["input"] == {}
    ends = {e["call_id"]: e for e in events if e["type"] == "tool_end"}
    assert ends["call_g"]["duration_ms"] is not None
    assert ends["call_p"]["duration_ms"] is not None
    assert runs["analyze_data"] == ["hi"]
    assert runs["current_datetime"] == [1]


def test_without_initial_tool_calls_resume_loses_call_id_and_input(monkeypatch):
    """回归保护：不预置 initial_tool_calls 时 on_tool_start 会退化成空 call_id/空入参。"""
    agent, _runs, _state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "hi"}, "call_g"),
            AIMessage(content="完成"),
        ],
    )
    tid = "1:4"
    asyncio.run(_collect(agent, tid))
    events = asyncio.run(
        _collect(agent, tid, resume={"decisions": [{"type": "approve"}]})
    )
    starts = [e for e in events if e["type"] == "tool_start"]
    assert starts and starts[0]["call_id"] == ""
    assert starts[0]["input"] == {}


def test_reject_skips_tool_and_model_still_answers(monkeypatch):
    agent, runs, state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "hi"}, "call_g"),
            AIMessage(content="已按你的要求不执行"),
        ],
    )
    tid = "1:5"
    asyncio.run(_collect(agent, tid))
    events = asyncio.run(
        _collect(
            agent,
            tid,
            resume={"decisions": [{"type": "reject", "message": "不要跑"}]},
            initial_tool_calls=[],
            initial_segment_id=1,
        )
    )
    assert runs["analyze_data"] == []
    assert not any(e["type"] == "tool_start" for e in events)
    body = "".join(e["text"] for e in events if e["type"] == "token")
    assert body == "已按你的要求不执行"
    # 模型确实收到了拒绝的 ToolMessage
    tool_msgs = [m for m in state["calls"][-1] if getattr(m, "type", "") == "tool"]
    assert tool_msgs and "不要跑" in str(tool_msgs[0].content)


def test_edit_runs_tool_with_edited_args(monkeypatch):
    agent, runs, _state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "old"}, "call_g"),
            AIMessage(content="完成"),
        ],
    )
    tid = "1:6"
    asyncio.run(_collect(agent, tid))
    events = asyncio.run(
        _collect(
            agent,
            tid,
            resume={
                "decisions": [
                    {
                        "type": "edit",
                        "edited_action": {
                            "name": "analyze_data",
                            "args": {"question": "new"},
                        },
                    }
                ]
            },
            initial_tool_calls=[
                {"name": "analyze_data", "call_id": "call_g", "args": {"question": "new"}}
            ],
            initial_segment_id=1,
        )
    )
    starts = [e for e in events if e["type"] == "tool_start"]
    assert starts[0]["input"] == {"question": "new"}
    assert runs["analyze_data"] == ["new"]


def test_two_consecutive_interrupts_have_distinct_ids(monkeypatch):
    agent, runs, _state = _build_agent(
        monkeypatch,
        [
            _tool_call("analyze_data", {"question": "one"}, "call_1"),
            _tool_call("analyze_data", {"question": "two"}, "call_2"),
            AIMessage(content="全部完成"),
        ],
    )
    tid = "1:7"
    asyncio.run(_collect(agent, tid))
    first = asyncio.run(agent.pending_interrupts(tid))[0]
    events1 = asyncio.run(
        _collect(
            agent,
            tid,
            resume={"decisions": [{"type": "approve"}]},
            initial_tool_calls=first["all_calls"],
            initial_segment_id=1,
        )
    )
    assert runs["analyze_data"] == ["one"]
    second_list = asyncio.run(agent.pending_interrupts(tid))
    assert len(second_list) == 1
    second = second_list[0]
    assert second["id"] != first["id"]
    events2 = asyncio.run(
        _collect(
            agent,
            tid,
            resume={"decisions": [{"type": "approve"}]},
            initial_tool_calls=second["all_calls"],
            initial_segment_id=2,
        )
    )
    assert runs["analyze_data"] == ["one", "two"]
    body = "".join(e["text"] for e in [*events1, *events2] if e["type"] == "token")
    assert body == "全部完成"
    assert asyncio.run(agent.pending_interrupts(tid)) == []


async def _collect(
    agent: ModelAgent,
    thread_id: str,
    *,
    resume=None,
    initial_tool_calls=None,
    initial_segment_id: int = 0,
):
    kwargs = {
        "thread_id": thread_id,
        "initial_tool_calls": initial_tool_calls,
        "initial_segment_id": initial_segment_id,
    }
    if resume is not None:
        kwargs["resume"] = resume
    else:
        kwargs["system_prompt"] = "sys"
    return [e async for e in agent.astream([], **kwargs)]
