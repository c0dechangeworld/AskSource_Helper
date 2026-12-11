"""app 服务配置

从 app/.env 读取（绝对路径定位，不受启动目录影响），未设置时使用便于本地开发的默认值。
各微服务各读各的配置文件：app/.env、auth/.env、codereact/.env，互不共用。

注意：app 服务不持有 JWT 密钥——令牌一律原样转发给 auth 服务的 /auth/introspect 做内省，
校验逻辑只存在于 auth 侧。因此这里刻意没有任何 jwt_* 配置，也避免密钥在多个服务间复制。
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# app 服务配置文件：始终相对本文件定位（app/.env），不受启动目录影响
_APP_ENV_FILE = Path(__file__).resolve().parent / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_APP_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # app 服务自己的库连接串（SQLAlchemy 异步 + aiomysql）。
    # 与 auth 服务指向同一个物理库 asksource_helper，但各自持有独立连接池：
    # 拆库时只需改这一项，两个服务不必同步配置。
    app_database_url: str = (
        "mysql+aiomysql://root:root@127.0.0.1:3306/asksource_helper?charset=utf8mb4"
    )

    # 远程内省的目标地址（auth 服务的 /auth/introspect）
    auth_service_url: str = "http://127.0.0.1:8001"

    # 单次内省请求的超时（秒）：auth 不可用时请求应尽快失败，而不是拖住整个业务请求
    introspect_timeout_seconds: float = 3.0

    # 内省结果（用户信息）本地缓存 TTL（秒）。
    # 权衡：调大能显著减少每请求一次 RPC，但禁号/降权的生效延迟最多也就这么长；
    # 15 秒对管理操作来说几乎即时，同时把高频接口的鉴权 RPC 摊薄。
    introspect_cache_ttl_seconds: int = 15

    # 缓存条数上限：防止海量一次性令牌把内存撑爆（超出后按 LRU 淘汰）
    introspect_cache_max_entries: int = 2048

    # ---- CodeReAct 沙箱执行面（MCP over streamable HTTP）----
    # 沙箱跑在独立容器里，只暴露 MCP 端点；主进程当 MCP 客户端，
    # 不装 pandas/pymysql 这类只在沙箱里用的重依赖。
    codereact_mcp_url: str = "http://127.0.0.1:8765/mcp"
    # 留空表示不发 Authorization；容器部署关闭鉴权（CODEREACT_MCP_AUTH=off）时保持为空
    codereact_token: str = ""
    # 共享产物卷在 app 侧的挂载点（沙箱侧对应 CODEREACT_ARTIFACT_DIR）；
    # 空 = <backend>/var/codereact，与沙箱默认值一致，便于同机开发
    codereact_artifact_dir: str = ""

    # ---- Text-to-SQL 向量层（OpenAI 兼容 Embedding）----
    # 走 Settings 而非裸 os.getenv，是为了让 app/.env 的配置真正生效
    # （pydantic-settings 读 .env 但不注入 os.environ）；进程环境变量优先级更高。
    embedding_model: str = "bge-m3"
    embedding_dim: int = 1024
    embedding_base_url: str = ""
    embedding_api_key: str = ""


@lru_cache
def get_app_settings() -> Settings:
    """带缓存的配置单例"""
    return Settings()
