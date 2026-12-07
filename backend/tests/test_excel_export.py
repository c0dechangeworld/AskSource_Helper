"""Excel 导出工具的回归测试：输入形态归一 + 落盘结果能被 openpyxl 读回。

重点守住三件事：
- 模型常见的几种输出（JSON / ```json 围栏 / Markdown 表格 / list[dict]）都能导出；
- 表头去重、缺字段补空、行不等长补齐，不会让 openpyxl 在 save 时报错；
- 以 "=" 开头的文本不会被写成公式（注入防线）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from app.excel_export import (
    ExcelExportError,
    TableData,
    build_workbook,
    export_text,
    parse_text,
    to_table,
    write_excel,
)


def _sheet(path: Path, name: str = "数据"):
    return load_workbook(path)[name]


# ---------------------------------------------------------------- 输入归一


def test_list_of_records_keeps_key_order_and_fills_gaps():
    table = to_table([{"名称": "A", "数量": 1}, {"名称": "B", "备注": "缺数量"}])

    assert table.columns == ["名称", "数量", "备注"]
    assert table.rows == [["A", 1, None], ["B", None, "缺数量"]]


def test_columns_rows_payload_accepts_records_and_matrix():
    records = to_table({"columns": ["a", "b"], "rows": [{"a": 1, "b": 2}]})
    assert (records.columns, records.rows) == (["a", "b"], [[1, 2]])

    matrix = to_table({"columns": ["a", "b"], "rows": [[1, 2], [3]]})
    assert matrix.rows == [[1, 2], [3, None]], "短了行要补空"


def test_single_object_becomes_one_row():
    table = to_table({"city": "上海", "temp": 31})
    assert table.columns == ["city", "temp"]
    assert table.rows == [["上海", 31]]


def test_matrix_uses_first_row_as_header_only_when_all_text():
    text_header = to_table([["城市", "温度"], ["上海", 31]])
    assert text_header.columns == ["城市", "温度"] and text_header.rows == [["上海", 31]]

    numeric_header = to_table([[1, 2], [3, 4]])
    assert numeric_header.columns == ["列1", "列2"] and len(numeric_header.rows) == 2


def test_header_duplicates_are_renamed():
    table = parse_text('{"columns": ["名称", "名称", "名称_2"], "rows": []}')
    assert table.columns == ["名称", "名称_2", "名称_2_2"]


def test_markdown_table_parsed_with_types():
    text = """
下面是对比结果：

| 城市 | 销量 | 备注 |
| :--- | ---: | --- |
| 上海 | 123 | 持平 |
| 北京 | 45.5 | - |
"""
    table = parse_text(text)
    assert table.columns == ["城市", "销量", "备注"]
    assert table.rows == [["上海", 123, "持平"], ["北京", 45.5, None]], "数字要还原成数字，- 视为空"


def test_fenced_json_inside_prose_is_extracted():
    text = '结果如下：\n```json\n[{"a": 1, "b": "x"}]\n```\n以上。'
    assert parse_text(text).rows == [[1, "x"]]


def test_invalid_input_raises_with_hint():
    with pytest.raises(ExcelExportError, match="没找到可导出的表格"):
        parse_text("这是一段没有表格的普通回答。")
    with pytest.raises(ExcelExportError):
        to_table(object())


# ---------------------------------------------------------------- 落盘结果


def test_write_excel_roundtrip(tmp_path: Path):
    out = tmp_path / "report.xlsx"
    path = write_excel([{"城市": "上海", "销量": 12}], out, sheet_name="销量")

    assert path == out.resolve()
    sheet = load_workbook(path)["销量"]
    assert [c.value for c in sheet[1]] == ["城市", "销量"]
    assert sheet["A2"].value == "上海" and sheet["B2"].value == 12
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref == "A1:B2"


def test_title_shifts_header_and_merges(tmp_path: Path):
    wb = build_workbook(TableData(columns=["a", "b"], rows=[[1, 2]]), title="月度报表")
    wb.save(tmp_path / "titled.xlsx")
    sheet = load_workbook(tmp_path / "titled.xlsx")["数据"]

    assert sheet["A1"].value == "月度报表"
    assert [c.value for c in sheet[2]] == ["a", "b"]
    assert sheet.freeze_panes == "A3"
    assert "A1:B1" in [str(rng) for rng in sheet.merged_cells.ranges]


def test_auto_filename_under_out_dir(tmp_path: Path):
    path = write_excel([{"a": 1}], out_dir=tmp_path)

    assert path.exists() and path.parent == tmp_path.resolve()
    assert path.name.startswith("数据_") and path.suffix == ".xlsx"
    # 同一秒内再写一次不能覆盖前一个文件
    assert write_excel([{"a": 1}], out_dir=tmp_path) != path


def test_formula_like_text_stays_text(tmp_path: Path):
    path = write_excel([{"公式": "=SUM(A1:A2)", "命令": "+1+2"}], tmp_path / "inject.xlsx")
    sheet = _sheet(path)

    assert sheet["A2"].value == "=SUM(A1:A2)"
    assert sheet["A2"].data_type == "s", "以 = 开头的文本必须存成字符串，不能变成公式"


def test_datetime_is_written_without_timezone(tmp_path: Path):
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("UTC"))
    path = write_excel([{"时间": moment, "空值": None, "嵌套": {"k": "v"}}], tmp_path / "dt.xlsx")
    sheet = _sheet(path)

    assert sheet["A2"].value == datetime(2026, 1, 2, 11, 4, 5), "UTC 要换算成本地时间且去掉时区"
    assert sheet["A2"].number_format == "yyyy-mm-dd hh:mm:ss"
    assert sheet["B2"].value is None
    assert json.loads(sheet["C2"].value) == {"k": "v"}


def test_bad_suffix_is_rejected(tmp_path: Path):
    with pytest.raises(ExcelExportError, match="只支持 .xlsx"):
        write_excel([{"a": 1}], tmp_path / "old.xls")


def test_export_text_end_to_end(tmp_path: Path):
    text = '```json\n{"columns": ["月份", "收入"], "rows": [["1月", 100], ["2月", 200]]}\n```'
    path = export_text(text, tmp_path / "e2e.xlsx", sheet_name="收入")
    sheet = _sheet(path, "收入")

    assert sheet.max_row == 3 and sheet.max_column == 2
    assert sheet["B3"].value == 200
