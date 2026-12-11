"""Excel 导出：把「模型返回的数据」落成 .xlsx 文件。

设计要点：
- 模型的输出形态并不固定：可能是纯 JSON、```json 围栏里的 JSON、Markdown 表格，
  也可能是调用方已经拿到手的 list[dict] / 二维数组 / {"columns": [...], "rows": [...]}。
  所以先把一切输入归一到唯一的中间结构 :class:`TableData`，写盘只认这一份，
  新增输入形态时只需要动解析层。
- 只用 openpyxl，不引 pandas：pandas 为了写一个表格要带上 numpy，而且它的类型推断会把
  "00123" 这种编码吃成数字，导出结果和模型给的原文对不上。
- 单元格按值类型分派：None 留空、数值 / bool / 日期原样写（日期带时区时先转成
  Asia/Shanghai 的无时区时间，Excel 不接受带时区的时间）、其余统一按文本写。
  文本会做三件事：去掉 Excel 不接受的控制字符、截断到 32767 字符上限、
  强制 data_type="s" —— 否则以 "=" 开头的内容会被当成公式，轻则显示 #NAME?，
  重则被 Excel 执行（CSV 注入的老问题）。
- 表头去重不靠报错：重名列会让筛选和透视表直接失效，重名时补 _2 / _3 后缀。
- 列宽按内容估算（中日韩字符按 2 个宽度算），有上下限；超长文本自动换行，
  避免一列 500 字的描述把整张表撑成一条竖线。
- 表头加粗 + 底色 + 冻结首行 + 自动筛选，让下游拿到文件就能直接排序/筛选。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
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

__all__ = [
    "DEFAULT_EXPORT_DIR",
    "ExcelExportError",
    "TableData",
    "build_workbook",
    "export_text",
    "parse_text",
    "to_table",
    "write_excel",
]

# 默认落盘目录：相对当前工作目录，服务里通常是 backend/
DEFAULT_EXPORT_DIR = Path("exports")
DEFAULT_SHEET_NAME = "数据"

# 单元格宽度上限：Excel 硬上限是 255，但再宽就得横向滚动了，60 是比较舒服的值
_MIN_COL_WIDTH = 8
_MAX_COL_WIDTH = 60
# Excel 单个单元格的字符上限
_MAX_CELL_CHARS = 32767
# 超过这个长度就自动换行（列宽已被 _MAX_COL_WIDTH 卡住，不换行就看不全）
_WRAP_THRESHOLD = 40
# 估算列宽时最多看多少行，避免几万行数据把这一步拖慢
_WIDTH_SAMPLE_ROWS = 200

_TZ = ZoneInfo("Asia/Shanghai")

# Excel/openpyxl 不接受的控制字符（保留 \t \n \r）
_ILLEGAL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# 工作表名不允许的字符，且长度上限 31
_SHEET_NAME_ILLEGAL = re.compile(r"[\[\]:*?/\\]")

_FENCE = re.compile(r"```[ \t]*(?:json|JSON|js|javascript)?[ \t]*\n(.*?)```", re.DOTALL)


class ExcelExportError(ValueError):
    """输入既不是可解析的表格数据，也不是能兜底的 JSON / Markdown 表格"""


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
    """把任意受支持的输入归一成 TableData（不合法时抛 ExcelExportError）"""
    if isinstance(data, TableData):
        return _normalize(data)
    if isinstance(data, str):
        return parse_text(data)
    if isinstance(data, Mapping):
        return _normalize(_from_mapping(data))
    if isinstance(data, Sequence) and not isinstance(data, (bytes, bytearray)):
        return _normalize(_from_sequence(list(data)))
    raise ExcelExportError(
        f"无法识别的数据类型 {type(data).__name__}；"
        "支持 list[dict] / list[list] / {'columns': [...], 'rows': [...]} / JSON 文本 / Markdown 表格"
    )


def parse_text(text: str) -> TableData:
    """从模型返回的文本里抠出表格。

    探测顺序：```json 围栏 -> 整段 JSON -> Markdown 表格。
    前两种失败不算错误（模型经常在 JSON 外面加一句解释），
    三种都失败才说明这段文本里根本没有表格。
    """
    raw = (text or "").strip()
    if not raw:
        raise ExcelExportError("输入为空，没有可导出的数据")

    for block in _FENCE.findall(raw):
        table = _try_json(block)
        if table is not None:
            return _normalize(table)

    table = _try_json(raw)
    if table is not None:
        return _normalize(table)

    table = _parse_markdown_table(raw)
    if table is not None:
        return _normalize(table)

    raise ExcelExportError(
        "文本里没找到可导出的表格：JSON 解析失败，也没有 Markdown 表格"
        "（形如 | 列1 | 列2 | 后面跟一行 | --- | --- |）"
    )


def _try_json(text: str) -> TableData | None:
    """尝试按 JSON 解析；解析不出来返回 None（交给下一种格式兜底）"""
    try:
        payload = json.loads(text.strip())
    except (json.JSONDecodeError, TypeError):
        return None
    return _from_payload(payload)


def _from_payload(payload: Any) -> TableData:
    """JSON 解析结果 -> TableData；结构不对时抛 ExcelExportError"""
    if isinstance(payload, Mapping):
        return _from_mapping(payload)
    if isinstance(payload, list):
        return _from_sequence(payload)
    raise ExcelExportError(
        f"JSON 顶层类型是 {type(payload).__name__}，需要 list（记录）或 object（含 columns/rows）"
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
    # 单个对象的兜底：一行键值对，比直接报错更贴近「模型返回了一条汇总」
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


def _parse_markdown_table(text: str) -> TableData | None:
    """找第一段 Markdown 表格：表头行 + 分隔行 + 数据行"""
    lines = text.splitlines()
    for idx in range(len(lines) - 1):
        header_line = lines[idx]
        if "|" not in header_line or not _is_md_separator(lines[idx + 1]):
            continue
        columns = [_column_name(c) for c in _split_md_row(header_line)]
        rows: list[list[Any]] = []
        for line in lines[idx + 2 :]:
            if "|" not in line:
                break
            rows.append([_md_cell(c) for c in _split_md_row(line)])
        return TableData(columns=columns, rows=rows)
    return None


def _is_md_separator(line: str) -> bool:
    if "-" not in line or "|" not in line:
        return False
    cells = [c for c in _split_md_row(line) if c]
    if not cells:
        return False
    return all(re.fullmatch(r":?-{1,}:?", c) for c in cells) and any("-" in c for c in cells)


def _split_md_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip().replace("\\|", "|") for cell in text.split("|")]


def _md_cell(cell: str) -> Any:
    """Markdown 单元格 -> 值：纯数字转成数字，空字符串转成 None"""
    text = cell.strip()
    if text in ("", "-", "—"):
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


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
    path: str | Path | None = None,
    *,
    sheet_name: str = DEFAULT_SHEET_NAME,
    title: str | None = None,
    out_dir: str | Path | None = None,
) -> Path:
    """把数据写成 .xlsx，返回文件的绝对路径。

    path 为空时在 out_dir（默认 exports/）下按时间戳自动命名；
    path 指向目录时等同于「在该目录下自动命名」。
    """
    table = to_table(data)
    target = _resolve_path(path, out_dir)
    wb = build_workbook(table, sheet_name=sheet_name, title=title)
    target.parent.mkdir(parents=True, exist_ok=True)
    wb.save(target)
    logger.info("已导出 Excel：%s（%d 行 × %d 列）", target, len(table.rows), len(table.columns))
    return target.resolve()


def export_text(
    text: str,
    path: str | Path | None = None,
    **kwargs: Any,
) -> Path:
    """直接从模型返回的文本导出（JSON / ```json 围栏 / Markdown 表格都行）"""
    return write_excel(parse_text(text), path, **kwargs)


# ------------------------------------------------------------------ 内部工具

_HEADER_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TITLE_FONT = Font(name="微软雅黑", size=14, bold=True)
_BODY_FONT = Font(name="微软雅黑", size=11)
_THIN_SIDE = Side(style="thin", color="D9D9D9")
_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)


def _resolve_path(path: str | Path | None, out_dir: str | Path | None) -> Path:
    """决定最终写哪个文件：显式路径 / 目录 / 自动命名，统一带上 .xlsx 后缀"""
    if path is None:
        return _unique_path(Path(out_dir or DEFAULT_EXPORT_DIR).expanduser(), "数据")

    target = Path(path).expanduser()
    if target.is_dir():
        return _unique_path(target, "数据")

    suffix = target.suffix.lower()
    if suffix == ".xlsx":
        return target
    if suffix == "":
        return target.with_suffix(".xlsx")
    raise ExcelExportError(f"只支持 .xlsx 输出，收到后缀 {target.suffix!r}")


def _unique_path(directory: Path, stem: str) -> Path:
    """时间戳命名；同秒重复生成时补序号，不覆盖已有文件"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = directory / f"{stem}_{stamp}.xlsx"
    index = 1
    while candidate.exists():
        candidate = directory / f"{stem}_{stamp}_{index}.xlsx"
        index += 1
    return candidate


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


# ------------------------------------------------------------------ CLI


def _read_input(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    return Path(source).expanduser().read_text(encoding="utf-8-sig")


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：python -m app.excel_export -i result.json -o 报表.xlsx"""
    parser = argparse.ArgumentParser(
        prog="python -m app.excel_export",
        description="把模型返回的数据（JSON / ```json 围栏 / Markdown 表格）导出成 Excel",
    )
    parser.add_argument("-i", "--input", default="-", help="输入文件，默认从标准输入读")
    parser.add_argument("-o", "--output", help="输出 .xlsx 路径；不填则自动命名到 --out-dir")
    parser.add_argument("--out-dir", default=str(DEFAULT_EXPORT_DIR), help="自动命名时的目录，默认 exports/")
    parser.add_argument("--sheet", default=DEFAULT_SHEET_NAME, help="工作表名，默认「数据」")
    parser.add_argument("--title", help="表格上方的大标题（可选）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        text = _read_input(args.input)
        path = export_text(text, args.output, sheet_name=args.sheet, title=args.title, out_dir=args.out_dir)
    except ExcelExportError as exc:
        print(f"导出失败：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"读写失败：{exc}", file=sys.stderr)
        return 1

    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
