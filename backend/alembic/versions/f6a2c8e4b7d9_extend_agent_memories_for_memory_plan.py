"""extend agent_memories for long-term memory plan

Revision ID: f6a2c8e4b7d9
Revises: e9f4a7c2d6b1
Create Date: 2026-11-28 01:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f6a2c8e4b7d9'
down_revision: Union[str, None] = 'e9f4a7c2d6b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'agent_memories',
        sa.Column('type', sa.String(length=16), nullable=False, server_default='fact'),
    )
    op.add_column(
        'agent_memories',
        sa.Column('importance', sa.Float(), nullable=False, server_default='0.5'),
    )
    op.add_column(
        'agent_memories',
        sa.Column('source', sa.String(length=16), nullable=False, server_default='manual'),
    )
    op.add_column('agent_memories', sa.Column('turn_id', sa.Integer(), nullable=True))
    op.add_column(
        'agent_memories',
        sa.Column('hash', sa.String(length=64), nullable=False, server_default=''),
    )
    op.add_column('agent_memories', sa.Column('ttl', sa.DateTime(), nullable=True))

    op.create_index(op.f('ix_agent_memories_type'), 'agent_memories', ['type'], unique=False)
    op.create_index(
        op.f('ix_agent_memories_importance'), 'agent_memories', ['importance'], unique=False
    )
    op.create_index(op.f('ix_agent_memories_turn_id'), 'agent_memories', ['turn_id'], unique=False)
    op.create_index(op.f('ix_agent_memories_hash'), 'agent_memories', ['hash'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_agent_memories_hash'), table_name='agent_memories')
    op.drop_index(op.f('ix_agent_memories_turn_id'), table_name='agent_memories')
    op.drop_index(op.f('ix_agent_memories_importance'), table_name='agent_memories')
    op.drop_index(op.f('ix_agent_memories_type'), table_name='agent_memories')
    op.drop_column('agent_memories', 'ttl')
    op.drop_column('agent_memories', 'hash')
    op.drop_column('agent_memories', 'turn_id')
    op.drop_column('agent_memories', 'source')
    op.drop_column('agent_memories', 'importance')
    op.drop_column('agent_memories', 'type')
