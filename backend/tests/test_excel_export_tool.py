"""excel_export 工具的回归测试：注册元数据、两条数据来源、以及落盘前的脱敏与路径清洗。

覆盖的重点：
- 工具能自动挂进模型池（不标 dangerous，因为写文件是幂等新增）；
- data 路径直接把模型手上的表格文本写成文件；
- sql 路径复用 texttosql 的只读校验与执行通路，且导出时保留数值类型、只打码密钥列；
- 文件名清洗防路径穿越，同名不覆盖。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

import app.tools  # noqa: F401  导入即注册内置工具
import app.tools.excel_export as excel_tool_module
from app.graph import get_tool_spec, get_tools
from app.tools.excel_export import ExcelExportTool
from app.sqlcodeorchestrator.sql import tools as texttosql_tools


@pytest.fixture(autouse=True)
def _export_dir(tmp_path, monkeypatch):
    """所有用例的文件都落在 tmp_path，不污染仓库目录"""
    monkeypatch.setattr(excel_tool_module, "EXPORT_DIR", tmp_path)
    return tmp_path


def _run(**kwargs) -> str:
    return asyncio.run(ExcelExportTool()._arun(**kwargs))


# ---------------------------------------------------------------- 注册


def test_tool_is_registered_and_auto_mounted():
    spec = get_tool_spec("excel_export")

    assert spec is not None, "app/tools/__init__.py 漏了 import"
    assert spec.category == "data"
    assert "excel" in spec.tags
    assert spec.example and spec.label
    assert spec.auto_mount is True, "导出是幂等新增文件，不该被当成危险工具摘掉"
    assert "excel_export" in {t.name for t in get_tools()}


def test_model_visible_args_exclude_internal_state():
    tool = next(t for t in get_tools() if t.name == "excel_export")

    assert set(tool.args) == {"sql", "data", "filename", "sheet", "title"}


# ---------------------------------------------------------------- data 路径


def test_data_source_writes_file(_export_dir):
    out = _run(data='[{"城市": "上海", "销量": 12}]', filename="销量表", title="汇总")

    assert "已导出 Excel" in out and "1 行 × 2 列" in out
    sheet = load_workbook(_export_dir / "销量表.xlsx")["数据"]
    assert [c.value for c in sheet[2]] == ["城市", "销量"]  # 有标题时表头在第 2 行
    assert sheet["B3"].value == 12


def test_markdown_data_source_uses_timestamp_name(_export_dir):
    text = "| 城市 | 销量 |\n| --- | --- |\n| 上海 | 12 |"
    assert "已导出" in _run(data=text, sheet="销量")

    created = list(_export_dir.glob("数据_*.xlsx"))
    assert len(created) == 1, "没给文件名时该按时间戳命名"
    sheet = load_workbook(created[0])["销量"]
    assert sheet["A2"].value == "上海" and sheet["B2"].value == 12


def test_missing_both_sources_gives_hint():
    out = _run()
    assert "请提供 sql 或 data 之一" in out


def test_bad_data_text_reports_reason():
    out = _run(data="这里没有表格")
    assert "导出失败" in out and "没找到可导出的表格" in out


# ---------------------------------------------------------------- sql 路径


def _fake_engine(rows: list[dict]):
    """构造与 AsyncConnection 同形的假连接：stream 是 async，mappings().fetchmany 也是 async"""

    async def _async_return(value):
        return value

    class _Conn:
        def __init__(self):
            self.statements: list[str] = []

        async def stream(self, statement, parameters=None, *, execution_options=None):
            self.statements.append(str(statement))
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(fetchmany=lambda n: _async_return(rows[:n]))
            )

    conn = _Conn()

    class _Engine:
        def connect(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return conn

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    return _Engine(), conn


def test_sql_source_masks_secrets_but_keeps_types(monkeypatch, _export_dir):
    engine, conn = _fake_engine(
        [{"bill_no": "PO2024010100001", "amount": 12.5, "password": "plain"}]
    )
    monkeypatch.setattr(texttosql_tools.texttosql_service, "get_engine", lambda: engine)

    out = _run(sql="SELECT bill_no, amount, password FROM po_order", filename="查询结果")

    assert "已导出" in out and "1 行 × 3 列" in out
    sheet = load_workbook(_export_dir / "查询结果.xlsx")["数据"]
    assert sheet["A2"].value == "PO2024010100001"
    assert sheet["B2"].value == 12.5, "数值要保类型，否则表格没法求和"
    assert sheet["C2"].value == "***", "密码列必须打码"
    assert "LIMIT 5000" in conn.statements[0], "导出上限应比 texttosql_query 的 50 行大"


def test_sql_source_rejects_writes():
    out = _run(sql="DELETE FROM po_order")
    assert "导出被拒绝" in out


def test_sql_source_with_no_rows_skips_file(_export_dir, monkeypatch):
    engine, _ = _fake_engine([])
    monkeypatch.setattr(texttosql_tools.texttosql_service, "get_engine", lambda: engine)

    out = _run(sql="SELECT bill_no FROM po_order")
    assert "没有可导出的行" in out
    assert not list(_export_dir.glob("*.xlsx"))


# ---------------------------------------------------------------- 落盘细节


def test_filename_is_sanitized_against_traversal(_export_dir):
    out = _run(data='[{"a": 1}]', filename="../../etc/passwd")

    assert "已导出" in out
    assert (_export_dir / "passwd.xlsx").exists(), "目录被模型改写就说明防穿越没生效"
    assert not (_export_dir.parent.parent / "etc" / "passwd.xlsx").exists()


def test_duplicate_filename_does_not_overwrite(_export_dir):
    _run(data='[{"a": 1}]', filename="报表")
    _run(data='[{"a": 2}]', filename="报表")

    assert (_export_dir / "报表.xlsx").exists() and (_export_dir / "报表_1.xlsx").exists()
    assert load_workbook(_export_dir / "报表_1.xlsx")["数据"]["A2"].value == 2
