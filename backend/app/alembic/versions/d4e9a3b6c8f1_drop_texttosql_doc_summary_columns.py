"""drop redundant summary columns from texttosql_table_docs

Revision ID: d4e9a3b6c8f1
Revises: c3d8f1a2b4e6
Create Date: 2026-12-04 22:10:00.000000

详情页只渲染 markdown，列表摘要从 profile_json 读取，
因此 comment / row_count / column_count / relation_count / time_range
这 5 个冗余列与 content_hash 都不再需要。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4e9a3b6c8f1'
down_revision: Union[str, None] = 'c3d8f1a2b4e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DROPPED = [
    'comment',
    'row_count',
    'column_count',
    'relation_count',
    'time_range',
    'content_hash',
]


def upgrade() -> None:
    op.drop_index('ix_texttosql_table_docs_generated_at', table_name='texttosql_table_docs')
    for column in _DROPPED:
        op.drop_column('texttosql_table_docs', column)


def downgrade() -> None:
    op.add_column(
        'texttosql_table_docs',
        sa.Column('comment', sa.String(length=255), nullable=False, server_default=''),
    )
    op.add_column(
        'texttosql_table_docs',
        sa.Column('row_count', sa.BigInteger(), nullable=False, server_default='0'),
    )
    op.add_column(
        'texttosql_table_docs',
        sa.Column('column_count', sa.Integer(), nullable=False, server_default='0'),
    )
    op.add_column(
        'texttosql_table_docs',
        sa.Column('relation_count', sa.Integer(), nullable=False, server_default='0'),
    )
    op.add_column(
        'texttosql_table_docs',
        sa.Column('time_range', sa.String(length=128), nullable=False, server_default=''),
    )
    op.add_column(
        'texttosql_table_docs',
        sa.Column('content_hash', sa.String(length=64), nullable=True),
    )
    op.create_index(
        'ix_texttosql_table_docs_generated_at',
        'texttosql_table_docs',
        ['generated_at'],
        unique=False,
    )
