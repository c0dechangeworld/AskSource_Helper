"""审批（chat_interrupts）的建/抢/收尾/清理。

事务边界：
- create 与调用方（暂停分支的 assistant 行 + usage）共用同一事务，由调用方 commit；
- claim / finish / rollback / heartbeat / mark_thread_deleted / expire / list_pending
  各自在独立短事务内 commit：claim 必须立刻提交，流式期间不持有行锁，
  其他标签页与清扫任务才能看到 resuming。

时间基准：本表所有 HITL 时间统一用 _utcnow() 写 naive UTC，禁止与 MySQL
会话时区 +08:00 的 NOW()/CURRENT_TIMESTAMP 混用比较。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_app_settings
from app.session.models import ChatInterrupt, ChatSession

from .schemas import InterruptOut

TERMINAL_STATUSES = ("resumed", "rejected", "expired")
ACTIVE_STATUSES = ("pending", "resuming")


def _utcnow() -> datetime:
    """naive UTC：存 MySQL DATETIME 时不做时区转换，比较也统一用这个函数。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def shape_actions(value: Mapping[str, Any], gated_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把中间件原始 HITLRequest 与配好 call_id 的 gated_calls 合并成前端用结构。"""
    actions_raw = list(value.get("action_requests") or []) if isinstance(value, Mapping) else []
    configs_raw = list(value.get("review_configs") or []) if isinstance(value, Mapping) else []
    out: list[dict[str, Any]] = []
    for i, action in enumerate(actions_raw):
        call = gated_calls[i] if i < len(gated_calls) else {}
        allowed: list[str] = ["approve", "edit", "reject"]
        if i < len(configs_raw) and isinstance(configs_raw[i], Mapping):
            raw_allowed = configs_raw[i].get("allowed_decisions")
            if raw_allowed:
                allowed = [str(x) for x in raw_allowed]
        out.append(
            {
                "name": str(action.get("name") or ""),
                "args": action.get("args") or {},
                "description": str(action.get("description") or ""),
                "call_id": str(call.get("call_id") or ""),
                "allowed_decisions": allowed,
            }
        )
    return out


async def create(
    db: AsyncSession,
    *,
    session_id: int,
    turn_id: int | None,
    thread_id: str,
    interrupt: Mapping[str, Any],
    actions: list[dict[str, Any]],
    assistant_message_id: int,
    context_json: dict[str, Any],
    ttl_seconds: int | None = None,
) -> ChatInterrupt:
    """建一条 pending 审批（按 interrupt_id 幂等）；不 commit，由调用方提交。"""
    interrupt_id = str(interrupt.get("id") or uuid4().hex)
    value = interrupt.get("value")
    if not isinstance(value, Mapping):
        value = {}
    payload = {"value": dict(value), "actions": actions}
    ttl = ttl_seconds if ttl_seconds is not None else get_app_settings().hitl_ttl_seconds
    now = _utcnow()
    expires_at = now + timedelta(seconds=ttl)

    existing = await db.scalar(
        select(ChatInterrupt).where(ChatInterrupt.interrupt_id == interrupt_id)
    )
    if existing is not None:
        existing.assistant_message_id = assistant_message_id
        existing.payload_json = payload
        existing.context_json = context_json
        existing.expires_at = expires_at
        await db.flush()
        return existing

    row = ChatInterrupt(
        session_id=session_id,
        turn_id=turn_id,
        assistant_message_id=assistant_message_id,
        thread_id=thread_id,
        interrupt_id=interrupt_id,
        mode="batched",
        payload_json=payload,
        context_json=context_json,
        status="pending",
        created_at=now,
        expires_at=expires_at,
    )
    db.add(row)
    await db.flush()
    return row


async def get_owned(
    db: AsyncSession, interrupt_id: str, user_id: int
) -> ChatInterrupt | None:
    """按 interrupt_id 取行并校验会话归属；不存在或不属于该用户返回 None。"""
    row = await db.scalar(
        select(ChatInterrupt).where(ChatInterrupt.interrupt_id == interrupt_id)
    )
    if row is None:
        return None
    session = await db.get(ChatSession, row.session_id)
    if session is None or session.user_id != user_id:
        return None
    return row


async def claim(
    db: AsyncSession,
    *,
    interrupt_id: str,
    user_id: int,
    decisions: list[dict[str, Any]],
) -> ChatInterrupt | None:
    """原子抢占 pending → resuming；抢占成功后立即 commit（独立短事务）。

    不在 UPDATE 里加 expires_at > now：过期行也要先抢到 resuming，由 astream_resume
    统一置 expired、删 thread 并报错，否则过期行会永远停在 pending。
    """
    row = await get_owned(db, interrupt_id, user_id)
    if row is None:
        return None
    now = _utcnow()
    result = await db.execute(
        update(ChatInterrupt)
        .where(
            ChatInterrupt.interrupt_id == interrupt_id,
            ChatInterrupt.status == "pending",
        )
        .values(
            status="resuming",
            decisions_json=decisions,
            resolved_at=now,
            heartbeat_at=now,
        )
    )
    await db.commit()
    if (result.rowcount or 0) == 0:  # pyright: ignore[reportAttributeAccessIssue]
        return None
    await db.refresh(row)
    return row


async def finish(db: AsyncSession, row: ChatInterrupt, *, status: str) -> None:
    """收尾置终态（resumed / rejected / expired）并提交。"""
    row.status = status
    row.resolved_at = _utcnow()
    await db.commit()


async def rollback(db: AsyncSession, row: ChatInterrupt) -> None:
    """开始流式前失败：退回 pending，清空抢占痕迹，卡片恢复可点。"""
    row.status = "pending"
    row.decisions_json = None
    row.resolved_at = None
    row.heartbeat_at = None
    await db.commit()


async def heartbeat(db: AsyncSession, interrupt_id: str) -> None:
    """续跑期间续租 heartbeat_at，长耗时工具不会被清扫误杀。"""
    await db.execute(
        update(ChatInterrupt)
        .where(
            ChatInterrupt.interrupt_id == interrupt_id,
            ChatInterrupt.status == "resuming",
        )
        .values(heartbeat_at=_utcnow())
    )
    await db.commit()


async def mark_thread_deleted(db: AsyncSession, thread_ids: Sequence[str]) -> None:
    """确认 checkpoint thread 已删除后标记该 thread 的所有行，避免清扫反复删除。"""
    ids = [tid for tid in dict.fromkeys(thread_ids) if tid]
    if not ids:
        return
    await db.execute(
        update(ChatInterrupt)
        .where(ChatInterrupt.thread_id.in_(ids))
        .values(thread_deleted_at=_utcnow())
    )
    await db.commit()


async def list_pending(db: AsyncSession, session_id: int) -> list[InterruptOut]:
    """返回会话内 pending 且未过期的审批（按 id 正序）。

    顺带把该会话已过期的 pending 行惰性置 expired 并提交（thread 留给清扫任务处理）；
    过滤 assistant_message_id IS NULL 的坏行（前端要求 message_id 非空）。
    """
    now = _utcnow()
    expired_rows = (
        await db.scalars(
            select(ChatInterrupt).where(
                ChatInterrupt.session_id == session_id,
                ChatInterrupt.status == "pending",
                ChatInterrupt.expires_at.is_not(None),
                ChatInterrupt.expires_at < now,
            )
        )
    ).all()
    for row in expired_rows:
        row.status = "expired"
        row.resolved_at = now
    # 独立短事务：即使没有过期行也提交一次，保证调用方看到一致视图
    await db.commit()

    rows = (
        await db.scalars(
            select(ChatInterrupt)
            .where(
                ChatInterrupt.session_id == session_id,
                ChatInterrupt.status == "pending",
                ChatInterrupt.assistant_message_id.is_not(None),
                ChatInterrupt.expires_at.is_not(None),
                ChatInterrupt.expires_at > now,
            )
            .order_by(ChatInterrupt.id.asc())
        )
    ).all()
    out: list[InterruptOut] = []
    for row in rows:
        payload = row.payload_json or {}
        actions = list(payload.get("actions") or [])
        out.append(
            InterruptOut(
                interrupt_id=row.interrupt_id,
                thread_id=row.thread_id,
                session_id=row.session_id,
                message_id=int(row.assistant_message_id),  # pyright: ignore[reportArgumentType]
                turn_id=row.turn_id,
                mode=row.mode,
                action_requests=actions,
                expires_at=row.expires_at_iso,
                status=row.status,
            )
        )
    return out


async def expire(db: AsyncSession) -> list[str]:
    """清扫：过期/停滞的审批置 expired，返回需要删 checkpoint 的 thread_id（去重）。

    三段：
    1. pending 且 expires_at < now → expired；
    2. resuming 且 heartbeat_at 缺失或早于 now - grace → expired；
    3. 终态行且 thread_deleted_at IS NULL → 收集 thread_id（终态即可删，
       不受审批 TTL 限制，否则收尾删 thread 失败要拖到 expires_at 才重试）。
    收集前检查同一 thread_id 下不存在其他 pending/resuming 行（同一轮可能多条 interrupt）。
    """
    settings = get_app_settings()
    now = _utcnow()
    stale_before = now - timedelta(seconds=settings.hitl_resume_grace_seconds)
    collected: list[str] = []

    # 1) 过期 pending
    pending_rows = (
        await db.scalars(
            select(ChatInterrupt).where(
                ChatInterrupt.status == "pending",
                ChatInterrupt.expires_at.is_not(None),
                ChatInterrupt.expires_at < now,
            )
        )
    ).all()
    for row in pending_rows:
        row.status = "expired"
        row.resolved_at = now
        collected.append(row.thread_id)

    # 2) 心跳停止的 resuming
    stale_rows = (
        await db.scalars(
            select(ChatInterrupt).where(
                ChatInterrupt.status == "resuming",
                or_(
                    ChatInterrupt.heartbeat_at.is_(None),
                    ChatInterrupt.heartbeat_at < stale_before,
                ),
            )
        )
    ).all()
    for row in stale_rows:
        row.status = "expired"
        row.resolved_at = now
        collected.append(row.thread_id)

    await db.flush()

    # 3) 终态行但 checkpoint 尚未确认删除
    terminal_rows = (
        await db.scalars(
            select(ChatInterrupt).where(
                ChatInterrupt.status.in_(TERMINAL_STATUSES),
                ChatInterrupt.thread_deleted_at.is_(None),
            )
        )
    ).all()
    for row in terminal_rows:
        collected.append(row.thread_id)

    await db.commit()

    threads: list[str] = []
    for tid in dict.fromkeys(collected):
        if not tid:
            continue
        active = await db.scalar(
            select(ChatInterrupt.id)
            .where(
                ChatInterrupt.thread_id == tid,
                ChatInterrupt.status.in_(ACTIVE_STATUSES),
            )
            .limit(1)
        )
        if active is None:
            threads.append(tid)
    return threads


async def drop_session_threads(db: AsyncSession, session_id: int) -> list[str]:
    """删除会话前要清理的 thread_id：该会话下 thread_deleted_at IS NULL 的全部行（含终态）。"""
    rows = (
        await db.scalars(
            select(ChatInterrupt.thread_id)
            .where(
                ChatInterrupt.session_id == session_id,
                ChatInterrupt.thread_deleted_at.is_(None),
            )
            .distinct()
        )
    ).all()
    return [tid for tid in rows if tid]


async def drop_turn_threads(
    db: AsyncSession, session_id: int, turn_id: int
) -> list[str]:
    """重新生成/截断轮次前要清理的 thread_id：该轮下 thread_deleted_at IS NULL 的全部行。"""
    if turn_id is None:
        return []
    rows = (
        await db.scalars(
            select(ChatInterrupt.thread_id)
            .where(
                ChatInterrupt.session_id == session_id,
                ChatInterrupt.turn_id == turn_id,
                ChatInterrupt.thread_deleted_at.is_(None),
            )
            .distinct()
        )
    ).all()
    return [tid for tid in rows if tid]


def resolve_decisions(
    row: ChatInterrupt, decisions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """校验并归一审批决定；不合法抛 ValueError（由 service 转 error 事件）。

    decisions 与 payload_json["value"]["action_requests"] 按位置对齐：
    type 必须在对应 action 的 allowed_decisions 内；edit 必须带 edited_action.args，
    且 edited_action.name 与 action 一致。
    """
    payload = row.payload_json or {}
    value = payload.get("value") if isinstance(payload, Mapping) else {}
    if not isinstance(value, Mapping):
        value = {}
    action_requests = list(value.get("action_requests") or [])
    review_configs = list(value.get("review_configs") or [])
    if len(decisions) != len(action_requests):
        raise ValueError("审批决定数量与待审操作不一致")

    normalized: list[dict[str, Any]] = []
    for i, (decision, action) in enumerate(zip(decisions, action_requests)):
        dtype = str(decision.get("type") or "")
        allowed = ["approve", "edit", "reject"]
        if i < len(review_configs) and isinstance(review_configs[i], Mapping):
            raw_allowed = review_configs[i].get("allowed_decisions")
            if raw_allowed:
                allowed = [str(x) for x in raw_allowed]
        if dtype not in allowed:
            raise ValueError(f"第 {i + 1} 个操作不支持 {dtype or '空'} 决定")
        item: dict[str, Any] = {"type": dtype}
        if dtype == "edit":
            edited = decision.get("edited_action")
            if not isinstance(edited, Mapping):
                raise ValueError("修改操作必须提供 edited_action")
            if edited.get("name") != action.get("name"):
                raise ValueError("修改操作不能改变工具名")
            args = edited.get("args")
            if not isinstance(args, Mapping):
                raise ValueError("修改操作必须提供 edited_action.args")
            item["edited_action"] = {"name": str(edited["name"]), "args": dict(args)}
        message = decision.get("message")
        if isinstance(message, str) and message:
            item["message"] = message
        normalized.append(item)
    return normalized
