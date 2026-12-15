"""add chat_messages.reasoning_text

Revision ID: b4c8e2f1a6d3
Revises: a3f7c9d2e5b8
Create Date: 2026-12-15 16:30:00.000000

思考内容单行摘要入库：历史会话时间线展示用，不参与对话上下文。
可空列，老数据为 NULL，前端按空串处理。
"""
from typing import Sequence, Union

from alembic import context as alembic_context
from alembic import op
import sqlalchemy as sa


revision: str = 'b4c8e2f1a6d3'
down_revision: Union[str, None] = 'a3f7c9d2e5b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    if alembic_context.is_offline_mode():
        return False
    bind = op.get_bind()
    return any(c["name"] == column for c in sa.inspect(bind).get_columns(table))


def upgrade() -> None:
    if not _has_column('chat_messages', 'reasoning_text'):
        op.add_column('chat_messages', sa.Column('reasoning_text', sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column('chat_messages', 'reasoning_text'):
        op.drop_column('chat_messages', 'reasoning_text')
