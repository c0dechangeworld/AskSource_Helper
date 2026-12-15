"""add chat_interrupts, tool call status/decision and agents.hitl_json

Revision ID: a3f7c9d2e5b8
Revises: e2c9b4a7d6f1
Create Date: 2026-12-15 10:00:00.000000

HITL（工具级审批）数据层：
- 新表 chat_interrupts：暂停中的审批行，一轮一条 assistant 消息，续跑更新同一行；
- chat_tool_calls 增加 status / decision：历史里能看出「被拒绝」「参数被改过」；
- agents 增加 hitl_json：agent 级审批策略覆盖（NULL=默认，{}=关闭）。

时间列由 Python 写 naive UTC（app.chat.interrupt_service._utcnow），
所以 created_at 只给 server_default 兜底，业务写入一律显式赋值。
所有 id 列统一 Integer，与 chat_sessions / chat_turns / chat_messages 保持一致，
避免 MySQL 外键类型不匹配（errno 3780）。
"""
from typing import Sequence, Union

from alembic import context as alembic_context
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3f7c9d2e5b8'
down_revision: Union[str, None] = 'e2c9b4a7d6f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    if alembic_context.is_offline_mode():
        return False
    bind = op.get_bind()
    return any(c["name"] == column for c in sa.inspect(bind).get_columns(table))


def _has_table(table: str) -> bool:
    if alembic_context.is_offline_mode():
        return False
    bind = op.get_bind()
    return sa.inspect(bind).has_table(table)


def upgrade() -> None:
    if not _has_table('chat_interrupts'):
        op.create_table(
            'chat_interrupts',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('session_id', sa.Integer(), nullable=False),
            sa.Column('turn_id', sa.Integer(), nullable=True),
            sa.Column('assistant_message_id', sa.Integer(), nullable=True),
            sa.Column('thread_id', sa.String(length=128), nullable=False),
            sa.Column('interrupt_id', sa.String(length=128), nullable=False),
            sa.Column('mode', sa.String(length=16), nullable=False, server_default='batched'),
            sa.Column('payload_json', sa.JSON(), nullable=False),
            sa.Column('context_json', sa.JSON(), nullable=False),
            sa.Column('decisions_json', sa.JSON(), nullable=True),
            sa.Column('status', sa.String(length=16), nullable=False, server_default='pending'),
            sa.Column(
                'created_at',
                sa.DateTime(),
                nullable=False,
                server_default=sa.text('CURRENT_TIMESTAMP'),
            ),
            sa.Column('resolved_at', sa.DateTime(), nullable=True),
            sa.Column('heartbeat_at', sa.DateTime(), nullable=True),
            sa.Column('expires_at', sa.DateTime(), nullable=True),
            sa.Column('thread_deleted_at', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('interrupt_id', name='uq_chat_interrupts_interrupt_id'),
            sa.ForeignKeyConstraint(
                ['session_id'], ['chat_sessions.id'], name='fk_chat_interrupts_session',
                ondelete='CASCADE',
            ),
            sa.ForeignKeyConstraint(
                ['turn_id'], ['chat_turns.id'], name='fk_chat_interrupts_turn',
                ondelete='SET NULL',
            ),
            sa.ForeignKeyConstraint(
                ['assistant_message_id'], ['chat_messages.id'],
                name='fk_chat_interrupts_message', ondelete='CASCADE',
            ),
        )
        op.create_index(
            'ix_chat_interrupts_session_status', 'chat_interrupts',
            ['session_id', 'status'], unique=False,
        )
        op.create_index('ix_chat_interrupts_turn', 'chat_interrupts', ['turn_id'], unique=False)
        op.create_index(
            'ix_chat_interrupts_message', 'chat_interrupts',
            ['assistant_message_id'], unique=False,
        )
        op.create_index(
            'ix_chat_interrupts_expires', 'chat_interrupts',
            ['status', 'expires_at'], unique=False,
        )
        op.create_index(
            'ix_chat_interrupts_heartbeat', 'chat_interrupts',
            ['status', 'heartbeat_at'], unique=False,
        )

    if not _has_column('chat_tool_calls', 'status'):
        op.add_column(
            'chat_tool_calls',
            sa.Column('status', sa.String(length=16), nullable=False, server_default='done'),
        )
    if not _has_column('chat_tool_calls', 'decision'):
        op.add_column(
            'chat_tool_calls',
            sa.Column('decision', sa.String(length=16), nullable=False, server_default=''),
        )
    if not _has_column('agents', 'hitl_json'):
        op.add_column('agents', sa.Column('hitl_json', sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column('agents', 'hitl_json'):
        op.drop_column('agents', 'hitl_json')
    if _has_column('chat_tool_calls', 'decision'):
        op.drop_column('chat_tool_calls', 'decision')
    if _has_column('chat_tool_calls', 'status'):
        op.drop_column('chat_tool_calls', 'status')
    if _has_table('chat_interrupts'):
        op.drop_index('ix_chat_interrupts_heartbeat', table_name='chat_interrupts')
        op.drop_index('ix_chat_interrupts_expires', table_name='chat_interrupts')
        op.drop_index('ix_chat_interrupts_message', table_name='chat_interrupts')
        op.drop_index('ix_chat_interrupts_turn', table_name='chat_interrupts')
        op.drop_index('ix_chat_interrupts_session_status', table_name='chat_interrupts')
        op.drop_table('chat_interrupts')
