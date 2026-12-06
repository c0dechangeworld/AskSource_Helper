# Langfuse 自托管部署（AskSource_Helper 观测面）

本目录是 Langfuse v4 的单机 Docker Compose 编排，**独立于** AskSource_Helper 与
AskSourceRAG 的应用栈：它只消费 trace，不被业务服务依赖，挂了不影响对话。

```
浏览器 ──3100──▶ langfuse-web ──▶ postgres（元数据）
                      │  └──────▶ clickhouse（trace 主存储）
                      │  └──────▶ redis（摄取队列）
                      └─────────▶ minio（事件/媒体/导出对象存储，专用实例）

AskSource_Helper backend ──HTTPS/OTLP──▶ langfuse-web:3000/api/public/otel
```

## 1. 为什么宿主端口是 3100 而不是 3000

那台机器上 `3000` 已经被 **Attu**（AskSourceRAG 的 Milvus 可视化管理面板，
见 `AskSourceRAG/deploy/milvus-server/docker-compose.yml` 的 `attu` 服务）占用。
直接 `up` 会报 `bind: address already in use`，而报错发生在 web 容器里，
容易被误判成 Langfuse 启动失败。

| 用途 | 宿主端口 | 容器内 | 是否对外 |
|---|---|---|---|
| Langfuse Web / API / OTLP | `3100` | `3000` | 仅 `127.0.0.1`，走隧道或 Nginx |
| langfuse-worker | `3130` | `3030` | 仅回环，排查用 |
| MinIO S3 API | `3190` | `9000` | 仅回环，调试用 |
| ClickHouse HTTP | `3123` | `8123` | 仅回环 |
| ClickHouse 原生 | `9050` | `9000` | 仅回环 |
| Postgres / Redis | 不映射 | — | 容器网络内 |

全部端口都写成 `127.0.0.1:` 前缀，公网访问请用
`ssh -L 3100:127.0.0.1:3100 <host>` 或前置 Nginx + TLS。

## 2. 为什么另起一个 MinIO，而不是复用 asr_minio

`AskSourceRAG/deploy/milvus-server/` 里的 `asr_minio` 是 **Milvus 的存储后端**：
Milvus 的环境变量里写死了 `MINIO_ACCESS_KEY_ID` / `MINIO_SECRET_ACCESS_KEY`
（同 `docker-compose.yml` 中的 `MINIO_ROOT_USER/PASSWORD`）。两者一旦不一致，
Milvus 会 `Access Key Id does not exist` → DataCoord 起不来 → 无限重启
（AskSourceRAG 的 README 11.5 记过这个坑）。

如果让 Langfuse 共用那台 MinIO：

- Langfuse 的桶与 Milvus 的 `milvus-bucket` 混在同一份 ACL 下，误删风险变高；
- 出于安全做凭据轮换时，必须同时改两个编排，任何一边漏改都会打挂 Milvus；
- asr_minio 没有映射宿主端口，Langfuse 要接入就得改它的网络与端口。

因此这里起**独立实例** `lf_minio`（同名镜像 `pgsty/minio`、独立卷 `langfuse_minio_data`、
独立口令），代价只是多约 100–200MB 内存。

## 3. 首次部署

```bash
cd deploy/langfuse
cp .env.example .env

# 生成口令（macOS/Linux 均可）
openssl rand -base64 32   # SALT
openssl rand -base64 32   # NEXTAUTH_SECRET
openssl rand -hex 32      # ENCRYPTION_KEY（必须 64 位 hex）
openssl rand -base64 32   # POSTGRES_PASSWORD / CLICKHOUSE_PASSWORD / REDIS_AUTH
openssl rand -base64 32   # MINIO_ROOT_PASSWORD（只能用 URL 安全字符）

chmod 600 .env
docker compose up -d
docker compose ps          # 五个 long-running 服务 + minio-init(Exited 0)
```

`minio-init` 是一次性容器，`Exited (0)` 才是正常。它用
`MC_HOST_lf` 环境变量绑定端点，执行 `mc mb --ignore-existing` 建桶后退出；
桶没建上时，事件上传会在 web 日志里以 S3 403/404 的形式反复重试。

验证：

```bash
curl -fsS http://127.0.0.1:3100/api/public/health
docker compose logs -f langfuse-web     # 首次要跑 Postgres + ClickHouse 迁移，约 1–2 分钟
docker compose logs minio-init           # 应看到 `Bucket created successfully`
```

浏览器打开 `http://127.0.0.1:3100` 注册首个账号（即为管理员）。若在 `.env` 里填了
`LANGFUSE_INIT_*` 系列，组织/项目/密钥会在首启时自动建好，跳过引导。

## 4. 接入 AskSource_Helper 后端

后端唯一真正跑模型的地方是 `backend/app/chat/chat_manager.py:471` 的
`astream_events(version="v2")`，模型本身由 `backend/app/settings/llm.py:187`
的 `ReasoningChatOpenAI` 构造。因此在 `astream_events` 里挂一个 callback 即可
覆盖全部对话调用，不必逐个包模型。

### 4.1 依赖

```bash
cd backend
poetry add "langfuse>=3"
# 或在 pyproject.toml [project.dependencies] 里加一行后 pip install -e .
```

### 4.2 配置（沿用现有 `.env` 风格）

在 `backend/app/settings/llm.py` 里加一个独立的设置类。**不要塞进 `LLMSettings`**：
那是一棵按平台嵌套的配置树（`deepseek` / `siliconflow` / `bailian`），`resolve_base_url()`
靠 `getattr(settings, platform)` 探测平台名，混进非平台字段只会给探测添噪音。

```python
class LangfuseSettings(BaseSettings):
    """Langfuse 观测开关：三项全空 = 完全关闭（默认）。"""

    model_config = SettingsConfigDict(
        env_file=str(_BACKEND_ENV_FILE),  # 与 app/config.py 同款：相对本文件定位 backend/.env
        env_file_encoding="utf-8",
        env_prefix="LANGFUSE_",
        extra="ignore",
    )

    public_key: str = ""
    secret_key: str = ""
    base_url: str = ""

    def enabled(self) -> bool:
        """三项齐全才算开启：缺一项的半配置等于没配。"""
        return bool(
            self.public_key.strip() and self.secret_key.strip() and self.base_url.strip()
        )


@lru_cache
def get_langfuse_settings() -> LangfuseSettings:
    """带缓存的配置单例"""
    return LangfuseSettings()
```

`backend/.env` 里加：

```ini
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=http://127.0.0.1:3100
```

### 4.3 注入 callback

关键一点：**不能指望 SDK 的 `get_client()` 自动读环境变量**。本项目没有 `load_dotenv`，
`backend/.env` 的键不会进 `os.environ`（见 `backend/app/graph/tools.py:17`），而 SDK 只认
真正的进程环境变量。所以必须用 `LangfuseSettings` 取到的值显式构造客户端完成注册：

```python
# chat_manager.py 顶部
def _build_langfuse_handler() -> Any:
    """按 LANGFUSE_* 配置构建一次 callback handler；未配置或未装 SDK 时返回 None。"""
    try:
        from langfuse import Langfuse
        from langfuse.langchain import CallbackHandler
    except ImportError:
        logger.warning("已配置 LANGFUSE_* 但未安装 langfuse，本次不启用追踪")
        return None

    settings = get_langfuse_settings()
    if not settings.enabled():
        return None

    try:
        # 构造即注册到进程级资源管理器；后续 CallbackHandler 按 public_key 复用同一客户端
        Langfuse(
            public_key=settings.public_key,
            secret_key=settings.secret_key,
            host=settings.base_url,
        )
        return CallbackHandler(public_key=settings.public_key)
    except Exception as exc:  # 观测是旁路，绝不能因为它让对话起不来
        logger.warning("Langfuse 初始化失败，本次不启用追踪：%s", exc)
        return None
```

handler 在**模型池构建时**取一次，随池重建自动读到新配的密钥，再作为构造参数发给每个
`ModelAgent`（`backend/app/chat/chat_manager.py:664`）：

```python
langfuse_handler = _build_langfuse_handler()
...
agents[pair] = ModelAgent(..., langfuse_handler=langfuse_handler)
```

最后在 `astream_events` 调用处按需加 `config`：

```python
astream_kwargs: dict[str, Any] = {"version": "v2", "context": {...}}
# getattr 兜底：测试会用 __new__ 绕过构造直接拼实例
if (handler := getattr(self, "langfuse_handler", None)) is not None:
    astream_kwargs["config"] = {"callbacks": [handler]}
async for ev in self.agent.astream_events({"messages": messages}, **astream_kwargs):
```

三个注意点：

- `CallbackHandler` 实例必须**复用于整个进程**，不要每次请求新建（会重复建连接与后台线程）；
  本项目在模型池构建时取一份，池重建时才重取。
- 不要依赖 `create_agent(...)` 里传 callback：`config` 在调用期合并更可靠，
  且能与 `request.override` 的模型切换共存。
- 若要按会话串联，可在 `astream_chat`（`backend/app/chat/service.py:44`）处传
  `session_id` / `user_id` 元数据，Langfuse UI 里就能按会话查看整条链路。

## 5. 网络打通（后端不在同一 compose 时）

若后端跑在宿主机的 8000 端口（`backend/start_all.sh` 的开发形态），直接用
`http://127.0.0.1:3100` 即可，无需额外网络。

若后端也容器化，把它接到 `langfuse_langfusenet` 上，用服务名
`http://langfuse-web:3000`；注意 OTLP 路径是 `/api/public/otel`。
跨 compose 时网络名带项目前缀（本项目 `name: langfuse` → `langfuse_langfusenet`）。

## 6. 资源、备份与常见故障

**内存预算**：web 1536m + worker 768m + clickhouse 1g + postgres 512m +
redis 256m + minio 512m ≈ 4.5G 峰值。2C4G 机器上会与业务争抢，
建议部署到独立机器，或把 `CLICKHOUSE_MEM_LIMIT` 降到 `700m` 并接受更慢的查询。

`langfuse-web` 的 `mem_limit` 默认 `1536m`、Node 堆上限 `768m`（由
`LANGFUSE_WEB_MEM_LIMIT` / `LANGFUSE_WEB_HEAP_MB` 覆盖）。堆上限必须显著小于
容器上限以留出堆外内存；反过来说，把 `mem_limit` 压回 `1g` 会因 Node 默认堆只有
约 560MB 而在启动阶段反复 `FATAL ERROR: Reached heap limit`。

**备份**：真正不可丢的是 `langfuse_postgres_data`（项目/密钥）与
`langfuse_clickhouse_data`（trace）。`docker compose down` 不会删卷，
但 `down -v` 会全丢。备份建议：

```bash
docker compose exec -T postgres pg_dump -U langfuse langfuse > backup-$(date +%F).sql
```

ClickHouse 数据量大，可接受丢失时只备份 Postgres；对象存储里的原始事件
（`langfuse_minio_data`）用于重建，不必每日备份。

**常见故障**：

- `web` 反复重启且日志是 `ECONNREFUSED clickhouse`：迁移没跑完，等 2 分钟再看；
  若一直失败，检查 `CLICKHOUSE_PASSWORD` 是否与 `clickhouse` 服务一致。
- 上传报 `S3 404`：`minio-init` 没成功。`docker compose logs minio-init`，
  并确认 `MINIO_ROOT_PASSWORD` 只含 URL 安全字符。
- 打开页面后静态资源 404：`NEXTAUTH_URL` 与实际访问地址不一致，改完
  `docker compose up -d langfuse-web` 重启。
- 后端能连 3100 但 UI 无 trace：先确认 `LANGFUSE_BASE_URL` 是后端**能访问**的地址；
  再在浏览器开发者工具看 `/api/public/otel` 是否返回 401（密钥错）。

