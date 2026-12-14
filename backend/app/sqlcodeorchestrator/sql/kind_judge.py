"""字段类别判官：把「这个字段是业务字段还是技术字段」交给 LLM 判定。

主备降级与熔断不在本模块实现，统一走 app.failover：
- 不做重试：底层 openai SDK 已有 2 次指数退避重试（实测 500 时共 3 次请求）；
  判官层再套一层只会让同步接口的等待时间翻倍。失败立刻切备用模型。
- 不做静默降级：主备都失败 → 字段保持 unknown 并告警，绝不回退字段名黑名单。
- 回复格式错误是「提示词或解析代码有问题」的信号：产生 format 告警
  （带原始回复片段），同时仍会尝试备用模型。
- 判定结果按签名缓存：签名 = 提示词版本 + 字段名 + 类型 + 注释。
  签名不变不重判，否则模型输出抖动会让内容哈希反复变化、向量反复全量重灌。
- 熔断只在一次刷新内生效：同一模型连续失败达到阈值，剩余表不再尝试它。

relation（外键 / 推断关联）由数据库事实决定，不交给模型判。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.failover import Attempt, CircuitBreaker, Slot, run_failover

from .config import get_judge_config
from .schemas import ColumnProfile, TableProfile

logger = logging.getLogger(__name__)

# 提示词或解析规则一改就递增：旧缓存全部失效重判。
PROMPT_VERSION = "v1"

ALLOWED_KINDS = ("business", "technical")

SYSTEM_PROMPT = """\
你是数据库字段分类专家。给定一张表和它的字段清单，判断每个字段属于哪一类：

- business：承载业务含义的字段。用户会拿它提问、筛选、统计。
  例：单据编号、金额、数量、单价、状态、类型、名称、日期、客户、供应商、仓库、物料、批次。
- technical：运维 / 审计 / 技术实现用的字段。用户几乎不会拿它提问。
  例：自增主键 ID、创建时间、更新时间、创建人、修改人、删除标记、乐观锁版本号、
  租户 ID、排序号、备注。

判据优先级：
1. 看字段注释的业务含义，注释优先于字段名。
2. 注释缺失或含糊时，再看字段名与类型。
3. 拿不准时判 business：漏掉业务字段的代价（用户问不到）大于多留一个技术字段。

只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块：
{"kinds": {"<字段名>": "business" | "technical", ...}}

要求：
- 必须覆盖输入里给出的每一个字段名，一个都不能少；
- 不要输出输入里不存在的字段名；
- 值只能是 business 或 technical。
"""

USER_TEMPLATE = """\
表名：{table}
表注释：{comment}
字段清单：
{columns}
"""


class JudgeUnavailable(Exception):
    """模型不可用（网络 / 超时 / 5xx / 未配置）。可换备用模型重试。"""


class JudgeFormatError(Exception):
    """模型回复格式不合规：需要管理员改提示词或解析代码。"""

    def __init__(self, message: str, raw: str = "") -> None:
        super().__init__(message)
        self.raw = raw[:2000]


@dataclass(slots=True)
class TableJudgeResult:
    """一张表的判定结果；ok=False 时 kinds 为空，字段保持 unknown。"""

    table: str
    ok: bool
    kinds: dict[str, str] = field(default_factory=dict)
    model: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    # 本表因熔断被跳过的角色；不产生逐表告警（避免刷屏），
    # 熔断本身由 CircuitBreaker 在触发时记一条
    skipped: list[str] = field(default_factory=list)

    @property
    def alerts(self) -> list[dict[str, Any]]:
        return [attempt.as_dict() for attempt in self.attempts]


def column_signature(column: ColumnProfile) -> str:
    """判定输入签名：提示词版本 + 字段名 + 类型 + 注释。"""
    payload = "|".join(
        [PROMPT_VERSION, column.name, column.data_type, column.comment or ""]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def needs_judge(column: ColumnProfile) -> bool:
    """缓存是否失效：没判过，或签名已变。"""
    return column.kind not in ALLOWED_KINDS or column.kind_signature != column_signature(column)


def _column_line(column: ColumnProfile) -> str:
    flags = [column.data_type]
    if not column.nullable:
        flags.append("非空")
    if column.key:
        flags.append("索引 " + column.key)
    if column.is_primary:
        flags.append("主键")
    comment = column.comment or "（无注释）"
    return "- %s（%s）：%s" % (column.name, "，".join(flags), comment)


def build_messages(profile: TableProfile, columns: list[ColumnProfile]) -> list[dict[str, str]]:
    body = USER_TEMPLATE.format(
        table=profile.table,
        comment=profile.comment or "（无注释）",
        columns="\n".join(_column_line(column) for column in columns),
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": body},
    ]


def _extract_json(text: str) -> dict[str, Any]:
    """严格解析：只接受一个 JSON 对象；允许前后空白与 ```json 包裹。

    不做「从自然语言里抠 JSON」的宽松处理：模型一旦开始写解释文字，
    说明提示词约束失效，必须让管理员看见，而不是悄悄容忍。
    """
    raw = (text or "").strip()
    if not raw:
        raise JudgeFormatError("模型返回空内容", raw)
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, flags=re.S)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise JudgeFormatError("回复不是合法 JSON：%s" % exc, text) from exc
    if not isinstance(payload, dict):
        raise JudgeFormatError("回复顶层不是 JSON 对象", text)
    return payload


def parse_reply(text: str, columns: list[ColumnProfile]) -> dict[str, str]:
    """把模型回复解析成 {字段名: kind}；任何不合规都抛 JudgeFormatError。"""
    payload = _extract_json(text)
    kinds = payload.get("kinds")
    if not isinstance(kinds, dict):
        raise JudgeFormatError("回复缺少 kinds 对象", text)

    expected = {column.name for column in columns}
    missing = sorted(expected - set(kinds))
    extra = sorted(set(kinds) - expected)
    if missing:
        raise JudgeFormatError("回复缺少字段：%s" % "、".join(missing[:10]), text)
    if extra:
        raise JudgeFormatError("回复多出字段：%s" % "、".join(extra[:10]), text)

    out: dict[str, str] = {}
    for name, kind in kinds.items():
        value = str(kind).strip().lower()
        if value not in ALLOWED_KINDS:
            raise JudgeFormatError(
                "字段 %s 的类别非法：%r（只允许 %s）"
                % (name, kind, " / ".join(ALLOWED_KINDS)),
                text,
            )
        out[name] = value
    return out


def _build_client(slot: dict[str, str]) -> Any:
    """按槽位配置建 chat 模型；配置不全直接当不可用。"""
    if not (slot.get("base_url") and slot.get("api_key") and slot.get("model")):
        raise JudgeUnavailable("判官模型未配置完整（base_url / api_key / model）")
    from app.settings.llm import build_model

    return build_model(
        "custom",
        slot["model"],
        False,
        api_key=slot["api_key"],
        base_url=slot["base_url"],
    )


async def _call_model(
    slot: dict[str, str], messages: list[dict[str, str]], timeout: float
) -> str:
    model = _build_client(slot)
    try:
        response = await asyncio.wait_for(model.ainvoke(messages), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise JudgeUnavailable("调用超时（%.0fs）" % timeout) from exc
    except JudgeUnavailable:
        raise
    except Exception as exc:  # 网络 / 鉴权 / 5xx 一律当不可用，交给备用模型
        raise JudgeUnavailable("%s: %s" % (exc.__class__.__name__, exc)) from exc

    content = getattr(response, "content", response)
    if isinstance(content, list):  # 有的网关把内容拆成分段
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content)


def _classify(exc: BaseException) -> tuple[str, str, str]:
    """把判官链路的异常归类：格式错误要带原始回复片段，让管理员能改提示词。"""
    if isinstance(exc, JudgeFormatError):
        return ("format", str(exc), exc.raw)
    return ("unavailable", str(exc), "")


async def judge_table(
    profile: TableProfile,
    columns: list[ColumnProfile],
    *,
    config: dict[str, Any] | None = None,
    breaker: CircuitBreaker | None = None,
) -> TableJudgeResult:
    """判定一张表的字段类别：主模型 → 备用模型，主备都失败则 ok=False。

    主备降级、失败分类、熔断全部交给 app.failover.run_failover：
    本函数只负责「发什么消息」和「怎么解析回复」。
    """
    cfg = config or get_judge_config()
    result = TableJudgeResult(table=profile.table, ok=False)
    if not columns:
        result.ok = True
        return result
    if not cfg.get("judge_configured"):
        result.attempts.append(
            Attempt(
                role="primary",
                name="",
                error_type="unavailable",
                message="判官模型未配置（需要 TEXTTOSQL_JUDGE_PRIMARY_*）",
            )
        )
        return result

    messages = build_messages(profile, columns)
    slots = [Slot(role="primary", name=cfg["primary"].get("model", ""), payload=cfg["primary"])]
    if cfg.get("backup_configured"):
        slots.append(
            Slot(role="backup", name=cfg["backup"].get("model", ""), payload=cfg["backup"])
        )
    timeout = float(cfg.get("timeout") or 20.0)

    async def _call(slot: Slot) -> str:
        return await _call_model(slot.payload, messages, timeout)

    outcome = await run_failover(
        slots,
        _call,
        transform=lambda text: parse_reply(text, columns),
        breaker=breaker,
        classify=_classify,
        context=profile.table,
    )

    result.ok = outcome.ok
    result.kinds = outcome.value if outcome.ok else {}
    result.model = outcome.name
    result.attempts = outcome.attempts
    result.skipped = outcome.skipped
    return result


def apply_result(columns: list[ColumnProfile], result: TableJudgeResult) -> int:
    """把判定结果写回列画像；返回实际更新的列数。

    判定失败时不动任何列：保持原有缓存（可能是上一版签名的结果），
    不写空值覆盖已有判定。
    """
    if not result.ok:
        return 0
    updated = 0
    for column in columns:
        kind = result.kinds.get(column.name)
        if not kind:
            continue
        signature = column_signature(column)
        if column.kind == kind and column.kind_signature == signature:
            continue
        column.kind = kind
        column.kind_signature = signature
        updated += 1
    return updated
