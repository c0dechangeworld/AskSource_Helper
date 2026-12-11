"""目标库与沙箱运行配置：只读环境变量与 **codereact 自己的 .env**，不 import app.*

为什么不复用 app.sqlcodeorchestrator.sql.config.get_target_url：
那边的实现依赖 app.config（pydantic-settings）。一旦这里 import app，沙箱侧就与后端
的配置结构绑死，后端重构会连带把 CodeReAct 拖坏。

为什么要有自己的 .env，而不是蹭主服务的 app/.env：
沙箱是独立容器，配置项（只读库、产物目录、token、监听地址）和 app 完全不是一套；
跟 app 共用一个文件，既会把 app 的模型密钥带进跑用户代码的进程，也让「改沙箱配置」
必须动主服务的文件。所以这里只认 `<backend>/codereact/.env`，容器里用环境变量注入。

优先级（进程环境 > 文件）：
1. 真实进程环境变量（容器 / systemd 注入，`load_env` 不覆盖已有的）
2. codereact/.env（可用 CODEREACT_ENV_FILE 指到别处）
3. 库连接串在文件里按 CODEREACT_DATABASE_URL -> TEXTTOSQL_DATABASE_URL -> APP_DATABASE_URL
   的顺序取；用 APP_DATABASE_URL 时库名换成 CODEREACT_DB（默认 wms）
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
# codereact 自己的配置文件；容器里可指向挂载进来的路径
_ENV_FILE = Path(os.getenv("CODEREACT_ENV_FILE", "").strip() or (_BACKEND_ROOT / "codereact" / ".env"))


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


def load_env(path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """把 codereact 自己的 .env 读进进程环境。

    只做「补齐」：已经存在的真实环境变量不覆盖（容器 / systemd 注入的优先级最高）。
    入口（server.main / runner.main）显式调用；不在 import 时自动执行 ——
    app 进程也会 import 这个包的部分模块，不该因为一次 import 就把沙箱凭据灌进环境。

    override=True 只给测试与热重载用。
    """
    values = _read_env_file(path or _ENV_FILE)
    for key, value in values.items():
        if override or key not in os.environ:
            os.environ[key] = value
    return values


def _setting(key: str) -> str:
    """取一个配置项：进程环境优先，其次 codereact/.env（与 load_env 的优先级一致）。

    直接回退读文件，而不是只认 os.environ：配置解析不该依赖「入口先调用过 load_env」
    这个时序 —— 单测、脚本里直接调 get_database_config() 也要拿到同一份配置。
    """
    value = (os.environ.get(key) or "").strip()
    if value:
        return value
    return (_read_env_file(_ENV_FILE).get(key) or "").strip()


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
    explicit = _setting("CODEREACT_DATABASE_URL")
    if explicit:
        config = _from_url(explicit, DEFAULT_DATABASE)
        return _register_password(config)

    shared = _setting("TEXTTOSQL_DATABASE_URL")
    if shared:
        return _register_password(_from_url(shared, DEFAULT_DATABASE))

    app_url = _setting("APP_DATABASE_URL")
    if not app_url:
        raise ValueError(
            "没有可用的目标库连接：请在 %s 里设置 CODEREACT_DATABASE_URL"
            "（或 TEXTTOSQL_DATABASE_URL / APP_DATABASE_URL），"
            "也可以直接用环境变量注入" % _ENV_FILE
        )
    database = _setting("CODEREACT_DB") or DEFAULT_DATABASE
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
    raw = _setting("CODEREACT_ARTIFACT_DIR")
    path = Path(raw).expanduser() if raw else _BACKEND_ROOT / "var" / "codereact"
    path.mkdir(parents=True, exist_ok=True)
    return path


__all__ = [
    "DatabaseConfig",
    "DEFAULT_DATABASE",
    "get_database_config",
    "get_artifact_dir",
    "load_env",
    "reset_config_cache",
]
