"""长期记忆接口/工具的输入输出结构。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MemoryType = Literal["preference", "fact", "event"]
MemorySource = Literal["tool", "extractor", "manual"]


class MemoryCreate(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    type: MemoryType = "fact"
    importance: float = Field(default=0.6, ge=0, le=1)
    source: MemorySource = "tool"
    turn_id: int | None = None
    ttl: datetime | None = None


class MemoryUpdate(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=20000)
    type: MemoryType | None = None
    importance: float | None = Field(default=None, ge=0, le=1)
    enabled: bool | None = None
    ttl: datetime | None = None


class MemoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    agent_id: int
    user_id: int
    type: str
    content: str
    importance: float
    source: str
    turn_id: int | None
    enabled: bool
    ttl: datetime | None
    created_at: datetime
    updated_at: datetime


class MemorySearchHit(BaseModel):
    id: int
    content: str
    type: str
    importance: float
    score: float
