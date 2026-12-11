"""工具结果文本与信封正文的渲染：app 进程自己的副本，不 import codereact。

为什么复制而不是复用：沙箱已拆成独立容器（MCP），主进程不再依赖 codereact 包
（见 docs/wms-codereact-scenarios.md §五）。但「给子代理模型看的 run_code 输出」
与「回给主 agent 的信封」用的是同一套截断与排版口径，两边格式不能漂移，因此
这里是有意副本，由 tests/test_codereact_parity.py 逐项对照钉死。

生产链路上 run_code 的文本来自沙箱（MCP 的 content，见 mcp_hooks），本模块的
render_run 只用于测试桩 / 无远端渲染时的兜底，保证格式仍与沙箱一致。
"""

from __future__ import annotations

import json
from typing import Any

from .masking import redact_text

__all__ = ["PROFILE_TEXT_LIMIT", "clip", "format_size", "render_run"]

# 送给模型的单条工具文本上限：工具结果会留在消息里，之后每轮重发
PROFILE_TEXT_LIMIT = 6000

# 产物取回提示：沙箱侧有 get_artifact 工具，app 侧没有（产物经信封交给上级代理）
DEFAULT_ARTIFACT_HINT = '取回请用 get_artifact(name="...")'


def clip(text: str, limit: int = PROFILE_TEXT_LIMIT) -> str:
    """按行截断而不是按字符：样例值常是 JSON，字符截断会切在半个对象中间"""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept) + "\n…（内容过长已截断，可用 run_code 精确取数）"


def format_size(size: int) -> str:
    if size < 1024:
        return "%d B" % size
    if size < 1024 * 1024:
        return "%.1f KB" % (size / 1024)
    return "%.1f MB" % (size / 1024 / 1024)


def render_run(
    result: dict[str, Any], *, artifact_hint: str = DEFAULT_ARTIFACT_HINT
) -> str:
    """把运行结果压成模型能读的文本：结论优先，原文其次，产物最后。

    artifact_hint 是产物取回方式的提示语：沙箱侧有 get_artifact 工具，app 侧
    代码代理没有（产物经信封交给上级代理），两边提示不同。
    """
    parts: list[str] = []
    ok = bool(result.get("ok"))
    duration = result.get("duration_ms") or 0
    parts.append(
        "执行%s（%.1fs，%d 次查询）"
        % ("成功" if ok else "失败", duration / 1000.0, result.get("sql_calls") or 0)
    )

    if not ok and result.get("error"):
        parts.append("【错误】\n%s" % result["error"])

    stdout = (result.get("stdout") or "").strip()
    if stdout:
        parts.append("【代码输出】\n%s" % stdout)

    stats = result.get("result") or {}
    if stats:
        parts.append(
            "【结构化结果】\n%s" % json.dumps(stats, ensure_ascii=False, indent=2, default=str)
        )

    artifacts = result.get("artifacts") or []
    if artifacts:
        lines = ["【产物】"]
        for item in artifacts:
            lines.append("- %s（%s）" % (item["name"], format_size(item["size_bytes"])))
        lines.append(artifact_hint)
        parts.append("\n".join(lines))

    if not ok and not result.get("error"):
        tail = (result.get("stderr") or "").strip()
        if tail:
            parts.append("【stderr】\n%s" % tail[-800:])

    return clip(redact_text("\n\n".join(parts)))
