"""Chat 服务层：把一次流式问答编排成事件流

分层边界：
- ChatManager 是模型池（启动预热、管理员保存后重建），ModelAgent 只管模型态和「问模型」：
  本模块用 pick() 挑现成实例（一个模型一份图），调 stream() 产出 token/reasoning/tool_start/tool_end/citations
  （事件定义在 app/graph/stream_protocol.py），请求路径上不建任何东西。
- 深度思考是逐轮参数：先经 agent.effective_thinking() 把「该行不支持」和「没表态」归一成
  具体布尔值，再用同一个值落库、写 meta、传给 stream()，保证三者不会说不一致。
- 本模块管模型之外的一切：解析并落库用户消息、会话与工作区归属、取历史、落库回复，
  并补上 meta / done / error 事件。router 只负责把这里的事件编码成 SSE。
- 助手回复的落库放在 finally：客户端中途断开（router 的 keepalive 会 cancel 上游）或
  上游报错时，已经生成的那一段也要入库。只在全新遍历结束时写会留下只有 user、没有
  assistant 的悬空一轮，下一轮历史就是两条连着的 user。
- 一轮问答以 user 消息 id 作为 turn_id，串起 user / assistant 消息行；content 是给
  UI 与下一轮 prompt 用的纯正文。每次 segment_start 只递增一个轻量 segment_id，
  用来标记工具调用属于第几轮模型调用，不再额外存一份分段正文。
- HITL（工具级审批）：一轮只有一条 assistant 行。暂停时先写这条行（允许空正文），
  待审状态只放 chat_interrupts；续跑在原行上追加正文与工具行，不新增第二条气泡。
- 工具调用拆到 chat_tool_calls 表：tool_start / tool_end 收集工具名、完整入参、
  call_id、完整结果、耗时与引用，和 assistant 消息在同一事务落库。这样既能按
  call_id / 工具名查询，也不让大段工具原文把消息行撑大。
- 思考增量（reasoning 事件）实时转发给前端，同时把整轮思考压成单行摘要随 assistant
  消息落库（reasoning_text）：历史会话时间线只能看这一行，不能展开；它不进下一轮
  对话上下文，也不把推理内容当成回答送回去。
- 引用卡片（citations 事件）只转发给前端展示；但它会附在对应的 tool_call 行上落库，
  模型写在正文里的 [n] 与链接也随回答文本入库，历史消息仍看得见它引用了什么。
- 数据库分三段各开短会话：一次流式回答可能挂数十秒，全程持有请求级会话会长时间占用
  连接池连接，并发稍高就耗尽。（实测 FastAPI 注入的 db 在流式期间仍存活，
  所以这是资源占用问题，不是 correctness 问题。）
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any

from sqlalchemy import select

from app.agents import service as agent_service
from app.context.history import load_history
from app.graph.hitl import thread_id_of
from app.graph.stream_protocol import ev_interrupt, ev_interrupt_resolved, tool_result_failed
from app.memory import set_memory_context
from app.memory.pipeline import BufferedTurn, pipeline as memory_pipeline
from app.session import service as session_service
from app.session.models import ChatInterrupt, ChatSession, ChatTurn
from app.workspace import service as workspace_service

from . import interrupt_service
from .chat_manager import ChatConfigError, ChatManager

logger = logging.getLogger(__name__)


def _one_line(text: str) -> str:
    """把思考内容压成单行：所有连续空白（含换行）折成单个空格。"""
    return " ".join((text or "").split())


class _Collector:
    """把 ModelAgent 的协议事件收集成落库需要的正文/工具行/用量，同时跟踪当前 segment。"""

    def __init__(self, initial_segment_id: int = 0) -> None:
        self.answer_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.usage_events: list[dict[str, Any]] = []
        self.segment_id = initial_segment_id
        self.pending_tools: dict[str, dict[str, Any]] = {}
        self.seq_counter = 0

    @property
    def reasoning_one_line(self) -> str:
        return _one_line("".join(self.reasoning_parts))

    def _next_seq(self) -> int:
        self.seq_counter += 1
        return self.seq_counter

    @staticmethod
    def _tool_key(tool: str, call_id: str) -> str:
        # 个别上游不返回 call_id，退化到按工具名配对（与前端协议一致）
        return call_id or tool

    def _new_tool_call(
        self, tool: str, call_id: str, parent_call_id: str = ""
    ) -> dict[str, Any]:
        return {
            "seq": self._next_seq(),
            "segment_id": self.segment_id,
            "tool_name": tool,
            "call_id": call_id,
            # 外层工具（如 data_orchestrator）的配对键：前端时间线据此缩进成子级
            "parent_call_id": parent_call_id,
            "input": {},
            "result": "",
            "preview": "",
            "duration_ms": None,
            "citations": [],
            "status": "done",
            "decision": "",
        }

    def _find_tool_call(self, key: str) -> dict[str, Any] | None:
        call = self.pending_tools.get(key)
        if call is not None:
            return call
        return next(
            (
                c
                for c in reversed(self.tool_calls)
                if self._tool_key(c.get("tool_name", ""), c.get("call_id", "")) == key
            ),
            None,
        )

    def feed(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind == "usage":
            self.usage_events.append(event)
        elif kind == "segment_start":
            self.segment_id = int(event.get("segment_id") or self.segment_id + 1)
        elif kind == "token":
            self.answer_parts.append(event["text"])
        elif kind == "reasoning":
            self.reasoning_parts.append(str(event.get("text") or ""))
        elif kind == "tool_start":
            tool = event.get("tool", "")
            call_id = event.get("call_id", "")
            call = self._new_tool_call(tool, call_id, event.get("parent_call_id", ""))
            call["input"] = event.get("input") or {}
            self.tool_calls.append(call)
            self.pending_tools[self._tool_key(tool, call_id)] = call
        elif kind == "citations":
            call = self._find_tool_call(
                self._tool_key(event.get("tool", ""), event.get("call_id", ""))
            )
            if call is not None:
                call["citations"].extend(event.get("items") or [])
        elif kind == "tool_end":
            tool = event.get("tool", "")
            call_id = event.get("call_id", "")
            key = self._tool_key(tool, call_id)
            call = self.pending_tools.pop(key, None) or self._find_tool_call(key)
            if call is None:  # 乱序容错：没收到 start 也按 end 补一条
                call = self._new_tool_call(tool, call_id, event.get("parent_call_id", ""))
                self.tool_calls.append(call)
            result_text = event.get("result") or event.get("preview") or ""
            call.update(
                tool_name=tool or call.get("tool_name", ""),
                call_id=call_id or call.get("call_id", ""),
                result=result_text,
                preview=event.get("preview", ""),
                duration_ms=event.get("duration_ms"),
            )
            if event.get("status") == "error" or tool_result_failed(result_text):
                call["status"] = "error"

    @property
    def answer(self) -> str:
        return "".join(self.answer_parts).strip()


async def astream_chat(
    *,
    user_id: int,
    message: str,
    session_id: int | None = None,
    platform: str = "",
    model: str = "",
    thinking: bool | None = None,
    workspace_id: int | None = None,
    regenerate: bool = False,
    agent_key: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """执行一次流式问答，逐个产出事件字典。

    事件：meta（会话与模型信息）→ (segment_start（分段边界）→ token*（正文增量）
    → reasoning*（思考增量，仅深度档）→ tool_start*/tool_end*（工具生命周期）
    → citations*（工具返回的引用）)* → done；任何阶段失败都产出 error 事件并结束，
    避免前端干等到超时。事件语义见 graph/stream_protocol.py。

    HITL 暂停时产出 interrupt 事件后结束，不产 done（这一轮还没结束）；
    审完走 astream_resume 在原 assistant 行上续跑。

    agent_key 命中 agents 表时，表里的提示词/模型/工具白名单/审批策略优先于请求值；
    提示词统一取 agent_prompts 的生效版本。
    thinking 只有在该模型支持深度思考时才生效（不支持时按快速发）。
    """
    from app.database import AsyncSessionLocal

    ctx: agent_service.AgentContext | None = None
    tool_names: list[str] | None = None
    agent_prompt: str | None = None
    set_memory_context(user_id=user_id)

    # 阶段一：解析 agent 配置、挑模型、准备会话与历史
    async with AsyncSessionLocal() as db:
        try:
            # 不传 agent_key 时查默认 chat；没建表/没配记录就继续走代码默认值，
            # 避免一次配置缺失把整个对话打挂。显式指定却不存在的 agent 则直接报错。
            try:
                ctx = await agent_service.resolve_agent(db, agent_key or "chat")
            except agent_service.AgentNotFound:
                if agent_key:
                    yield {"type": "error", "message": f"agent {agent_key!r} 不存在或未启用"}
                    return
            except Exception:
                ctx = None

            pool = await ChatManager.get(db)
            if ctx is not None:
                platform = ctx.platform or platform
                model = ctx.model or model
                if thinking is None:
                    thinking = ctx.thinking
                agent_prompt = ctx.system_prompt
                tool_names = ctx.tool_names

            agent = pool.pick(platform=platform, model=model)
            use_thinking = agent.effective_thinking(thinking)
            set_memory_context(agent_id=ctx.agent_id if ctx is not None else None)
        except ChatConfigError as exc:
            yield {"type": "error", "message": str(exc)}
            return
        except Exception as exc:  # 读库失败 / 模型构建失败
            yield {
                "type": "error",
                "message": f"模型初始化失败：{exc.__class__.__name__}: {exc}",
            }
            return

        if session_id:
            existing = await session_service.get_session(db, session_id, user_id)
            if existing is None:
                yield {"type": "error", "message": "会话不存在"}
                return
            sid = session_id
            # 重新生成：先删掉本轮（末条 user 及其后续回答），再走下方追加新提问的正常流程
            if regenerate:
                last_turn = await session_service.last_turn_id(db, sid)
                if last_turn is not None:
                    threads = await interrupt_service.drop_turn_threads(db, sid, last_turn)
                    for tid in threads:
                        await ChatManager.forget_thread(tid)
                await session_service.truncate_last_turn(db, sid, user_id)
        else:
            # 新会话才解析工作区归属：校验所有权，未传则回落默认区；
            # 已有会话的归属不随请求参数漂移
            try:
                wid = await workspace_service.resolve_owned_id(db, user_id, workspace_id)
            except workspace_service.WorkspaceError as exc:
                yield {"type": "error", "message": str(exc)}
                return
            created = await session_service.create_session(
                db,
                user_id=user_id,
                platform=agent.platform,
                model=agent.model_name,
                thinking=use_thinking,
                workspace_id=wid,
            )
            sid = created.id
        set_memory_context(session_id=sid)

        user_message = await session_service.append_message(
            db,
            sid,
            user_id,
            role="user",
            content=message,
            platform=agent.platform,
            model=agent.model_name,
        )
        # append_message 已为这条 user 消息创建 chat_turn 行；assistant / 工具行回指同一个 turn_id。
        turn_id = getattr(user_message, "turn_id", None) if user_message is not None else None
        set_memory_context(turn_id=turn_id)
        history = await load_history(db, sid)

    # HITL 的 thread 依赖 turn_id：没有 turn 无法建 checkpoint，也不能用 "None" 当 thread
    try:
        thread_id = thread_id_of(sid, turn_id)
    except ValueError as exc:
        yield {"type": "error", "message": str(exc)}
        return

    meta_extras: dict[str, Any] = {}
    if ctx is not None:
        meta_extras = {
            "agent_key": ctx.agent_key,
            "prompt_version": ctx.prompt_version,
        }
    yield {"type": "meta", "session_id": sid, **agent.descriptor(use_thinking), **meta_extras}

    # 阶段二：流式调用模型（不持有数据库连接）
    collector = _Collector()
    persisted = False

    async def _persist_normal() -> Any:
        """正常结束/异常兜底的落库：assistant 行 + 工具行 + usage + 记忆入队。

        没有正文也没有工具行时不写空行（保持现有行为）。可重入：调用前先判 persisted
        并置位（与旧 persist() 一致），except 分支与 finally 兜底不会写第二条 assistant 行。
        """
        nonlocal persisted
        if persisted:
            return None
        answer = collector.answer
        if not (answer or collector.tool_calls):
            persisted = True
            return None
        persisted = True
        async with AsyncSessionLocal() as db:
            msg = await session_service.append_message(
                db,
                sid,
                user_id,
                role="assistant",
                content=answer,
                tool_calls=collector.tool_calls,
                turn_id=turn_id,
                reasoning_text=collector.reasoning_one_line,
                commit=False,
            )
            if msg is None:
                return None
            await session_service.record_turn_usage(
                db,
                turn_id,
                usage_events=collector.usage_events,
                platform=agent.platform,
                model=agent.model_name,
                accumulate=False,
                commit=False,
            )
            await db.commit()
        # 后台抽取不阻塞响应；失败由 pipeline 自己吞掉，这里仍保留 suppress，
        # 避免 enqueue 异常导致 DB 已提交但 done 事件发不出去
        with contextlib.suppress(Exception):
            await memory_pipeline.enqueue_turn(
                BufferedTurn(
                    agent_id=ctx.agent_id if ctx is not None else None,
                    user_id=user_id,
                    session_id=sid,
                    turn_id=turn_id,
                    text=f"用户：{message}\n助手：{answer}",
                    tokens=(len(message) + len(answer)) // 4,
                    model=agent.chat_model,
                )
            )
        return msg

    async def _write_pause(
        info: Mapping[str, Any],
    ) -> tuple[int, ChatInterrupt, list[dict[str, Any]]] | None:
        """写暂停分支：同一条 assistant 行（可空正文）+ chat_interrupts + usage，同一事务。"""
        actions = interrupt_service.shape_actions(info["value"], info["gated_calls"])
        async with AsyncSessionLocal() as db:
            msg = await session_service.append_message(
                db,
                sid,
                user_id,
                role="assistant",
                content=collector.answer,
                tool_calls=collector.tool_calls,
                turn_id=turn_id,
                reasoning_text=collector.reasoning_one_line,
                commit=False,
            )
            if msg is None:
                return None
            record = await interrupt_service.create(
                db,
                session_id=sid,
                turn_id=turn_id,
                thread_id=thread_id,
                interrupt=info,
                actions=actions,
                assistant_message_id=msg.id,
                context_json={
                    "thinking": use_thinking,
                    "tool_names": list(tool_names) if tool_names is not None else None,
                    "hitl_tools": (
                        list(ctx.hitl_tools)
                        if ctx is not None and ctx.hitl_tools is not None
                        else None
                    ),
                    "agent_key": ctx.agent_key if ctx is not None else (agent_key or "chat"),
                    "agent_id": ctx.agent_id if ctx is not None else None,
                    "prompt_version": ctx.prompt_version if ctx is not None else None,
                    "segment_id": collector.segment_id,
                    # 二次中断沿用同一份 agent 级 TTL，避免回落到全局默认值
                    "ttl_seconds": ctx.hitl_ttl_seconds if ctx is not None else None,
                },
                ttl_seconds=ctx.hitl_ttl_seconds if ctx is not None else None,
            )
            await session_service.record_turn_usage(
                db,
                turn_id,
                usage_events=collector.usage_events,
                platform=agent.platform,
                model=agent.model_name,
                accumulate=False,
                commit=False,
            )
            await db.commit()
        return msg.id, record, actions

    try:
        astream_kwargs: dict[str, Any] = {
            "system_prompt": agent_prompt,
            "thinking": use_thinking,
            # 仅用于 Langfuse 观测：把同一轮问答归到某个会话/用户下
            "session_id": sid,
            "user_id": user_id,
            "thread_id": thread_id,
            "hitl_tools": ctx.hitl_tools if ctx is not None else None,
        }
        if tool_names is not None:
            astream_kwargs["tool_names"] = tool_names
        async for event in agent.astream(history, **astream_kwargs):
            collector.feed(event)
            yield event
    except Exception as exc:  # 网络 / 上游错误转成事件，不让流静默中断
        await _persist_normal()
        with contextlib.suppress(Exception):
            pending = await agent.pending_interrupts(thread_id)
            if not pending:
                await ChatManager.forget_thread(thread_id)
        yield {"type": "error", "message": f"{exc.__class__.__name__}: {exc}"}
        return
    else:
        interrupts = await agent.pending_interrupts(thread_id)
        if interrupts:
            info = interrupts[0]
            persisted = True  # 进入暂停事务前置位，避免 commit 后被取消触发 finally 再写一条
            result = await _write_pause(info)
            if result is None:
                await ChatManager.forget_thread(thread_id)
                yield {"type": "error", "message": "会话不存在，无法保存审批"}
                return
            message_id, record, actions = result
            yield ev_interrupt(
                interrupt_id=record.interrupt_id,
                message_id=message_id,
                thread_id=thread_id,
                session_id=sid,
                turn_id=turn_id,
                mode=record.mode,
                action_requests=actions,
                expires_at=record.expires_at_iso,
            )
            return  # 不产 done：这一轮还没结束

        msg = await _persist_normal()
        answer = collector.answer
        await ChatManager.forget_thread(thread_id)  # HITL 关闭时是无害 no-op
        yield {
            "type": "done",
            "session_id": sid,
            "message_id": msg.id if msg is not None else None,
            "content": answer,
        }
    finally:
        # 客户端断开：这里会被抛 GeneratorExit / CancelledError。不能再接着 yield，
        # 但仍可以 await —— shield 保证写事务不会被取消掉，拿不到结果也得让它跑完。
        if not persisted:
            async def _fallback() -> None:
                nonlocal persisted
                if persisted:
                    return
                pending = await agent.pending_interrupts(thread_id)
                if pending:
                    # 客户端在暂停前断开：仍写 assistant + interrupt 行（不发 SSE），
                    # 刷新后 GET /chat/interrupts 仍能恢复
                    persisted = True
                    try:
                        await _write_pause(pending[0])
                    except Exception:
                        logger.exception("保存审批失败：session=%s thread=%s", sid, thread_id)
                    return
                await _persist_normal()
                await ChatManager.forget_thread(thread_id)

            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(_fallback())


async def astream_resume(
    *,
    user_id: int,
    interrupt_id: str,
    decisions: list[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    """处理一次审批并续跑同一 thread；事件流与 /chat 完全一致（前端复用同一套消费逻辑）。"""
    from app.database import AsyncSessionLocal

    # 步骤 1-6：归属校验、原子抢占、选实例、校验决定、过期/checkpoint 检查、还原上下文
    async with AsyncSessionLocal() as db:
        row = await interrupt_service.get_owned(db, interrupt_id, user_id)
        if row is None:
            yield {"type": "error", "message": "该审批不存在"}
            return
        claimed = await interrupt_service.claim(
            db, interrupt_id=interrupt_id, user_id=user_id, decisions=decisions
        )
        if claimed is None:
            yield {"type": "error", "message": "该审批已被处理或已过期"}
            return
        row = claimed

        # 步骤 2：挑本轮原来的模型（不用会话当前设置，用户可能暂停期间切了模型）
        try:
            turn = await db.get(ChatTurn, row.turn_id) if row.turn_id is not None else None
            if turn is not None:
                platform, model_name = turn.platform, turn.model
            else:
                session = await db.get(ChatSession, row.session_id)
                platform = session.platform if session is not None else ""
                model_name = session.model if session is not None else ""
            pool = await ChatManager.get(db)
            agent = pool.pick(platform=platform, model=model_name)
        except Exception as exc:
            await interrupt_service.rollback(db, row)
            yield {"type": "error", "message": f"模型初始化失败：{exc}"}
            return

        # 步骤 3：校验并归一 decisions
        try:
            validated = interrupt_service.resolve_decisions(row, decisions)
        except ValueError as exc:
            await interrupt_service.rollback(db, row)
            yield {"type": "error", "message": str(exc)}
            return
        row.decisions_json = validated

        thread_id = row.thread_id
        session_id = row.session_id
        turn_id = row.turn_id
        message_id = row.assistant_message_id
        context_json = dict(row.context_json or {})
        if message_id is None:
            await interrupt_service.rollback(db, row)
            yield {"type": "error", "message": "该审批缺少关联消息，无法续跑"}
            return
        message_id = int(message_id)

        # 步骤 4：过期与 checkpoint 检查（过期行也要在这里置 expired、删 thread）
        if row.expires_at is not None and row.expires_at < interrupt_service._utcnow():
            await interrupt_service.finish(db, row, status="expired")
            if await ChatManager.forget_thread(thread_id):
                await interrupt_service.mark_thread_deleted(db, [thread_id])
            yield {"type": "error", "message": "该审批已过期，请重新提问"}
            return
        interrupts = await agent.pending_interrupts(thread_id)
        if not interrupts:
            await interrupt_service.finish(db, row, status="expired")
            if await ChatManager.forget_thread(thread_id):
                await interrupt_service.mark_thread_deleted(db, [thread_id])
            yield {"type": "error", "message": "审批状态已失效，请重新提问"}
            return
        info = interrupts[0]

        old_msg = await session_service.get_message(db, message_id)
        old_content = old_msg.content if old_msg is not None else ""
        old_reasoning = (old_msg.reasoning_text or "") if old_msg is not None else ""

    # 步骤 5：还原续跑上下文（thinking / tool_names / hitl_tools / 记忆上下文）
    use_thinking = bool(context_json.get("thinking"))
    tool_names = context_json.get("tool_names")
    hitl_tools = context_json.get("hitl_tools")
    agent_key = context_json.get("agent_key")
    agent_id = context_json.get("agent_id")
    prompt_version = context_json.get("prompt_version")
    segment_id = int(context_json.get("segment_id") or 0)
    set_memory_context(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        turn_id=turn_id,
    )

    # 步骤 3 续：用 all_calls 生成续跑要预置的工具调用
    all_calls = list(info.get("all_calls") or [])
    gated_calls = list(info.get("gated_calls") or [])
    gated_plan: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for i, gcall in enumerate(gated_calls):
        decision = validated[i] if i < len(validated) else {"type": "reject"}
        gated_plan.append((gcall, decision))

    executed_calls: list[dict[str, Any]] = []
    matched_gated: set[int] = set()
    decision_by_key: dict[str, list[str]] = {}
    for gcall, decision in gated_plan:
        key = str(gcall.get("call_id") or gcall.get("name") or "")
        decision_by_key.setdefault(key, []).append(str(decision["type"]))
    for call in all_calls:
        matched_idx = None
        for gi, (gcall, _decision) in enumerate(gated_plan):
            if gi in matched_gated:
                continue
            same_id = bool(gcall.get("call_id")) and gcall.get("call_id") == call.get("call_id")
            same_name = (
                (not gcall.get("call_id") or not call.get("call_id"))
                and gcall.get("name") == call.get("name")
            )
            if same_id or same_name:
                matched_idx = gi
                break
        if matched_idx is None:
            # 未 gated 的并行调用：续跑时同样由 ToolNode 执行，原样保留
            executed_calls.append(
                {
                    "name": call.get("name", ""),
                    "call_id": call.get("call_id", ""),
                    "args": call.get("args") or {},
                }
            )
            continue
        matched_gated.add(matched_idx)
        _gcall, decision = gated_plan[matched_idx]
        dtype = decision["type"]
        if dtype == "approve":
            executed_calls.append(
                {
                    "name": call.get("name", ""),
                    "call_id": call.get("call_id", ""),
                    "args": call.get("args") or {},
                }
            )
        elif dtype == "edit":
            edited = decision.get("edited_action") or {}
            executed_calls.append(
                {
                    "name": call.get("name", ""),
                    "call_id": call.get("call_id", ""),
                    "args": edited.get("args") or {},
                }
            )
        # reject / respond 不执行，跳过

    # 步骤 6：meta + interrupt_resolved（decisions 归一成 {index, type}）
    summary = [{"index": i, "type": d["type"]} for i, d in enumerate(validated)]
    meta_extras: dict[str, Any] = {}
    if agent_key is not None:
        meta_extras["agent_key"] = agent_key
    if prompt_version is not None:
        meta_extras["prompt_version"] = prompt_version
    yield {
        "type": "meta",
        "session_id": session_id,
        **agent.descriptor(use_thinking),
        **meta_extras,
    }
    yield ev_interrupt_resolved(interrupt_id=interrupt_id, decisions=summary)

    # 步骤 7：续跑（心跳续租，长耗时工具不会被清扫误杀）
    collector = _Collector(initial_segment_id=segment_id)

    async def _heartbeat_loop() -> None:
        from app.config import get_app_settings

        interval = max(0.01, float(get_app_settings().hitl_resume_heartbeat_seconds))
        while True:
            await asyncio.sleep(interval)
            try:
                async with AsyncSessionLocal() as hb_db:
                    await interrupt_service.heartbeat(hb_db, interrupt_id)
            except Exception:
                logger.warning("审批心跳失败：%s", interrupt_id, exc_info=True)

    heartbeat_task = asyncio.create_task(_heartbeat_loop())
    stream_exc: Exception | None = None
    stream_started = False
    try:
        astream_kwargs: dict[str, Any] = {
            "resume": {"decisions": validated},
            "thread_id": thread_id,
            "thinking": use_thinking,
            "session_id": session_id,
            "user_id": user_id,
            "hitl_tools": hitl_tools,
            "initial_tool_calls": executed_calls,
            "initial_segment_id": segment_id,
        }
        if tool_names is not None:
            astream_kwargs["tool_names"] = tool_names
        async for event in agent.astream([], **astream_kwargs):
            stream_started = True
            collector.feed(event)
            yield event
    except Exception as exc:
        stream_exc = exc
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task

    if stream_exc is not None and not stream_started:
        # astream 还没产出任何事件就失败：rollback 回 pending 并重发同一 interrupt，
        # 卡片恢复可点（已发过 interrupt_resolved，前端需要重新拿到 interrupt 才可重试）
        async with AsyncSessionLocal() as db:
            db_row = await db.scalar(
                select(ChatInterrupt).where(ChatInterrupt.interrupt_id == interrupt_id)
            )
            if db_row is not None:
                await interrupt_service.rollback(db, db_row)
                original_actions = list((db_row.payload_json or {}).get("actions") or [])
                expires_at = db_row.expires_at_iso
                mode = db_row.mode
            else:
                original_actions, expires_at, mode = [], "", "batched"
        yield ev_interrupt(
            interrupt_id=interrupt_id,
            message_id=message_id,
            thread_id=thread_id,
            session_id=session_id,
            turn_id=turn_id,
            mode=mode,
            action_requests=original_actions,
            expires_at=expires_at,
        )
        yield {"type": "error", "message": f"{stream_exc.__class__.__name__}: {stream_exc}"}
        return

    # 步骤 8-10：写回同一 assistant 行 + 工具行 + usage；二次中断或正常收尾
    full_answer = (old_content + "".join(collector.answer_parts)).strip()
    full_reasoning = _one_line(f"{old_reasoning} {collector.reasoning_one_line}")

    # 给工具行补上审批决定（approve/edit 来自 gated_plan；reject 没有事件，单独合成）
    tool_rows: list[dict[str, Any]] = []
    used_decisions: dict[str, int] = {}
    for call in collector.tool_calls:
        key = str(call.get("call_id") or call.get("tool_name") or "")
        decisions_for_key = decision_by_key.get(key, [])
        idx = used_decisions.get(key, 0)
        dtype = decisions_for_key[idx] if idx < len(decisions_for_key) else ""
        used_decisions[key] = idx + 1
        row_call = dict(call)
        if dtype:
            row_call["decision"] = dtype
            if dtype == "edit":
                # tool_start 的 input 已是编辑后参数；再兜一层确保写库值正确
                pass
        tool_rows.append(row_call)
    for gcall, decision in gated_plan:
        dtype = str(decision["type"])
        if dtype not in ("reject", "respond"):
            continue
        message_text = str(decision.get("message") or "")
        if not message_text:
            message_text = "用户拒绝执行该操作" if dtype == "reject" else ""
        tool_rows.append(
            {
                "segment_id": segment_id,
                "tool_name": gcall.get("name", ""),
                "call_id": gcall.get("call_id", ""),
                "parent_call_id": "",
                "input": gcall.get("args") or {},
                "result": message_text,
                "preview": message_text,
                "duration_ms": None,
                "citations": [],
                "status": "rejected" if dtype == "reject" else "done",
                "decision": dtype,
            }
        )

    new_interrupts = await agent.pending_interrupts(thread_id) if stream_exc is None else []
    new_record: ChatInterrupt | None = None
    new_actions: list[dict[str, Any]] = []
    final_status = "resumed" if any(d["type"] in ("approve", "edit") for d in validated) else "rejected"

    async with AsyncSessionLocal() as db:
        await session_service.update_message_content(
            db, message_id, full_answer, reasoning_text=full_reasoning, commit=False
        )
        if tool_rows:
            await session_service.append_tool_calls(db, message_id, tool_rows, commit=False)
        await session_service.record_turn_usage(
            db,
            turn_id,
            usage_events=collector.usage_events,
            platform=agent.platform,
            model=agent.model_name,
            accumulate=True,
            commit=False,
        )
        db_row = await db.scalar(
            select(ChatInterrupt).where(ChatInterrupt.interrupt_id == interrupt_id)
        )
        if db_row is not None and stream_exc is None:
            db_row.decisions_json = validated
            db_row.resolved_at = interrupt_service._utcnow()
            if new_interrupts:
                info2 = new_interrupts[0]
                new_actions = interrupt_service.shape_actions(
                    info2["value"], info2["gated_calls"]
                )
                new_context = {**context_json, "segment_id": collector.segment_id}
                new_record = await interrupt_service.create(
                    db,
                    session_id=session_id,
                    turn_id=turn_id,
                    thread_id=thread_id,
                    interrupt=info2,
                    actions=new_actions,
                    assistant_message_id=message_id,
                    context_json=new_context,
                    ttl_seconds=context_json.get("ttl_seconds"),
                )
                db_row.status = final_status
            else:
                db_row.status = final_status
        await db.commit()

    if stream_exc is not None:
        # 流式过程中失败：保持 resuming（心跳已停，由清扫按 grace 置 expired），不自动重试
        yield {"type": "error", "message": f"{stream_exc.__class__.__name__}: {stream_exc}"}
        return

    if new_record is not None:
        yield ev_interrupt(
            interrupt_id=new_record.interrupt_id,
            message_id=message_id,
            thread_id=thread_id,
            session_id=session_id,
            turn_id=turn_id,
            mode=new_record.mode,
            action_requests=new_actions,
            expires_at=new_record.expires_at_iso,
        )
        return

    # 正常收尾：记忆入队一次（失败不影响响应）+ 删 checkpoint（成功后才标记已删）
    async with AsyncSessionLocal() as db:
        user_msg = await session_service.load_turn_user_message(db, session_id, turn_id)
    user_text = user_msg.content if user_msg is not None else ""
    with contextlib.suppress(Exception):
        await memory_pipeline.enqueue_turn(
            BufferedTurn(
                agent_id=agent_id,
                user_id=user_id,
                session_id=session_id,
                turn_id=turn_id,
                text=f"用户：{user_text}\n助手：{full_answer}",
                tokens=(len(user_text) + len(full_answer)) // 4,
                model=agent.chat_model,
            )
        )
    if await ChatManager.forget_thread(thread_id):
        async with AsyncSessionLocal() as db:
            await interrupt_service.mark_thread_deleted(db, [thread_id])

    yield {
        "type": "done",
        "session_id": session_id,
        "message_id": message_id,
        "content": full_answer,
    }
