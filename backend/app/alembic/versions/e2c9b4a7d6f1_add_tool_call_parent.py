"""add chat_tool_calls.parent_call_id

Revision ID: e2c9b4a7d6f1
Revises: d7a2f4c8e1b3
Create Date: 2026-12-14 16:10:00.000000

时间线要区分「谁调用了谁」：子图里的 texttosql_* 属于外层 data_orchestrator。
parent_call_id 存外层那次调用的配对键（call_id，缺 id 时为工具名），空串=顶层。
老数据保持空串（按顶层渲染），不回填——历史里本来也没记过父链。

列可能是手工补过（升级前服务已能写该字段），所以这里按 inspector 判重，
已存在就跳过，避免重复 ALTER 报 Duplicate column。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e2c9b4a7d6f1'
down_revision: Union[str, None] = 'd7a2f4c8e1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return any(c["name"] == column for c in sa.inspect(bind).get_columns(table))


def upgrade() -> None:
    if not _has_column('chat_tool_calls', 'parent_call_id'):
        op.add_column(
            'chat_tool_calls',
            sa.Column('parent_call_id', sa.String(length=128), nullable=False, server_default=''),
        )
    if not _has_column('chat_tool_calls', 'parent_call_id'):
        return
    inspector = sa.inspect(op.get_bind())
    index_names = {i["name"] for i in inspector.get_indexes('chat_tool_calls')}
    if 'ix_chat_tool_calls_parent_call_id' not in index_names:
        op.create_index(
            op.f('ix_chat_tool_calls_parent_call_id'),
            'chat_tool_calls',
            ['parent_call_id'],
            unique=False,
        )


def downgrade() -> None:
    op.drop_index(op.f('ix_chat_tool_calls_parent_call_id'), table_name='chat_tool_calls')
    op.drop_column('chat_tool_calls', 'parent_call_id')
