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
        env_file=str(_APP_ENV_FILE),  # 与 app/config.py 同款：相对本文件定位 app/.env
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

`backend/app/.env` 里加：

```ini
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=http://127.0.0.1:3100
```

### 4.3 注入 callback

关键一点：**不能指望 SDK 的 `get_client()` 自动读环境变量**。本项目没有 `load_dotenv`，
`backend/app/.env` 的键不会进 `os.environ`（见 `backend/app/graph/tools.py:17`），而 SDK 只认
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

## 7. 部署到服务器（生产形态）

本节把一个“只在开发者本机跑过”的 Langfuse 搬到一台有公网域名的服务器上，并让本机后端
开始往服务器发 trace。此前 1–6 节描述的是单机开发形态，第 7 节只做增量，不替换它们。

### 7.0 先看懂整体链路，再动手

一次对话产生的 trace 要经过下面几跳才落到服务器的磁盘上：

```
本机 backend (uvicorn :8000)
   │  1. HTTPS 请求 https://<域名>/api/public/otel，带 pk-lf-/sk-lf- 认证
   ▼
服务器 Nginx (:443，TLS 终结)
   │  2. 反向代理到 127.0.0.1:3100（必须关闭响应缓冲）
   ▼
服务器 langfuse-web 容器（容器内 :3000，宿主只绑 127.0.0.1:3100）
   │  3. 写入元数据与队列
   ├─ postgres    组织 / 用户 / API 密钥 / 会话
   ├─ clickhouse  每条 trace 与 observation 本体
   ├─ redis       摄取队列
   └─ minio       原始事件对象与媒体附件
```

对应的，本次部署要同时成立的只有四件事。任何一步没做，最终表现都是“后端报错”或
“UI 里看不到 trace”，但根因在它前面那一跳：

1. **服务器能跑起来**：目录到位、`.env` 口令齐全、端口不冲突、磁盘够。
2. **浏览器能打开**：域名解析到这台机，Nginx 提供 HTTPS，`NEXTAUTH_URL` 与它一致。
3. **本机能推送**：本机 `LANGFUSE_BASE_URL` 指向这个 HTTPS 地址，且密钥是服务器认可的。
4. **数据不会丢**：加密材料不反复改，Postgres 有备份。

开始前先在心里记下三个值，后面每条命令都会用到：

- `SERVER`：服务器地址，如 `root@1.2.3.4`（本文统一写成 `root@<server>`）。
- `LANG_HOST`：Langfuse 的域名，如 `langfuse.example.com`（本文统一写成 `langfuse.example.com`）。
- `MIGRATE`：要不要迁移本机历史数据，`yes` / `no`。**第一次部署建议 `no`**，见 7.4。

#### 关于 `langfuse.example.com`

这不是一个真实地址，只是**占位符**。`example.com` 是 RFC 2606 保留的示例域名，永远解析
不到任何机器——照抄它，`dig` 会返回空、certbot 会报域名不可达。

它出现在本文所有需要「Langfuse 对外地址」的地方，共三处，必须同时换成你自己的域名：

| 位置 | 变量 / 配置项 | 换成 |
|---|---|---|
| 7.3 服务器 `.env` | `NEXTAUTH_URL` | `https://<你的域名>` |
| 7.6 Nginx 配置 | `server_name` | `<你的域名>`（不带协议） |
| 7.8 本机 `backend/app/.env` | `LANGFUSE_BASE_URL` | `https://<你的域名>` |

域名从哪来：在任一域名商买一个（阿里云、腾讯云、Cloudflare 均可），在 DNS 里加一条
A 记录指向服务器公网 IP，等几分钟后 `dig +short <你的域名>` 返回该 IP 即可。

**没有域名、只有公网 IP？** 不要用 7.6 的 Nginx 方案，改用本节末尾的
「7.6-A 无域名方案：SSH 隧道」，`LANGFUSE_BASE_URL` 保持 `http://127.0.0.1:3100` 不变。

### 7.1 服务器前置检查（在服务器上执行）

```bash
ssh root@<server>
```

逐项检查，每项都给出了“期望输出”和“不满足时怎么处理”。这几项放在最前面，是因为
它们失败时的报错都藏在容器日志深处，事后排查代价大得多。

**① Docker 与 Compose 版本**

```bash
docker --version
docker compose version
```

期望：`Docker version 24.x` 以上、`Docker Compose version v2.x`。没有 Compose v2 时
`docker compose` 会提示命令不存在（旧写法是 `docker-compose`）。

处理：Debian/Ubuntu `apt install -y docker.io docker-compose-plugin`；CentOS 用官方脚本，
装完 `systemctl enable --now docker`。

**② 内存、磁盘、CPU**

```bash
free -h
df -h /var/lib/docker
nproc
```

期望：可用内存 ≥ 4G（有 swap 更稳），`/var/lib/docker` 可用 ≥ 20G，CPU ≥ 2 核。
第 6 节算过峰值约 4.5G，库里还有业务栈时容易在首次迁移阶段被 OOM kill。

处理：机器太小就先改 `.env`（7.3 里已经带这两项）：

```ini
LANGFUSE_WEB_MEM_LIMIT=1g      # 从 1536m 下调
CLICKHOUSE_MEM_LIMIT=700m      # 从 1g 下调
```

并接受首次迁移更慢、查询更慢。机器只有 2G 内存时建议换机，不要硬压。

**③ 端口占用**

```bash
ss -lntp | grep -E ':(80|443|3000|3100|3123|3190|9050) '
```

期望：`80/443` 由 Nginx 占用（还没装 Nginx 时为空），`3000` 可能已被 Attu 占用——这正是
编排里把宿主端口改成 `3100` 的原因（见第 1 节）。`3100/3123/3190/9050` 现在应该为空。

若 `3100` 已被占：改 `.env` 的 `LANGFUSE_WEB_PORT=3110`，同时把 7.6 的 `proxy_pass`
改成同一个端口，两处必须一致。

**④ 域名解析**

```bash
dig +short langfuse.example.com
```

期望：输出服务器的公网 IP。为空说明 A 记录还没生效，此时**不要继续**：后面 certbot
申请证书会以“域名不可达”失败。

**⑤ 出网能力**

```bash
curl -sI https://docker.langfuse.com | head -1
```

期望：`HTTP/2 200` 或 `HTTP/1.1 200`。拉镜像和申请证书都依赖出网；有的内网机器只放行
特定域名，需要提前开通。

### 7.2 上传编排目录（在本机执行）

只搬 `docker-compose.yml`、`.env.example`、`README.md` 三个文件。**不要带本机的 `.env`**：
里面是开发口令（`deploy/langfuse/.env` 被根 `.gitignore` 排除），服务器必须独立一份，
否则两台机器共用同一套密码，且服务器的域名配置也写不进去。

```bash
# 本机，在仓库根目录执行
rsync -av --exclude .env --exclude .git deploy/langfuse/ \
  root@<server>:/opt/langfuse/
```

若目标目录不存在，`rsync` 会自己创建末级目录，但父目录 `/opt` 需要先有：

```bash
ssh root@<server> 'mkdir -p /opt/langfuse'
```

传完立即校验，确认没有把 `.env` 带上去：

```bash
ssh root@<server> 'ls -la /opt/langfuse'
```

期望只看到 `docker-compose.yml`、`.env.example`、`README.md`（可能还有 `.` 与 `..`）。
**如果看到了 `.env`，删掉它**，否则 7.3 的 `cp` 会覆盖时提示已存在，容易踩到旧口令。

### 7.3 生成服务器专用的 `.env`（在服务器上执行）

**先确认你改的是哪个文件。** 仓库里有两个名字很像、内容完全不同的模板：

| 文件 | 用途 | 里面有没有 `SALT` 等 7 个口令 |
|---|---|---|
| `deploy/langfuse/.env.example` | **本节要用的**，Langfuse 自己的配置 | 有 |
| `backend/app/.env.example` | 业务后端（模型、数据库、搜索） | 没有，全是 `DEEPSEEK__BASE_URL` 之类 |
| `backend/auth/.env.example` | 鉴权微服务（`JWT_SECRET_KEY` 等） | 没有 |

在服务器上执行的所有命令，目录都是 `/opt/langfuse`（7.2 刚同步过去的那份），
**不要**改 `backend/app/.env`。路径不对时 `grep` 找不见那些键，就会出现“`.env.example` 里
没有这些变量”的错觉。

先确认模板确实在、且含 7 个待填口令：

```bash
cd /opt/langfuse
ls -l .env.example
grep -n 'CHANGE_ME' .env.example
```

期望看到 7 行、行号对应下表：

| 行号 | 变量 | 生成命令 |
|---|---|---|
| 34 | `SALT` | `openssl rand -base64 32` |
| 35 | `NEXTAUTH_SECRET` | `openssl rand -base64 32` |
| 36 | `ENCRYPTION_KEY` | `openssl rand -hex 32` |
| 40 | `POSTGRES_PASSWORD` | `openssl rand -base64 32` |
| 45 | `CLICKHOUSE_PASSWORD` | `openssl rand -base64 32` |
| 50 | `REDIS_AUTH` | `openssl rand -base64 32` |
| 55 | `MINIO_ROOT_PASSWORD` | `openssl rand -hex 32` |

行号只用于确认「这些键在这里」；下面用批处理直接原地替换，不靠手工核对行号。

**一条命令完成复制 + 生成 + 回填**（在服务器上，`/opt/langfuse` 下执行）：

```bash
cd /opt/langfuse
cp .env.example .env

# 7 个口令一次性生成并原地写回 .env，逐个替换对应的 CHANGE_ME 占位符
sed -i \
  -e "s|SALT=CHANGE_ME_base64_32|SALT=$(openssl rand -base64 32)|" \
  -e "s|NEXTAUTH_SECRET=CHANGE_ME_base64_32|NEXTAUTH_SECRET=$(openssl rand -base64 32)|" \
  -e "s|ENCRYPTION_KEY=CHANGE_ME_64_hex|ENCRYPTION_KEY=$(openssl rand -hex 32)|" \
  -e "s|POSTGRES_PASSWORD=CHANGE_ME_strong_pg_pw|POSTGRES_PASSWORD=$(openssl rand -base64 32)|" \
  -e "s|CLICKHOUSE_PASSWORD=CHANGE_ME_strong_ch_pw|CLICKHOUSE_PASSWORD=$(openssl rand -base64 32)|" \
  -e "s|REDIS_AUTH=CHANGE_ME_strong_redis_pw|REDIS_AUTH=$(openssl rand -base64 32)|" \
  -e "s|MINIO_ROOT_PASSWORD=CHANGE_ME_strong_minio_pw|MINIO_ROOT_PASSWORD=$(openssl rand -hex 32)|" \
  .env
```

两点必须遵守，否则会在启动阶段或上传阶段炸：

- `ENCRYPTION_KEY` 与 `MINIO_ROOT_PASSWORD` 用 `-hex`：前者 Langfuse 只收 64 位十六进制；
  后者会被拼进 `MC_HOST_lf` 的 URL（`docker-compose.yml:257`），base64 里的 `+ / =`
  会让 `minio-init` 建桶失败，表现为 S3 403/404。
- `sed` 用了 `|` 作分隔符，是因为 base64 里会出现 `/`；不要换回 `/`。

如果你更愿意手工逐条执行（例如想单独核对每个值），那就是执行 7 条 `openssl rand`，
把输出粘到上表对应行号：

```bash
openssl rand -base64 32   # → 34 行 SALT
openssl rand -base64 32   # → 35 行 NEXTAUTH_SECRET
openssl rand -hex 32      # → 36 行 ENCRYPTION_KEY
openssl rand -base64 32   # → 40 行 POSTGRES_PASSWORD
openssl rand -base64 32   # → 45 行 CLICKHOUSE_PASSWORD
openssl rand -base64 32   # → 50 行 REDIS_AUTH
openssl rand -hex 32      # → 55 行 MINIO_ROOT_PASSWORD
```

**再改两项地址配置**（这两项不是随机口令，按服务器实际形态写）：

```ini
NEXTAUTH_URL=https://langfuse.example.com   # 换成你的真实域名；结尾不要带斜杠
LANGFUSE_TRUSTED_PROXY_COUNT=1              # 前面有一层 Nginx 就必须是 1
```

- 走 7.6-A 的 SSH 隧道方案时，`NEXTAUTH_URL` 写 `http://127.0.0.1:3100`，
  `LANGFUSE_TRUSTED_PROXY_COUNT` 保持 `0`（没有 Nginx 这一跳）。
- `LANGFUSE_WEB_PORT` 保持 `3100`，除非 7.1 ③ 发现端口冲突。

**自检**（必须全部通过才继续）：

```bash
chmod 600 .env
grep -v '^\s*#' .env | grep -c CHANGE_ME    # 期望 0（一定要排除注释行）
grep -n 'CHANGE_ME' .env                    # 排查用：只剩 1 行注释是正常的
grep -E '^(SALT|ENCRYPTION_KEY|MINIO_ROOT_PASSWORD|NEXTAUTH_URL)=' .env
docker compose config --quiet   # 期望无输出；有输出说明还有必填项没设
```

- **不要直接用 `grep -c CHANGE_ME .env`**：模板第 3 行是注释
  `# 用法：cp .env.example .env → 逐个替换 CHANGE_ME → chmod 600 .env`，
  它本身含 `CHANGE_ME` 字样，所以填完全部口令后这条命令仍会输出 `1`。
  `grep -c` 数的是「含该串的行数」，不是「未填的占位符个数」。
- 正确判据是上面第一条（排除注释后为 0）。若非 0，用它打印的行号定位：
  `grep -n CHANGE_ME .env`，真占位符都长得像 `SALT=CHANGE_ME_base64_32`。
- `docker compose config --quiet` 报「在 .env 设置 xxx」：`docker-compose.yml` 里某个
  必填变量在 `.env` 是空的（`${VAR:?...}` 语法），补齐后重跑即可。
- 抽查那 4 行时**不要**把输出贴进聊天或提交，里面是真实口令。

### 7.4 启动前必须确定的三个选择

这三项决定了后面 7.5–7.9 里哪些步骤要做。**先定，再 `up`**：`SALT` / `ENCRYPTION_KEY`
一旦首次启动后写入数据库就不能再改，改了等于所有已存凭据作废。

**选择一：加密材料用新的还是沿用本机的**

#### 这三个值到底是干什么的

7.3 生成的口令里，有三个不是普通密码，而是**密钥材料**。它们不参与任何网络连接，
只用于加解密数据库里已经存下来的东西：

| 变量 | 管什么 | 换掉之后的后果 |
|---|---|---|
| `SALT` | 给 API key 等凭据做哈希时的盐值 | 已存在的 `pk-lf-…` / `sk-lf-…` 验不过，等同于全部失效 |
| `ENCRYPTION_KEY` | 加密数据库里的敏感字段（模型密钥、集成凭据等） | 已存密文解不开，UI 里那些配置变成乱码或报错 |
| `NEXTAUTH_SECRET` | 签发登录会话 cookie（NextAuth JWT） | 所有人被强制登出；登录后再改一次又会再踢一次 |

共同点只有一句：**它们只影响历史数据能不能读，不影响新数据能不能写**。所以
「用新值」的代价是「旧的项目/密钥/trace 全看不见」，而不是「服务起不来」。

#### 先回答一个问题，就知道走哪条

问自己：**服务器这台 Langfuse 里，你想不想要本机已经产生的那些数据？**

- 不想（只是想有个更稳的、长期运行的服务）→ 走**方案 A**，全新开始。
- 想要（本机 UI 里的项目、`pk/sk`、历史 trace 要能接着看）→ 走**方案 B**，沿用本机密钥。

两者对比如下：

| | 方案 A：全新（`MIGRATE=no`，推荐） | 方案 B：沿用（`MIGRATE=yes`） |
|---|---|---|
| 三个密钥 | 用 7.3 新生成的 | 必须与本机 `.env` **逐字节相同** |
| 服务器初始库 | 空的，首启自动建表 | 空表 + 随后导入本机 Postgres 备份 |
| 本机历史 trace | 留在本机，服务器看不到 | 想看到还要额外迁 ClickHouse（7.9-B） |
| API 密钥 | 复用旧那对（填 INIT）或 UI 里新建 | 复用旧那对，本机 `backend/app/.env` 不用改 |
| 停机 | 无 | 导入那几分钟要停写入 |
| 以后的风险 | 无历史包袱 | 三个密钥从此不能动 |

**你现在的情况**：7.3 已经在服务器生成过新值了。如果还没执行过 `docker compose up`
（没跑过数据库迁移），两种方案都还能选；**一旦 `up` 过，就只能走 A 了**（详见方案 B 末尾）。

#### 方案 A：全新开始（`MIGRATE=no`）

什么都不用做——7.3 生成的三个值就是最终值。只需要确认三件事：

```bash
# 1) 三个值都已填（不是 CHANGE_ME）
grep -E '^(SALT|NEXTAUTH_SECRET|ENCRYPTION_KEY)=' .env

# 2) 没有从本机拷过来的旧值（服务器上不该出现本机的任何密钥）
# 3) 服务器还没启动过（没有 Postgres 数据卷）
docker volume ls | grep langfuse_postgres_data
```

第 3 条**输出为空**才是干净的；有输出说明已经 `up` 过，此时 `.env` 里的值必须保持不变，
否则要按方案 B 末尾的「清库重来」处理。

后续按 7.5 启动即可。若要用本机那对 `pk/sk`，按选择二填 `LANGFUSE_INIT_*`。

#### 方案 B：沿用本机密钥（`MIGRATE=yes`）

前提：服务器**从未启动过**（没有数据卷）。如果已经启动过，见本节末尾。

第 1 步，在本机把三个密钥单独抽出来（只抽这三行，不要把整个 `.env` 传走）：

```bash
# 本机，仓库根目录
cd /Users/jay/PycharmProjects/AskSource_Helper
grep -E '^(SALT|NEXTAUTH_SECRET|ENCRYPTION_KEY)=' deploy/langfuse/.env > /tmp/lf-secrets.txt
cat /tmp/lf-secrets.txt     # 只是核对有 3 行，不要把内容发到任何聊天窗口
```

第 2 步，传到服务器：

```bash
scp /tmp/lf-secrets.txt root@<server>:/tmp/
```

第 3 步，在服务器把这三行覆盖进 `.env`（用脚本覆盖，避免手抄出错）：

```bash
cd /opt/langfuse
# 先用临时文件校验：必须正好 3 行，且每行都以 SALT=/NEXTAUTH_SECRET=/ENCRYPTION_KEY= 开头
grep -cE '^(SALT|NEXTAUTH_SECRET|ENCRYPTION_KEY)=' /tmp/lf-secrets.txt    # 期望 3

# 按变量名原位替换，Key 与值都来自本机那份文件
while IFS= read -r line; do
  key="${line%%=*}"
  sed -i "s|^${key}=.*|${line}|" .env
done < /tmp/lf-secrets.txt

rm /tmp/lf-secrets.txt
grep -E '^(SALT|NEXTAUTH_SECRET|ENCRYPTION_KEY)=' .env    # 与本机一致
```

第 4 步，**先别急着启动**：方案 B 通常还要导入本机 Postgres（否则服务器是空库，
沿用旧密钥也没有意义——没有旧数据可解）。顺序是：

1. 按 7.5 启动服务器，确认 `/api/public/health` 返回 200（此时库是空的，属正常）。
2. 按 7.9-A 导入本机 Postgres 备份。
3. 重启 `langfuse-web`，用本机原账号登录，确认项目和 `pk/sk` 还在。

验证成功的样子：登录后 UI 里能看到原来的组织/项目/API 密钥，`backend/app/.env` 里的
旧 `pk/sk` 继续能上报。**验证失败最常见的原因是三个值有一个抄错了一个字符**，
现象是 UI 能登录但凭据页打不开或报解密错误——回到第 3 步逐行比对。

#### 已经开始过了，才发现想改用本机的值？

唯一办法是清空服务器数据重来，**这会删掉服务器上一切**（如果上面已有 trace 就没了）：

```bash
cd /opt/langfuse
docker compose down -v          # -v 会删除所有 4 个数据卷，不可恢复
docker volume ls | grep langfuse   # 期望为空
# 然后回到方案 B 第 3 步，把三个值换成与本机一致的，再 docker compose up -d
```

这也是本文唯一推荐使用 `down -v` 的场景；平时回滚或升级都用不带 `-v` 的 `down`。

**选择二：API 密钥是否复用本机那一对**

本机后端当前用的是 `backend/app/.env` 的 `pk-lf-dd20…` / `sk-lf-25bf…`。有两个方案：

- 复用（本机 .env 不用改密钥）：在服务器 `.env` 里填整组 `LANGFUSE_INIT_*`，见下面。
- 不复用：空库首启，浏览器注册账号后在 UI 的 Project Settings → API Keys 里新建一对，
  再填回本机 `backend/app/.env`。多一步人工操作，但密钥能轮换。

复用用的 `LANGFUSE_INIT_*` 是**只在空库首次启动生效**的一次性初始化，库里有数据后会被
静默忽略（所以别指望用它轮换密钥）。填法：

```ini
LANGFUSE_INIT_ORG_ID=<uuid>              # python3 -c 'import uuid;print(uuid.uuid4())'
LANGFUSE_INIT_ORG_NAME=asksource
LANGFUSE_INIT_PROJECT_ID=<uuid>
LANGFUSE_INIT_PROJECT_NAME=asksource-helper
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-dd206e22-61e3-4b75-a8c4-8441bfec3c62
LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-25bf9ba7-d1c7-46a2-b6fd-38440e2744cd
LANGFUSE_INIT_USER_EMAIL=admin@example.com
LANGFUSE_INIT_USER_NAME=admin
LANGFUSE_INIT_USER_PASSWORD=<至少 8 位的强密码>
LANGFUSE_DISABLE_SIGNUP_ONBOARDING=true  # 模板里已是 true，保持即可
```

整组填满才生效（org、project、user 三段都要有）；只填一半时首启会静默跳过初始化。
`MIGRATE=yes` 时**不要填这一组**：组织与项目已经随 Postgres 数据一起过来了。

**选择三：历史数据是否迁移**

- `MIGRATE=no`：跳过 7.9，直接 7.5。
- `MIGRATE=yes`：先完成 7.5 让服务器跑起来，再约 5 分钟停机执行 7.9。

### 7.5 首次启动与验收（在服务器上执行）

```bash
cd /opt/langfuse
docker compose pull        # 首次会下载 7 个镜像，约 1–3 分钟，视带宽
docker compose up -d
```

`up` 之后不要立刻打开网页，按下面顺序观察。首次启动有明确的时间线：

- **0–30 秒**：`postgres`、`redis`、`minio`、`clickhouse` 依次进入 `healthy`，
  其余容器在等它们。
- **30 秒–2 分钟**：`langfuse-web` 跑 Postgres 与 ClickHouse 迁移。这段时间 `/health`
  可能返回 502 或连接被拒，**属于正常**，反复重启才需要查。
- **2 分钟后**：`/api/public/health` 返回 200。

逐步验收命令：

```bash
# 1) 容器状态
docker compose ps
```

期望看到 6 个服务 `Up`，其中 `lf_postgres`、`lf_clickhouse`、`lf_redis`、`lf_minio`
带 `(healthy)`；`lf_minio_init` 是 `Exited (0)`——它是一次性建桶容器，**退出即成功**。

```bash
# 2) 建桶是否成功
docker compose logs minio-init
```

期望最后一行含 `Bucket created successfully` 或类似建桶成功信息。失败见 7.5.1。

```bash
# 3) web 是否活过来
curl -fsS http://127.0.0.1:3100/api/public/health
echo $?        # 期望 0；非 0 说明还没起来或迁移失败
```

```bash
# 4) 迁移过程有没有错误（Ctrl+C 退出）
docker compose logs -f langfuse-web
```

期望：日志中出现 web 开始监听 3000、没有 `ECONNREFUSED`、没有 `FATAL ERROR: Reached heap limit`、
没有反复重启。

#### 7.5.1 首次启动常见故障对照

- **`bind: address already in use`**：宿主端口被占，改 `.env` 的 `LANGFUSE_WEB_PORT`
  并同步改 7.6 的 `proxy_pass`；`docker compose up -d` 前先 `docker compose down`。
- **`web` 反复重启，日志 `ECONNREFUSED clickhouse`**：迁移没跑完，等 2 分钟；
  仍失败则检查 `CLICKHOUSE_PASSWORD` 与 `clickhouse` 服务读的是同一个 `.env` 值。
- **`FATAL ERROR: Reached heap limit` 循环**：`LANGFUSE_WEB_MEM_LIMIT` 太小。
  按第 6 节，`1g` 会让 Node 默认堆只有约 560MB，改回 `1536m` 或同时下调其它服务。
- **`minio-init` 退出码非 0 / 日志报 URL 解析错误**：`MINIO_ROOT_PASSWORD` 用了 base64
  里的 `+ / =`。换成 `openssl rand -hex 32`，然后 `docker compose up -d --force-recreate minio-init`。
- **占位符自检非 0**：用 `grep -v '^\s*#' .env | grep -n CHANGE_ME` 定位；注意
  `grep -c CHANGE_ME .env` 输出 1 是正常的（第 3 行注释里就有这个词）。
  真占位符没填时 `up` 会直接报“在 .env 设置 xxx”。

### 7.6 Nginx + TLS（在服务器上执行）

目标：浏览器用 `https://<你的域名>` 打开 UI，而 Langfuse 自己仍然是回环绑定。

> 本节所有 `langfuse.example.com` 都是占位符（说明见 7.0），执行前替换成你真实域名。
> 没有域名时不要做本节，改用 7.6-A 的 SSH 隧道。

#### 7.6.0 「有域名但没有证书」怎么解决

**证书不需要买。** Let's Encrypt 免费签发，certbot 全自动申请、部署、续期，
90 天有效期由 systemd timer 自动续。你要做的只是让域名指向这台机、80 端口可访问。

三种证书来源，按推荐顺序：

| 来源 | 费用 | 前置条件 | 续期 |
|---|---|---|---|
| **Let's Encrypt（certbot）** | 免费 | 域名解析到本机 + 80 端口公网可达 | 自动（systemd timer） |
| 云厂商免费 DV 证书 | 免费 | 需上传证书文件到服务器 | 手动，每 1 年 |
| 付费 DV 证书 | 收费 | 同上 | 手动 |

下面按 Let's Encrypt 走。**在做本节之前，先确认两件事**，否则 certbot 一定失败：

```bash
# 1) 域名必须解析到本机公网 IP
dig +short <你的域名>          # 期望：本机的公网 IP，不是空、不是别的 IP

# 2) 80 端口从公网可达（HTTP-01 校验要用）
#    在本机执行，不是在服务器上
curl -m 5 -I http://<你的域名>   # 期望：能连上（哪怕返回 502 也算通了）
```

第 2 条如果你还没配 Nginx，会连不上——那就先做完下面的 Nginx 配置再来验，
顺序是：先配 Nginx（80 能应答）→ 再跑 certbot。

如果你**无法开放 80 端口**（比如云防火墙限制），certbot 的 HTTP-01 会失败，
改用 DNS-01（需要 DNS 服务商的 API 凭据）：`certbot --nginx -d <域名> --preferred-challenges dns`，
这条路配置更复杂，非必要不建议。

安装（Debian/Ubuntu 为例）：

```bash
apt install -y nginx certbot python3-certbot-nginx
systemctl enable --now nginx
```

写站点配置 `/etc/nginx/conf.d/langfuse.conf`：

```nginx
server {
    listen 80;
    server_name langfuse.example.com;   # ← 换成你的真实域名，不带 https://

    location / {
        proxy_pass http://127.0.0.1:3100;      # 与 LANGFUSE_WEB_PORT 一致
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;                    # trace/事件上传不能被 Nginx 缓冲
        proxy_read_timeout 300s;
        client_max_body_size 20m;               # 批量事件与媒体上传
    }
}
```

四行配置各有对应关系，不能省：

- `proxy_pass` 的端口 ↔ `.env` 的 `LANGFUSE_WEB_PORT`。
- `X-Forwarded-Proto` + `LANGFUSE_TRUSTED_PROXY_COUNT=1` ↔ 登录后的跳转与 cookie 安全属性；
  少了它，浏览器会被重定向回 `http`，出现“登录后立刻回登录页”。
- `proxy_buffering off` ↔ 大批量 OTLP 上传；开了缓冲会超时丢事件。
- `client_max_body_size` ↔ 媒体附件；默认 1m 会 413。

校验并生效：

```bash
nginx -t                 # 期望 syntax is ok / test is successful
systemctl reload nginx
```

此时先确认 HTTP 已通：

```bash
curl -I http://langfuse.example.com   # ← 换成你的真实域名
```

期望 `HTTP/1.1 200 OK`（或 307 重定向到登录页，也是正常的）。

申请证书，certbot 会自动改写上面这个 server 块为 443 并加 80→443 跳转：

```bash
certbot --nginx -d langfuse.example.com   # ← 换成你的真实域名
```

执行时它会交互式问两个问题（首次运行）：

- **邮箱**：填一个你能收信的地址，用于到期提醒与紧急通知。
- **同意服务条款（ToS）**：输入 `A` 同意（Let's Encrypt 要求）。

也可以全自动、无交互（适合脚本化，或你想跳过提问）：

```bash
certbot --nginx -d langfuse.example.com --agree-tos -m you@example.com -n
```

成功的样子：输出末尾出现

```
Congratulations! You have successfully enabled https://langfuse.example.com
```

并且 `/etc/nginx/conf.d/langfuse.conf` 被自动改写：多了 `listen 443 ssl;`、
`ssl_certificate` / `ssl_certificate_key` 两行，以及一个把 `http` 跳到 `https` 的 server 块。

证书文件落在（验证是否生成成功）：

```bash
ls -l /etc/letsencrypt/live/<你的域名>/
# 期望看到 fullchain.pem 与 privkey.pem 两个文件，且 privkey.pem 权限是 600
```

**certbot 报错对照**（这一段最常见，按报错对号入座）：

- **`DNS problem: NXDOMAIN looking up A for …`**：域名没有解析记录或还没生效。
  回 7.6.0 第 1 条，`dig` 必须能返回 IP；新加记录可能要等几分钟到 24 小时。
- **`Connection refused` / `Timeout during connect`**：80 端口从公网不可达。
  检查云厂商安全组（不只是 `ufw`！云控制台的入站规则也要放行 80）、`ufw status`、
  以及 Nginx 是否在 `listen 80`。这是 certbot 失败的第一大原因。
- **`unauthorized` 但域名能 ping 通**：检查 `server_name` 是否与 `-d` 完全一致，
  大小写、末尾斜杠、`www` 前缀都要一模一样。
- **`Too many failed authorizations`**：短时间内失败太多次被限流，等 1 小时后重试；
  调试期间可先用 `--dry-run`（见下）避免消耗配额。
- **`Another instance of Certbot is running`**：有残留进程，`ps aux | grep certbot` 后结束它。

先用 **staging 环境演练**一次是稳妥做法（不消耗正式配额，证书浏览器会显示不受信任，
但流程能完整跑通）：

```bash
certbot --nginx -d langfuse.example.com --staging
# 成功后删掉 staging 证书，再跑正式命令
certbot delete --cert-name langfuse.example.com
certbot --nginx -d langfuse.example.com
```

换域名的两点注意：

- `server_name` 不带协议，写 `langfuse.example.com` 而不是 `https://langfuse.example.com`。
- `certbot -d` 的值必须与 `server_name` **完全一致**，否则证书签下来但 Nginx 匹配不上。

校验 HTTPS：

```bash
curl -I https://langfuse.example.com
curl -fsS https://langfuse.example.com/api/public/health && echo OK
# 再从本机用 openssl 确认证书链有效（本机执行）
openssl s_client -connect <你的域名>:443 -servername <你的域名> </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -dates
```

（上面两行同样要换成真实域名。）

`openssl` 那条期望输出 `subject=CN = <你的域名>` 和两个日期，
`notAfter` 应在 90 天内且有效。如果 `verify return code` 不是 0，说明证书链有问题。

证书会自动续期，确认机制已装好：

```bash
systemctl list-timers | grep certbot     # 期望看到 certbot.timer 下一次执行时间
certbot renew --dry-run                  # 期望所有证书 "not yet due for renewal"，无错误
```

浏览器打开 `https://langfuse.example.com`：

- 填了 `LANGFUSE_INIT_*`：应直接进项目，用 INIT 里的邮箱/密码登录。
- 没填：出现注册页，第一个注册的账号是管理员。

**Nginx 排查**：

- **502 Bad Gateway**：Nginx 到了但 Langfuse 没在 3100，回 7.5 检查 `docker compose ps`。
- **静态资源 404 / 登录跳转循环**：`NEXTAUTH_URL` 与浏览器地址不一致，改 `.env` 后
  `docker compose up -d langfuse-web` 重启。
- **Nginx 自己也跑在容器里**：配置里的 `127.0.0.1` 指向 Nginx 容器自身，会 502。
  这种情况把 `proxy_pass` 换成宿主网关地址（Linux 上常用 `172.17.0.1:3100`），
  此时宿主端口也必须能被该地址访问。
- **证书续期**：certbot 安装时会自动加 cron / systemd timer，`certbot renew --dry-run`
  能通过就不必管；失败多半是 80 端口被防火墙关了。

#### 7.6.1 「服务器本机一切正常，外部 https 却连不上」怎么定位

这是最容易误判的一类故障：在服务器上 `nginx -t` 通过、`openssl s_client -connect
127.0.0.1:443` 也返回 `Verification: OK`，但浏览器或本机 `curl` 报
`SSL_ERROR_SYSCALL` / `EOF occurred in violation of protocol`。**这种情况下 TLS、证书、
Nginx 全都是好的，问题在网络层。**

按下面顺序隔离，三步就能定性：

```bash
# ① 服务器本机：TLS 是否正常（预期 TLSv1.3 + Verification: OK）
openssl s_client -connect 127.0.0.1:443 -servername <你的域名> -brief </dev/null

# ② 从外部：TCP 是否能连上（预期 succeeded，说明端口放行）
nc -zv -w 8 <你的域名> 443

# ③ 从外部：TLS 握手是否完成
curl -svI --max-time 12 https://<你的域名>
```

三种结果的判读：

| ① 本机 TLS | ② nc | ③ curl | 结论 |
|---|---|---|---|
| OK | succeeded | 成功 | 链路正常，问题在客户端本地（代理/证书信任） |
| OK | succeeded | ClientHello 后 EOF | **TCP 通了但 TLS 被掐**：端口放行但中间设备拦截 |
| OK | **失败** | 连不上 | **端口未放行**：云安全组 / ufw 缺规则 |
| 失败 | 任意 | 任意 | 服务器自身 TLS 有问题，查 `nginx -t` 与 `/var/log/nginx/error.log` |

**第 3 行（端口未放行）是最常见的情况，且极易漏判。** 两层防火墙必须都放行：

1. **云厂商安全组**（腾讯云轻量云在「防火墙」页、云服务器在「安全组」页）：
   入站规则加 `TCP:443`。这是默认最常缺的一条。
2. **系统防火墙**：`ufw allow 443/tcp` 或 `firewall-cmd --permanent --add-port=443/tcp
   && firewall-cmd --reload`。

只做第 2 层、没做第 1 层时，服务器本机一切正常（`ss` 显示 443 在监听、本机 `curl`
成功），但从外网就是连不上——因为数据包在到达机器前就被云防火墙丢了。

**为什么 80 能通、443 不通**：两者是独立规则。80 通常是模板默认放行的（用于 certbot
的 HTTP-01 校验），443 需要手工加。所以「域名能跳转到 https」不代表 443 已放行。

**另一个易混淆点：fake-ip 代理**。若本机 DNS 返回 `198.18.x.x`（运行 `scutil --dns`
可确认），说明 Clash/Surge 的 TUN 模式在接管流量。此时 `curl` 的 “Connected to …” 是
连上了本地代理，不代表连上了服务器；`nc` 同样可能被代理伪装成成功。判断时务必用
`dig @8.8.8.8 <域名>` 拿真实公网 IP，再用 `curl --resolve <域名>:443:<真实IP> --noproxy '*'`
绕过代理直连，否则会把代理的问题误诊成服务器问题。

### 7.6-A 无域名方案：SSH 隧道（只有公网 IP 时用）

没有域名就无法申请 TLS 证书，也就不能把 Langfuse 直接暴露到公网。此时**跳过 7.6 整套
Nginx + certbot**，改用 SSH 本地端口转发：本机把服务器的 3100 映射到自己的 3100，
后端看到的仍是 `http://127.0.0.1:3100`，与现在完全一样，配置文件不用动。

服务器侧只做一件事：**保持 compose 的 `127.0.0.1:3100` 绑定不变**，不要改成 `0.0.0.0`
（改成公网监听等于把整个 Langfuse 无认证暴露出去）。

本机侧建隧道（另开一个终端窗口，保持它一直运行）：

```bash
ssh -N -L 3100:127.0.0.1:3100 root@<server>
```

参数含义：`-N` 只转发不登录 shell；`-L 3100:127.0.0.1:3100` 表示「本机 3100 → 经服务器
→ 服务器的 127.0.0.1:3100」。

验证隧道通了：

```bash
curl -fsS http://127.0.0.1:3100/api/public/health && echo OK
```

失败对照：

- **`bind: Address already in use`**：本机 3100 还被本地 Langfuse 占着，
  先 `cd deploy/langfuse && docker compose down`，或换本机端口
  `ssh -N -L 3110:127.0.0.1:3100 root@<server>`（同时把本机 `LANGFUSE_BASE_URL`
  改成 `http://127.0.0.1:3110`）。
- **`Permission denied (publickey)`**：本机还没配免密登录，先 `ssh-copy-id root@<server>`。

此时本机 `backend/app/.env` **保持** `LANGFUSE_BASE_URL="http://127.0.0.1:3100"` 不动，
7.8 的改动跳过。后续 7.9/7.11 照常。

代价与补偿：

- 浏览器看 UI 也要隧道在跑，地址仍是 `http://127.0.0.1:3100`。
- 隧道断了后端会静默丢 trace（观测是旁路，不影响对话），恢复后从下一句继续。
- 想长期免手工，可以把这条 `ssh` 写进 `launchd`（macOS）或 `autossh` 守护，
  但注意它依赖你本机在线；服务器重启后隧道会自动重连。

### 7.6-B 不用 TLS 的三种形态：先选一个，代价各不相同

「不用 TLS」不是一个选项，而是三个完全不同的部署形态。先看清楚自己在选哪个，
再往下做——最容易出事的是第 3 种，它等于把 Langfuse 连同数据库管理端口裸露在公网。

| 形态 | 数据怎么走 | 是否需要域名 | 是否暴露公网 | 适用 |
|---|---|---|---|---|
| **B1 SSH 隧道** | 加密的 SSH 通道 | 不需要 | 不暴露 | 个人开发机、临时调试 |
| **B2 IP + 明文 HTTP** | 明文 HTTP | 不需要 | 3100 直接对公网 | 内网/可信网络，**不要用于生产** |
| **B3 纯内网 + 明文** | 明文 HTTP | 不需要 | 不暴露（只在内网） | 同一 VPC 内的后端到 Langfuse |

三者的共同点：都不申请证书、都不做 TLS，`LANGFUSE_BASE_URL` 都以 `http://` 开头。

#### B1：SSH 隧道（推荐，即 7.6-A）

就是上一节，不需要域名、不暴露公网，且**仍然是加密传输**（SSH 本身负责加密）。
对「只有一台服务器、没有域名」的个人项目，这是最省事也最安全的做法，
继续用上面 7.6-A 的步骤即可，本节不用再看。

#### B2：服务器 IP + 明文 HTTP（有风险）

做法：把 compose 的端口绑定从 `127.0.0.1:` 改成 `0.0.0.0:`，本机
`LANGFUSE_BASE_URL=http://<服务器IP>:3100`，`NEXTAUTH_URL=http://<服务器IP>:3100`。

必须同时接受下面所有后果，**否则不要用**：

- **API 密钥与 trace 明文过网**：中间任何一跳（运营商、机房、云厂商、公司出口）都能
  抓取 `sk-lf-…`，拿到后可以读你项目的全部 trace。密钥一旦泄露需要轮换。
- **登录 Cookie 可被窃取**：没有 TLS 时 NextAuth 的 cookie 走明文，可被中间人截获。
- **必须自己加认证边界**：3100 暴露后，Langfuse 自身的账号体系就是唯一防线；
  不要开 `LANGFUSE_DISABLE_SIGNUP_ONBOARDING=false`，否则谁都能注册。
- **端口暴露检查要更严**：7.7 那条「`ss -lntp` 不能出现 `0.0.0.0`」不再适用，
  但要改为确认**只有 3100 是 `0.0.0.0`**，3123（ClickHouse）、3190（MinIO）必须仍是
  `127.0.0.1`，否则等于把 trace 数据库直接开放。

若只是 IP 直连又不想明文，还有个折中：用自签证书 + `curl -k`。
但 Python SDK（`Langfuse(host=...)`）默认会校验证书，自签会导致上报失败，
需要额外配置 `verify=False`，而当前 `_build_langfuse_handler()`（`backend/app/chat/chat_manager.py:264`）
没有透出这个参数——所以**自签证书这条基本不可用**，别在这上面花时间。

#### B3：纯内网明文（后端容器化时最常用）

如果后端也跑在 Docker 里、和 Langfuse 在同一台机或同一 VPC，那根本不需要 TLS：
直接走容器网络，`LANGFUSE_BASE_URL=http://langfuse-web:3000`（服务名 + 容器端口 3000，
不是宿主 3100）。这属于第 5 节「网络打通」的情况，安全性由网络边界保证，
数据不出网卡外部，明文也无所谓。

判断标准很简单：**两个容器之间是否只经过可信网络**。是 → 用 B3，不要域名也不要证书。

#### 一句话决策

- 有域名 → 做 7.6 的 Nginx + TLS（最正规）。
- 没域名、只有本机要连 → B1（7.6-A）。
- 后端容器与 Langfuse 同机/同 VPC → B3。
- 没域名、又要公网任何人访问 → 只能 B2，但接受上面列出的全部风险。

### 7.7 防火墙与端口暴露核对（在服务器上执行）

```bash
# 放行公网端口（ufw 为例；firewalld 用 firewall-cmd --permanent --add-service=http/https）
ufw allow 80/tcp
ufw allow 443/tcp
ufw status
```

**走 7.6-A 的 SSH 隧道方案时，80/443 都不需要对外开**：只需在 7.1 ③ 放的 SSH 端口
（默认 22）打通即可，其余保持关闭。`ufw` 就只保留 `22/tcp`。

**走 7.6-B2（IP + 明文 HTTP）时**，只需放行 `3100/tcp`，**不要**放行
`3123`（ClickHouse HTTP）、`3190`（MinIO）、`9050`、`3130`。把数据库管理端口开出去
比不开 TLS 更危险——前者泄露的是 trace 原始数据与对象存储。

核对哪些端口在公网监听：

```bash
ss -lntp | grep -E ':(3100|3123|3190|9050|3130) '
```

期望（按你选的形态分两种）：

- **7.6 TLS / 7.6-A 隧道 / 7.6-B3 内网**：每一行都是 `127.0.0.1:` 开头，
  **不能出现 `0.0.0.0:` 或 `[::]:`**。出现说明有人把 compose 绑定改掉了，
  回 `docker-compose.yml:101` 等处改回 `127.0.0.1:` 前缀。
- **7.6-B2 IP 明文**：只允许 `3100` 是 `0.0.0.0:3100`，其余四行必须仍是 `127.0.0.1:`。
  若 `3123` / `3190` 也在 `0.0.0.0`，等于把 trace 存储和对象存储开放到公网，立刻改回。

再从**另一台机器**（不是服务器本身）验证外网打不开：

```bash
curl -m 5 http://<服务器公网IP>:3100/api/public/health
```

期望超时或连接被拒。能 200 就是端口泄露，必须回到上面修正。

TCP 打不通不代表 UDP 或其他端口也没问题，最后再看一眼全部对外监听：

```bash
ss -lntu | grep -v '127.0.0.1' | grep -v '::1'
```

期望只剩 `22`（和上面放行的 `80/443`）。陌生端口要逐个确认是不是业务服务。

### 7.8 本机后端切换到服务器（在本机执行）

> 走 7.6-A 隧道方案时**本节基本不用做**：`LANGFUSE_BASE_URL` 已是
> `http://127.0.0.1:3100`，只需保留隧道在跑，跳过第 1 步，直接看第 2 步的重启。
> 下面的域名写法只适用于 7.6 的 Nginx 方案。

1. 把 `backend/app/.env` 的 `LANGFUSE_BASE_URL` 换成**你自己的域名**
   （本文替换前的占位写法是 `https://langfuse.example.com`）：

```ini
LANGFUSE_BASE_URL=https://lf.yourcompany.com
```

换之前先确认这个域名已解析到服务器、已能 `curl -fsS https://lf.yourcompany.com/api/public/health`
返回 200（见 7.6）。三项必查：

- 协议必须是 `https`（走 7.6 的证书），写成 `http` 会导致 401 或跳转异常。
- 结尾不要带 `/`，SDK 自己会拼 `/api/public/otel`。
- 域名不能是 `langfuse.example.com`，那是占位符，永远连不上。

`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 只有走“不复用密钥”方案时才需要换成新的。

2. **完整重启后端**。`backend/start_all.sh` 默认开热重载（`RELOAD=1`），但 uvicorn 的
   reload 只监听源码变化，**不会重新读 `.env`**，而 `LangfuseSettings` 还有 `lru_cache`。
   所以结论是：`Ctrl+C` 停掉后重新执行。

```bash
cd backend
./start_all.sh
```

3. 分三层验证，哪层失败就回对应的节：

```bash
# 层 1：本机到服务器的网络与证书
curl -fsS https://lf.yourcompany.com/api/public/health && echo OK
# 走 7.6-A 隧道时改用：curl -fsS http://127.0.0.1:3100/api/public/health && echo OK

# 层 2：后端启动日志里不应出现 Langfuse 初始化失败告警
#        期望没有 "Langfuse 初始化失败" 与 "已配置 LANGFUSE_* 但未安装 langfuse"

# 层 3：业务验证——在本机发一句对话，然后到 UI 的 Traces 页刷新
#        期望出现 name=chat 的 trace；若按会话串联，还能按 session id 过滤
```

3 层全过就完成了。失败对照：

- **层 1 超时**：本机出网/DNS 或服务器 443 没开；回 7.1 ④ 与 7.7。
- **层 1 证书报错 `SSL: certificate verify failed`**：域名与证书不匹配，回 7.6 重签。
- **层 1 报 `Could not resolve host`**：域名没写对或 A 记录未生效，回 7.0 的域名说明。
- **层 1 返回 401**：`pk/sk` 与服务器不一致；回 7.4 选择二。
- **层 2 有初始化失败**：日志会带原因（多半是 host 不可达或密钥格式错）。
- **层 3 UI 没有 trace**：先查 `docker compose logs langfuse-worker` 是否在跑，
  再确认 `LANGFUSE_BASE_URL` 是后端能访问的地址（容器里跑后端时不能写 127.0.0.1）。

4. 确认服务器收数后，停掉本机那套 Langfuse，省下约 4.5G 内存。**用 `down` 不用
   `down -v`**——`down` 保留卷，随时可回滚：

```bash
cd deploy/langfuse && docker compose down
```

### 7.9 历史数据迁移（可选，`MIGRATE=yes` 才做）

先明确哪些数据在哪：

- `langfuse_postgres_data`：组织/用户/API 密钥/会话。**体积小，必须迁**。
- `langfuse_clickhouse_data`：trace 与 observation 本体。大，可迁可不迁。
- `langfuse_minio_data`：原始事件对象与媒体。trace 展示不依赖它，通常不迁。

**A. 只迁元数据（推荐，停机约 1 分钟）**

```bash
# 本机：停写入，导出
cd deploy/langfuse
docker compose stop langfuse-web langfuse-worker
docker compose exec -T postgres pg_dump -U langfuse langfuse > /tmp/lf-$(date +%F).sql
ls -lh /tmp/lf-*.sql          # 期望非 0 字节，通常几百 KB
scp /tmp/lf-*.sql root@<server>:/tmp/
```

```bash
# 服务器：目标库必须是空的（还没跑过 7.5 的 INIT，或已清库），否则主键冲突
cd /opt/langfuse
docker compose stop langfuse-web langfuse-worker
docker compose exec -T postgres psql -U langfuse langfuse < /tmp/lf-$(date +%F).sql
docker compose start langfuse-web langfuse-worker
```

校验：UI 里应能看到原来的组织与项目，浏览器用原账号密码能登录（前提是 7.4 选择一里
加密材料与本机一致）。本机栈可保留一段时间再 `docker compose down`。

**B. 迁 ClickHouse trace（体积大，版本必须一致）**

两侧 `CLICKHOUSE_VERSION` 必须完全相同，先核对：
`grep CLICKHOUSE_VERSION deploy/langfuse/.env`（本机）与服务器 `.env` 的同名项。

用停栈搬卷最稳：

```bash
# 本机：停栈（不删卷）
cd deploy/langfuse && docker compose down
```

```bash
# 服务器：先让卷存在，再接收数据
cd /opt/langfuse
docker compose create
# 本机执行 rsync：卷名带 compose 项目前缀（name: langfuse）
rsync -a --delete \
  /var/lib/docker/volumes/langfuse_langfuse_clickhouse_data/_data/ \
  root@<server>:/var/lib/docker/volumes/langfuse_langfuse_clickhouse_data/_data/
```

复制完必须改属主，compose 里 ClickHouse 以 `101:101` 运行（`docker-compose.yml:171`）：

```bash
ssh root@<server> 'chown -R 101:101 /var/lib/docker/volumes/langfuse_langfuse_clickhouse_data/_data'
```

然后服务器 `docker compose up -d`，等健康后打开 UI 看旧时间段的 Traces。

**C. MinIO 媒体对象（可选）**

只影响历史 trace 里的图片/附件能否预览，不迁也不影响 trace 列表。可用 `mc mirror`
把本机 `langfuse` 桶同步到服务器同名桶，运维成本高，一般跳过。

### 7.10 回滚到本机 Langfuse

任何一步不理想都可以回退，服务器数据不受影响：

```bash
# 本机
cd deploy/langfuse && docker compose up -d     # 卷还在，直接起来
# backend/app/.env 改回
LANGFUSE_BASE_URL=http://127.0.0.1:3100
# 重启后端
cd backend && ./start_all.sh
```

服务器侧只需 `docker compose stop`（**切勿 `down -v`**），不占资源且随时再切回去。

### 7.11 服务器日常运维

**备份**（放在服务器之外，别和 Docker 卷同盘）：

```bash
mkdir -p /backup
docker compose exec -T postgres pg_dump -U langfuse langfuse \
  | gzip > /backup/lf-$(date +%F).sql.gz
```

用 `crontab -e` 加一行每日 03:00：

```cron
0 3 * * * cd /opt/langfuse && docker compose exec -T postgres pg_dump -U langfuse langfuse | gzip > /backup/lf-$(date +\%F).sql.gz
```

ClickHouse 体积大，可接受丢失时只备份 Postgres。

**升级**：

```bash
docker compose exec -T postgres pg_dump -U langfuse langfuse > /backup/pre-upgrade.sql
# 改 .env 的 LANGFUSE_IMAGE_TAG（web/worker 同步）
docker compose pull && docker compose up -d
docker compose logs -f langfuse-web     # 迁移随启动自动跑
```

**磁盘**：

```bash
docker system df                # 看镜像/卷/构建缓存占比
docker compose logs --tail=100 langfuse-worker
```

增长主要来自 ClickHouse（trace）与 MinIO（事件对象）。保留策略可在 UI 里按项目设置。

**永远不要做的事**：已上线的实例上改 `SALT` / `ENCRYPTION_KEY` / `NEXTAUTH_SECRET`；
用 `docker compose down -v`；把 3100/3123/3190 改成 `0.0.0.0`。

### 7.12 验收清单

按顺序勾，全部通过才算部署完成：

- [ ] 服务器 `docker compose ps` 六个服务 Up，`lf_minio_init` 为 `Exited (0)`
- [ ] `curl http://127.0.0.1:3100/api/public/health` 返回 200
- [ ] 三处地址一致：服务器 `.env` 的 `NEXTAUTH_URL`、Nginx 的 `server_name`、本机的 `LANGFUSE_BASE_URL`（隧道方案则是本机 `127.0.0.1:3100`）
- [ ] 所有 `langfuse.example.com` 已替换为真实域名（隧道方案不适用此项）
- [ ] 浏览器打开能进入 UI 并登录
- [ ] `ss -lntp` 里 3100/3123/3190/9050 全为 `127.0.0.1`
- [ ] 本机 `curl -fsS https://<域名>/api/public/health` 返回 OK（隧道方案改用 `http://127.0.0.1:3100`）
- [ ] 本机发一句对话后，UI 的 Traces 出现 `chat` trace
- [ ] 本机旧 Langfuse 已 `down`（卷保留）
- [ ] 服务器 Postgres 已有一次成功备份











