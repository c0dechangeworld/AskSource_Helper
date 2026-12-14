"""两级召回的渲染、合并、降级与截断（全程不连 Milvus / MySQL）

守住四条后续容易被改断的性质：
1. 一级摘要精简且不含样例/枚举计数，technical 字段不因注释含「时间」混进关键字段；
2. 二级字段文档自带表上下文与关联目标；
3. 合并时字段得分按「全局排名」归一化，technical 沉底且不计入覆盖度；
4. 工具渲染有预算上限，字段分数与表说明不被表头截断吃掉。
"""

from app.sqlcodeorchestrator.sql.kind_judge import column_signature
from app.sqlcodeorchestrator.sql.recall import merge_recall
from app.sqlcodeorchestrator.sql.render import (
    column_kind,
    render_column_doc,
    render_table_summary,
)
from app.sqlcodeorchestrator.sql.schemas import ColumnProfile, RelationProfile, TableProfile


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


def test_render_table_summary_is_compact_and_has_no_samples():
    text = render_table_summary(_profile())
    assert "采购订单主表" in text
    assert "主键：id" in text
    assert "supplier_id" in text
    assert "```json" not in text
    assert "业务：" not in text
    assert "created_at" not in text      # 判官判为 technical 的字段不进关键字段
    assert len(text) <= 1200


def test_unjudged_columns_still_reach_the_summary():
    """判官缺席（unknown）时字段不能被静默丢弃：宁可多进摘要，也不能检索不到。"""
    profile = _profile()
    for column in profile.columns:
        column.kind = ""
        column.kind_signature = ""
    text = render_table_summary(profile)
    assert "created_at" in text
    assert "order_no" in text


def test_render_table_summary_business_line_only_when_summary_differs():
    """`_profile()` 没设 summary，上面那条 `not in` 断言恒真，测不到 §5.1 的逻辑。
    这条用例显式构造两种 summary，把「与标题串相同 / 不同」两条分支都走到。"""
    profile = _profile()

    # profiler.py:656 默认生成的就是「表名 —— 表注释」，与标题串相同 → 不输出
    profile.summary = "%s —— %s" % (profile.table, profile.comment)
    assert "业务：" not in render_table_summary(profile)

    # summary 变成真正的业务描述句 → 输出
    profile.summary = "记录采购订单主单据"
    assert "业务：记录采购订单主单据" in render_table_summary(profile)

    # 表没有注释时，即使 summary 与标题串不同也不输出（不把「未填写表注释」灌进索引）
    profile.comment = ""
    assert "业务：" not in render_table_summary(profile)


def test_render_column_doc_keeps_table_context():
    profile = _profile()
    column = profile.columns[2]
    text = render_column_doc(profile, column)
    assert "po_order" in text
    assert "supplier_id" in text
    assert "supplier.id" in text
    assert column_kind(column) == "relation"


def test_merge_recall_promotes_table_with_field_evidence():
    tables = [
        {"table_name": "a", "table_comment": "表 A"},
        {"table_name": "b", "table_comment": "表 B"},
    ]
    fields = [
        {"table_name": "b", "column_name": "code", "column_kind": "business",
         "column_comment": "编码", "data_type": "varchar(32)"},
        {"table_name": "b", "column_name": "name", "column_kind": "business",
         "column_comment": "名称", "data_type": "varchar(64)"},
        {"table_name": "b", "column_name": "status", "column_kind": "business",
         "column_comment": "状态", "data_type": "tinyint"},
    ]
    hits = merge_recall(tables, fields, limit=2)
    assert hits[0].table == "b"
    assert len(hits[0].fields) == 3
    assert hits[0].coverage == 1.0


def test_merge_recall_without_fields_keeps_stage1_order():
    tables = [
        {"table_name": "a", "table_comment": ""},
        {"table_name": "b", "table_comment": ""},
    ]
    hits = merge_recall(tables, [], limit=2)
    assert [hit.table for hit in hits] == ["a", "b"]


def test_technical_field_gets_lower_weight():
    """created_at 排第 0（1.0 * 0.7 = 0.7）仍然高于排第 1 的业务字段（0.5），
    所以靠的不是乘系数，而是排序键把 technical 沉底。"""
    tables = [{"table_name": "a", "table_comment": ""}]
    fields = [
        {"table_name": "a", "column_name": "created_at", "column_kind": "technical",
         "column_comment": "创建时间", "data_type": "datetime"},
        {"table_name": "a", "column_name": "amount", "column_kind": "business",
         "column_comment": "金额", "data_type": "decimal(12,2)"},
    ]
    hits = merge_recall(tables, fields, limit=1)
    assert hits[0].fields[0].column == "amount"
    assert hits[0].field_score == 0.5      # 取业务字段的权重，不被技术字段顶替
    assert hits[0].coverage == 1 / 3       # technical 不计入覆盖度


def test_field_score_uses_global_rank_not_table_rank():
    """5 个 a 表字段 + 1 个 b 表字段：b 的字段排全局第 5，得分必须远低于 1.0。
    若按表内位置归一化，b 的第一名会拿满 1.0，这条断言会失败。"""
    tables = [{"table_name": "a"}, {"table_name": "b"}]
    fields = [
        {"table_name": "a", "column_name": "c%d" % i, "column_kind": "business"}
        for i in range(5)
    ]
    fields.append({"table_name": "b", "column_name": "code", "column_kind": "business"})

    hits = merge_recall(tables, fields, limit=2)
    by_table = {hit.table: hit for hit in hits}
    assert by_table["a"].field_score == 1.0
    assert by_table["b"].field_score < 0.3


def test_format_recall_shows_summary_and_truncation_note():
    from app.sqlcodeorchestrator.sql.recall import FieldHit, TableHit
    from app.sqlcodeorchestrator.sql.tools import _format_recall

    hit = TableHit(
        table="supplier",
        comment="供应商主表",
        summary="表 supplier —— 供应商主表；主键 id",
        table_score=1.0,
        field_score=1.0,
        coverage=1.0,
        fields=[FieldHit("supplier", "supplier_code", "供应商编码", "varchar(32)",
                         "business", 1.0, "")],
        final_score=1.0,
    )
    text = _format_recall("供应商编码在哪个表", [hit])
    assert "表说明：" in text
    assert "supplier_code" in text
    assert "supplier_code (varchar(32))：供应商编码  [1.00]" in text  # 字段分数要保留
    assert text.index("supplier_code") < text.index("表说明：")       # 表说明在字段之后
    assert "[1.00]" in text          # 分数不许被表头截断吃掉

    many = [hit] * 40                # 40 条 ≈ 4.6k 字符，必然超过 4000
    assert "结果已截断" in _format_recall("q", many)
