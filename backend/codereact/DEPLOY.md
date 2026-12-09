# CodeReAct Docker 部署文档

本目录存放 CodeReAct 沙箱及其配套 app/auth 服务的容器化部署文件。沙箱以独立容器运行，通过 MCP streamable HTTP 向主后端提供 `describe_dataset` / `run_code` / `get_artifact` 三个工具；主后端当 MCP 客户端连接，两者通过共享卷交换产物。

## 一、文件清单

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 沙箱镜像。安装 `.[codereact]`（含 pandas / pymysql / openpyxl / matplotlib），入口 `codereact-mcp`，以 `streamable-http` 监听 `0.0.0.0:8765/mcp` |
| `Dockerfile.app` | app 与 auth 共用的后端镜像。只装主依赖，不含 pandas/pymysql；精确复制源码，不把宿主机 `.env` 带进镜像 |
| `docker-compose.yml` | 三服务编排：`codereact`(8765)、`app`(8000)、`auth`(8001)，含共享产物卷、健康检查与安全加固 |
| `.env.docker.example` | compose 环境变量模板（token、目标库、业务库、JWT 密钥） |

构建上下文统一为 `../..`（即 `backend/`），所以所有命令都在本目录执行。

## 二、前置条件

1. Docker 20.10+ 且包含 Compose V2（`docker compose version` 可用）。
2. 两个 MySQL 库已就绪：
   - `wms`：CodeReAct 的目标库，只读账号，仅需 SELECT 权限。
   - `asksource_helper`：app/auth 业务库，需读写权限，且已执行过 Alembic 迁移。
3. 宿主机可达 MySQL：
   - Docker Desktop（macOS/Windows）：镜像内已内置 `host.docker.internal`，模板默认用此域名。
   - Linux：需在 `codereact` / `app` / `auth` 服务下补 `extra_hosts: ["host.docker.internal:host-gateway"]`，或把连接串里的主机换成宿主-IP/数据库容器服务名。
4. 目标库连接串优先用 `CODEREACT_DATABASE_URL`；沙箱配置只认环境变量与自身配置，不读 `app/.env`。

## 三、配置

```bash
cd /Users/jay/PycharmProjects/AskSource_Helper/backend/codereact
cp .env.docker.example .env.docker
```

编辑 `.env.docker`，至少改这四项：

| 变量 | 填写内容 | 约束 |
|---|---|---|
| `CODEREACT_TOKEN` | 一长串随机字符串 | 沙箱与 app 必须完全一致；沙箱侧留空会拒绝启动 |
| `CODEREACT_DATABASE_URL` | `mysql+pymysql://只读用户:密码@主机:3306/wms?charset=utf8mb4` | 账号对 `wms` 只读；密码会被自动登记进脱敏黑名单 |
| `APP_DATABASE_URL` | `mysql+aiomysql://用户:密码@主机:3306/asksource_helper?charset=utf8mb4` | 驱动必须是 `aiomysql` |
| `JWT_SECRET` | 另一串随机字符串 | auth 签发/校验令牌用 |

可选：`AUTH_DATABASE_URL` 单独指定 auth 库，留空则复用 `APP_DATABASE_URL`。

## 四、部署步骤

1. 初始化数据库结构（首次部署或迁移后执行）：

```bash
docker compose --env-file .env.docker run --rm app alembic upgrade head
```

2. 构建并启动全部服务：

```bash
docker compose --env-file .env.docker up -d --build
```

3. 观察启动日志，确认沙箱进入 streamable HTTP 模式：

```bash
docker compose --env-file .env.docker logs -f codereact
```

预期出现：`codereact MCP server 启动（streamable HTTP）：http://0.0.0.0:8765/mcp`。

## 五、验证

沙箱默认只在 `appnet` 内部网络暴露，未映射宿主机端口。容器内探活：

```bash
docker compose --env-file .env.docker exec codereact \
  python -c "import os,urllib.request; r=urllib.request.Request('http://127.0.0.1:8765/health', headers={'Authorization':'Bearer '+os.environ['CODEREACT_TOKEN']}); print(urllib.request.urlopen(r,timeout=3).read().decode())"
# 预期：{"ok":true}
```

未带 token 应返回 401：

```bash
docker compose --env-file .env.docker exec codereact \
  python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health',timeout=3)"
# 预期：HTTP Error 401
```

端到端验证：登录前端，发起一次会触发 `analyze_data` 的对话，观察 `codereact` 日志出现 `run_code` 调用记录，且 `app` 日志无 `codereact unavailable`。

如需从宿主机直接访问 MCP 端点（外部 MCP 客户端或本地调试），在 `docker-compose.yml` 的 `codereact` 服务下增加：

```yaml
    ports:
      - "8765:8765"
```

然后：

```bash
curl -H "Authorization: Bearer $CODEREACT_TOKEN" http://127.0.0.1:8765/health
# {"ok":true}
```

## 六、关键约束

- **token 一致**：`CODEREACT_TOKEN` 在沙箱与 app 两侧必须相同；沙箱侧未设置直接 `SystemExit`，app 侧未设置则不挂载 `analyze_data` 工具。
- **共享卷一致**：`CODEREACT_ARTIFACT_DIR` 两侧都指向 `/var/codereact`，由卷 `codereact-artifacts` 承载。产物下载端点按目录内 `.session` 文件校验会话归属，两侧挂载点不同会导致跨用户 404。
- **产物隔离**：`run_code` 每次新建子进程执行，产物按会话隔离；`get_artifact(include_history=True)` 才翻历史。
- **并发控制**：`CODEREACT_MCP_MAX_CONCURRENCY` 默认 4，每个 run 一份 pandas 内存，超出排队而非打满内存。
- **产物保留**：`CODEREACT_RETENTION_HOURS=24`、`CODEREACT_MAX_RUNS=100`，超龄/超额 run 目录在每次 `run_code` 时清理；需长期留存请自行拷走或改对象存储。
- **安全加固**：容器以 uid 10001 运行、只读根文件系统、`cap_drop ALL`、`no-new-privileges`、`/tmp` 用 512MB tmpfs、内存上限 4GB。沙箱本身是软沙箱，网络隔离与 cgroup 由部署侧负责。
- **无状态**：`streamable_http_app(..., stateless_http=True)`，不依赖上次请求状态，可横向扩容；会话标识走请求头 `X-CodeReAct-Session`。

## 七、运维

```bash
# 查看状态
docker compose --env-file .env.docker ps

# 只看沙箱日志
docker compose --env-file .env.docker logs -f codereact

# 重启单个服务
docker compose --env-file .env.docker restart codereact

# 停止并移除容器（保留产物卷）
docker compose --env-file .env.docker down

# 连产物卷一起删除（不可恢复）
docker compose --env-file .env.docker down -v
```

## 八、故障排查

| 现象 | 原因与处理 |
|---|---|
| 沙箱启动失败，日志含 `必须设置 CODEREACT_TOKEN` | `.env.docker` 未设置 token，或启动时漏了 `--env-file .env.docker` |
| app 日志 `codereact unavailable` | app 侧 token 与沙箱不一致，或沙箱未健康；核对两侧 `CODEREACT_TOKEN`，看 `docker compose ps` 健康状态 |
| `describe_dataset` 报目标库不可达 | 连接串主机/账号错误；宿主机 MySQL 在 Linux 上需 `extra_hosts`；确认账号有 SELECT 权限 |
| 产物下载 404 | 两侧 `CODEREACT_ARTIFACT_DIR` 挂的不是同一卷，或 `.session` 归属不匹配 |
| 图表中文乱码 | 沙箱镜像已装 `fonts-noto-cjk`；若仍乱码，检查 `MPLCONFIGDIR` 是否有写权限（指向共享产物目录） |
| 沙箱 OOM 被杀 | 并发 run 太多；调小 `CODEREACT_MCP_MAX_CONCURRENCY` 或调大 `mem_limit` |
