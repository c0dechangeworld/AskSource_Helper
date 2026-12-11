"""Excel 写盘核心：TableData -> 带样式的 .xlsx（给沙箱里的 save_excel 用）。

这是 app/excel_export.py 写盘核心的**有意副本**，理由同 sqlguard / masking：
app 与 codereact 双向都不许 import（后端不碰沙箱包、沙箱也不 import app.*），
所以共用逻辑只能靠副本 + 对照测试，宁可重复也不要依赖。
行为一致性由 tests/test_codereact_parity.py 钉死：同一份输入两边各写一个文件，
逐格比对值 / 类型 / 样式，改一边忘另一边会直接红。

与 app/excel_export.py 的刻意差异（其余必须保持一致）：
- 不含文本解析层（parse_text / Markdown / ```json 围栏）：那是给「模型返回的文本」
  用的，沙箱里的模型手里是真对象（list[dict] / DataFrame），不需要从文本里抠表；
- 不含自动命名（_resolve_path / _unique_path）：落盘位置由 artifact_path() 决定，
  文件名清洗在那边，这里只认显式路径；
- 不含 CLI。

单元格语义与那边完全一致：None 留空、数值/日期原样（带时区的时间先转 Asia/Shanghai）、
文本强制字符串（防 "=" 开头被当公式）、控制字符清洗、32767 截断、表头去重补 _2、
列宽按显示宽度估算、表头加粗底色 + 冻结 + 自动筛选。
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_SHEET_NAME", "ExcelExportError", "TableData", "build_workbook", "to_table", "write_excel"]

DEFAULT_SHEET_NAME = "数据"

# 以下常量与 app/excel_export.py 保持一致（改这里就要改那边，并跑 parity 测试）
_MIN_COL_WIDTH = 8
_MAX_COL_WIDTH = 60
_MAX_CELL_CHARS = 32767
_WRAP_THRESHOLD = 40
_WIDTH_SAMPLE_ROWS = 200

_TZ = ZoneInfo("Asia/Shanghai")

_ILLEGAL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SHEET_NAME_ILLEGAL = re.compile(r"[\[\]:*?/\\]")


class ExcelExportError(ValueError):
    """输入不是可写盘的表格数据，或输出路径不是 .xlsx"""


@dataclass(slots=True)
class TableData:
    """归一后的表格：columns 定顺序和表头，rows 是等长的二维数组"""

    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def is_empty(self) -> bool:
        return not self.columns and not self.rows


# ------------------------------------------------------------------ 输入归一


def to_table(data: Any) -> TableData:
    """把受支持的结构化输入归一成 TableData（不合法时抛 ExcelExportError）。

    受支持：TableData / list[dict] / list[list] / 一维数组 / {"columns": [...], "rows": [...]}。
    字符串不支持（刻意差异，见模块 docstring）——手里是文本时先自己解析成结构。
    """
    if isinstance(data, TableData):
        return _normalize(data)
    if isinstance(data, Mapping):
        return _normalize(_from_mapping(data))
    if isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
        return _normalize(_from_sequence(list(data)))
    raise ExcelExportError(
        f"无法识别的数据类型 {type(data).__name__}；"
        "支持 list[dict] / list[list] / {'columns': [...], 'rows': [...]} / pandas.DataFrame"
        "（DataFrame 请先 .to_dict('records')）"
    )


def _from_mapping(data: Mapping[str, Any]) -> TableData:
    """{"columns": [...], "rows": [...]} 这种显式描述列的形态"""
    has_columns = "columns" in data
    rows_raw = data.get("rows", data.get("data"))
    if has_columns and isinstance(rows_raw, Sequence) and not isinstance(rows_raw, (str, bytes)):
        columns = [_column_name(c) for c in data["columns"]]
        records = list(rows_raw)
        if records and all(isinstance(r, Mapping) for r in records):
            return _from_records(records, columns=columns)
        return TableData(columns=columns, rows=[list(r) if isinstance(r, (list, tuple)) else [r] for r in records])
    if has_columns and rows_raw is None:
        return TableData(columns=[_column_name(c) for c in data["columns"]], rows=[])
    # 单个对象的兜底：一行键值对，比直接报错更贴近「模型整理了一条汇总」
    return _from_records([data])


def _from_sequence(items: list[Any]) -> TableData:
    """list[dict] 按记录处理，其余按二维数组处理"""
    if not items:
        return TableData(columns=[], rows=[])
    if all(isinstance(item, Mapping) for item in items):
        return _from_records(items)
    if all(isinstance(item, (list, tuple)) for item in items):
        return _from_records_matrix([list(item) for item in items])
    # 一维数组：当成单列表，列名用「值」
    return TableData(columns=["值"], rows=[[item] for item in items])


def _from_records(records: Sequence[Mapping[str, Any]], columns: list[str] | None = None) -> TableData:
    """按记录写表：列取所有记录键的并集（保持首次出现顺序），缺的字段留空"""
    if columns is None:
        columns = []
        for record in records:
            for key in record:
                name = _column_name(key)
                if name not in columns:
                    columns.append(name)
    rows: list[list[Any]] = []
    for record in records:
        rows.append([record.get(_raw_key(record, name)) for name in columns])
    return TableData(columns=columns, rows=rows)


def _raw_key(record: Mapping[str, Any], name: str) -> Any:
    """列名经过字符串化，这里找回原始键（键本身不是 str 时用它取值）"""
    if name in record:
        return name
    for key in record:
        if _column_name(key) == name:
            return key
    return name


def _from_records_matrix(matrix: list[list[Any]]) -> TableData:
    """二维数组：首行当表头（全是文本且不重复），否则按「列1/列2…」生成"""
    if not matrix:
        return TableData(columns=[], rows=[])
    head = matrix[0]
    is_header = bool(head) and all(isinstance(c, str) and c.strip() for c in head)
    if is_header:
        columns = [_column_name(c) for c in head]
        body = [list(r) for r in matrix[1:]]
    else:
        columns = [f"列{i + 1}" for i in range(len(head))]
        body = [list(r) for r in matrix]
    return TableData(columns=columns, rows=body)


def _column_name(value: Any) -> str:
    """列名统一成非空字符串（None/空表头补「未命名列」）"""
    if isinstance(value, Mapping):
        for key in ("name", "title", "label", "column", "字段", "列名"):
            if key in value:
                return _column_name(value[key])
    name = str(value).strip() if value is not None else ""
    return name or "未命名列"


def _normalize(table: TableData) -> TableData:
    """补齐列名、去重、把每行拉成等长 —— 写盘前必须过的关"""
    columns: list[str] = []
    counts: dict[str, int] = {}
    for raw in table.columns:
        base = _column_name(raw)
        counts[base] = counts.get(base, 0) + 1
        name = base if counts[base] == 1 else f"{base}_{counts[base]}"
        while name in columns:  # 用户自己就写了「名称_2」时继续往后加
            counts[base] += 1
            name = f"{base}_{counts[base]}"
        columns.append(name)

    width = len(columns)
    rows: list[list[Any]] = []
    for row in table.rows:
        cells = list(row)[:width]
        if len(cells) < width:
            cells.extend([None] * (width - len(cells)))
        rows.append(cells)

    if not width and rows:
        columns = [f"列{i + 1}" for i in range(max(len(r) for r in rows))]
    return TableData(columns=columns, rows=rows)


# ------------------------------------------------------------------ 写盘


def build_workbook(
    table: TableData,
    *,
    sheet_name: str = DEFAULT_SHEET_NAME,
    title: str | None = None,
) -> Workbook:
    """把 TableData 渲染成带样式的 Workbook（不落盘，便于单测和二次加工）"""
    table = _normalize(table)
    wb = Workbook()
    ws = wb.active
    if ws is None:  # 新建的 Workbook 一定有活动表，这层只用于类型收窄
        ws = wb.create_sheet()
    ws.title = _safe_sheet_name(sheet_name)

    header_row = 1
    if title:
        ws.cell(row=1, column=1, value=_safe_text(title))
        if len(table.columns) > 1:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(table.columns))
        cell = ws.cell(row=1, column=1)
        cell.font = _TITLE_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 24
        header_row = 2

    if table.columns:
        for col, name in enumerate(table.columns, start=1):
            cell = ws.cell(row=header_row, column=col)
            _write_cell(cell, name)
            cell.font = _HEADER_FONT
            cell.fill = _HEADER_FILL
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = _BORDER
        ws.row_dimensions[header_row].height = 20
        ws.freeze_panes = f"A{header_row + 1}"
        last_col = get_column_letter(len(table.columns))
        ws.auto_filter.ref = f"A{header_row}:{last_col}{header_row + len(table.rows)}"

        for r, row in enumerate(table.rows, start=header_row + 1):
            for c, value in enumerate(row, start=1):
                cell = ws.cell(row=r, column=c)
                _write_cell(cell, value)
                cell.font = _BODY_FONT
                cell.border = _BORDER
                cell.alignment = Alignment(
                    vertical="top",
                    horizontal="left" if isinstance(cell.value, str) else "right",
                    wrap_text=isinstance(cell.value, str)
                    and _display_width(cell.value) > _WRAP_THRESHOLD,
                )

        for col, name in enumerate(table.columns, start=1):
            ws.column_dimensions[get_column_letter(col)].width = _column_width(name, table.rows, col - 1)

    if not table.columns:
        logger.warning("导出内容为空：表格没有列，生成的工作簿只有空表")

    return wb


def write_excel(
    data: Any,
    path: str | Path,
    *,
    sheet_name: str = DEFAULT_SHEET_NAME,
    title: str | None = None,
) -> Path:
    """把数据写成 .xlsx，返回文件的绝对路径。

    path 必填：落盘位置由调用方（沙箱里是 artifact_path）决定，这里不做自动命名。
    """
    target = Path(path).expanduser()
    suffix = target.suffix.lower()
    if suffix == "":
        target = target.with_suffix(".xlsx")
    elif suffix != ".xlsx":
        raise ExcelExportError(f"只支持 .xlsx 输出，收到后缀 {target.suffix!r}")

    table = to_table(data)
    wb = build_workbook(table, sheet_name=sheet_name, title=title)
    target.parent.mkdir(parents=True, exist_ok=True)
    wb.save(target)
    logger.info("已导出 Excel：%s（%d 行 × %d 列）", target, len(table.rows), len(table.columns))
    return target.resolve()


# ------------------------------------------------------------------ 内部工具

_HEADER_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TITLE_FONT = Font(name="微软雅黑", size=14, bold=True)
_BODY_FONT = Font(name="微软雅黑", size=11)
_THIN_SIDE = Side(style="thin", color="D9D9D9")
_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)


def _safe_sheet_name(name: str) -> str:
    cleaned = _SHEET_NAME_ILLEGAL.sub("_", (name or "").strip())[:31]
    return cleaned or DEFAULT_SHEET_NAME


def _safe_text(value: str) -> str:
    return _ILLEGAL_CHARS.sub("", value)[:_MAX_CELL_CHARS]


def _cell_value(value: Any) -> Any:
    """把 Python 值翻译成 Excel 能接受的值"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (int, Decimal)):
        return value if not isinstance(value, Decimal) else float(value)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(_TZ)
        return value.replace(tzinfo=None)
    if isinstance(value, (date, time, timedelta)):
        return value
    if isinstance(value, (Mapping, list, tuple, set)):
        return _safe_text(json.dumps(_jsonable(value), ensure_ascii=False))
    return _safe_text(str(value))


def _jsonable(value: Any) -> Any:
    """把嵌套结构转成可 json.dumps 的形式（日期转字符串、set 转列表）"""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (Decimal,)):
        return float(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    return value


def _write_cell(cell: Any, value: Any) -> None:
    """写一个单元格；文本一律强制成字符串，防公式注入与类型误判"""
    converted = _cell_value(value)
    cell.value = converted
    if isinstance(converted, str):
        # openpyxl 遇到 "=" 开头的字符串会把 data_type 定成 'f'（公式），显式改回文本
        cell.data_type = "s"
    elif isinstance(converted, datetime):
        cell.number_format = "yyyy-mm-dd hh:mm:ss"
    elif isinstance(converted, date):
        cell.number_format = "yyyy-mm-dd"
    elif isinstance(converted, time):
        cell.number_format = "hh:mm:ss"


def _display_width(text: str) -> int:
    """按显示宽度算长度：全角字符（中日韩）占 2 格"""
    total = 0
    for char in text[:200]:
        if char == "\n":
            return max(total, _MAX_COL_WIDTH)
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return total


def _column_width(name: str, rows: Sequence[Sequence[Any]], index: int) -> float:
    """列宽 = 表头与样本列内容的最大显示宽度（带上下限）"""
    width = _display_width(name)
    for row in rows[:_WIDTH_SAMPLE_ROWS]:
        if index >= len(row):
            break
        value = row[index]
        if value is None:
            continue
        text = value if isinstance(value, str) else str(_cell_value(value))
        width = max(width, _display_width(text))
    return min(max(width + 2, _MIN_COL_WIDTH), _MAX_COL_WIDTH)
