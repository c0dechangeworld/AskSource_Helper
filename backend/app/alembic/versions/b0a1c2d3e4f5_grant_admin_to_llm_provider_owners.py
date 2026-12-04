"""grant admin to llm_provider owners (data-only)

Revision ID: b0a1c2d3e4f5
Revises: f6a2c8e4b7d9
Create Date: 2026-11-29 00:00:00.000000

从 auth 迁移 49f7e1d08ae0（add users.is_admin）中拆出的 app 侧那半条数据语句：
「已经在 llm_providers 里配过密钥的人自动提为管理员」。它读的是 app 服务的表，
按两套迁移链的边界放在 app 链里。users 表归 auth 服务，这里只做数据 UPDATE，
不做任何 DDL，也不建外键（跨服务逻辑关联）。

依赖前提：auth 链的 49f7e1d08ae0 已执行（users.is_admin 列存在）。
"""

from typing import Sequence, Union

from alembic import op


revision: str = 'b0a1c2d3e4f5'
down_revision: Union[str, None] = 'f6a2c8e4b7d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 配置现在全局生效，不能让属主改完迁移就失去维护权
    op.execute("UPDATE users SET is_admin = 1 WHERE id IN (SELECT user_id FROM llm_providers)")


def downgrade() -> None:
    # 无法区分哪些 is_admin 是本迁移提起来的，不做回滚
    pass
