"""字段类别判官单测：提示词、严格解析、主备降级、缓存复用（全程不连模型 / 数据库）"""

import asyncio

import pytest

from app.failover import CircuitBreaker
from app.sqlcodeorchestrator.sql import kind_judge
from app.sqlcodeorchestrator.sql.kind_judge import (
    JudgeFormatError,
    JudgeUnavailable,
    apply_result,
    build_messages,
    column_signature,
    judge_table,
    needs_judge,
    parse_reply,
)
from app.sqlcodeorchestrator.sql.render import column_kind
from app.sqlcodeorchestrator.sql.schemas import ColumnProfile, TableProfile


def _profile() -> TableProfile:
    return TableProfile(
        table="po_order",
        comment="采购订单主表",
        primary_key=["id"],
        columns=[
            ColumnProfile(name="id", data_type="bigint", comment="主键", is_primary=True),
            ColumnProfile(name="order_no", data_type="varchar(32)", comment="采购订单号"),
            ColumnProfile(name="create_user", data_type="bigint", comment="创建人ID"),
        ],
    )


def _cfg(primary=True, backup=True):
    return {
        "primary": {"base_url": "https://PRIMARY", "api_key": "k", "model": "m-primary"}
        if primary
        else {"base_url": "", "api_key": "", "model": ""},
        "backup": {"base_url": "https://BACKUP", "api_key": "k", "model": "m-backup"}
        if backup
        else {"base_url": "", "api_key": "", "model": ""},
        "timeout": 5.0,
        "judge_configured": primary,
        "backup_configured": backup,
    }


def _reply(kinds: dict[str, str]) -> str:
    import json

    return json.dumps({"kinds": kinds}, ensure_ascii=False)


# ---------------------------------------------------------------- 提示词与签名

def test_prompt_covers_every_column_and_forbids_prose():
    profile = _profile()
    messages = build_messages(profile, profile.columns)
    assert messages[0]["role"] == "system"
    body = messages[1]["content"]
    for column in profile.columns:
        assert column.name in body
    assert "business" in messages[0]["content"] and "technical" in messages[0]["content"]
    assert "只输出一个 JSON 对象" in messages[0]["content"]


def test_signature_tracks_prompt_version_name_type_and_comment():
    base = _profile().columns[1]
    assert column_signature(base) == column_signature(_profile().columns[1])

    renamed = _profile().columns[1]
    renamed.name = "bill_no"
    assert column_signature(renamed) != column_signature(base)

    retyped = _profile().columns[1]
    retyped.data_type = "varchar(64)"
    assert column_signature(retyped) != column_signature(base)

    recommented = _profile().columns[1]
    recommented.comment = "改过的注释"
    assert column_signature(recommented) != column_signature(base)


def test_needs_judge_only_when_cache_invalid():
    column = _profile().columns[1]
    assert needs_judge(column) is True          # 从未判定

    column.kind = "business"
    column.kind_signature = column_signature(column)
    assert needs_judge(column) is False

    column.comment = "注释变了"                  # 签名失效
    assert needs_judge(column) is True


# ---------------------------------------------------------------- 严格解析

def test_parse_reply_accepts_exact_json_and_fenced_json():
    columns = _profile().columns
    good = _reply({c.name: "business" for c in columns})
    assert parse_reply(good, columns)["create_user"] == "business"
    assert parse_reply("```json\n%s\n```" % good, columns)["id"] == "business"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "抱歉，我无法判断",
        "这是结果：%s" % _reply({"id": "technical", "order_no": "business",
                                "create_user": "technical"}),
        _reply({"id": "technical", "order_no": "business"}),          # 缺字段
        _reply({"id": "technical", "order_no": "business",
                "create_user": "technical", "ghost": "business"}),    # 多字段
        _reply({"id": "technical", "order_no": "business",
                "create_user": "unknown"}),                           # 类别非法
        '{"kinds": ["id", "order_no"]}',                              # kinds 不是对象
        '{"result": {}}',                                             # 缺 kinds
        "[1, 2, 3]",                                                  # 顶层不是对象
    ],
)
def test_parse_reply_rejects_everything_else(text):
    with pytest.raises(JudgeFormatError):
        parse_reply(text, _profile().columns)


def test_format_error_carries_raw_excerpt():
    raw = "抱歉，我无法判断" * 200
    with pytest.raises(JudgeFormatError) as exc:
        parse_reply(raw, _profile().columns)
    assert exc.value.raw
    assert len(exc.value.raw) <= 2000


# ---------------------------------------------------------------- 主备降级

def _patch_models(monkeypatch, handlers):
    """handlers: {model_name: callable(messages) -> str 或 Exception}"""
    calls: list[str] = []

    async def _call_model(slot, messages, timeout):
        name = slot["model"]
        calls.append(name)
        handler = handlers[name]
        outcome = handler(messages) if callable(handler) else handler
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(kind_judge, "_call_model", _call_model)
    return calls


def test_primary_success_skips_backup(monkeypatch):
    profile = _profile()
    calls = _patch_models(
        monkeypatch,
        {"m-primary": _reply({c.name: "business" for c in profile.columns})},
    )
    result = asyncio.run(judge_table(profile, profile.columns, config=_cfg()))
    assert result.ok is True
    assert result.model == "m-primary"
    assert result.alerts == []
    assert calls == ["m-primary"]


def test_primary_unavailable_falls_back_to_backup(monkeypatch):
    profile = _profile()
    calls = _patch_models(
        monkeypatch,
        {
            "m-primary": JudgeUnavailable("连接超时"),
            "m-backup": _reply({c.name: "technical" for c in profile.columns}),
        },
    )
    result = asyncio.run(judge_table(profile, profile.columns, config=_cfg()))
    assert result.ok is True
    assert result.model == "m-backup"
    assert [a["role"] for a in result.alerts] == ["primary"]
    assert result.alerts[0]["error_type"] == "unavailable"
    assert calls == ["m-primary", "m-backup"]


def test_primary_format_error_alerts_and_still_tries_backup(monkeypatch):
    """格式错误必须留痕（管理员要改提示词），但不能因此放弃备用模型。"""
    profile = _profile()
    _patch_models(
        monkeypatch,
        {
            "m-primary": "抱歉，我无法判断",
            "m-backup": _reply({c.name: "business" for c in profile.columns}),
        },
    )
    result = asyncio.run(judge_table(profile, profile.columns, config=_cfg()))
    assert result.ok is True
    assert result.model == "m-backup"
    assert [a["error_type"] for a in result.alerts] == ["format"]
    assert result.alerts[0]["role"] == "primary"
    assert result.alerts[0]["raw"]          # 原始回复片段要带上


def test_both_models_fail_keeps_columns_unknown(monkeypatch):
    """主备都失败：不回退启发式，字段保持 unknown，两条告警都要留。"""
    profile = _profile()
    _patch_models(
        monkeypatch,
        {
            "m-primary": JudgeUnavailable("503"),
            "m-backup": "不是 JSON",
        },
    )
    result = asyncio.run(judge_table(profile, profile.columns, config=_cfg()))
    assert result.ok is False
    assert result.kinds == {}
    assert [(a["role"], a["error_type"]) for a in result.alerts] == [
        ("primary", "unavailable"),
        ("backup", "format"),
    ]

    assert apply_result(profile.columns, result) == 0
    assert all(column_kind(c) == "unknown" for c in profile.columns)


def test_no_backup_configured_reports_single_alert(monkeypatch):
    profile = _profile()
    _patch_models(monkeypatch, {"m-primary": JudgeUnavailable("超时")})
    result = asyncio.run(
        judge_table(profile, profile.columns, config=_cfg(backup=False))
    )
    assert result.ok is False
    assert [a["role"] for a in result.alerts] == ["primary"]


def test_unconfigured_judge_alerts_without_calling_model(monkeypatch):
    profile = _profile()
    calls = _patch_models(monkeypatch, {})
    result = asyncio.run(
        judge_table(profile, profile.columns, config=_cfg(primary=False, backup=False))
    )
    assert result.ok is False
    assert calls == []
    assert result.alerts[0]["message"].startswith("判官模型未配置")


# ---------------------------------------------------------------- 熔断（不重试）

def test_breaker_stops_calling_a_model_after_threshold(monkeypatch):
    """同一模型连续失败达阈值后，本次刷新不再尝试它：剩余表直接走备用。"""
    profile = _profile()
    calls = _patch_models(
        monkeypatch,
        {
            "m-primary": JudgeUnavailable("网关黑洞"),
            "m-backup": _reply({c.name: "business" for c in profile.columns}),
        },
    )
    breaker = CircuitBreaker(threshold=2)

    first = asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))
    second = asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))
    third = asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))

    assert first.ok and second.ok and third.ok          # 都靠备用模型判成
    assert calls == ["m-primary", "m-backup", "m-primary", "m-backup", "m-backup"]
    assert third.skipped == ["primary"]                 # 第三次不再碰主模型
    assert third.attempts == []                         # 熔断跳过不产生逐表告警
    assert breaker.is_open("primary") is True

    alerts = breaker.tripped_alerts({"primary": "m-primary", "backup": "m-backup"})
    assert len(alerts) == 1                             # 按角色一条，不按表刷屏
    assert alerts[0]["role"] == "primary"
    assert "熔断" in alerts[0]["message"]


def test_breaker_resets_on_success(monkeypatch):
    """偶发失败不该让后面几十张表都被熔断：成功一次即清零。"""
    profile = _profile()
    good = _reply({c.name: "business" for c in profile.columns})
    state = {"fail": True}

    def primary(_messages):
        if state["fail"]:
            raise JudgeUnavailable("抖动")
        return good

    _patch_models(monkeypatch, {"m-primary": primary, "m-backup": good})
    breaker = CircuitBreaker(threshold=2)

    asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))
    assert breaker.failures.get("primary") == 1
    assert breaker.is_open("primary") is False

    state["fail"] = False
    asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))
    assert breaker.failures.get("primary") is None       # 成功清零
    assert breaker.is_open("primary") is False


def test_breaker_counts_format_errors_too(monkeypatch):
    """格式错误同样累计：提示词坏了就不该继续拿它刷几十张表。"""
    profile = _profile()
    _patch_models(monkeypatch, {"m-primary": "抱歉，我无法判断"})
    breaker = CircuitBreaker(threshold=2)

    asyncio.run(judge_table(profile, profile.columns, config=_cfg(backup=False), breaker=breaker))
    asyncio.run(judge_table(profile, profile.columns, config=_cfg(backup=False), breaker=breaker))
    assert breaker.is_open("primary") is True

    third = asyncio.run(
        judge_table(profile, profile.columns, config=_cfg(backup=False), breaker=breaker)
    )
    assert third.skipped == ["primary"]
    assert third.attempts == []


def test_breaker_tripped_both_models_leaves_columns_unknown(monkeypatch):
    """主备都熔断：字段保持 unknown，不回退启发式。"""
    profile = _profile()
    _patch_models(
        monkeypatch,
        {"m-primary": JudgeUnavailable("502"), "m-backup": JudgeUnavailable("502")},
    )
    breaker = CircuitBreaker(threshold=1)

    asyncio.run(judge_table(profile, profile.columns, config=_cfg(), breaker=breaker))
    result = asyncio.run(
        judge_table(profile, profile.columns, config=_cfg(), breaker=breaker)
    )
    assert result.ok is False
    assert sorted(result.skipped) == ["backup", "primary"]
    assert apply_result(profile.columns, result) == 0
    assert all(column_kind(c) == "unknown" for c in profile.columns)
    assert len(breaker.tripped_alerts({"primary": "m-primary", "backup": "m-backup"})) == 2


def test_judge_config_defaults_are_fast_fail():
    """默认超时 20s、熔断阈值 2：网关黑洞时不会把一次点击拖成几十分钟。"""
    from app.sqlcodeorchestrator.sql.config import get_judge_config

    cfg = get_judge_config()
    assert cfg["timeout"] == 20.0
    assert cfg["breaker_threshold"] == 2


# ---------------------------------------------------------------- 写回与下游

def test_apply_result_writes_kind_and_signature():
    profile = _profile()
    result = kind_judge.TableJudgeResult(
        table=profile.table,
        ok=True,
        kinds={c.name: ("technical" if c.name != "order_no" else "business")
               for c in profile.columns},
        model="m-primary",
    )
    assert apply_result(profile.columns, result) == 3
    kinds = {c.name: column_kind(c) for c in profile.columns}
    assert kinds == {"id": "technical", "order_no": "business", "create_user": "technical"}
    assert all(c.kind_signature for c in profile.columns)
    assert all(not needs_judge(c) for c in profile.columns)


def test_relation_columns_are_not_overridden_by_judge():
    """relation 由数据库事实决定：判官给 technical 也不能改写。"""
    profile = _profile()
    profile.columns[2].is_foreign = True
    result = kind_judge.TableJudgeResult(
        table=profile.table, ok=True,
        kinds={c.name: "technical" for c in profile.columns},
    )
    apply_result(profile.columns, result)
    assert column_kind(profile.columns[2]) == "relation"


def test_unknown_kind_is_not_treated_as_technical():
    """判官缺席时字段不能被静默降权：unknown 必须按非技术字段处理。"""
    from app.sqlcodeorchestrator.sql.recall import merge_recall

    tables = [{"table_name": "po_order", "table_comment": "订单"}]
    fields = [
        {"table_name": "po_order", "column_name": "order_no", "column_kind": "unknown",
         "column_comment": "采购订单号", "data_type": "varchar(32)"},
    ]
    hits = merge_recall(tables, fields, limit=1)
    assert hits[0].fields[0].score == 1.0     # 没有被 TECHNICAL_FIELD_WEIGHT 降权
    assert hits[0].coverage == 1 / 3          # 仍计入覆盖度
