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
from typing import Any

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


# ---------------------------------------------------------------- Milvus

@lru_cache
def get_milvus_config() -> dict[str, str]:
    """Milvus 连接配置：url / token / db_name / 两级 collection，全部从 env 读取。"""
    return {
        "url": os.getenv("MILVUS_URL", "http://127.0.0.1:19530"),
        "token": os.getenv("MILVUS_TOKEN", ""),
        "db_name": os.getenv("MILVUS_DB_NAME", "default"),
        # 新表级 collection 必须用 v2 schema；不要回落到旧 MILVUS_COLLECTION，
        # 旧 collection 没有 summary_text 字段，混用会在 upsert 时直接报错。
        "table_collection": os.getenv(
            "MILVUS_TABLE_COLLECTION", "texttosql_table_docs_v2"
        ),
        "column_collection": os.getenv(
            "MILVUS_COLUMN_COLLECTION", "texttosql_column_docs_v1"
        ),
        # 只给影子比对和旧 vector_index.py 用；新模块不读这个键。
        # 删除旧模块时一起删掉，避免两套配置长期并存。
        "collection": os.getenv("MILVUS_COLLECTION", "texttosql_table_docs"),
    }


@lru_cache
def get_embedding_config() -> dict[str, Any]:
    """稠密向量配置：主模型 + 可选备用模型 + 超时 + 熔断阈值。

    主模型优先读 EMBEDDING_PRIMARY_*（与 EMBEDDING_BACKUP_* 对称），
    缺项时回退到 app/.env 里的 EMBEDDING_MODEL / _BASE_URL / _API_KEY；
    维度固定取 EMBEDDING_DIM，必须与 Milvus collection 的 dense_vector 严格一致。
    主备都未配置 api_key/base_url 时向量层回退到本地哈希向量（仅保证可跑通）。

    没配 EMBEDDING_BACKUP_* 就是单模型，失败即抛错，不静默降级。
    备用模型返回的向量维度不一致会被判失败，不会悄悄写进维度固定的 collection。
    """
    settings = get_app_settings()
    timeout = os.getenv("EMBEDDING_TIMEOUT", "").strip()
    threshold = os.getenv("EMBEDDING_BREAKER_THRESHOLD", "").strip()

    explicit = _judge_slot("EMBEDDING_PRIMARY")
    primary = {
        "base_url": explicit["base_url"] or settings.embedding_base_url,
        "api_key": explicit["api_key"] or settings.embedding_api_key,
        "model": explicit["model"] or settings.embedding_model,
    }
    backup = _judge_slot("EMBEDDING_BACKUP")
    return {
        # 顶层键与 primary 保持一致：service 用它算 embedding 签名，
        # 两个 index 模块用它判断「是否走真实模型」，不能各说各的
        "model": primary["model"],
        "dim": settings.embedding_dim,
        "base_url": primary["base_url"],
        "api_key": primary["api_key"],
        "primary": primary,
        "backup": backup,
        "backup_configured": bool(
            backup["base_url"] and backup["api_key"] and backup["model"]
        ),
        # 单批（EMBED_BATCH 条）的超时；实测全量 476 条约 15s，60s 足够
        "timeout": float(timeout) if timeout else 60.0,
        "breaker_threshold": int(threshold) if threshold else 2,
    }


# ---------------------------------------------------------------- 字段类别判官


def _judge_slot(prefix: str) -> dict[str, str]:
    return {
        "base_url": os.getenv("%s_BASE_URL" % prefix, "").strip(),
        "api_key": os.getenv("%s_API_KEY" % prefix, "").strip(),
        "model": os.getenv("%s_MODEL" % prefix, "").strip(),
    }


def _settings_slot(prefix: str) -> dict[str, str]:
    """从 Settings 取槽位：pydantic-settings 会读 app/.env（进程环境变量优先）。

    判官不能用 _judge_slot 的裸 os.getenv——.env 只被 pydantic 解析、没注入
    os.environ，那样读出来永远是空串，判官会被判成「未配置」。
    """
    settings = get_app_settings()
    key = prefix.lower()
    return {
        "base_url": (getattr(settings, "%s_base_url" % key, "") or "").strip(),
        "api_key": (getattr(settings, "%s_api_key" % key, "") or "").strip(),
        "model": (getattr(settings, "%s_model" % key, "") or "").strip(),
    }


@lru_cache
def get_judge_config() -> dict[str, Any]:
    """字段类别判官的主备模型配置。

    主备都配了才叫「主备降级」；只配一个就是单模型，失败即告警。
    一个都没配时 judge_configured=False：判官不跑、字段保持 unknown，
    并在重建结果里报出告警——不回退命名启发式。

    timeout 默认 20s：实测判官正常响应 1~2s/表，20s 足够；
    网关黑洞时 20s 就放弃，比 60s 快三倍。
    breaker_threshold 默认 2：同一模型连续失败 2 次，本次刷新不再尝试它。
    """
    settings = get_app_settings()
    primary = _settings_slot("TEXTTOSQL_JUDGE_PRIMARY")
    backup = _settings_slot("TEXTTOSQL_JUDGE_BACKUP")
    return {
        "primary": primary,
        "backup": backup,
        "timeout": float(settings.texttosql_judge_timeout),
        "breaker_threshold": int(settings.texttosql_judge_breaker_threshold),
        "judge_configured": bool(primary["base_url"] and primary["api_key"] and primary["model"]),
        "backup_configured": bool(backup["base_url"] and backup["api_key"] and backup["model"]),
    }
