"""TextToSQL ReAct 工具的注册、只读校验、融合与脱敏（全程不连 MySQL / Milvus）

守住四条后续容易被改断的性质：
1. 4 个工具进注册表，category=data，且注入字段不出现在模型可见入参里；
2. 只读校验能挡住写操作、多语句、WITH ... UPDATE；
3. 外层 LIMIT 一定夹住模型自带的 LIMIT；
4. 结果是「给模型看的文本」，查询失败绝不抛异常。
"""

import pytest

from app.graph import get_tool_spec, get_tools, list_tool_specs
from app.sqlcodeorchestrator.sql import tools as texttosql_tools
from app.sqlcodeorchestrator.sql.tools import (
    TextToSqlDescribeTableTool,
    TextToSqlListTablesTool,
    TextToSqlQueryTool,
    TextToSqlSearchDocsTool,
    _format_rows,
    _validate_readonly,
    _wrap_sql,
)
from app.sqlcodeorchestrator.sql.recall import merge_recall

TOOL_NAMES = {
    "texttosql_list_tables",
    "texttosql_describe_table",
    "texttosql_search_docs",
    "texttosql_query",
}


# ---------------------------------------------------------------- 注册与可用性


def test_texttosql_tools_are_registered_without_leaking_injected_fields():
    assert TOOL_NAMES <= {s.name for s in list_tool_specs()}
    assert TOOL_NAMES <= {s.name for s in list_tool_specs(["data"])}
    for name in TOOL_NAMES:
        spec = get_tool_spec(name)
        assert spec is not None, f"{name} 未注册（app/tools/__init__.py 漏了 import？）"
        assert spec.category == "data"
        assert spec.icon and spec.example

    # 这四个工具只作为编排器 sql 节点的工具箱，默认不挂给主 agent（enabled_by_default=False），
    # 所以这里按名字显式取实例，验证的是注册与 schema，不是自动挂载。
    tool = next(
        t for t in get_tools(names=["texttosql_describe_table", "texttosql_query"])
        if t.name == "texttosql_describe_table"
    )
    assert set(tool.args) == {"table"}
    query_tool = next(
        t for t in get_tools(names=["texttosql_describe_table", "texttosql_query"])
        if t.name == "texttosql_query"
    )
    assert set(query_tool.args) == {"sql", "max_rows"}


def test_texttosql_tools_report_their_own_classes():
    names = {t.name for t in get_tools(tags=["texttosql"], include_disabled=True)}
    assert names == TOOL_NAMES
    for tool in get_tools(tags=["texttosql"], include_disabled=True):
        assert tool.description and tool.args_schema is not None


def test_texttosql_tools_convert_to_openai_schema():
    """能进注册表还不够：必须能转成模型侧 schema，否则绑不进图。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    params = {
        name: set(
            convert_to_openai_tool(get_tools(names=[name])[0])["function"]
            .get("parameters", {})
            .get("properties", {})
        )
        for name in TOOL_NAMES
    }
    assert params["texttosql_list_tables"] == set()
    assert params["texttosql_describe_table"] == {"table"}
    assert params["texttosql_search_docs"] == {"query", "limit"}
    assert params["texttosql_query"] == {"sql", "max_rows"}


# ---------------------------------------------------------------- 只读校验


def test_readonly_accepts_select_and_with():
    assert _validate_readonly("SELECT 1") == "SELECT 1"
    assert _validate_readonly(" select * from po_order ; ") == "select * from po_order"
    assert _validate_readonly("WITH x AS (SELECT 1) SELECT * FROM x").startswith("WITH")


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO po_order VALUES (1)",
        "update po_order set status = 1",
        "DELETE FROM po_order",
        "DROP TABLE po_order",
        "SELECT 1; DELETE FROM po_order",
        "WITH x AS (SELECT 1) UPDATE po_order SET status = 1",
        "SET @a = 1",
        "SELECT * INTO OUTFILE '/tmp/x' FROM po_order",
        "",
    ],
)
def test_readonly_rejects_writes_and_multi_statements(sql):
    with pytest.raises(ValueError):
        _validate_readonly(sql)


# ---------------------------------------------------------------- LIMIT 兜底与融合


def test_wrap_sql_clamps_inner_self_limit_without_derived_table():
    # 模型自己写的大 LIMIT 被就地改小，且不再用 SELECT * FROM (...) 包裹
    # （包裹会让 a.id, b.id 这类合法查询撞上 Duplicate column name）
    wrapped = _wrap_sql("SELECT * FROM po_order LIMIT 9999", 20)
    assert wrapped == "SELECT * FROM po_order LIMIT 20"
    assert "FROM (SELECT" not in wrapped


def test_wrap_sql_keeps_smaller_inner_limit_and_appends_when_absent():
    assert _wrap_sql("SELECT * FROM po_order LIMIT 5", 20).endswith("LIMIT 5")
    assert _wrap_sql("SELECT * FROM po_order", 20).endswith("LIMIT 20")


def test_merge_recall_dedupes_tables_and_keeps_field_evidence():
    """一级按 RRF 顺序给表排名分，二级命中只在候选表内生效，同表同列只算一次。"""
    tables = [
        {"table_name": "po_order", "table_comment": "订单", "summary_text": "表 po_order"},
        {"table_name": "po_customer", "table_comment": "客户", "summary_text": "表 po_customer"},
    ]
    fields = [
        {"table_name": "po_order", "column_name": "bill_no", "column_kind": "business",
         "column_comment": "单据编号", "data_type": "varchar(50)"},
        {"table_name": "po_order", "column_name": "bill_no", "column_kind": "business",
         "column_comment": "单据编号", "data_type": "varchar(50)"},
        {"table_name": "po_line", "column_name": "qty", "column_kind": "business",
         "column_comment": "数量", "data_type": "decimal(12,2)"},
    ]
    hits = merge_recall(tables, fields, limit=2)
    assert [hit.table for hit in hits] == ["po_order", "po_customer"]
    order = hits[0]
    # 重复命中只算一次；不在候选表里的 po_line 直接丢弃
    assert [item.column for item in order.fields] == ["bill_no"]
    assert order.fields[0].score == 1.0
    assert hits[1].fields == []


def test_merge_recall_stops_at_limit():
    tables = [
        {"table_name": "po_order", "table_comment": "订单"},
        {"table_name": "po_customer", "table_comment": "客户"},
        {"table_name": "po_line", "table_comment": "明细"},
    ]
    hits = merge_recall(tables, [], limit=2)
    assert [hit.table for hit in hits] == ["po_order", "po_customer"]


# ---------------------------------------------------------------- 结果格式化


def test_format_rows_masks_secrets_and_has_no_raise():
    rows = [{"password": "500fcf45d1df", "order_no": "PO2024010100001"}]
    text = _format_rows(rows, "po_order")
    assert "***" in text and "500fcf45d1df" not in text
    assert "PO2024010100001" in text
    assert _format_rows([], "po_order") == "（查询成功，没有返回任何行）"


def test_query_tool_rejects_writes_with_a_readable_text():
    import asyncio

    tool = TextToSqlQueryTool()
    out = asyncio.run(tool._arun(sql="DELETE FROM po_order"))
    assert "查询被拒绝" in out
    assert isinstance(out, str)


def test_query_tool_executes_select_through_engine(monkeypatch):
    """覆盖查询执行路径：服务端游标走 stream()，再异步 fetchmany。

    假连接与真实 AsyncConnection 同形：stream 是 async，结果的
    mappings().fetchmany 也是 async；旧写法 conn.execution_options(...).execute(...)
    或 execute(stream_results=True) 都会在这里报「查询执行失败」，
    本测试因此能在没有 MySQL 的情况下守住这条路径。
    """
    import asyncio
    from types import SimpleNamespace

    class _FakeConn:
        def __init__(self):
            self.stream_called = False

        async def stream(self, statement, parameters=None, *, execution_options=None):
            self.stream_called = True
            assert execution_options is None
            assert str(statement).startswith("SELECT")
            rows = [{"bill_no": "PO2024010100001", "status": "已审核"}]
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(
                    fetchmany=lambda n: _async_return(rows[:n])
                )
            )

    async def _async_return(value):
        return value

    conn = _FakeConn()

    class _FakeEngine:
        def connect(self):
            class _Ctx:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *exc):
                    return False

            return _Ctx()

    monkeypatch.setattr(texttosql_tools.texttosql_service, "get_engine", lambda: _FakeEngine())
    out = asyncio.run(TextToSqlQueryTool()._arun(sql="SELECT bill_no, status FROM po_order"))
    assert "查询执行失败" not in out
    assert "PO2024010100001" in out and "已审核" in out
    assert conn.stream_called


def test_describe_tool_returns_text_on_blank_table():
    import asyncio

    out = asyncio.run(TextToSqlDescribeTableTool()._arun(table="  "))
    assert "表名不能为空" in out


def test_module_exports_all_four_tools():
    assert set(texttosql_tools.__all__) == {
        "TextToSqlListTablesTool",
        "TextToSqlDescribeTableTool",
        "TextToSqlSearchDocsTool",
        "TextToSqlQueryTool",
    }
