"""代码代理的系统提示词与任务书拼装。

系统提示词分两段：
- 静态段：怎么干活（修错纪律、输出格式、约束），由本模块维护；
- 【工具】段：由 MCP `list_tools` 发现的工具描述渲染而成，不在这里手抄。
  服务端改工具说明/参数只影响这一段的渲染结果，提示词不会与 schema 脱节。

任务书（build_brief）管「干什么」（目标、已知口径、期望产出），由主 agent 的
analyze_data 工具下发，必须自包含 —— 子代理看不到主对话历史。
"""

from __future__ import annotations

from typing import Iterable

from .tools import ToolSpec

__all__ = ["build_brief", "build_system_prompt"]

_HEAD = """\
你是数据分析代码代理：在一个受限沙箱里写 Python 代码完成取数与计算，产出业务结论。
你不与最终用户对话；调用方只给你一份任务书，你返回结论、结构化结果与遗留问题。

【工具】
"""

_TAIL = """

【流程】
1. 读任务书：目标、已知信息（表/字段/口径）、期望产出。已知信息里给了表/字段就优先使用；
   字段或口径拿不准时用 describe_dataset(table="...") 核对实时结构；表名本身拿不准
   不要猜、也不要找表（本代理没有表检索工具），写【待确认】交回上级代理定位。
2. 写一个完整脚本，一次跑完「取数 → 计算 → emit 结论 → 写产物」，而不是拆成很多小片段。
3. 报错就读错误信息，修复后重发完整脚本。同一个问题连修两次仍失败就换思路，
   不要重复发送几乎相同的代码。
4. 语义不确定（统计口径、时间范围、用哪张表、正负号含义）不要猜：停下来，
   在最终回复里用「【待确认】」开头逐条列出问题。

【输出】
最终回复（不带工具调用）就是给上级代理的交付，按下面组织：
- 结论：直接回答任务目标，带关键数字与口径说明；
- 产物：列文件名与内容说明；
- 【待确认】：需要上级代理向用户澄清的问题（没有就省略这一段）。
不要贴大段代码；不要复述执行过程。

【约束】
- SQL 只允许 SELECT / WITH；q() 单次默认 1000 行、上限 20000 行，取数后在代码里聚合；
- 沙箱禁止外网与创建子进程；文件只能写进产物目录；
- 产出 xlsx 用 openpyxl，图表用 matplotlib（无头后端已配置）；
- 回传文本会自动脱敏，不要尝试绕过。
"""


def _render_default(value: object) -> str:
    if isinstance(value, str):
        return '"%s"' % value
    return str(value)


def _signature(spec: ToolSpec) -> str:
    """把 inputSchema 还原成 `name(a, b=1)` 形式，便于模型一眼看清参数。"""
    schema = spec.input_schema or {}
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    parts: list[str] = []
    for name, raw in properties.items():
        arg = raw or {}
        if name in required:
            parts.append(name)
        else:
            parts.append("%s=%s" % (name, _render_default(arg.get("default", None))))
    return "%s(%s)" % (spec.name, ", ".join(parts))


def _render_tool(spec: ToolSpec) -> list[str]:
    description = (spec.description or "").strip()
    first, *rest = description.splitlines() if description else ("",)
    lines = ["- %s：%s" % (_signature(spec), first)]
    lines.extend("  " + line.rstrip() for line in rest)
    return lines


def build_system_prompt(tools: Iterable[ToolSpec]) -> str:
    """静态工作纪律 + 由服务端 schema 渲染的工具段。"""
    specs = list(tools)
    if specs:
        tool_lines: list[str] = []
        for spec in specs:
            tool_lines.extend(_render_tool(spec))
    else:
        tool_lines = ["（服务端没有暴露任何工具，请直接说明无法执行）"]
    return _HEAD + "\n".join(tool_lines) + _TAIL


def build_brief(goal: str, background: str = "", deliverable: str = "") -> str:
    """把主 agent 下发的任务要素拼成自包含任务书。"""
    lines = ["【任务目标】%s" % (goal or "").strip()]
    known = (background or "").strip()
    lines.append("【已知信息】%s" % (known or "（无）——先查清表结构再动手"))
    lines.append("【期望产出】%s" % ((deliverable or "").strip() or "结论与关键数字"))
    return "\n".join(lines)
