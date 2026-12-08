"""目标库连接配置：只读环境变量与 backend/.env，**不 import app.***

为什么不复用 app.texttosql.config.get_target_url：
那边的实现依赖 app.config（pydantic-settings）。一旦这里 import app，沙箱侧就与后端
的配置结构绑死，后端重构会连带把 CodeReAct 拖坏。这里自己读一遍 .env 的成本只有
十几行，换来的是「后端改了也不会波及沙箱」。

优先级：
1. CODEREACT_DATABASE_URL（完整连接串，独立部署时用）
2. TEXTTOSQL_DATABASE_URL（与 app 的 TextToSQL 共用同一套只读账号时用）
3. backend/.env 里的 APP_DATABASE_URL，只把库名换成 CODEREACT_DB（默认 wms）
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import masking

# 默认目标库
DEFAULT_DATABASE = "wms"

# 后端根目录（本文件在 <backend>/codereact/config.py）
_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _BACKEND_ROOT / ".env"


@dataclass(frozen=True)
class DatabaseConfig:
    """一个只读 MySQL 连接需要的全部字段"""

    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str = "utf8mb4"

    def describe(self) -> str:
        """给人看的摘要，绝不包含密码"""
        return "%s@%s:%d/%s" % (self.user, self.host, self.port, self.database)


def _read_env_file(path: Path) -> dict[str, str]:
    """解析 KEY=VALUE 形式的 .env（不引入 python-dotenv，只处理本项目用得到的写法）。

    只做三件事：跳过注释/空行、切第一个等号、去掉成对引号。
    不做变量展开——.env 里没有 ${} 形式的引用，多写反而会引入难以排查的行为。
    """
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        key, _, value = raw.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _from_url(raw: str, default_database: str) -> DatabaseConfig:
    """把 SQLAlchemy/pymysql 风格的连接串拆成字段（驱动名不参与，这里只用 pymysql）"""
    parsed = urlparse(raw)
    if not parsed.hostname:
        raise ValueError("连接串缺少主机名：%s" % _scrub(raw))
    query = {}
    for pair in (parsed.query or "").split("&"):
        if "=" in pair:
            key, _, value = pair.partition("=")
            query[key.lower()] = value
    return DatabaseConfig(
        host=parsed.hostname,
        port=int(parsed.port or 3306),
        user=unquote(parsed.username or "root"),
        password=unquote(parsed.password or ""),
        database=parsed.path.lstrip("/") or default_database,
        charset=query.get("charset") or "utf8mb4",
    )


def _scrub(raw: str) -> str:
    """报错信息里抹掉密码，避免异常文本被模型看到"""
    parsed = urlparse(raw)
    if parsed.password:
        return raw.replace(parsed.password, "***")
    return raw


def get_database_config() -> DatabaseConfig:
    """解析出目标库连接信息；任何一步失败都抛 ValueError（调用方转成说明文本）。

    结果按进程缓存（_cached_database_config）：沙箱子进程会先热一次配置再抹掉
    密钥类环境变量，之后每次连库都必须拿缓存值，不能重读环境。
    """
    return _cached_database_config()


@lru_cache(maxsize=1)
def _cached_database_config() -> DatabaseConfig:
    explicit = os.getenv("CODEREACT_DATABASE_URL", "").strip()
    if explicit:
        config = _from_url(explicit, DEFAULT_DATABASE)
        return _register_password(config)

    shared = os.getenv("TEXTTOSQL_DATABASE_URL", "").strip()
    if shared:
        return _register_password(_from_url(shared, DEFAULT_DATABASE))

    env_values = _read_env_file(_ENV_FILE)
    app_url = (
        os.getenv("APP_DATABASE_URL", "").strip()
        or env_values.get("APP_DATABASE_URL", "").strip()
    )
    if not app_url:
        raise ValueError(
            "没有可用的目标库连接：请设置 CODEREACT_DATABASE_URL，"
            "或在 backend/.env 里配置 APP_DATABASE_URL"
        )
    database = os.getenv("CODEREACT_DB", "").strip() or DEFAULT_DATABASE
    base = _from_url(app_url, database)
    return _register_password(
        DatabaseConfig(
            host=base.host,
            port=base.port,
            user=base.user,
            password=base.password,
            database=database,
            charset=base.charset,
        )
    )


def _register_password(config: DatabaseConfig) -> DatabaseConfig:
    """把密码登记进 masking 的密钥黑名单：任何回传文本里的明文都会被换成 ***。"""
    masking.register_secret(config.password)
    return config


def reset_config_cache() -> None:
    """清掉连接配置缓存（测试与热重载用）"""
    _cached_database_config.cache_clear()


def get_artifact_dir() -> Path:
    """代码产物目录；每次运行在其下建一个 run-<id> 子目录"""
    raw = os.getenv("CODEREACT_ARTIFACT_DIR", "").strip()
    path = Path(raw).expanduser() if raw else _BACKEND_ROOT / "var" / "codereact"
    path.mkdir(parents=True, exist_ok=True)
    return path


__all__ = [
    "DatabaseConfig",
    "DEFAULT_DATABASE",
    "get_database_config",
    "get_artifact_dir",
    "reset_config_cache",
]
