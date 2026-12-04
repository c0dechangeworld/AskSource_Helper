"""texttosql 的连接配置

默认复用 app 服务自己的数据库账号（app_database_url 里的账号密码），只把库名换成 wms；
也可以用 TEXTTOSQL_DATABASE_URL 直接指定完整连接串（含库名）。

为什么不复用 app.database 的 engine：
那边连的是本项目的业务库（asksource_helper），而这里要读的是被问询的
目标库（wms）。两套连接各自独立，避免把只读的元数据扫描混进业务事务。
"""

from __future__ import annotations

import os
from functools import lru_cache

from sqlalchemy.engine import URL, make_url

from app.config import get_app_settings

# 默认目标库
DEFAULT_DATABASE = "wms"


@lru_cache
def get_target_url() -> URL:
    """目标库连接串（异步驱动 aiomysql，与 app.database 保持一致）。

    TEXTTOSQL_DATABASE_URL 优先；否则取 app 服务自己的数据库账号密码 + 默认库名。
    """
    raw = os.getenv("TEXTTOSQL_DATABASE_URL", "").strip()
    if raw:
        url = make_url(raw)
        database = url.database or DEFAULT_DATABASE
    else:
        url = make_url(get_app_settings().app_database_url)
        database = os.getenv("TEXTTOSQL_DB", DEFAULT_DATABASE)

    return URL.create(
        drivername="mysql+aiomysql",
        username=url.username,
        password=url.password,
        host=url.host or "127.0.0.1",
        port=url.port or 3306,
        database=database,
        query={"charset": "utf8mb4"},
    )


def get_target_database() -> str:
    """当前扫描的库名（用于文档标题与提示信息）"""
    return get_target_url().database or DEFAULT_DATABASE
