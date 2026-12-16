"""系统提示词拼装：基础提示词 + 各分段。

管理端「生成系统提示词」接口调用它拼出完整提示词并保存；运行时直接使用
已保存的提示词，不再二次拼装。生成的提示词与保存的提示词都不含当天日期
（每天变化会让前缀缓存从那一行起整段失效，hash 也按去掉日期后计算），
当前日期只由 current_datetime 工具在需要时取。
XML 分块规则见 app.xml_blocks。
"""

import hashlib
import re
from collections.abc import Iterable
from datetime import datetime
from zoneinfo import ZoneInfo

from app.xml_blocks import join_blocks, xml_block

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
# 仅用于从旧提示词中剥掉，不再新增到生成的提示词里
LEGACY_CITATION_HINT = (
    "需要最新或你无法核实的信息时调用 web_search / read_url，"
    "并在回答中用它们返回的编号 [n] 标注参考来源；"
    "不要在末尾另列“参考来源”清单，界面会单独展示。"
)
LEGACY_DEFAULT_PROMPT = (
    "你是 AskSource 助手。回答要简洁、直接；"
    "需要外部信息或执行操作时优先调用已提供的工具，不要编造结果。"
    "引用只在正文里用 [n] 标注，不要在末尾另列“参考来源”清单，界面会单独展示。"
)
_DATE_LINE_RE = re.compile(r"^<time>今天是 \d{4}-\d{2}-\d{2} 周[一二三四五六日]（北京时间）。</time>$")
# 兼容旧版裸日期，保证历史提示词重新保存时 hash 稳定
_LEGACY_DATE_LINE_RE = re.compile(r"^今天是 \d{4}-\d{2}-\d{2} 周[一二三四五六日]（北京时间）。$")


def _is_date_line(line: str) -> bool:
    stripped = line.strip()
    return bool(_DATE_LINE_RE.match(stripped) or _LEGACY_DATE_LINE_RE.match(stripped))


# 幂等剥离用：匹配分段起始标签 <tag>；未登记的 key 也认（小写字母/数字/下划线）
_SECTION_OPEN_RE = re.compile(r"^<([a-z][a-z0-9_]*)>$")

# 生成系统提示词时使用的分段标签；未列出的 key 回退到小写 key
SECTION_TAGS = {
    "identity": "identity",
    "soul": "soul",
    "agents_guide": "agents_guide",
    "skills_snapshot": "skills_snapshot",
    "user_profile": "user_profile",
    "long_term_memory": "long_term_memory",
}
_KNOWN_TAGS = set(SECTION_TAGS.values())


def section_header(key: str, trust_level: str, hint: str | None = None) -> str:
    """兼容旧签名：返回不带 trust_hint 的空 XML 块。

    生成系统提示词时只写正文，不再把信任提示拼进提示词。
    """
    del trust_level, hint
    tag = SECTION_TAGS.get(key, key.lower())
    return xml_block(tag)


def date_line(now: datetime | None = None) -> str:
    """旧版兼容辅助：生成 `<time>今天是 ...（北京时间）。</time>`；提示词与请求都不再拼它。"""
    moment = (now or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    text = f"今天是 {moment:%Y-%m-%d} {_WEEKDAYS[moment.weekday()]}（北京时间）。"
    return xml_block("time", text, inline=True)


def strip_trailing_date(prompt: str) -> str:
    """只去掉末尾日期，保留提示词正文和分段，用于计算稳定的 prompt hash。"""
    lines = (prompt or "").rstrip().splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and _is_date_line(lines[-1]):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).rstrip()


def compute_prompt_hash(prompt: str) -> str:
    """agent_prompts 保存时算好的稳定 hash；不含每天变化的日期行。"""
    return hashlib.sha256(strip_trailing_date(prompt).encode("utf-8")).hexdigest()


def strip_legacy_default_prompt(prompt: str) -> str:
    """生成时剥掉旧版默认文案，避免继续带进系统提示词。"""
    text = prompt or ""
    if text.startswith(LEGACY_DEFAULT_PROMPT):
        text = text[len(LEGACY_DEFAULT_PROMPT):].lstrip("\n")
    return text


def _strip_composed_suffix(prompt: str) -> str:
    """去掉已拼过的分段块、日期行和引用规则，避免保存后再生成时重复拼接。"""
    lines = prompt.rstrip().splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        match = _SECTION_OPEN_RE.match(stripped)
        # 兼容旧版 [TAG] 表头
        old = re.match(r"^\[([A-Z_]+)] .+$", stripped)
        if (match and match.group(1) in _KNOWN_TAGS) or (
            old and old.group(1).lower() in {t.lower() for t in _KNOWN_TAGS}
        ):
            lines = lines[:index]
            break
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip() == LEGACY_CITATION_HINT:
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    if lines and _is_date_line(lines[-1]):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).rstrip()


# 自定义 agent 提示词（DB 里保存的版本）可能早于工具新增，运行时统一追加这段
# 数据编排器使用规范；已包含标记的提示词（如 DEFAULT_SYSTEM_PROMPT）不重复追加。
RUNTIME_GUIDANCE_MARKER = "context 只写已确认的确定口径"
RUNTIME_TOOL_GUIDANCE = (
    "调用 data_orchestrator 时：question 写清要回答什么；context 只写已确认的确定口径"
    "（表名、字段、时间范围、过滤条件、含税与否、用户原话限定），字段名写死、"
    "不写「A 或 B」待查；只下发用户明确要求的产出，不要擅自加按供应商/仓库等可选拆分；"
    "记忆或历史中已确认不存在或为 0 的检查项直接写结论，不再让编排器验证。"
    "拿到结果后向用户解释结论；【待确认】必须先问用户；产物下载链接原样保留，"
    "不要改写、省略或编造文件名。"
)


def with_runtime_tool_guidance(prompt: str, tool_names: Iterable[str] | None) -> str:
    """给系统提示词补上 data_orchestrator 使用规范（对 DB 自定义提示词同样生效）。

    只在本轮实际挂载了 data_orchestrator 时追加；空提示词（表示本轮不带系统消息）
    原样返回；已有标记的提示词幂等跳过，保证前缀稳定。
    """
    if not (prompt or "").strip():
        return prompt
    if "data_orchestrator" not in set(tool_names or ()):
        return prompt
    if RUNTIME_GUIDANCE_MARKER in prompt:
        return prompt
    return join_blocks(prompt, xml_block("tool_guidance", RUNTIME_TOOL_GUIDANCE))


def build_system_prompt(
    prompt: str,
    *,
    sections: Iterable[tuple[str, str, str, str]] | None = None,
    now: datetime | None = None,
    date_line_fn=None,
) -> str:
    """把按预设顺序排列的分段拼到基础提示词后，不拼接日期或 trust_hint。

    `sections` 仍按旧签名传 (key, trust_level, content, hint)，顺序由调用方按
    priority 排好；每段只把正文写进 `<tag>` 块，trust_level / hint 不再进入提示词，
    各段之间空行分隔。函数幂等：传入已拼好的提示词会先去掉旧后缀再按当前状态重拼。
    基础提示词为空但仍传了 sections 时，只生成有正文的分段；两者都为空时返回空串。
    `now` / `date_line_fn` 仅为兼容旧调用保留，已不再参与拼装。
    """
    base = _strip_composed_suffix(prompt or "")
    section_list = list(sections or [])
    if not base.strip() and not section_list:
        return ""

    blocks = [base] if base.strip() else []
    for key, _trust, content, _hint in section_list:
        body = (content or "").rstrip()
        if not body.strip():
            continue
        tag = SECTION_TAGS.get(key, key.lower())
        blocks.append(xml_block(tag, body))
    return join_blocks(*blocks)
