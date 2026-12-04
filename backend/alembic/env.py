"""Alembic 迁移环境（异步）—— auth 服务的迁移目录

本目录只管理 auth 服务的表（users / refresh_tokens）；app 服务的表见 backend/app/alembic/。
两个服务共用同一个物理库（asksource_helper），但各自维护独立的 metadata 与迁移链，
互不 import、互不依赖。

连接串与 ORM 元数据都复用 auth 自身的配置：
- URL 来自 auth.config.get_settings().database_url（mysql+aiomysql://...）
- target_metadata 来自 auth.database.Base，并导入 auth.models 以注册所有表
迁移执行走 async engine（run_sync 包装同步逻辑）。
"""

import asyncio
from logging.config import fileConfig

from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy import pool

from alembic import context

from auth.config import get_settings
from auth.database import Base
import auth.models  # noqa: F401  确保 auth 的所有模型注册到 Base.metadata

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# 用应用配置的数据库串覆盖 alembic.ini 中的占位 url
config.set_main_option("sqlalchemy.url", get_settings().database_url)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table="alembic_version_auth",
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # 两套迁移链共用一个物理库，版本表必须分开，否则会互相覆盖 revision
        version_table="alembic_version_auth",
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run migrations through a connection."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
