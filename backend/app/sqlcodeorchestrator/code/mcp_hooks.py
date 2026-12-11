"""MCP 执行面：沙箱在独立容器里跑 `codereact-mcp`（streamable HTTP），app 只当客户端。

工具面不在这里写死：任务开始时用 `list_tools` 拿服务端的真实 schema（名字、参数、
默认值、描述、meta），再交给 tools.build_tools 生成 LangChain 工具。所以服务端加工具、
改参数都不用改 app；这里只负责「调用 + 把两份输出交回去」。

两份输出：
- content：执行面渲染好的文本（给模型看）；
- structuredContent：原始 RunResult（给信封取事实，不解析文本）。

会话与鉴权走 HTTP 头（Authorization / X-CodeReAct-Session），不占工具参数——
这两样对模型是噪音，也不该出现在 schema 里。

为什么每次调用新建一个 MCP 会话：工具调用发生在 `asyncio.to_thread` 的线程里，
没有可复用的连接池；一次任务最多 5 次 run_code，握手开销可以忽略，换来的是不会
把半死会话挂在进程里。httpx 客户端由 create_mcp_http_client 创建，随调用退出关闭。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any

from app.config import Settings, get_app_settings

from .tools import RUN_KIND, CodeAgentHooks, CodeAgentOutput, ToolSpec

__all__ = ["build_mcp_hooks", "health_check"]

logger = logging.getLogger(__name__)

# 探活总预算：available() 在建池路径上同步跑，拖久了会拖慢整个建池
_HEALTH_TIMEOUT_S = 3.0
# 列工具 / 短请求的读超时
_DISCOVER_TIMEOUT_S = 10.0
# 没有 timeout_s 参数的工具（表结构、产物）给一个不过分的上限
_DEFAULT_READ_TIMEOUT_S = 60.0
# 沙箱整体超时之外再留握手与网络余量，避免客户端先于服务端放弃
_TIMEOUT_MARGIN_S = 30.0

SESSION_HEADER = "X-CodeReAct-Session"
_KIND_META = "codereact/kind"


def _headers(settings: Settings, session_id: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    token = settings.codereact_token.strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    if session_id:
        headers[SESSION_HEADER] = session_id
    return headers


def _run_sync(coro: Any) -> Any:
    """在同步调用点跑协程；已被 async 调用方持有事件循环时换线程，避免嵌套 asyncio.run。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _call_tool(
    settings: Settings,
    tool: str,
    arguments: dict[str, Any],
    *,
    read_timeout: float,
    session_id: str = "",
) -> Any:
    from mcp import Client
    # create_mcp_http_client 由 streamable_http 转手导出（该模块没有 __all__），
    # 运行时可用；Pyright 只认显式 re-export，故在此按行忽略。
    from mcp.client.streamable_http import (
        create_mcp_http_client,  # pyright: ignore[reportPrivateImportUsage]
        streamable_http_client,
    )

    headers = _headers(settings, session_id)
    async with create_mcp_http_client(headers=headers) as http_client:
        transport = streamable_http_client(settings.codereact_mcp_url, http_client=http_client)
        async with Client(transport, read_timeout_seconds=read_timeout) as client:
            return await client.call_tool(tool, arguments, read_timeout_seconds=read_timeout)


async def _list_tools(settings: Settings) -> Any:
    from mcp import Client
    # create_mcp_http_client 由 streamable_http 转手导出（该模块没有 __all__），
    # 运行时可用；Pyright 只认显式 re-export，故在此按行忽略。
    from mcp.client.streamable_http import (
        create_mcp_http_client,  # pyright: ignore[reportPrivateImportUsage]
        streamable_http_client,
    )

    async with create_mcp_http_client(headers=_headers(settings)) as http_client:
        transport = streamable_http_client(settings.codereact_mcp_url, http_client=http_client)
        async with Client(transport, read_timeout_seconds=_HEALTH_TIMEOUT_S) as client:
            return await client.list_tools()


def _text_of(result: Any) -> str:
    """把 MCP 结果里的文本块拼起来（content 可能有多段）。"""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(str(text))
    return "\n".join(parts)


def _to_specs(result: Any) -> tuple[ToolSpec, ...]:
    """把 list_tools 的结果转成客户端自己的描述；meta 里的 kind 是唯一的语义标记。"""
    specs: list[ToolSpec] = []
    for item in getattr(result, "tools", None) or []:
        meta = getattr(item, "meta", None) or {}
        specs.append(
            ToolSpec(
                name=str(getattr(item, "name", "") or ""),
                description=str(getattr(item, "description", "") or ""),
                input_schema=dict(getattr(item, "input_schema", None) or {}),
                kind=str(meta.get(_KIND_META) or ""),
            )
        )
    return tuple(spec for spec in specs if spec.name)


def _discover(settings: Settings) -> tuple[ToolSpec, ...]:
    """取服务端当前暴露的工具清单；失败就抛，由调用方（成为一轮失败）处理。"""
    result = _run_sync(asyncio.wait_for(_list_tools(settings), timeout=_DISCOVER_TIMEOUT_S))
    return _to_specs(result)


def _invoke(
    settings: Settings,
    tool: str,
    arguments: dict[str, Any],
    *,
    read_timeout: float,
    session_id: str = "",
) -> tuple[Any, str]:
    """调一次 MCP 工具，返回（structuredContent, 渲染文本）。测试从这里注入假实现。"""
    result = _run_sync(
        _call_tool(
            settings,
            tool,
            arguments,
            read_timeout=read_timeout,
            session_id=session_id,
        )
    )
    rendered = _text_of(result)
    if getattr(result, "is_error", False):
        raise RuntimeError(rendered or ("沙箱工具 %s 执行失败" % tool))
    return getattr(result, "structured_content", None), rendered


def _probe(settings: Settings) -> None:
    """探活：握手 + 列工具，任何异常都由 health_check 转成不可用。"""
    _run_sync(asyncio.wait_for(_list_tools(settings), timeout=_HEALTH_TIMEOUT_S + 2))


def health_check(settings: Settings | None = None) -> bool:
    """available() 用：远端没配好或连不上就不挂 analyze_data，免得调了只拿回一串报错。

    这里吞掉全部异常（含配置读取失败）：探活是在建池路径上同步跑的，
    它自己炸掉不该把整个建池拖垮，按不可用处理即可。
    """
    try:
        cfg = settings or get_app_settings()
        # 容器部署可以不鉴权（CODEREACT_MCP_AUTH=off），此时只按端点判断可用性
        if not cfg.codereact_mcp_url.strip():
            return False
        _probe(cfg)
    except Exception:
        logger.warning("codereact MCP 端点探活失败", exc_info=True)
        return False
    return True


def build_mcp_hooks(session_id: str, settings: Settings | None = None) -> CodeAgentHooks:
    """发现服务端工具面，构造一次任务专用的执行面。"""
    cfg = settings or get_app_settings()
    specs = _discover(cfg)
    run_tool = next((spec.name for spec in specs if spec.kind == RUN_KIND), "")
    run_tools = {spec.name for spec in specs if spec.kind == RUN_KIND}

    def _call(tool: str, arguments: dict[str, Any]) -> CodeAgentOutput:
        timeout_s = arguments.get("timeout_s")
        read_timeout = max(
            _DEFAULT_READ_TIMEOUT_S,
            float(timeout_s or 0) + _TIMEOUT_MARGIN_S,
        )
        structured, rendered = _invoke(
            cfg,
            tool,
            arguments,
            read_timeout=read_timeout,
            session_id=session_id,
        )
        # run 类工具必须带回结构化事实，否则信封只能信模型复述
        if tool in run_tools and not isinstance(structured, dict):
            raise RuntimeError("沙箱服务未返回结构化运行结果")
        return CodeAgentOutput(result=structured, rendered=rendered)

    return CodeAgentHooks(call=_call, tools=specs, run_tool=run_tool)
