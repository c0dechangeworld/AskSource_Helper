"""代码代理的工具面：由 MCP 服务端暴露的 schema 生成，不在这里手写 codereact 的工具。

为什么要发现而不是写死：服务端（沙箱容器）才是工具实现的所有者，改参数、加工具、
调默认值都发生在那边；客户端再维护一份同样的 schema，就等于把同一份契约写两遍，
任何一次服务端升级都要同步改 app，漏改只有运行期才暴露。

客户端只保留「语义策略」，不保留 schema：
- `_EXCLUDED_KINDS`：哪些类别的工具不给子代理（产物取回走信封，不挂）；
- `RUN_KIND`：哪一类工具返回结构化运行事实、要吃执行预算；
- 其余（名字、参数、默认值、描述）全部来自 `list_tools`。

服务端加一个工具，这里不用改；只有「kind 的含义」或「structuredContent 的形状」变了，
才需要动客户端——那种变化本来就应该被 review。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from langchain_core.tools import BaseTool, tool
from pydantic import Field, create_model

from .rendering import render_run

__all__ = [
    "CodeAgentHooks",
    "CodeAgentOutput",
    "ToolSpec",
    "build_tools",
    "default_hooks",
]

# 产物经信封交给上级代理转达，子代理不需要 get_artifact
_EXCLUDED_KINDS = frozenset({"artifact"})
# 有结构化运行事实、按次数计预算的那一类（服务端 meta: codereact/kind=run）
RUN_KIND = "run"

# 执行面没给渲染文本时的兜底提示（测试桩会走到这里）
_ARTIFACT_HINT = "产物清单以上面为准；最终回复里请列文件名与内容说明。"

_TYPE_MAP: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


@dataclass(frozen=True)
class ToolSpec:
    """服务端一个工具的模型侧描述；全部来自 MCP `list_tools`，不是本地手写。"""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    kind: str = ""


@dataclass(frozen=True)
class CodeAgentOutput:
    """一次工具调用的两份产物：结构化运行事实 + 执行面渲染好的文本。

    两者必须同源返回：渲染文本是这一次执行的输出，不该成为「拿着 result 再问一次」
    的第二个方法 —— 那样两个调用之间就有了隐式时序要求，一旦错配，模型读到的
    是上一次执行的结果。rendered 为空表示执行面不负责渲染（测试桩），由 build_tools
    用本地 render_run 兜底，格式与沙箱保持一致。
    """

    result: Any = None
    rendered: str = ""


@dataclass
class CodeAgentHooks:
    """执行面：一个通用的 call + 服务端发现到的工具清单。

    call 负责「工具名 → 执行 → 两份输出」，换传输（MCP / 测试桩）不影响工具层；
    run_tool 是 kind=run 的工具名，runner 用它做执行预算，不再写死 "run_code"。
    """

    call: Callable[[str, dict[str, Any]], CodeAgentOutput]
    tools: tuple[ToolSpec, ...] = ()
    run_tool: str = ""


def default_hooks(session_id: str | None = None) -> CodeAgentHooks:
    """执行面固定走 MCP：沙箱容器里跑 codereact-mcp，主进程只当客户端。

    session_id 一路带到沙箱（走请求头），用于产物按会话隔离。
    """
    from .mcp_hooks import build_mcp_hooks

    return build_mcp_hooks(session_id or "")


def _args_schema(spec: ToolSpec) -> type:
    """把 MCP 的 inputSchema 转成 LangChain 需要的 pydantic 参数模型。

    只覆盖 codereact 实际用到的 JSON Schema 子集（标量 / 数组 / 对象）；
    未知类型退回 Any，宁可少校验也不要因为一个没见过的字段让工具注册不上。
    """
    schema = spec.input_schema or {}
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fields: dict[str, Any] = {}
    for name, raw in properties.items():
        arg = raw or {}
        json_type = str(arg.get("type") or "")
        py_type = _TYPE_MAP.get(json_type, Any)
        default = ... if name in required else arg.get("default", None)
        fields[name] = (py_type, Field(default, description=str(arg.get("description") or "")))
    return create_model("%s_args" % spec.name, **fields)


def _make_tool(
    spec: ToolSpec,
    hooks: CodeAgentHooks,
    on_run: Callable[[Any], None] | None,
) -> BaseTool:
    """把一个发现的 ToolSpec 包成 LangChain 工具；执行细节全在 hooks.call 里。"""

    async def _run(**kwargs: Any) -> str:
        try:
            output = await asyncio.to_thread(hooks.call, spec.name, dict(kwargs))
        except Exception as exc:  # 工具内绝不抛异常：抛出去会作废整轮闭环
            return "%s 执行失败：%s" % (spec.name, exc)
        # 只有 run 类工具才有「运行事实」，其余工具（表结构等）只回文本
        if spec.kind == RUN_KIND and output.result is not None and on_run is not None:
            on_run(output.result)
        if output.rendered:
            return output.rendered
        if output.result is not None:
            return render_run(output.result, artifact_hint=_ARTIFACT_HINT)
        return "（工具没有返回内容）"

    return tool(
        spec.name,
        args_schema=_args_schema(spec),
        description=spec.description,
    )(_run)


def build_tools(
    hooks: CodeAgentHooks,
    on_run: Callable[[Any], None] | None = None,
) -> list[BaseTool]:
    """按发现到的工具清单生成模型侧工具（每次运行一份，hooks 闭包互不干扰）。

    hooks 必传：执行面由调用方（runner 用 default_hooks(session_id)）装配，
    这里不再留第二条默认路径，免得「有的入口走 MCP、有的入口静默用空实现」。
    """
    return [
        _make_tool(spec, hooks, on_run)
        for spec in hooks.tools
        if spec.kind not in _EXCLUDED_KINDS
    ]
