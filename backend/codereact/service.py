"""与传输无关的执行契约：MCP stdio 与未来的 HTTP 端点共用同一套函数。

为什么单独一层：server.py 只是把这三个函数包成 MCP 工具（stdio JSON-RPC 帧），
独立部署后 HTTP 端点要返回结构化 JSON，不能再让调用方去解析「给模型看的文本」。
run_analysis 因此同时给两份东西：
- rendered：给模型看的文本，MCP 工具照旧只返回它（外部行为不变）；
- result  ：原始 RunResult 的 JSON-safe 且已脱敏副本，调用方据此拼信封
  （结构化结果 / 产物 / 最后一次错误都从这里取，不解析文本、不信模型复述）。

session_id：远端一个服务进程会同时服务多个用户会话，产物视图必须按会话隔离；
不传时退回原来的「本进程 = 一个会话」语义，MCP stdio 与本机直连都不受影响。

本模块不 import app.*，也不 import mcp：沙箱侧服务只依赖标准库与 codereact 自身。
"""

from __future__ import annotations

import logging
import math
from typing import Any

from . import dataset
from .masking import redact_text
from .rendering import (
    format_size,
    render_run,
    render_table,
    render_table_list,
    search_tables,
)
from .sandbox import find_artifact, list_artifacts, run_code

__all__ = [
    "INLINE_ARTIFACT_LIMIT",
    "describe_dataset",
    "get_artifact",
    "register_db_secret",
    "run_analysis",
]

# 产物文件多大以内直接把内容贴给模型（再大只给路径）
INLINE_ARTIFACT_LIMIT = 200 * 1024

DEFAULT_ARTIFACT_HINT = '取回请用 get_artifact(name="...")'

logger = logging.getLogger("codereact")


def register_db_secret() -> None:
    """把数据库密码登记进 masking 黑名单（回传文本/结构化结果里一律 ***）。

    沙箱服务进程启动时登记一次即可；没配目标库不报错，describe/run 时会再给说明。
    """
    try:
        from .config import get_database_config

        get_database_config()
    except Exception:
        pass


register_db_secret()


def describe_dataset(table: str = "", keyword: str = "", limit: int = 20) -> str:
    """看表清单 / 单表结构，返回给模型看的文本。"""
    try:
        if table.strip():
            return render_table(dataset.describe_table(table.strip()))
        kw = keyword.strip()
        if not kw:
            return render_table_list(dataset.list_tables(None, limit=limit), None)
        rows, note = search_tables(kw, limit)
        if not rows:
            return "没有匹配「%s」的表。换个更贴近表注释的说法再试，或不带 keyword 看全清单。" % kw
        return render_table_list(rows, kw, note)
    except dataset.TableNotFound as exc:
        return "%s。可先用 describe_dataset(keyword=\"...\") 按业务含义找表。" % exc
    except Exception as exc:  # 工具内绝不抛异常：抛出去会作废整轮回答
        logger.exception("describe_dataset 失败")
        return "查看数据集失败：%s。请确认目标库是否可达。" % exc


def _json_safe(value: Any) -> Any:
    """把 RunResult 压成能直接过 HTTP JSON 的纯值；非 JSON 类型一律 str()。

    emit() 允许模型塞 datetime / Path / set / Decimal，渲染文本用
    json.dumps(default=str) 兜住，结构化副本必须做同一件事，否则远端一序列化就 500。
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


def _redact(value: Any) -> Any:
    """结构化副本同样要过兜底打码：远端边界比「贴在对话里的文本」更宽。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def run_analysis(
    code: str,
    timeout_s: int = 30,
    *,
    session_id: str | None = None,
    artifact_hint: str = DEFAULT_ARTIFACT_HINT,
) -> dict[str, Any]:
    """执行一段分析代码，同时返回「给模型的文本」与「给信封的原始数据」。

    MCP 工具取 rendered（行为不变）；未来的 HTTP 端点把整个 dict 作为 JSON 返回，
    调用方的 on_run 钩子拿 result 生成信封，不解析文本、不丢 emit / 产物 / 错误。
    """
    result = run_code(code, timeout_s, session_id=session_id)
    return {
        "rendered": render_run(result, artifact_hint=artifact_hint),
        "result": _redact(_json_safe(dict(result))),
    }


def get_artifact(
    name: str = "",
    include_history: bool = False,
    *,
    session_id: str | None = None,
) -> str:
    """按文件名取回产物；不传 name 时列出本会话的产物。"""
    if not name.strip():
        items = list_artifacts(all_runs=include_history, session_id=session_id)
        if not items:
            return "还没有任何产物。run_analysis 里用 artifact_path(\"名字\") 写文件后会自动出现。"
        lines = ["共有 %d 个产物（新的在前）：" % len(items)]
        for item in items[:50]:
            lines.append(
                "- %s（%s，%s）" % (item["name"], format_size(item["size_bytes"]), item["run_id"])
            )
        return redact_text("\n".join(lines))

    path = find_artifact(name, all_runs=include_history, session_id=session_id)
    if path is None:
        return "没有找到产物 %s。可调用 get_artifact() 不带参数看清单。" % name
    size = path.stat().st_size
    suffix = path.suffix.lower()
    if suffix in (".csv", ".json", ".txt", ".md", ".py", ".log") and size <= INLINE_ARTIFACT_LIMIT:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return "产物存在但读取失败：%s" % exc
        return redact_text("产物 %s（%s）内容：\n\n%s" % (path.name, format_size(size), content))
    return "产物 %s 已就绪：%s（%s）" % (path.name, path, format_size(size))
