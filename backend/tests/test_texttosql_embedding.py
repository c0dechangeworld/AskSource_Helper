"""embedding 主备降级 / 超时 / 熔断 / 维度校验单测（全程不连模型）"""

import asyncio

import pytest

from app.failover import CircuitBreaker
from app.sqlcodeorchestrator.sql import index_common
from app.sqlcodeorchestrator.sql.index_common import EmbeddingUnavailable, embed_texts

DIM = 4


def _cfg(*, primary=True, backup=True, timeout=5.0, threshold=2):
    return {
        "model": "m-primary",
        "dim": DIM,
        "base_url": "https://PRIMARY" if primary else "",
        "api_key": "k" if primary else "",
        "primary": {
            "base_url": "https://PRIMARY" if primary else "",
            "api_key": "k" if primary else "",
            "model": "m-primary",
        },
        "backup": {
            "base_url": "https://BACKUP" if backup else "",
            "api_key": "k" if backup else "",
            "model": "m-backup",
        },
        "backup_configured": backup,
        "timeout": timeout,
        "breaker_threshold": threshold,
    }


def _patch(monkeypatch, cfg, handlers):
    """handlers: {model: callable(batch) -> list[list[float]] 或 Exception}"""
    calls: list[str] = []

    async def _embed_batch(slot, batch, timeout):
        name = (slot.payload or {}).get("model", "")
        calls.append(name)
        handler = handlers[name]
        outcome = handler(batch) if callable(handler) else handler
        if asyncio.iscoroutine(outcome):
            outcome = await outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(index_common, "get_embedding_config", lambda: cfg)
    monkeypatch.setattr(index_common, "_embed_batch", _embed_batch)
    return calls


def _vec(n: int = 1) -> list[list[float]]:
    return [[0.1] * DIM for _ in range(n)]


# ---------------------------------------------------------------- 基本路径

def test_empty_texts_short_circuits(monkeypatch):
    calls = _patch(monkeypatch, _cfg(), {"m-primary": lambda b: _vec(len(b))})
    assert asyncio.run(embed_texts([])) == []
    assert calls == []


def test_primary_success_never_touches_backup(monkeypatch):
    calls = _patch(monkeypatch, _cfg(), {"m-primary": lambda b: _vec(len(b))})
    vectors = asyncio.run(embed_texts(["a", "b"]))
    assert len(vectors) == 2
    assert calls == ["m-primary"]


def test_unconfigured_falls_back_to_local_hash(monkeypatch):
    """一个模型都没配才回退本地哈希：这是「未配置」，不是「失败」。"""
    calls = _patch(monkeypatch, _cfg(primary=False, backup=False), {})
    vectors = asyncio.run(embed_texts(["订单"]))
    assert len(vectors) == 1 and len(vectors[0]) == DIM
    assert calls == []


# ---------------------------------------------------------------- 主备降级

def test_primary_failure_switches_to_backup(monkeypatch):
    calls = _patch(
        monkeypatch,
        _cfg(),
        {
            "m-primary": EmbeddingUnavailable("502"),
            "m-backup": lambda b: _vec(len(b)),
        },
    )
    vectors = asyncio.run(embed_texts(["a"]))
    assert len(vectors) == 1
    assert calls == ["m-primary", "m-backup"]       # 各一次，不重试


def test_both_models_fail_raises_and_never_uses_local_hash(monkeypatch):
    """配了真实模型却失败：绝不静默写哈希向量，那会让整个 collection 语义失效。"""
    _patch(
        monkeypatch,
        _cfg(),
        {
            "m-primary": EmbeddingUnavailable("502"),
            "m-backup": EmbeddingUnavailable("503"),
        },
    )
    with pytest.raises(EmbeddingUnavailable) as exc:
        asyncio.run(embed_texts(["a"]))
    message = str(exc.value)
    assert "primary" in message and "backup" in message
    assert "502" in message and "503" in message


def test_dimension_mismatch_is_format_error_and_tries_backup(monkeypatch):
    """维度与 collection 契约不符：归 format，照样尝试备用模型。"""
    calls = _patch(
        monkeypatch,
        _cfg(),
        {
            "m-primary": lambda b: [[0.1] * (DIM + 1) for _ in b],   # 维度错
            "m-backup": lambda b: _vec(len(b)),
        },
    )
    vectors = asyncio.run(embed_texts(["a"]))
    assert len(vectors) == 1 and len(vectors[0]) == DIM
    assert calls == ["m-primary", "m-backup"]


def test_dimension_mismatch_on_both_models_raises(monkeypatch):
    _patch(
        monkeypatch,
        _cfg(),
        {
            "m-primary": lambda b: [[0.1] * (DIM + 1) for _ in b],
            "m-backup": lambda b: [[0.1] * (DIM + 2) for _ in b],
        },
    )
    with pytest.raises(EmbeddingUnavailable) as exc:
        asyncio.run(embed_texts(["a"]))
    assert "format" in str(exc.value)


def test_timeout_is_reported_as_unavailable(monkeypatch):
    """超时发生在真实 _embed_batch 内（wait_for），这里打桩 OpenAIEmbeddings 验证。"""
    import langchain_openai

    class _SlowEmbeddings:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def aembed_documents(self, batch):
            await asyncio.sleep(1)
            return _vec(len(batch))

    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", _SlowEmbeddings)

    slot = index_common.Slot(
        role="primary", name="m", payload={"model": "m", "api_key": "k", "base_url": "u"}
    )
    with pytest.raises(EmbeddingUnavailable) as exc:
        asyncio.run(index_common._embed_batch(slot, ["a"], 0.01))
    assert "超时" in str(exc.value)


def test_network_error_is_reported_as_unavailable(monkeypatch):
    import langchain_openai

    class _BrokenEmbeddings:
        def __init__(self, **kwargs):
            pass

        async def aembed_documents(self, batch):
            raise ConnectionError("502")

    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", _BrokenEmbeddings)

    slot = index_common.Slot(
        role="primary", name="m", payload={"model": "m", "api_key": "k", "base_url": "u"}
    )
    with pytest.raises(EmbeddingUnavailable) as exc:
        asyncio.run(index_common._embed_batch(slot, ["a"], 5.0))
    assert "ConnectionError" in str(exc.value)


# ---------------------------------------------------------------- 熔断

def test_breaker_trips_across_batches(monkeypatch):
    """主模型连续两批失败即熔断：剩余批次不再等它。"""
    calls = _patch(
        monkeypatch,
        _cfg(),
        {
            "m-primary": EmbeddingUnavailable("黑洞"),
            "m-backup": lambda b: _vec(len(b)),
        },
    )
    breaker = CircuitBreaker(threshold=2)
    texts = ["t%d" % i for i in range(index_common.EMBED_BATCH * 3)]
    vectors = asyncio.run(embed_texts(texts, breaker=breaker))

    assert len(vectors) == len(texts)
    assert calls.count("m-primary") == 2          # 熔断后不再尝试
    assert calls.count("m-backup") == 3
    assert breaker.is_open("primary") is True
    alerts = breaker.tripped_alerts({"primary": "m-primary"})
    assert len(alerts) == 1 and "熔断" in alerts[0]["message"]


def test_breaker_resets_after_a_successful_batch(monkeypatch):
    state = {"fail": True}

    def primary(batch):
        if state["fail"]:
            raise EmbeddingUnavailable("抖动")
        return _vec(len(batch))

    _patch(monkeypatch, _cfg(backup=False), {"m-primary": primary})
    breaker = CircuitBreaker(threshold=2)

    # 单模型失败会直接抛错（不做静默降级），但失败计数要记下来
    with pytest.raises(EmbeddingUnavailable):
        asyncio.run(embed_texts(["a"], breaker=breaker))
    assert breaker.failures["primary"] == 1
    assert breaker.is_open("primary") is False

    state["fail"] = False
    asyncio.run(embed_texts(["b"], breaker=breaker))
    assert "primary" not in breaker.failures       # 成功清零
