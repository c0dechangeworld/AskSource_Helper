# CodeReAct 沙箱 Docker 部署（只部署沙箱）

本目录只负责 `codereact` 沙箱容器。app / auth / 前端在宿主机运行（或另行部署），通过映射端口和共享产物目录与沙箱对接：沙箱以 MCP streamable HTTP 提供 `describe_dataset` / `run_code` / `get_artifact`，宿主 app 当 MCP 客户端连 `http://127.0.0.1:8765/mcp`。

## 一、文件清单

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 沙箱镜像。安装 `.[codereact]`（pandas / pymysql / openpyxl / matplotlib），入口 `codereact-mcp`，监听 `0.0.0.0:8765/mcp` |
| `docker-compose.yml` | 单服务编排：端口映射、产物目录挂载、健康检查与安全加固 |
| `.env.docker.example` | 环境变量模板（目标库、端口、产物目录、运行用户） |

构建上下文是 `../..`（即 `backend/`），所有命令都在本目录 `backend/codereact/deploy/` 执行。

## 二、前置条件

1. Docker 20.10+ 且包含 Compose V2（`docker compose version` 可用）。
2. 目标库 `wms` 已就绪，只读账号、仅需 SELECT 权限。
3. 宿主机可达 MySQL：
   - Docker Desktop（macOS/Windows）：内置 `host.docker.internal`，模板默认用它。
   - Linux：给 `codereact` 服务补 `extra_hosts: ["host.docker.internal:host-gateway"]`，或把连接串主机换成宿主机 IP。
4. 产物与日志目录存在且可写：

```bash
mkdir -p backend/var/codereact backend/var/logs/codereact
# Linux 还要保证属主与 CODEREACT_RUN_UID/GID 一致
```

## 三、配置

```bash
cd backend/codereact/deploy
cp .env.docker.example .env.docker
```

| 变量 | 默认 | 说明 |
|---|---|---|
| `CODEREACT_DATABASE_URL` | 无（必填） | 只读目标库连接串；密码会被自动登记进脱敏黑名单 |
| `CODEREACT_HOST_BIND` | `127.0.0.1` | 宿主机监听地址；只在需要外部客户端直连时才改 `0.0.0.0` |
| `CODEREACT_HOST_PORT` | `8765` | 宿主机端口 |
| `CODEREACT_ARTIFACT_HOST_DIR` | `../../var/codereact` | 与宿主 app 共享的产物目录（相对 compose 文件） |
| `CODEREACT_LOG_HOST_DIR` | `../../var/logs/codereact` | 日志落盘目录；容器输出重定向到其下 `server.log` |
| `CODEREACT_RUN_UID` / `CODEREACT_RUN_GID` | `10001` | 容器运行用户；**Linux 必须改成 `id -u` / `id -g`**，否则写不进产物目录 |

沙箱不鉴权（`CODEREACT_MCP_AUTH=off`），访问边界就是 `CODEREACT_HOST_BIND:CODEREACT_HOST_PORT`。

## 四、启动

```bash
docker compose --env-file .env.docker up -d --build
tail -f backend/var/logs/codereact/server.log
```

预期日志：`codereact MCP server 启动（streamable HTTP）：http://0.0.0.0:8765/mcp`。

日志走文件后 `docker compose logs` 是空的，排查一律看 `server.log`。

## 五、验证

```bash
curl -s http://127.0.0.1:8765/health
# 预期：{"ok":true}

# 确认容器能写共享产物目录
docker compose --env-file .env.docker exec codereact \
  python -c "from pathlib import Path; p=Path('/var/codereact/.probe'); p.write_text('ok'); print(p.read_text()); p.unlink()"
# 预期：ok
```

`/health` 与 `/mcp` 都不校验 `Authorization`；端口可达即可调用，所以不要把监听地址暴露到公网。

## 六、与宿主 app 对接

app 在宿主机运行时，`backend/app/.env` 只需保持默认：

```dotenv
CODEREACT_MCP_URL=http://127.0.0.1:8765/mcp
# 留空 = 不发 Authorization；产物目录留空 = <backend>/var/codereact，与容器挂载点一致
CODEREACT_TOKEN=
CODEREACT_ARTIFACT_DIR=
```

app 启动后会在日志里挂载 `analyze_data` 等工具；发起一次数据分析对话，`codereact` 日志应出现 `run_code`，`app` 日志不应出现 `codereact unavailable`。

## 七、关键约束

- **无鉴权、只靠端口**：`CODEREACT_MCP_AUTH=off`；访问边界只有映射端口。不要改 `0.0.0.0` 后直接暴露公网，必须由防火墙/安全组限制来源。
- **产物目录一致**：容器 `/var/codereact` 绑定到宿主 `backend/var/codereact`，与 app 默认值相同；两边不一致会导致产物下载 404。
- **运行用户**：容器以 `CODEREACT_RUN_UID:GID` 运行，必须对产物目录有写权限；Linux 上不改就是 uid 10001，通常写不进去。
- **并发控制**：`CODEREACT_MCP_MAX_CONCURRENCY` 默认 4，每个 run 一份 pandas 内存，超出排队。
- **产物保留**：`CODEREACT_RETENTION_HOURS=24`、`CODEREACT_MAX_RUNS=100`，超龄/超额目录在每次 `run_code` 时清理。
- **安全加固**：只读根文件系统、`cap_drop ALL`、`no-new-privileges`、`/tmp` 512MB tmpfs、内存上限 4GB。沙箱是软沙箱，网络隔离与 cgroup 由部署侧负责。
- **日志落宿主**：容器输出重定向到 `${CODEREACT_LOG_HOST_DIR}/server.log`（追加写，不轮转）；文件随运行增长，需要时自行 `logrotate` 或定时清理。`docker compose logs` 不再有内容。
- **无状态**：`stateless_http=True`，会话标识走 `X-CodeReAct-Session` 头，可横向扩容。

## 八、运维

```bash
docker compose --env-file .env.docker ps
tail -f backend/var/logs/codereact/server.log
docker compose --env-file .env.docker restart codereact
docker compose --env-file .env.docker down          # 保留产物与日志目录（宿主机目录本就不受影响）
```

## 九、故障排查

| 现象 | 原因与处理 |
|---|---|
| 宿主机 `curl 127.0.0.1:8765/health` 连不上 | 端口没映射或 `CODEREACT_HOST_BIND` 绑到了别处；`docker compose ps` 看端口列，`lsof -nP -iTCP:8765` 查占用 |
| 日志报 `Permission denied: /var/codereact` | 容器 uid 与宿主机目录属主不匹配；Linux 把 `CODEREACT_RUN_UID/GID` 改成 `id -u`/`id -g` |
| app 日志 `codereact unavailable` | 沙箱未健康或 `CODEREACT_MCP_URL` 不通；先 `curl /health`，再查 `CODEREACT_TOKEN` 是否为空 |
| `describe_dataset` 报目标库不可达 | 连接串主机/账号错误；Linux 需 `extra_hosts`；确认账号有 SELECT 权限 |
| 产物下载 404 | 容器挂载目录与 app 的 `CODEREACT_ARTIFACT_DIR` 不一致，或 `.session` 归属不匹配 |
| 图表中文乱码 | 镜像已装 `fonts-noto-cjk`；若仍乱码，检查产物目录写权限（`MPLCONFIGDIR` 指向其下 `.mplconfig`） |
| 日志文件不存在或为空 | 挂载目录没建或容器用户无写权限；`mkdir -p backend/var/logs/codereact`，Linux 把 `CODEREACT_RUN_UID/GID` 改成 `id -u`/`id -g` |
| `docker compose logs` 为空 | 正常，输出已重定向到 `server.log`，看宿主文件 |
| 沙箱 OOM 被杀 | 调小 `CODEREACT_MCP_MAX_CONCURRENCY` 或调大 `mem_limit` |
