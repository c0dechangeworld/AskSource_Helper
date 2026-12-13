"""add column_vector_fingerprint to texttosql_table_docs

Revision ID: c5e1a7d3b9f4
Revises: b2f6c1d8a3e5
Create Date: 2026-12-13 10:00:00.000000

两级召回后表级与字段级索引各自独立同步：表级失败不能阻塞字段级，
所以字段级需要自己的指纹 column_vector_fingerprint。
不回填：空串天然表示「从未同步」，首次 refresh 会当作待同步。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c5e1a7d3b9f4'
down_revision: Union[str, None] = 'b2f6c1d8a3e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'texttosql_table_docs',
        sa.Column(
            'column_vector_fingerprint',
            sa.String(length=64),
            nullable=False,
            server_default='',
        ),
    )


def downgrade() -> None:
    op.drop_column('texttosql_table_docs', 'column_vector_fingerprint')
