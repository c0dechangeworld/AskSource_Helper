"""MCP server：stdio 给外部客户端，streamable HTTP 给容器部署的 app 主进程。

为什么是粗粒度（3 个）而不是把每条 SQL 包成一个工具：
- 细粒度映射等于把 texttosql 搬到另一个进程，只多一次 IPC，零收益；
- 代码执行的价值在于「一次调用里做多步」，工具边界应该按「一类任务」切，
  而不是按「一次查询」切；
- 工具少，模型的工具选择错误率也低。

三个工具的分工：
- describe_dataset  按表名核对实时字段、行数、样例行（表定位交给主 agent 的混合检索）
- run_code          写代码取数 + 计算，返回结论、结构化结果与产物
- get_artifact      按文件名取回产物（xlsx / png / csv）

两种传输：
- stdio（默认）：外部 MCP 客户端用 `codereact-mcp` 直接拉起，stdin/stdout 即传输层；
- streamable HTTP（CODEREACT_MCP_TRANSPORT=streamable-http）：沙箱容器暴露 /mcp，
  app 主进程当 MCP 客户端按 URL 连；默认校验 Bearer token，容器部署可设
  CODEREACT_MCP_AUTH=off 关闭鉴权，只靠映射端口限制访问。
  stdout 在 stdio 下是 JSON-RPC 帧，本模块禁止 print；日志一律写 stderr。

工具返回 CallToolResult：content 是给模型看的渲染文本（外部客户端行为不变），
structured_content 是原始 RunResult —— app 侧 codeagent 的信封直接取它，不解析文本。

会话隔离走传输层（HTTP 头 X-CodeReAct-Session），不占工具参数：一个容器进程同时服务
多个会话时产物视图必须按会话隔离，而这个标识对模型是噪音。stdio 客户端没有该头，
沿用「本进程 = 一个会话」的语义。

工具上的 meta（`codereact/kind`）是给客户端做策略用的：run / describe / artifact。
客户端据此决定挂哪些工具、哪些结果要记进运行事实，而不是把工具名写死在 app 里。
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
import threading
from contextvars import ContextVar
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from . import service

logger = logging.getLogger("codereact")
if not logger.handlers:
    # stdio 传输下 stdout 只能有 JSON-RPC 帧，日志必须走 stderr
    logger.addHandler(logging.StreamHandler(sys.stderr))
    # 不要再冒泡到 root：装了别的 handler 时会重复打印
    logger.propagate = False

mcp = MCPServer("codereact")

# 当前请求的会话标识：HTTP 传输从请求头取，stdio 恒为空（= 进程级单会话）。
# 用 ContextVar 而不是工具参数：它是传输上下文，不该出现在模型可见的 schema 里。
SESSION_HEADER = "x-codereact-session"
_SESSION_ID: ContextVar[str] = ContextVar("codereact_session_id", default="")

# 进程启动时登记一次数据库密码：之后所有回传文本与结构化结果都会把它打成 ***。
# 放在入口而不是 service 模块级，是为了让 service 保持纯函数（import 不读 .env）。
service.register_db_secret()


def _max_concurrency() -> int:
    try:
        return max(1, int(os.getenv("CODEREACT_MCP_MAX_CONCURRENCY", "4") or 4))
    except ValueError:
        return 4


# run 会起子进程，并发上限必须比「来多少请求起多少进程」更保守（一个词 = 一份 pandas 内存）。
# 懒创建：main() 会先 load_env()，模块 import 时还读不到 codereact/.env 里的值。
_RUN_SLOTS: threading.BoundedSemaphore | None = None
_RUN_SLOTS_LOCK = threading.Lock()


def _run_slots() -> threading.BoundedSemaphore:
    global _RUN_SLOTS

    if _RUN_SLOTS is None:
        with _RUN_SLOTS_LOCK:
            if _RUN_SLOTS is None:
                _RUN_SLOTS = threading.BoundedSemaphore(_max_concurrency())
    return _RUN_SLOTS


def _payload(rendered: str, result: Any) -> CallToolResult:
    """把「给模型看的文本」与「给信封的原始结果」装进同一个 MCP 结果。"""
    return CallToolResult(
        content=[TextContent(type="text", text=rendered)],
        structured_content=result if isinstance(result, dict) else {},
    )


# ---------------------------------------------------------------- 工具


@mcp.tool(meta={"codereact/kind": "describe"})
def describe_dataset(table: str) -> str:
    """按表名核对目标库（wms）的实时字段、行数与脱敏样例行，确认字段名和取值格式后再写代码。

    本工具不负责找表：表定位由上级代理用 texttosql_search_docs（向量 + BM25 混合检索）
    完成，表名写在任务书里。表名不确定时不要猜，在结论里写【待确认】交回上级代理。
    脚本内的 tables(keyword=...) / describe(table) 是另一条路径，会占用执行预算。
    """
    return service.describe_dataset(table)


@mcp.tool(meta={"codereact/kind": "run"})
def run_code(code: str, timeout_s: int = 30) -> CallToolResult:
    """在受限沙箱里执行 Python 代码做多步取数与计算，返回输出、结构化结果与产物。

    可用名字（已预先注入命名空间，无需 import）：
    - q(sql, limit=1000)      执行只读 SQL，返回 list[dict]，原值不脱敏
    - df(sql, limit=1000)     同上，直接返回 pandas DataFrame
    - tables(keyword=None)    表清单
    - describe(table)         单表结构（含脱敏样例）
    - emit(key, value)        把结论放进结构化结果（优先用它而不是 print 大段数据）
    - artifact_path(name)     分配一个产物路径，写完文件后会被自动列在【产物】里
    - save_excel(rows, name, sheet="数据", title="")  把表格写成 .xlsx 产物
                              （list[dict] / list[list] / DataFrame 都行，格式与对话侧导出一致）
    - ARTIFACT_DIR            本次运行的产物目录（字符串）

    约束：只有 SELECT / WITH 能通过校验；单次 q() 默认 1000 行、上限 20000 行；
    默认禁止网络与创建子进程；文件只能写进本次产物目录，读不到 .env/私钥这类密钥文件；
    超时会被整组杀掉。单个产物上限 64MB。
    产出 xlsx 请用 openpyxl，图表可用 matplotlib（均已随 codereact 依赖安装）。
    每次执行都是全新进程，脚本必须自包含。

    content 是渲染文本，structuredContent 是原始 RunResult（程序化调用方取这个）。
    """
    with _run_slots():
        payload = service.run_analysis(
            code, timeout_s, session_id=_SESSION_ID.get() or None
        )
    return _payload(payload["rendered"], payload["result"])


@mcp.tool(meta={"codereact/kind": "artifact"})
def get_artifact(name: str = "", include_history: bool = False) -> str:
    """按文件名取回 run_code 产出的文件；不传 name 时列出本次会话的产物。

    文本类文件（csv / json / txt / md）会直接贴出内容预览；
    二进制文件（xlsx / png / pdf）只给绝对路径，交给调用方下载。
    默认只看本次会话创建的产物：目录是共享的，翻历史会看到别的会话的文件；
    明确要找旧文件时才传 include_history=True。
    """
    return service.get_artifact(
        name, include_history, session_id=_SESSION_ID.get() or None
    )


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Any) -> Any:
    """容器探活；与 /mcp 一样过 Bearer 校验，不额外开匿名端点。"""
    from starlette.responses import JSONResponse

    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- 传输


def _expected_token() -> str:
    # 与 app 侧 Settings.codereact_token 同一个环境变量，部署时只配一处
    return os.getenv("CODEREACT_TOKEN", "").strip()


def _token_ok(header: str, token: str) -> bool:
    """校验 Authorization 头；纯函数便于单测把鉴权规则钉住。"""
    raw = str(header or "")
    provided = raw[7:].strip() if raw.lower().startswith("bearer ") else ""
    return bool(token) and hmac.compare_digest(provided, token)


class _BearerAuthApp:
    """ASGI 层鉴权：不缓冲响应（SSE 是长连接，BaseHTTPMiddleware 会坏事）。"""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # lifespan / websocket 直通
            return
        # 不能假设 ASGI 服务器把 header 名转成小写：统一按小写取值
        headers = {
            name.decode("latin-1").lower(): value
            for name, value in (scope.get("headers") or [])
        }
        if not _token_ok(headers.get("authorization", b"").decode("latin-1"), self.token):
            body = json.dumps({"error": "未授权：缺少或不匹配 CODEREACT_TOKEN"}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        # 会话标识只放传输层：工具执行在 worker 线程里读同一个 ContextVar
        session = headers.get(SESSION_HEADER, b"").decode("latin-1").strip()
        reset = _SESSION_ID.set(session)
        try:
            await self.app(scope, receive, send)
        finally:
            _SESSION_ID.reset(reset)


def _auth_disabled() -> bool:
    """显式关闭 Bearer 校验：容器部署用 CODEREACT_MCP_AUTH=off，靠端口绑定做隔离。"""
    return os.getenv("CODEREACT_MCP_AUTH", "1").strip().lower() in {"0", "false", "off", "no"}


def _run_http() -> None:
    token = _expected_token()
    auth_disabled = _auth_disabled()
    if auth_disabled:
        logger.warning("CODEREACT_MCP_AUTH=off：/mcp 与 /health 不校验 Authorization，仅应绑定受控端口")
    elif not token:
        raise SystemExit("必须设置 CODEREACT_TOKEN（与 app 侧 codereact_token 一致），拒绝无鉴权启动")
    host = os.getenv("CODEREACT_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("CODEREACT_MCP_PORT", "8765") or 8765)
    except ValueError:
        port = 8765
    path = os.getenv("CODEREACT_MCP_PATH", "/mcp").strip() or "/mcp"

    import uvicorn

    # stateless：容器前面可能挂负载均衡，一次调用不该依赖上一次建立的会话状态；
    # 产物隔离靠请求头 X-CodeReAct-Session，与传输层的会话无关。
    app = mcp.streamable_http_app(
        host=host, streamable_http_path=path, stateless_http=True
    )
    logger.info("codereact MCP server 启动（streamable HTTP）：http://%s:%d%s", host, port, path)
    uvicorn.run(app if auth_disabled else _BearerAuthApp(app, token), host=host, port=port)


def main() -> None:
    """入口脚本 `codereact-mcp`：默认 stdio，设 CODEREACT_MCP_TRANSPORT=streamable-http 走 HTTP。

    先读 codereact 自己的 .env（不覆盖容器注入的环境变量），再登记库密码 ——
    import 期那次登记发生在读文件之前，拿不到值，所以这里要补一次。
    """
    from .config import load_env

    load_env()
    service.register_db_secret()

    transport = os.getenv("CODEREACT_MCP_TRANSPORT", "stdio").strip().lower()
    if transport in ("http", "streamable-http", "streamable_http"):
        _run_http()
        return
    logger.info("codereact MCP server 启动（stdio）")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
