"""texttosql 服务层：连接目标库、生成画像、缓存结果。

为什么是全程异步：
目标库驱动已换成 aiomysql（mysql+aiomysql），profiler 的查询全部是 await 的，
所以这里直接 async with engine.connect() 即可，不再需要 run_in_threadpool 把同步
查询丢进线程池——那层包装在异步驱动下反而多余，且会占线程。

缓存：整库扫描 34 张表要跑上百条 SQL（重叠度校验最贵），
按 TTL 缓存一份结果；表结构变化不频繁，默认 10 分钟，也支持手动 refresh。
"""

from __future__ import annotations

import time
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from . import profiler
from .config import get_target_database, get_target_url
from .schemas import DatabaseProfile, TableProfile

# 缓存有效期（秒）
CACHE_TTL_SECONDS = 600

_engine: AsyncEngine | None = None
_cache: DatabaseProfile | None = None
_cached_at: float = 0.0


class TableNotFound(LookupError):
    """目标库里没有这张表"""


def get_engine() -> AsyncEngine:
    """异步引擎（只读扫描用），进程内复用。"""
    global _engine
    if _engine is None:
        _engine = create_async_engine(
            get_target_url(),
            pool_pre_ping=True,
            pool_recycle=3600,
            pool_size=4,
            max_overflow=2,
        )
    return _engine


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def _build_database_profile() -> DatabaseProfile:
    database = get_target_database()
    async with get_engine().connect() as conn:
        tables = await profiler.profile_database(conn, database)
    return DatabaseProfile(
        database=database,
        generated_at=_now_text(),
        table_count=len(tables),
        tables=tables,
    )


def _cache_valid() -> bool:
    return _cache is not None and (time.monotonic() - _cached_at) < CACHE_TTL_SECONDS


def clear_cache() -> None:
    global _cache, _cached_at
    _cache = None
    _cached_at = 0.0


async def get_database_profile(*, refresh: bool = False) -> DatabaseProfile:
    """整库画像（带 TTL 缓存）。refresh=True 时强制重新扫描。"""
    global _cache, _cached_at
    if refresh or not _cache_valid():
        profile = await _build_database_profile()
        _cache = profile
        _cached_at = time.monotonic()
    assert _cache is not None
    return _cache


async def list_table_profiles(*, refresh: bool = False) -> list[TableProfile]:
    profile = await get_database_profile(refresh=refresh)
    return profile.tables


async def get_table_profile(table: str, *, refresh: bool = False) -> TableProfile:
    """单表画像：命中缓存就直接返回，避免为了看一张表扫整库。"""
    if not refresh and _cache_valid() and _cache is not None:
        for item in _cache.tables:
            if item.table == table:
                return item

    database = get_target_database()
    async with get_engine().connect() as conn:
        tables = await profiler.list_tables(conn, database)
        comments = {t["name"]: t["comment"] for t in tables}
        if table not in comments:
            raise TableNotFound("表 %s 不存在于库 %s" % (table, database))
        return await profiler.profile_table(
            conn, database, table, table_comment=comments.get(table, "") or ""
        )
