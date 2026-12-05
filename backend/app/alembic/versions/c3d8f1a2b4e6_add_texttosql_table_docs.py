"""add texttosql_table_docs table

Revision ID: c3d8f1a2b4e6
Revises: b0a1c2d3e4f5
Create Date: 2026-12-04 10:00:00.000000

把 texttosql 生成的「表描述文档」落库到主库 asksource_helper，
替代 app.texttosql.service 里进程内的 600 秒内存缓存。
目标库（默认 wms）只作为画像数据来源，本表不参与目标库读写。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision: str = 'c3d8f1a2b4e6'
down_revision: Union[str, None] = 'b0a1c2d3e4f5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'texttosql_table_docs',
        sa.Column('id', mysql.BIGINT(), autoincrement=True, nullable=False),
        sa.Column('database_name', sa.String(length=64), nullable=False),
        sa.Column('table_name', sa.String(length=128), nullable=False),
        sa.Column('comment', sa.String(length=255), nullable=False, server_default=''),
        sa.Column('row_count', mysql.BIGINT(), nullable=False, server_default='0'),
        sa.Column('column_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('relation_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('time_range', sa.String(length=128), nullable=False, server_default=''),
        sa.Column('profile_json', sa.JSON(), nullable=True),
        sa.Column('markdown', mysql.MEDIUMTEXT(), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=True),
        sa.Column('generated_at', sa.DateTime(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        # 一表一份：同一目标库内表名唯一
        sa.UniqueConstraint(
            'database_name', 'table_name', name='uq_texttosql_table_docs_db_table'
        ),
    )
    op.create_index(
        'ix_texttosql_table_docs_generated_at',
        'texttosql_table_docs',
        ['generated_at'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        'ix_texttosql_table_docs_generated_at', table_name='texttosql_table_docs'
    )
    op.drop_table('texttosql_table_docs')
