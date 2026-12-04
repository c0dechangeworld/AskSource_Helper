"""turn 级后台抽取：从一轮对话里提取值得长期保留的偏好/事实/事件。

模型输出 JSON 数组，字段与 MemoryCreate 对齐；解析失败时返回空列表，
不能让抽取失败影响正常对话。
"""

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .schemas import MemoryCreate

EXTRACT_SYSTEM_PROMPT = """你是长期记忆抽取器。请从用户与助手的对话中提取值得跨会话保留的信息。

只输出 JSON 数组，不要 markdown，不要解释。每个元素字段：
- type: preference / fact / event
- content: 记忆正文，一句话，中文
- importance: 0~1 的数字
- ttl_hours: 仅 event 类填写预计有效小时数；其它类型填 null

规则：
- 只提用户明确表达的稳定偏好、事实或带时间范围的事件；临时情绪和一次性请求不要提。
- 不要重复下面「已有记忆」里的内容；若只是旧记忆的新说法，也不要输出。
- 没有值得保留的信息就输出 []。"""


def _strip_code_fence(text: str) -> str:
    return re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.MULTILINE).strip()


def parse_extracted(content: Any) -> list[MemoryCreate]:
    """把模型输出解析成 MemoryCreate；容错处理代码块和非法 JSON。"""
    if isinstance(content, list):
        raw = content
    else:
        text = _strip_code_fence(str(content or ""))
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            return []
        try:
            raw = json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []

    out: list[MemoryCreate] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        body = str(item.get("content") or "").strip()
        if not body:
            continue
        memory_type = item.get("type") or "fact"
        if memory_type not in ("preference", "fact", "event"):
            memory_type = "fact"
        try:
            importance = float(item.get("importance") or 0.6)
        except (TypeError, ValueError):
            importance = 0.6
        importance = max(0.0, min(1.0, importance))

        ttl = None
        if memory_type == "event":
            try:
                hours = float(item.get("ttl_hours") or 24)
            except (TypeError, ValueError):
                hours = 24
            from datetime import datetime, timedelta

            ttl = datetime.now() + timedelta(hours=max(1.0, hours))

        out.append(
            MemoryCreate(
                content=body,
                type=memory_type,
                importance=importance,
                source="extractor",
                ttl=ttl,
            )
        )
    return out


async def extract_memories(
    model: Any,
    turns: list[str],
    existing: list[str],
) -> list[MemoryCreate]:
    """调 LLM 抽取；任何异常都吞掉，返回空列表。"""
    if not turns:
        return []
    existing_block = "\n".join(f"- {text}" for text in existing[:20]) or "（无）"
    user_text = (
        "已有记忆：\n"
        f"{existing_block}\n\n"
        "本轮对话：\n"
        + "\n---\n".join(turns)
    )
    try:
        response = await model.ainvoke(
            [
                SystemMessage(content=EXTRACT_SYSTEM_PROMPT),
                HumanMessage(content=user_text),
            ]
        )
    except Exception:
        return []
    return parse_extracted(getattr(response, "content", ""))
