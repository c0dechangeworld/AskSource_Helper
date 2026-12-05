"""add schema_fingerprint to texttosql_table_docs

Revision ID: b2f6c1d8a3e5
Revises: d4e9a3b6c8f1
Create Date: 2026-12-05 10:20:00.000000

增量重建依赖结构指纹判断「哪些表变了」：列名 / 类型 / 注释 / 可空 /
默认值 / 索引标记规范化后取 sha256 存 schema_fingerprint。老数据留空串，
首次重建时自然会被认成「有变动」并补齐。

vector_fingerprint 记录「已成功同步到 Milvus 的那一版」：向量同步失败时
它不会跟进，下次刷新就会重新补同步，避免画像更新了但向量库静默缺数据。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b2f6c1d8a3e5'
down_revision: Union[str, None] = 'd4e9a3b6c8f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for column in ('schema_fingerprint', 'vector_fingerprint'):
        op.add_column(
            'texttosql_table_docs',
            sa.Column(column, sa.String(length=64), nullable=False, server_default=''),
        )
    op.create_index(
        'ix_texttosql_table_docs_schema_fingerprint',
        'texttosql_table_docs',
        ['schema_fingerprint'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        'ix_texttosql_table_docs_schema_fingerprint',
        table_name='texttosql_table_docs',
    )
    for column in ('vector_fingerprint', 'schema_fingerprint'):
        op.drop_column('texttosql_table_docs', column)