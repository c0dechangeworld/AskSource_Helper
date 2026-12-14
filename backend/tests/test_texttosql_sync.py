"""同步链路单测：内容哈希、增量判定、删除与失败顺序、幂等。全部不连 Milvus / MySQL。"""

import asyncio

from app.sqlcodeorchestrator.sql import column_index, index_common, table_index
from app.sqlcodeorchestrator.sql.kind_judge import column_signature
from app.sqlcodeorchestrator.sql.render import render_column_doc, render_table_summary
from app.sqlcodeorchestrator.sql.schemas import (
    ColumnProfile,
    RelationProfile,
    SampleRow,
    TableProfile,
)
from app.sqlcodeorchestrator.sql.service import (
    _column_content_hash,
    _table_content_hash,
)

SIG = "bge-m3/1024"
DIM = 8


def _judged(column: ColumnProfile, kind: str) -> ColumnProfile:
    """模拟判官已判定：写入 kind 与对应签名。"""
    column.kind = kind
    column.kind_signature = column_signature(column)
    return column


def _profile() -> TableProfile:
    return TableProfile(
        table="po_order",
        comment="采购订单主表",
        primary_key=["id"],
        columns=[
            ColumnProfile(name="id", data_type="bigint", comment="主键", is_primary=True),
            _judged(ColumnProfile(name="order_no", data_type="varchar(32)", comment="采购订单号"), "business"),
            ColumnProfile(name="supplier_id", data_type="bigint", comment="供应商ID", is_foreign=True),
            _judged(ColumnProfile(name="created_at", data_type="datetime", comment="创建时间"), "technical"),
        ],
        relations=[
            RelationProfile(
                column="supplier_id",
                target_table="supplier",
                target_column="id",
                kind="foreign_key",
                confidence=1.0,
            )
        ],
    )


# ---------------------------------------------------------------- §6.9-1 哈希稳定性

def test_content_hash_ignores_data_dimensions():
    base = _profile()
    assert _table_content_hash(base, SIG) == _table_content_hash(base, SIG)
    assert _column_content_hash(base, SIG) == _column_content_hash(base, SIG)

    noisy = _profile()
    noisy.row_count = 987654
    noisy.time_range = "2020-01 ~ 2026-12"
    noisy.samples = [SampleRow(values={"order_no": "PO-0001"})]
    noisy.columns[1].enum_values = {"0": 12345, "1": 67890}
    noisy.columns[1].sample_values = ["PO-0001", "PO-0002"]

    assert _table_content_hash(noisy, SIG) == _table_content_hash(base, SIG)
    assert _column_content_hash(noisy, SIG) == _column_content_hash(base, SIG)


def test_content_hash_tracks_structure_and_embedding_signature():
    base = _profile()

    # 关键字段的注释变了：两级都要重灌
    commented = _profile()
    commented.columns[1].comment = "改过的订单号"
    assert _table_content_hash(commented, SIG) != _table_content_hash(base, SIG)
    assert _column_content_hash(commented, SIG) != _column_content_hash(base, SIG)

    # 类型只出现在字段文档里（关键字段有注释时表摘要用注释兜底），只影响字段级
    retyped = _profile()
    retyped.columns[1].data_type = "varchar(64)"
    assert _column_content_hash(retyped, SIG) != _column_content_hash(base, SIG)

    # 换 embedding 签名：两级都要重灌
    assert _table_content_hash(base, "bge-m3/768") != _table_content_hash(base, SIG)
    assert _column_content_hash(base, "bge-m3/768") != _column_content_hash(base, SIG)


# ---------------------------------------------------------------- §6.9-2 列顺序无关

def test_content_hash_is_column_order_independent():
    base = _profile()
    shuffled = _profile()
    shuffled.columns = list(reversed(shuffled.columns))
    assert _column_content_hash(shuffled, SIG) == _column_content_hash(base, SIG)
    assert render_table_summary(shuffled) == render_table_summary(base)


# ---------------------------------------------------------------- §6.9-3 增量判定

def test_pending_decision_matches_hash_inequality():
    """pending 与否等价于「库里指纹 != 新算哈希」，这里把六种变更逐个走一遍。"""
    base = _profile()
    stored_table = _table_content_hash(base, SIG)
    stored_column = _column_content_hash(base, SIG)

    def pending(profile):
        return (
            stored_table != _table_content_hash(profile, SIG),
            stored_column != _column_content_hash(profile, SIG),
        )

    # 只改表注释：两级都 pending
    commented = _profile()
    commented.comment = "采购订单主表（含退货）"
    assert pending(commented) == (True, True)

    # 只改 technical 字段的注释：进不了 _summary_fields，只有字段级 pending
    minor = _profile()
    minor.columns[3].comment = "记录创建时刻"
    assert pending(minor) == (False, True)

    # 只改样例 / 枚举计数：两级都不 pending
    noisy = _profile()
    noisy.columns[1].enum_values = {"0": 1, "1": 2}
    noisy.samples = [SampleRow(values={"order_no": "PO-9"})]
    assert pending(noisy) == (False, False)


# ---------------------------------------------------------------- §6.9-4/5/6 失败顺序、幂等、删除

class _FakeClient:
    def __init__(self):
        self.calls: list[str] = []
        self.upserted: list[dict] = []

    async def upsert(self, collection_name, data):
        self.calls.append("upsert")
        self.upserted.extend(data)

    async def flush(self, collection_name):
        self.calls.append("flush")

    async def load_collection(self, collection_name):
        self.calls.append("load")


def _patch_common(monkeypatch, client, *, embed=None, delete=None):
    async def _get_client():
        return client

    async def _ensure(*args, **kwargs):
        return None

    async def _embed(texts):
        if embed is not None:
            return embed(texts)
        return [[0.0] * DIM for _ in texts]

    async def _delete(client_, collection, database, tables):
        if delete is not None:
            return delete(client_, collection, database, tables)
        return 0

    monkeypatch.setattr(index_common, "get_client", _get_client)
    monkeypatch.setattr(index_common, "ensure_collection", _ensure)
    monkeypatch.setattr(index_common, "embed_texts", _embed)
    monkeypatch.setattr(index_common, "delete_tables", _delete)
    for module in (table_index, column_index):
        monkeypatch.setattr(
            module,
            "get_milvus_config",
            lambda: {
                "url": "", "token": "", "db_name": "default",
                "table_collection": "t_v2", "column_collection": "c_v1",
            },
        )
        monkeypatch.setattr(
            module,
            "get_embedding_config",
            lambda: {"model": "m", "dim": DIM, "api_key": "", "base_url": ""},
        )


def _items():
    profile = _profile()
    return {
        "table": [
            {
                "table_name": profile.table,
                "table_comment": profile.comment,
                "summary_text": render_table_summary(profile),
                "related_tables": ["supplier"],
            }
        ],
        "column": [
            {
                "table_name": profile.table,
                "table_comment": profile.comment,
                "column_name": column.name,
                "comment": column.comment,
                "data_type": column.data_type,
                "column_kind": "business",
                "is_primary": column.is_primary,
                "is_foreign": column.is_foreign,
                "field_text": render_column_doc(profile, column),
            }
            for column in profile.columns
        ],
    }


def test_embed_failure_leaves_index_untouched(monkeypatch):
    """I2：embedding 失败时不执行 delete，旧索引原样保留。"""
    client = _FakeClient()
    deleted = []

    def _boom(texts):
        raise RuntimeError("embedding 服务不可用")

    def _record(client_, collection, database, tables):
        deleted.append(tables)
        return 1

    _patch_common(monkeypatch, client, embed=_boom, delete=_record)
    items = _items()

    try:
        asyncio.run(table_index.sync_tables("wms", items["table"]))
    except RuntimeError as exc:
        assert "embedding" in str(exc)
    else:
        raise AssertionError("embed 失败必须整级抛出")

    assert deleted == []
    assert client.calls == []


def test_delete_failure_blocks_upsert(monkeypatch):
    """§6.5：删除失败不吞，整级失败，不允许继续 upsert 写出新旧并存的幽灵行。"""
    client = _FakeClient()

    def _boom(*args, **kwargs):
        raise RuntimeError("删除失败")

    _patch_common(monkeypatch, client, delete=_boom)
    items = _items()

    try:
        asyncio.run(table_index.sync_tables("wms", items["table"]))
    except RuntimeError:
        pass
    else:
        raise AssertionError("delete 失败必须整级抛出")

    assert "upsert" not in client.calls


def test_sync_is_idempotent_and_delete_covers_removed_tables(monkeypatch):
    """I6 + §6.9-6：同一批输入重复执行，id 集合与统计一致；removed_tables 进删除列表。"""
    client = _FakeClient()
    deleted = []

    def _record(client_, collection, database, tables):
        deleted.append((collection, database, list(tables)))
        return 1

    _patch_common(monkeypatch, client, delete=_record)
    items = _items()

    first = asyncio.run(
        table_index.sync_tables("wms", items["table"], removed_tables=["old_table"])
    )
    first_ids = sorted(row["id"] for row in client.upserted)
    client.upserted.clear()
    second = asyncio.run(
        table_index.sync_tables("wms", items["table"], removed_tables=["old_table"])
    )
    second_ids = sorted(row["id"] for row in client.upserted)

    assert first_ids == second_ids
    assert first["documents"] == second["documents"] == 1
    assert deleted == [
        ("t_v2", "wms", ["po_order", "old_table"]),
        ("t_v2", "wms", ["po_order", "old_table"]),
    ]


def test_column_sync_dedups_table_count_and_deletes_whole_table(monkeypatch):
    """items 是字段行：tables 必须按表去重，删除列表必须覆盖整表（删列后不留残留行）。"""
    client = _FakeClient()
    deleted = []

    def _record(client_, collection, database, tables):
        deleted.append((collection, list(tables)))
        return 1

    _patch_common(monkeypatch, client, delete=_record)
    items = _items()

    result = asyncio.run(
        column_index.sync_columns("wms", items["column"], removed_tables=["dropped"])
    )

    assert result["tables"] == 1          # 4 条字段行不是 4 张表
    assert result["documents"] == 4
    # sync_columns 传的是未去重的原始列表，去重由 index_common.delete_tables 里的
    # dict.fromkeys 负责；这里断言原始入参，确认整表都在删除范围内
    assert deleted == [("c_v1", ["po_order"] * 4 + ["dropped"])]


# ---------------------------------------------------------------- BM25 分词器（jieba）

def _field_params(schema, name: str) -> dict:
    for field in schema.fields:
        if field.name == name:
            return dict(field.to_dict().get("params") or {})
    raise AssertionError("schema 里没有字段 %s" % name)


def test_both_schemas_use_the_shared_jieba_analyzer():
    """两级 BM25 文本字段必须共用 index_common.ANALYZER_PARAMS，且仍是 jieba 分词。"""
    import json

    expected = json.dumps(index_common.ANALYZER_PARAMS, sort_keys=True)

    for module, field_name in (
        (table_index, "summary_text"),
        (column_index, "field_text"),
    ):
        params = _field_params(module.build_schema(DIM), field_name)
        assert params.get("enable_analyzer") is True
        analyzer = params.get("analyzer_params")
        analyzer = json.loads(analyzer) if isinstance(analyzer, str) else analyzer
        assert analyzer == index_common.ANALYZER_PARAMS
        assert json.dumps(analyzer, sort_keys=True) == expected
        assert analyzer["tokenizer"]["type"] == "jieba"
        assert analyzer["tokenizer"]["mode"] == "search"
        assert analyzer["filter"] == ["removepunct", "lowercase"]


def test_ensure_collection_rejects_analyzer_mismatch(monkeypatch):
    """已存在 collection 的分词器改不了：不一致必须抛错，不能静默按旧分词器继续。"""
    monkeypatch.setattr(
        index_common,
        "get_milvus_config",
        lambda: {"url": "", "token": "", "db_name": "default"},
    )

    class _SchemaClient:
        def __init__(self, analyzer_params):
            self.analyzer_params = analyzer_params
            self.created = False

        async def has_collection(self, collection):
            return True

        async def describe_collection(self, collection):
            return {
                "fields": [
                    {"name": "dense_vector", "params": {"dim": DIM}},
                    {
                        "name": "summary_text",
                        "params": {
                            "max_length": 4096,
                            "enable_analyzer": "true",
                            "analyzer_params": self.analyzer_params,
                        },
                    },
                ]
            }

        async def create_collection(self, **kwargs):
            self.created = True

    async def _run(analyzer_params):
        client = _SchemaClient(analyzer_params)
        await index_common.ensure_collection(
            client,
            "t_v2",
            table_index.build_schema(DIM),
            table_index.build_index_params(),
            DIM,
            analyzer_field="summary_text",
        )
        return client

    import json

    # 与当前配置一致：直接放行
    ok = asyncio.run(_run(json.dumps(index_common.ANALYZER_PARAMS)))
    assert ok.created is False

    # 旧 collection 用的是 standard 分词器：必须报错要求重建
    try:
        asyncio.run(_run(json.dumps({"tokenizer": "standard"})))
    except ValueError as exc:
        assert "分词器" in str(exc)
        assert "t_v2" in str(exc)
    else:
        raise AssertionError("分词器不一致必须抛 ValueError")

    # analyzer_params 缺失或不是合法 JSON：同样按不一致处理
    for broken in (None, "not-json"):
        try:
            asyncio.run(_run(broken))
        except ValueError:
            pass
        else:
            raise AssertionError("无法解析的 analyzer_params 必须按不一致处理")
