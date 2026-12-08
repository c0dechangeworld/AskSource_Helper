"""工具结果的文本渲染：MCP server 侧的唯一实现。

从 server.py 抽出：截断口径、排版、密钥兜底打码这些「给模型看的文本」规则只该
有一份，MCP 的 content 与 structuredContent 才不会各说各话。

app 侧（app/codeagent/rendering.py）有一份逐字副本：主进程不再 import codereact
包，两边由 tests/test_codereact_parity.py 对照钉死，改这里要同步改那边。

本模块遵守 codereact 包约定：不 import app.*。除 search_tables 按需 import
dataset（依赖 pymysql）外，其余都是纯文本处理 —— 主依赖环境 import 本模块不炸。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .masking import redact_text

__all__ = [
    "DEFAULT_ARTIFACT_HINT",
    "PROFILE_TEXT_LIMIT",
    "clip",
    "format_size",
    "split_keyword",
    "search_tables",
    "render_table_list",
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


def render_table_list(rows: list[dict[str, Any]], keyword: str | None, note: str = "") -> str:
    head = "目标库共 %d 张表" % len(rows)
    if keyword:
        head += "（关键词：%s）" % keyword
    if note:
        head += note
    lines = [head + "（表名：注释｜估算行数）："]
    for row in rows:
        comment = row.get("comment") or ""
        lines.append(
            "- %s%s｜约 %d 行"
            % (row["name"], "：" + comment if comment else "", row.get("rows_est") or 0)
        )
    lines.append("提示：拿到表名后调 describe_dataset(table=\"...\") 看字段与样例行。")
    return clip(redact_text("\n".join(lines)))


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


_SEPARATORS = re.compile(r"[、，,/／\s（）()；;：:]+")


def split_keyword(keyword: str) -> list[str]:
    """把「应收应付」这类连写词拆成能命中表注释的检索词。

    表注释里写的是「应收、应付票据核销目标单据」，整串 LIKE 一定落空；而模型
    拿到「没有匹配」只会换个说法再试，白白消耗一次调用。这里按分隔符切，
    中文连写词（无分隔符）再退化成二字窗口，两档就够了。

    二字窗口的阈值取 3 而不是 4：像「出入库」这种三字口语词，注释里写的是
    「入库出库单」，只有拆成「出入 / 入库」才能命中。
    """
    parts = [p for p in _SEPARATORS.split(keyword) if len(p) >= 2]
    if len(parts) >= 2:
        return parts
    compact = _SEPARATORS.sub("", keyword)
    if len(compact) >= 3:
        return [compact[i : i + 2] for i in range(len(compact) - 1)]
    return parts or ([compact] if compact else [])


def search_tables(keyword: str, limit: int) -> tuple[list[dict[str, Any]], str]:
    """先整串匹配，落空再按拆分词合并去重；返回结果与给模型看的说明"""
    from . import dataset  # 按需导入：dataset 依赖 pymysql，不属于纯渲染路径

    rows = dataset.list_tables(keyword, limit=limit)
    if rows:
        return rows, ""

    terms = split_keyword(keyword)
    merged: dict[str, dict[str, Any]] = {}
    for term in terms:
        for row in dataset.list_tables(term, limit=limit):
            merged[row["name"]] = row
    if not merged:
        return [], ""
    ranked = sorted(
        merged.values(), key=lambda r: (r.get("rows_est") or 0, r["name"]), reverse=True
    )
    return ranked[:limit], "（整串无命中，已按 %s 拆分匹配）" % "、".join(terms)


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
