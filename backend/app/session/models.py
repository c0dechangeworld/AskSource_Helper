"""会话与消息 ORM 模型（落库到 MySQL）

使用 app 服务自己的 SQLAlchemy Base（与 auth 相互独立，两服务共库但各自维护 metadata），
使 Alembic autogenerate 能把这两张表纳入版本管理，风格与 settings/models.py 一致。

关系：chat_sessions 1 —— N chat_messages，删除会话时级联清掉消息。
"""

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ChatSession(Base):
    """一次连续对话的容器；同一用户可并行多个会话"""

    __tablename__ = "chat_sessions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # user_id 指向 auth 服务的 users 表，跨服务不建物理外键，按逻辑关联使用
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    # 归属工作区；NULL = 未分组。删除工作区时会话保留（SET NULL）
    workspace_id: Mapped[int | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="SET NULL"), index=True, default=None
    )
    # 会话标题：首条用户消息自动截取，也支持前端改名
    title: Mapped[str] = mapped_column(String(255), default="")
    # 记录会话使用的平台与模型，便于重开对话时恢复上下文配置
    platform: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    thinking: Mapped[bool] = mapped_column(Boolean, default=False)
    # active / archived，归档不出现在默认列表
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), index=True
    )

    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", passive_deletes=True
    )
    turns: Mapped[list["ChatTurn"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<ChatSession id={self.id} user_id={self.user_id} title={self.title!r}>"


class ChatTurn(Base):
    """一轮问答：user 消息落库时创建，LLM usage 汇总在这里。

    input/output/total 是整轮多次模型调用的累加值（计费口径）；
    last_* 是最后一次调用的值，表示本轮结束时的上下文快照（算剩余上下文用）。
    """

    __tablename__ = "chat_turns"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    platform: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    last_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    last_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    # 上游 usage 的细分字段原样留档：cache_read / cache_creation / audio / reasoning 等
    input_token_details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    output_token_details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    session: Mapped["ChatSession"] = relationship(back_populates="turns")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<ChatTurn id={self.id} session_id={self.session_id} total={self.total_tokens}>"


class ChatMessage(Base):
    """会话内的一条消息；role 与 OpenAI / langchain 的取值对齐"""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    # user / assistant / system / tools
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    # 归属的问答轮次；user 消息落库时创建 chat_turn 行并回指它，老数据为 NULL
    turn_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="SET NULL"), index=True, nullable=True
    )
    # role=tools 时记录工具名；assistant 发起的 tool_call 名称也写这里
    tool_name: Mapped[str] = mapped_column(String(128), default="")
    # 本轮思考内容的单行摘要（空白压成单个空格）；只用于历史时间线展示，不进对话上下文
    reasoning_text: Mapped[str | None] = mapped_column(Text, nullable=True, default="")
    # 本次消息的 token 用量，0 表示未统计
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    # 这条消息已被摘要覆盖：原文保留在库里供用户翻看，但不进对话上下文
    is_summary: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    session: Mapped["ChatSession"] = relationship(back_populates="messages")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<ChatMessage id={self.id} session_id={self.session_id} role={self.role}>"


class ChatToolCall(Base):
    """一次工具调用；从 chat_messages.segments 里拆出来便于查询与统计"""

    __tablename__ = "chat_tool_calls"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    # 发出这次工具调用的 assistant 消息；消息删除时由 FK 级联清理
    message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True
    )
    # 与 assistant 消息相同，指向该轮的 chat_turns.id
    turn_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="SET NULL"), index=True, nullable=True
    )
    # 本轮内的全局顺序，以及它归属的 assistant segment_id
    seq: Mapped[int] = mapped_column(Integer, default=0)
    segment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_name: Mapped[str] = mapped_column(String(128), default="", index=True)
    # 模型侧 tool_call_id；上游不返回时为空串，配对退化到 tool_name
    call_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    # 外层工具调用的配对键（call_id，缺 id 时为工具名）：时间线据此缩进成子级，空串=顶层
    parent_call_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    input_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    result_text: Mapped[str] = mapped_column(Text, default="")
    # 给前端展开区用的截断摘要，完整结果在 result_text
    preview: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    citations_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    # done / rejected / error；rejected 表示审批拒绝后合成的记录，未真正执行工具
    status: Mapped[str] = mapped_column(String(16), default="done")
    # '' / approve / edit / reject / respond：人工审批决定
    decision: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<ChatToolCall id={self.id} tool={self.tool_name!r} call_id={self.call_id!r}>"


class ChatInterrupt(Base):
    """一次工具级审批（HITL）：暂停时落 pending，续跑时更新同一行。

    一轮只有一条 assistant 行；暂停时先建（允许空正文），续跑在原行追加正文与工具行，
    审批状态单独由本表承载。所有 HITL 时间统一存 naive UTC（由 Python 写入），
    不与 MySQL 会话时区 +08:00 的 NOW() 混用。
    """

    __tablename__ = "chat_interrupts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="SET NULL"), index=True, nullable=True
    )
    assistant_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True, nullable=True
    )
    thread_id: Mapped[str] = mapped_column(String(128))
    interrupt_id: Mapped[str] = mapped_column(String(128), unique=True)
    mode: Mapped[str] = mapped_column(String(16), default="batched")
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    context_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    decisions_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    # pending / resuming / resumed / rejected / expired
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 终态行对应的 checkpoint thread 已删除的时刻；NULL 表示还没删过
    thread_deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def expires_at_iso(self) -> str:
        """naive UTC → 带 Z 的 ISO 字符串，前端直接倒计时。"""
        if self.expires_at is None:
            return ""
        return (
            self.expires_at.replace(tzinfo=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ChatInterrupt id={self.id} interrupt_id={self.interrupt_id!r} "
            f"status={self.status}>"
        )


class ChatSummary(Base):
    """会话的历史摘要；一个会话一条，覆盖 is_summary=true 的原始消息。

    摘要由 LLM 生成，内容独立存表，不占用 chat_messages 的角色；
    对话时由 app.context.history 用 <message_summary> 分块带进上下文。
    """

    __tablename__ = "chat_summaries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True, unique=True
    )
    content: Mapped[str] = mapped_column(Text)
    # 生成摘要时用的模型（platform/model），便于追溯
    model: Mapped[str] = mapped_column(String(192), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<ChatSummary id={self.id} session_id={self.session_id}>"
