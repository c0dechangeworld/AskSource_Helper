"""texttosql 单元测试：脱敏、枚举解析、关联推断、Markdown 渲染（不连 MySQL）

profiler 里所有对库的访问都经过 _exec(conn, sql, **params)，
所以用假 Connection 就能完整覆盖生成逻辑。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

from sqlalchemy.ext.asyncio import AsyncConnection

import app.sqlcodeorchestrator.sql.profiler as profiler
from app.sqlcodeorchestrator.sql.render import render_database, render_table
from app.sqlcodeorchestrator.sql.schemas import (
    ColumnProfile,
    DatabaseProfile,
    RelationProfile,
    SampleRow,
    TableProfile,
)


# ---------------------------------------------------------------- 脱敏

def test_mask_secrets():
    assert profiler.mask_value("sys_user", "password", "500fcf45d1df") == "***"
    assert profiler.mask_value("t", "api_key", "sk-123") == "***"


def test_mask_phone_keeps_edges():
    assert profiler.mask_value("data_consumer", "phone", "13812345678") == "138****5678"
    assert profiler.mask_value("t", "mobile", "123456") == "***"


def test_mask_email_keeps_domain():
    assert profiler.mask_value("t", "email", "admin@example.com") == "a***@example.com"


def test_mask_address_and_person():
    assert profiler.mask_value("t", "address", "北京市朝阳区中山路1号").endswith("***")
    assert profiler.mask_value("t", "contacts", "张三") == "张**"
    assert profiler.mask_value("t", "author", "李四") == "李**"


def test_mask_keeps_business_format():
    # 单号、状态码、日期、金额要原样保留，模型靠它们理解格式
    assert profiler.mask_value("po_order", "bill_no", "PO2024010100001") == "PO2024010100001"
    assert profiler.mask_value("po_order", "status", "已审核") == "已审核"
    assert profiler.mask_value("t", "bill_date", datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02 03:04:05"
    assert profiler.mask_value("t", "amount", Decimal("12.30")) == "12.30"


def test_mask_truncates_long_text():
    out = profiler.mask_value("blog_content", "content", "x" * 200)
    assert len(out) <= profiler.MAX_VALUE_LEN + 1
    assert out.endswith("…")


# ---------------------------------------------------------------- 枚举

def test_parse_enum_hint_from_comment():
    hint = profiler.parse_enum_hint("状态 0：禁用 1：正常 2：删除")
    assert hint == "0=禁用 1=正常 2=删除"


def test_parse_enum_hint_needs_two_pairs():
    assert profiler.parse_enum_hint("状态") == ""
    assert profiler.parse_enum_hint("0：禁用") == ""


def test_enum_candidate_rejects_ids_and_dates():
    assert not profiler._is_enum_candidate({"name": "id", "data_type": "bigint", "col_key": "PRI", "extra": "auto_increment"})
    assert not profiler._is_enum_candidate({"name": "shop_no", "data_type": "int", "col_key": "", "extra": ""})
    assert not profiler._is_enum_candidate({"name": "create_time", "data_type": "datetime", "col_key": "", "extra": ""})
    assert not profiler._is_enum_candidate({"name": "address", "data_type": "varchar(2000)", "col_key": "", "extra": ""})
    assert profiler._is_enum_candidate({"name": "status", "data_type": "tinyint(1)", "col_key": "", "extra": ""})


# ---------------------------------------------------------------- 假连接

class FakeConn:
    """按 SQL 片段返回预设结果的异步替身，并记录执行过的语句。

    profiler 现在依赖 AsyncConnection（aiomysql），所以 execute 必须是 async，
    返回对象仍要支持 .mappings().all()。
    """

    def __init__(self, routes):
        self.routes = routes
        self.executed: list[str] = []

    async def execute(self, sql, params=None):
        text_sql = str(sql)
        self.executed.append(text_sql)
        for needle, payload in self.routes:
            if needle in text_sql:
                return SimpleNamespace(
                    mappings=lambda: SimpleNamespace(all=lambda: payload)
                )
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: []))


def _as_conn(conn: object) -> AsyncConnection:
    """FakeConn 只实现 infer_relations 用到的方法，cast 让类型检查通过，运行期仍是替身。"""
    return cast(AsyncConnection, conn)


def test_infer_relations_prefers_real_foreign_key():
    fks = [{"table_name": "po_order_entry", "column_name": "bill_no",
            "target_table": "po_order", "target_column": "bill_no"}]
    columns = [{"name": "bill_no", "data_type": "varchar(50)", "col_key": "",
                "extra": "", "comment": "", "nullable": "NO", "default_value": None}]
    relations = asyncio.run(
        profiler.infer_relations(_as_conn(FakeConn([])), "po_order_entry", columns, {}, fks)
    )
    assert len(relations) == 1
    assert relations[0].kind == "foreign_key"
    assert relations[0].confidence == 1.0


def test_infer_relations_uses_overlap_ratio():
    conn = _as_conn(FakeConn([("COUNT(*) AS total", [{"total": 100, "matched": 95}])]))
    columns = [{"name": "shop_no", "data_type": "int", "col_key": "",
                "extra": "", "comment": "", "nullable": "NO", "default_value": None}]
    relations = asyncio.run(profiler.infer_relations(conn, "po_order", columns, {}, []))
    assert len(relations) == 1
    assert relations[0].target_table == "data_shop"
    assert relations[0].kind == "inferred"
    assert 0.6 <= relations[0].confidence <= 0.99
    assert "95%" in relations[0].evidence


def test_infer_relations_drops_low_overlap():
    conn = _as_conn(FakeConn([("COUNT(*) AS total", [{"total": 100, "matched": 10}])]))
    columns = [{"name": "shop_no", "data_type": "int", "col_key": "",
                "extra": "", "comment": "", "nullable": "NO", "default_value": None}]
    assert asyncio.run(profiler.infer_relations(conn, "po_order", columns, {}, [])) == []


def test_infer_relations_skips_auto_increment_primary_key():
    """自增主键不能当关联源，否则 id 会命中所有表的 id。"""
    conn = _as_conn(FakeConn([("COUNT(*) AS total", [{"total": 2000, "matched": 2000}])]))
    columns = [{"name": "id", "data_type": "int", "col_key": "PRI",
                "extra": "auto_increment", "comment": "", "nullable": "NO",
                "default_value": None}]
    key_columns = {"sys_log": {"id"}}
    assert asyncio.run(
        profiler.infer_relations(conn, "po_order", columns, key_columns, [])
    ) == []


def test_infer_relations_rejects_single_value_column():
    """去重后只有 1 个取值（create_user 恒为 1）时，重叠率 100% 也不可信。"""
    conn = _as_conn(FakeConn([("COUNT(*) AS total", [{"total": 1, "matched": 1}])]))
    columns = [{"name": "create_user", "data_type": "bigint", "col_key": "",
                "extra": "", "comment": "", "nullable": "YES", "default_value": None}]
    assert asyncio.run(profiler.infer_relations(conn, "po_order", columns, {}, [])) == []


def test_infer_relations_drops_self_reference_on_bill_no():
    """bill_no 关联到自己这张表的 bill_no 不是有意义的关联。"""
    conn = _as_conn(FakeConn([("COUNT(*) AS total", [{"total": 2000, "matched": 2000}])]))
    columns = [{"name": "bill_no", "data_type": "varchar(50)", "col_key": "",
                "extra": "", "comment": "", "nullable": "NO", "default_value": None}]
    key_columns = {"po_order": {"bill_no"}, "se_order": {"bill_no"}}
    relations = asyncio.run(
        profiler.infer_relations(conn, "po_order", columns, key_columns, [])
    )
    assert [r.target_table for r in relations] == ["se_order"]


# ---------------------------------------------------------------- 渲染

def _profile() -> TableProfile:
    return TableProfile(
        table="po_order",
        comment="购货订单",
        summary="po_order —— 购货订单",
        row_count=6000,
        time_range="2024-12-04 ~ 2026-12-04",
        primary_key=["id"],
        columns=[
            ColumnProfile(name="id", data_type="int", comment="购货订单ID（主键）",
                          nullable=False, key="PRI", extra="auto_increment", is_primary=True),
            ColumnProfile(name="bill_no", data_type="varchar(50)", comment="单据编号",
                          nullable=False, is_foreign=True,
                          sample_values=["PO2024010100001"]),
            ColumnProfile(name="audit_status", data_type="varchar(50)", comment="审核状态",
                          enum_values={"已审核": 5900, "未审核": 100}),
        ],
        relations=[
            RelationProfile(column="bill_no", target_table="po_order", target_column="bill_no",
                            kind="foreign_key", confidence=1.0, evidence="数据库外键约束")
        ],
        samples=[SampleRow(values={"id": "1", "bill_no": "PO2024010100001",
                                   "audit_status": "已审核"})],
    )


def test_render_table_contains_all_sections():
    md = render_table(_profile())
    assert "po_order —— 购货订单" in md
    assert "字段清单" in md
    assert "关联线索" in md
    assert "抽样数据（已脱敏/截断）" in md
    assert "- `bill_no` (varchar(50), [非空])：单据编号" in md
    assert "取值 已审核(5900)" in md
    assert "PO2024010100001" in md


def test_render_table_handles_empty_relations_and_samples():
    profile = _profile()
    profile.relations = []
    profile.samples = []
    md = render_table(profile)
    assert "未发现外键或可推断的关联字段" in md
    assert "（无抽样数据）" in md


def test_render_database_lists_every_table():
    profile = DatabaseProfile(
        database="wms", generated_at="2026-12-04 12:00:00", table_count=1,
        tables=[_profile()],
    )
    md = render_database(profile)
    assert "# 数据库 `wms` 表结构说明" in md
    assert "- 表数量：1" in md
    assert "## 表目录" in md
    assert "`po_order` —— 购货订单（6,000 行）" in md


# ---------------------------------------------------------------- 结构指纹与增量

def _cols(**overrides):
    base = {
        "name": "id",
        "data_type": "bigint",
        "comment": "主键",
        "nullable": "NO",
        "default_value": None,
        "col_key": "PRI",
        "extra": "auto_increment",
    }
    base.update(overrides)
    return base


def test_schema_fingerprint_ignores_column_order():
    a = [_cols(name="id"), _cols(name="bill_no", data_type="varchar(50)", col_key="")]
    for column in a:
        column.pop("extra", None)
    assert profiler.schema_fingerprint(a) == profiler.schema_fingerprint(list(reversed(a)))


def test_schema_fingerprint_detects_type_change():
    old = [_cols(name="amount", data_type="decimal(8,2)", col_key="")]
    new = [_cols(name="amount", data_type="decimal(12,2)", col_key="")]
    assert profiler.schema_fingerprint(old) != profiler.schema_fingerprint(new)


def test_schema_fingerprint_normalizes_case_and_whitespace():
    old = [_cols(name="Status", data_type="VARCHAR( 50 )", comment="订单 状态",
                 col_key="", extra="")]
    new = [_cols(name="status", data_type="varchar(50)", comment="订单 状态",
                 col_key="", extra="")]
    assert profiler.schema_fingerprint(old) == profiler.schema_fingerprint(new)


def test_schema_fingerprint_keeps_null_and_empty_default_distinct():
    null_default = [_cols(name="remark", data_type="varchar(50)",
                          default_value=None, col_key="", extra="")]
    empty_default = [_cols(name="remark", data_type="varchar(50)",
                           default_value="", col_key="", extra="")]
    assert profiler.schema_fingerprint(null_default) != profiler.schema_fingerprint(empty_default)


def test_diff_columns_reports_added_removed_and_type_changed():
    from app.sqlcodeorchestrator.sql.service import diff_columns

    old = [
        {"name": "id", "data_type": "bigint", "comment": "主键"},
        {"name": "bill_no", "data_type": "varchar(50)", "comment": "单据编号"},
    ]
    new = [
        {"name": "id", "data_type": "bigint", "comment": "主键"},
        {"name": "amount", "data_type": "decimal(12,2)", "comment": "金额"},
    ]
    result = diff_columns(old, new)
    assert result["added"] == ["amount"]
    assert result["removed"] == ["bill_no"]
    assert result["type_changed"] == []
    assert result["comment_changed"] == []


def test_diff_columns_new_table_has_empty_structure():
    from app.sqlcodeorchestrator.sql.service import _empty_diff

    empty = _empty_diff()
    assert empty == {
        "added": [],
        "removed": [],
        "type_changed": [],
        "comment_changed": [],
    }


def test_build_documents_truncates_by_utf8_bytes():
    """两级都不切块：表级一表一条、字段级一列一条，只按 schema 字节上限截断。"""
    from app.sqlcodeorchestrator.sql import column_index, table_index

    table_docs = table_index.build_documents(
        "wms",
        [
            {
                "table_name": "t",
                "table_comment": "注" * 5000,
                "summary_text": "好" * 30000,
                "related_tables": ["r%d" % i for i in range(80)],
            }
        ],
    )
    assert len(table_docs) == 1
    assert len(table_docs[0]["table_comment"].encode("utf-8")) <= (
        table_index.TABLE_COMMENT_MAX_BYTES
    )
    assert len(table_docs[0]["related_tables"]) == table_index.RELATED_TABLES_MAX
    assert len(table_docs[0]["summary_text"].encode("utf-8")) <= (
        table_index.SUMMARY_TEXT_MAX_BYTES
    )

    column_docs = column_index.build_documents(
        "wms",
        [
            {
                "table_name": "t",
                "table_comment": "注" * 5000,
                "column_name": "c",
                "comment": "释" * 5000,
                "data_type": "varchar(32)",
                "column_kind": "business",
                "field_text": "好" * 30000,
            }
        ],
    )
    assert len(column_docs) == 1
    assert len(column_docs[0]["column_comment"].encode("utf-8")) <= (
        column_index.COLUMN_COMMENT_MAX_BYTES
    )
    assert len(column_docs[0]["field_text"].encode("utf-8")) <= (
        column_index.FIELD_TEXT_MAX_BYTES
    )


def test_content_hash_changes_with_text_and_embedding():
    from app.sqlcodeorchestrator.sql.service import (
        _column_content_hash,
        _table_content_hash,
    )

    profile = _profile()
    assert _table_content_hash(profile, "bge-m3/1024") == _table_content_hash(
        profile, "bge-m3/1024"
    )
    assert _table_content_hash(profile, "bge-m3/1024") != _table_content_hash(
        profile, "bge-m3/1536"
    )
    assert _column_content_hash(profile, "bge-m3/1024") != _column_content_hash(
        profile, "bge-m3/1536"
    )

    changed = _profile()
    changed.comment = "改过的注释"
    assert _table_content_hash(profile, "bge-m3/1024") != _table_content_hash(
        changed, "bge-m3/1024"
    )
    assert _column_content_hash(profile, "bge-m3/1024") != _column_content_hash(
        changed, "bge-m3/1024"
    )
