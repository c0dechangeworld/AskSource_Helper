"""通用主备降级 + 熔断组件单测（app/failover.py），全程不连任何外部依赖。

守住四条容易被改断的性质：
1. 不重试：每个槽位只试一次，失败立刻切下一个；
2. 不静默降级：全部失败时 ok=False 且 value 为 None，失败记录一条不少；
3. call 与 transform 的异常都能被分类，format 类错误照样尝试下一个槽位；
4. 熔断按 key 计数、成功清零、跳过时不再调用也不产生逐次告警。
"""

import asyncio

import pytest

from app.failover import Attempt, CircuitBreaker, Slot, default_classify, run_failover


def _slots(*roles: str) -> list[Slot]:
    return [Slot(role=role, name="name-%s" % role, payload=role) for role in roles]


def _classify(exc: BaseException) -> tuple[str, str, str]:
    if isinstance(exc, ValueError):
        return ("format", str(exc), "raw:%s" % exc)
    return default_classify(exc)


# ---------------------------------------------------------------- 基本降级

def test_first_slot_success_returns_immediately():
    called: list[str] = []

    async def call(slot):
        called.append(slot.role)
        return "ok-%s" % slot.role

    result = asyncio.run(run_failover(_slots("primary", "backup"), call))
    assert result.ok is True
    assert result.value == "ok-primary"
    assert result.role == "primary"
    assert result.name == "name-primary"
    assert result.attempts == []
    assert result.skipped == []
    assert called == ["primary"]          # 不碰备用


def test_failure_switches_to_backup_without_retry():
    called: list[str] = []

    async def call(slot):
        called.append(slot.role)
        if slot.role == "primary":
            raise ConnectionError("502")
        return "ok-backup"

    result = asyncio.run(run_failover(_slots("primary", "backup"), call))
    assert result.ok is True
    assert result.value == "ok-backup"
    assert called == ["primary", "backup"]           # 各只试一次，没有重试
    assert [(a.role, a.error_type) for a in result.attempts] == [("primary", "unavailable")]
    assert result.alerts[0]["message"].startswith("ConnectionError")


def test_all_slots_fail_returns_not_ok_and_keeps_every_attempt():
    async def call(slot):
        raise TimeoutError("黑洞")

    result = asyncio.run(run_failover(_slots("primary", "backup"), call))
    assert result.ok is False
    assert result.value is None                       # 绝不编造结果
    assert [a.role for a in result.attempts] == ["primary", "backup"]
    assert all(a.error_type == "unavailable" for a in result.attempts)


def test_empty_slots_returns_not_ok():
    result = asyncio.run(run_failover([], lambda slot: None))
    assert result.ok is False
    assert result.attempts == []


# ---------------------------------------------------------------- transform 与分类

def test_transform_error_is_classified_and_still_tries_next_slot():
    """解析失败不能阻止尝试备用槽位，但必须留一条 format 记录。"""
    async def call(slot):
        return "raw-%s" % slot.role

    def transform(raw):
        if raw == "raw-primary":
            raise ValueError("不是合法 JSON")
        return {"parsed": raw}

    result = asyncio.run(
        run_failover(_slots("primary", "backup"), call, transform=transform, classify=_classify)
    )
    assert result.ok is True
    assert result.value == {"parsed": "raw-backup"}
    assert [(a.role, a.error_type, a.raw) for a in result.attempts] == [
        ("primary", "format", "raw:不是合法 JSON")
    ]


def test_transform_success_value_is_returned():
    async def call(slot):
        return "  42  "

    result = asyncio.run(
        run_failover(_slots("primary"), call, transform=lambda raw: int(raw.strip()))
    )
    assert result.ok is True
    assert result.value == 42


def test_default_classify_marks_everything_unavailable():
    error_type, message, raw = default_classify(KeyError("k"))
    assert error_type == "unavailable"
    assert message.startswith("KeyError")
    assert raw == ""


# ---------------------------------------------------------------- 熔断

def test_breaker_trips_after_threshold_and_skips_slot():
    called: list[str] = []

    async def call(slot):
        called.append(slot.role)
        if slot.role == "primary":
            raise ConnectionError("黑洞")
        return "ok"

    breaker = CircuitBreaker(threshold=2)
    for _ in range(3):
        result = asyncio.run(
            run_failover(_slots("primary", "backup"), call, breaker=breaker)
        )
        assert result.ok is True

    assert called == ["primary", "backup", "primary", "backup", "backup"]
    assert breaker.is_open("primary") is True
    assert result.skipped == ["primary"]              # 第三次不再碰主槽位
    assert result.attempts == []                      # 跳过不产生逐次告警


def test_breaker_resets_on_success():
    state = {"fail": True}

    async def call(slot):
        if state["fail"]:
            raise ConnectionError("抖动")
        return "ok"

    breaker = CircuitBreaker(threshold=2)
    asyncio.run(run_failover(_slots("primary"), call, breaker=breaker))
    assert breaker.failures["primary"] == 1
    assert breaker.is_open("primary") is False

    state["fail"] = False
    asyncio.run(run_failover(_slots("primary"), call, breaker=breaker))
    assert "primary" not in breaker.failures           # 成功清零
    assert breaker.is_open("primary") is False


def test_breaker_tripped_alerts_one_per_key():
    async def call(slot):
        raise ConnectionError("502")

    breaker = CircuitBreaker(threshold=1)
    asyncio.run(run_failover(_slots("primary", "backup"), call, breaker=breaker))
    asyncio.run(run_failover(_slots("primary", "backup"), call, breaker=breaker))

    alerts = breaker.tripped_alerts({"primary": "m-primary", "backup": "m-backup"})
    assert [a["role"] for a in alerts] == ["primary", "backup"]
    assert alerts[0]["name"] == "m-primary"
    assert "熔断" in alerts[0]["message"]


def test_breaker_all_slots_tripped_returns_not_ok():
    async def call(slot):
        raise ConnectionError("502")

    breaker = CircuitBreaker(threshold=1)
    asyncio.run(run_failover(_slots("primary", "backup"), call, breaker=breaker))
    result = asyncio.run(
        run_failover(_slots("primary", "backup"), call, breaker=breaker)
    )
    assert result.ok is False
    assert result.value is None
    assert sorted(result.skipped) == ["backup", "primary"]


def test_breaker_threshold_is_clamped_to_one():
    breaker = CircuitBreaker(threshold=0)
    assert breaker.threshold == 1


def test_attempt_as_dict_truncates_raw():
    attempt = Attempt(role="primary", name="m", error_type="format",
                      message="bad", raw="x" * 5000)
    assert len(attempt.as_dict()["raw"]) == 2000
