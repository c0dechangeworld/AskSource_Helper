"""工具结果的文本渲染：MCP server 侧的唯一实现。

从 server.py 抽出：截断口径、排版、密钥兜底打码这些「给模型看的文本」规则只该
有一份，MCP 的 content 与 structuredContent 才不会各说各话。

app 侧（app/sqlcodeorchestrator/code/rendering.py）有一份逐字副本：主进程不再 import codereact
包，两边由 tests/test_codereact_parity.py 对照钉死，改这里要同步改那边。

本模块遵守 codereact 包约定：不 import app.*，也不 import dataset（依赖 pymysql），
全是纯文本处理 —— 主依赖环境 import 本模块不炸。表定位已交给主 agent 的混合检索，
这里不再有 keyword 检索分支。
"""

from __future__ import annotations

import json
from typing import Any

from .masking import redact_text

__all__ = [
    "DEFAULT_ARTIFACT_HINT",
    "PROFILE_TEXT_LIMIT",
    "clip",
    "format_size",
    "render_table",
    "render_run",
]

# 送给模型的单条工具文本上限：工具结果会留在消息里，之后每轮重发
PROFILE_TEXT_LIMIT = 6000

# 产物取回提示：沙箱侧有 get_artifact 工具，app 侧代码代理没有（产物经信封转达）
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


def render_table(profile: dict[str, Any]) -> str:
    lines = ["表 %s%s" % (profile["table"], "：" + profile["comment"] if profile["comment"] else "")]
    lines.append("行数：%d" % profile["row_count"])
    lines.append("字段：")
    for col in profile["columns"]:
        key = " 主键" if col.get("key") == "PRI" else ""
        comment = "（%s）" % col["comment"] if col["comment"] else ""
        lines.append("- %s %s%s%s" % (col["name"], col["type"], comment, key))
    if profile["samples"]:
        lines.append("样例行（已脱敏，仅供看格式）：")
        for index, sample in enumerate(profile["samples"], start=1):
            pairs = "; ".join("%s=%s" % (k, v) for k, v in sample.items())
            lines.append("[%d] %s" % (index, pairs))
    return clip(redact_text("\n".join(lines)))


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

    artifact_hint 是产物取回方式的提示语：MCP server 有 get_artifact 工具，
    app 侧代码代理没有（产物经信封交给上级代理），两边提示不同。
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
