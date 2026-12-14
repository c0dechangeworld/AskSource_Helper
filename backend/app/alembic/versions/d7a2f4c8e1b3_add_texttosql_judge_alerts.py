"""add texttosql_judge_alerts

Revision ID: d7a2f4c8e1b3
Revises: c5e1a7d3b9f4
Create Date: 2026-12-14 10:30:00.000000

字段类别判官不做静默降级：主备模型都不可用、或回复格式不合规时，
字段保持 unknown，失败记录落这张表，管理员据此改配置 / 提示词 / 解析代码。
只追加不更新：同一张表反复失败要能看出历史。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision: str = 'd7a2f4c8e1b3'
down_revision: Union[str, None] = 'c5e1a7d3b9f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'texttosql_judge_alerts',
        sa.Column('id', mysql.BIGINT(), autoincrement=True, nullable=False),
        sa.Column('database_name', sa.String(length=64), nullable=False),
        sa.Column('table_name', sa.String(length=128), nullable=False),
        sa.Column('role', sa.String(length=16), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=False, server_default=''),
        sa.Column('error_type', sa.String(length=32), nullable=False),
        sa.Column('message', sa.String(length=512), nullable=False, server_default=''),
        sa.Column('raw_response', mysql.MEDIUMTEXT(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(),
            server_default=sa.text('CURRENT_TIMESTAMP'),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_texttosql_judge_alerts_db_id',
        'texttosql_judge_alerts',
        ['database_name', 'id'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        'ix_texttosql_judge_alerts_db_id',
        table_name='texttosql_judge_alerts',
    )
    op.drop_table('texttosql_judge_alerts')
