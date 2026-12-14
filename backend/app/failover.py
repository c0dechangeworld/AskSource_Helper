"""主备降级 + 熔断的通用组件。

适用场景：任何一个「有主备两套外部依赖、失败必须留痕、不能静默降级」的调用。
判官（LLM 判字段类别）是第一个使用者；embedding、外部检索等同样可以直接套用。

三条硬约束（改动前先读）：
1. 不做重试。底层 SDK（openai 默认 max_retries=2）已有指数退避重试，
   这一层再套一遍只会让同步接口的等待时间翻倍。失败立刻切下一个槽位。
2. 不做静默降级。所有槽位都失败就返回 ok=False + 完整失败记录，
   由调用方决定「保持 unknown / 保持旧值 / 抛错」，组件自己绝不编造结果。
3. 熔断只在一次运行内生效，不跨调用记忆：依赖恢复后下次调用自然重试。

为什么需要熔断：调用方常在一个同步请求里串行跑几十上百次（判官是 34 张表）。
网关黑洞时「每次都等满超时」会把一次点击拖成几十分钟；熔断把最坏耗时
压到 threshold × 超时，剩余调用直接走备用槽位。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

logger = logging.getLogger(__name__)

# 分类器返回 (error_type, message, raw)；raw 用于把原始响应片段带给管理员
ClassifyFn = Callable[[BaseException], "tuple[str, str, str]"]


def default_classify(exc: BaseException) -> tuple[str, str, str]:
    """默认分类：任何异常都归为 unavailable。"""
    return ("unavailable", "%s: %s" % (exc.__class__.__name__, exc), "")


@dataclass(slots=True)
class Slot:
    """一个可尝试的槽位。payload 由调用方定义（模型配置、连接串……）。"""

    role: str            # primary / backup / …，熔断按它计数
    name: str = ""       # 展示名（模型名、端点名），用于告警
    payload: Any = None


@dataclass(slots=True)
class Attempt:
    """一次槽位调用的失败记录。"""

    role: str
    name: str
    error_type: str      # 由 classify 决定：unavailable / format / …
    message: str
    raw: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "name": self.name,
            "error_type": self.error_type,
            "message": self.message,
            "raw": self.raw[:2000],
        }


@dataclass(slots=True)
class FailoverResult:
    """一次主备调用的结果；ok=False 时 value 为 None。"""

    ok: bool
    value: Any = None
    role: str = ""
    name: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    # 因熔断被跳过的角色：不产生逐次告警（避免刷屏），熔断本身由 CircuitBreaker 记一条
    skipped: list[str] = field(default_factory=list)

    @property
    def alerts(self) -> list[dict[str, Any]]:
        return [attempt.as_dict() for attempt in self.attempts]


class CircuitBreaker:
    """按 key（通常是角色）计数的熔断器。

    同一 key 连续失败 threshold 次即熔断，本次运行内不再尝试它；
    成功一次立即清零——偶发抖动不该让后面几十次调用都被熔断。
    """

    def __init__(self, threshold: int = 2) -> None:
        self.threshold = max(1, int(threshold))
        self.failures: dict[str, int] = {}
        self.tripped: dict[str, str] = {}

    def is_open(self, key: str) -> bool:
        return key in self.tripped

    def record_failure(self, key: str, reason: str) -> bool:
        """记一次失败；返回本次是否刚触发熔断。"""
        if key in self.tripped:
            return False
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        if count >= self.threshold:
            self.tripped[key] = reason
            return True
        return False

    def record_success(self, key: str) -> None:
        self.failures.pop(key, None)

    def tripped_alerts(self, names: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """已熔断的 key 各一条告警（不是每次调用一条）。"""
        lookup = names or {}
        return [
            {
                "role": key,
                "name": lookup.get(key, ""),
                "error_type": "unavailable",
                "message": "连续失败 %d 次，本次运行已熔断：%s"
                % (self.failures.get(key, self.threshold), reason),
                "raw": "",
            }
            for key, reason in self.tripped.items()
        ]


async def run_failover(
    slots: Sequence[Slot],
    call: Callable[[Slot], Awaitable[Any]],
    *,
    transform: Callable[[Any], Any] | None = None,
    breaker: CircuitBreaker | None = None,
    classify: ClassifyFn = default_classify,
    context: str = "",
) -> FailoverResult:
    """按顺序尝试槽位，第一个成功即返回；全部失败返回 ok=False。

    call(slot) 负责真正发起调用；transform(raw) 负责把原始结果转成业务值
    （解析、校验）。两者抛出的异常都交给 classify 归类并记成一次失败，
    所以「模型不可用」和「回复格式不合规」能被区分开，同时都不会阻止尝试下一个槽位。

    context 只用于日志，方便定位是哪一张表 / 哪一次调用。
    """
    result = FailoverResult(ok=False)
    if not slots:
        return result

    for slot in slots:
        if breaker is not None and breaker.is_open(slot.role):
            # 熔断中：不再等满超时，直接跳到下一个槽位
            result.skipped.append(slot.role)
            continue
        try:
            raw = await call(slot)
            value = transform(raw) if transform is not None else raw
        except Exception as exc:
            error_type, message, raw_excerpt = classify(exc)
            result.attempts.append(
                Attempt(
                    role=slot.role,
                    name=slot.name,
                    error_type=error_type,
                    message=message,
                    raw=raw_excerpt,
                )
            )
            log = logger.error if error_type == "format" else logger.warning
            log(
                "主备调用失败（%s / %s / %s）：%s%s",
                context or "-", slot.role, slot.name or "-", message,
                "；原始响应片段：%s" % raw_excerpt[:500] if raw_excerpt else "",
            )
            if breaker is not None and breaker.record_failure(slot.role, message):
                logger.error(
                    "槽位 %s 已熔断，本次运行不再尝试（%s）", slot.role, context or "-"
                )
            continue

        if breaker is not None:
            breaker.record_success(slot.role)
        result.ok = True
        result.value = value
        result.role = slot.role
        result.name = slot.name
        return result

    return result
