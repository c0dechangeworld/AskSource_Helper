"""长期记忆 ORM 模型。

表仍是 `agent_memories`，粒度为 `agent_id + user_id`：
- `user_id=0` 表示 agent 全局记忆；
- 非 0 表示只属于该用户。

字段按长期记忆方案补齐：type / importance / source / turn_id / hash / ttl。
"""

from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from auth.database import Base


class AgentMemory(Base):
    """一条可独立启用/停用、可更新、可过期的长期记忆"""

    __tablename__ = "agent_memories"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    agent_id: Mapped[int] = mapped_column(
        ForeignKey("agents.id", ondelete="CASCADE"), index=True
    )
    # 不建 FK：0 是全局哨兵值，不是真实用户
    user_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    type: Mapped[str] = mapped_column(String(16), default="fact", index=True)
    content: Mapped[str] = mapped_column(Text)
    importance: Mapped[float] = mapped_column(Float, default=0.5, index=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    turn_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    # 到期时间；NULL 表示永不过期
    ttl: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<AgentMemory agent={self.agent_id} user={self.user_id} id={self.id}>"
