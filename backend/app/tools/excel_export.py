"""Excel 导出工具：把本轮的数据落成 .xlsx 文件，让用户能拿走去用。

为什么主路径是 sql 而不是「让模型把整张表写进工具参数」：
- 模型逐字复述几十行数据既费 token、又容易漏列抄错；而它刚跑过 texttosql_query，
  手里正好有那条 SQL。让工具重新执行一次拿全量，比让模型复述可靠得多。
- 导出的行数上限（EXPORT_ROW_LIMIT）比 texttosql_query 的 50 行大得多 ——
  「导出成 Excel」的意义就是拿到查询工具展示不完的那部分数据。
data 参数留给非数据库来源：模型自己整理的表格、read_url 摘到的 Markdown 表。

安全边界：
- SQL 复用 texttosql 的只读校验（单条 SELECT/WITH）与 LIMIT 兜底，不另开一条执行通路；
- 落盘前过 profiler.mask_for_export：密钥/证件类列整体打码，其余保持原始类型
  （不像发给模型的展示文本那样把数字转字符串、截断长文本，否则表格没法求和）；
- 文件名只取 basename 并清洗非法字符，目录由服务端常量决定，模型改不了路径（防穿越）；
- 同名文件不覆盖，补序号。

产物怎么交给用户：本工具只返回「文件落在哪里 + 行列数」的说明文本。要变成浏览器下载，
还需要一个带鉴权的下载端点（前端目前没有 Blob 下载逻辑），那是路由层的事，不在工具里做。
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from app.graph.tools import ToolCategory, register_tool

# 同目录的私有函数：只读校验与 LIMIT 兜底必须和 texttosql_query 完全一致，
# 复制一份迟早会漂（导出带了写语句、或上限规则不同，都比报错更糟）。
from app.sqlcodeorchestrator.sql.tools import (
    QUERY_TIMEOUT_SECONDS,
    _validate_readonly,
    _wrap_sql,
    fetch_rows,
)

logger = logging.getLogger(__name__)

# 导出目录：相对进程工作目录（服务里是 backend/）；模型只能给文件名，改不了目录
EXPORT_DIR = Path("exports")
# 单次导出最多取多少行：够出一份能用的报表，又不至于把内存和执行时间拖垮
EXPORT_ROW_LIMIT = 5000
# 文件名最多留多少字符（含后缀），太长的名字在浏览器/邮件附件里都容易出问题
MAX_FILENAME_CHARS = 80
# Windows / macOS 都不接受的字符，外加路径分隔符
_ILLEGAL_NAME_CHARS = re.compile(r"[\x00-\x1f\\/:*?\"<>|]")
DEFAULT_SHEET_NAME = "数据"


class ExcelExportArgs(BaseModel):
    """两种数据来源二选一：sql（推荐）或 data（模型手上的表格文本）"""

    sql: str = Field(
        default="",
        description=(
            "一条只读 SELECT / WITH，导出它的全量结果（至多 5000 行）。"
            "用户刚查过数据时直接复用那条 SQL，不要自己重写成别的口径。"
        ),
    )
    data: str = Field(
        default="",
        description=(
            "模型手上已有的表格数据：JSON 数组（如 [{\"列\": 值}]）或 Markdown 表格原文。"
            "非数据库来源时用，与 sql 二选一。"
        ),
    )
    filename: str = Field(
        default="",
        description="文件名（不含目录与后缀），不填按时间戳命名；服务端会强制加 .xlsx",
    )
    sheet: str = Field(default=DEFAULT_SHEET_NAME, description="工作表名，默认「数据」")
    title: str = Field(default="", description="可选：写在表格上方的大标题")


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "excel"],
    icon="file-spreadsheet",
    label="导出 Excel",
    max_calls=2,
    example='excel_export(sql="SELECT order_no, status, amount FROM po_order")',
)
class ExcelExportTool(BaseTool):
    """把查询结果或模型手上的表格导出成 Excel 文件。"""

    name: str = "excel_export"
    description: str = (
        "把数据导出成 Excel 文件（.xlsx）。用户说「导出表格 / 下载 Excel / 存成文件」时调用。"
        "两种来源二选一：sql 给一条只读 SELECT（推荐，直接复用刚才 texttosql_query 用过的 SQL，"
        "会重新执行并导出至多 5000 行，比查询工具展示的行多得多）；"
        "data 给 JSON 数组或 Markdown 表格原文（代码里整理好的数据、网页摘录的表格用这个）。"
        "返回文件路径、行数与列名；导出结果已按列脱敏（密码 / 证件类字段打码）。"
    )
    args_schema: ClassVar[Any] = ExcelExportArgs

    @classmethod
    def available(cls) -> bool:
        """依赖只有 openpyxl（已进 pyproject）；缺包时由 _arun 给出可读说明，不摘掉工具。"""
        return True

    async def _arun(  # type: ignore[override]
        self,
        sql: str = "",
        data: str = "",
        filename: str = "",
        sheet: str = DEFAULT_SHEET_NAME,
        title: str = "",
    ) -> str:
        try:
            from app import excel_export as excel
        except ImportError as exc:  # 部署环境漏装依赖时别把整轮回答作废
            return "导出不可用：当前环境缺少 openpyxl（%s）。请让管理员安装依赖后再试。" % exc

        sql = (sql or "").strip()
        data = (data or "").strip()
        if not sql and not data:
            return (
                "请提供 sql 或 data 之一：sql 是一条只读 SELECT（推荐复用刚才的查询），"
                "data 是 JSON 数组或 Markdown 表格原文。"
            )

        sheet_name = (sheet or "").strip() or DEFAULT_SHEET_NAME
        title_text = (title or "").strip() or None

        try:
            if sql:
                table, note = await _table_from_sql(excel, sql)
            else:
                table = excel.parse_text(data)
                note = "数据来源：调用方提供的表格文本"
        except excel.ExcelExportError as exc:  # 子类，必须排在 ValueError 前面
            return "导出失败：%s" % exc
        except ValueError as exc:
            return "导出被拒绝：%s。" % exc
        except asyncio.TimeoutError:
            return "导出超时（查询超过 %d 秒），请缩小范围或先加更具体的过滤条件。" % QUERY_TIMEOUT_SECONDS
        except OSError as exc:
            return "读取数据失败：%s。" % exc
        except Exception as exc:
            return "导出失败：%s。若与查询有关，先用 texttosql_query 确认 SQL 可用。" % exc

        if not table.rows:
            return "没有可导出的行，未生成文件。"

        target = _unique_target(_safe_stem(filename))
        try:
            path = excel.write_excel(table, target, sheet_name=sheet_name, title=title_text)
        except OSError as exc:
            return "写入文件失败：%s。" % exc

        columns = "、".join(table.columns[:20])
        if len(table.columns) > 20:
            columns += "…（共 %d 列）" % len(table.columns)
        logger.info("导出 Excel：%s（%d 行 × %d 列）", path, len(table.rows), len(table.columns))
        return (
            "已导出 Excel：%s\n工作表「%s」· %d 行 × %d 列\n列：%s\n%s"
            % (path, sheet_name, len(table.rows), len(table.columns), columns, note)
        )

    def _run(  # type: ignore[override]
        self,
        sql: str = "",
        data: str = "",
        filename: str = "",
        sheet: str = DEFAULT_SHEET_NAME,
        title: str = "",
    ) -> str:
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"


async def _table_from_sql(excel: Any, sql: str) -> tuple[Any, str]:
    """执行只读 SQL 并转成待写盘的 TableData；行/列名保持 SELECT 顺序。

    与 texttosql_query 的唯一区别是行数上限和脱敏口径：导出要全量 + 保类型，
    所以这边不调用只给模型看的 _format_rows/mask_value。
    """
    from app.sqlcodeorchestrator.sql.profiler import mask_for_export

    statement = _validate_readonly(sql)  # 非只读直接 ValueError，由调用方转成文本
    statement = _wrap_sql(statement, EXPORT_ROW_LIMIT, hard_limit=EXPORT_ROW_LIMIT)
    rows = await fetch_rows(statement, EXPORT_ROW_LIMIT)

    if not rows:
        return excel.TableData(columns=[], rows=[]), ""

    columns = list(rows[0].keys())
    table = excel.TableData(
        columns=columns,
        rows=[[mask_for_export(name, row.get(name)) for name in columns] for row in rows],
    )
    note = "数据来源：SQL 查询结果（密钥 / 证件类字段已打码）"
    if len(rows) >= EXPORT_ROW_LIMIT:
        note += "；已达上限 %d 行，如需更多请缩小查询范围分批导出" % EXPORT_ROW_LIMIT
    return table, note


def _safe_stem(filename: str) -> str:
    """文件名清洗：只保留 basename、去非法字符、剥掉模型自己写的后缀"""
    raw = (filename or "").strip().replace("\\", "/")
    if not raw:
        return ""
    stem = _ILLEGAL_NAME_CHARS.sub("_", Path(raw).name).strip(" .")
    if stem.lower().endswith(".xlsx"):
        stem = stem[:-5].strip(" .")
    return stem[:MAX_FILENAME_CHARS].strip(" .")


def _unique_target(stem: str) -> Path:
    """在 EXPORT_DIR 下取一个不覆盖已有文件的路径；没给名字就按时间戳命名"""
    base = stem or "数据_%s" % datetime.now().strftime("%Y%m%d_%H%M%S")
    target = EXPORT_DIR / ("%s.xlsx" % base)
    index = 1
    while target.exists():
        target = EXPORT_DIR / ("%s_%d.xlsx" % (base, index))
        index += 1
    return target


__all__ = ["EXPORT_DIR", "EXPORT_ROW_LIMIT", "ExcelExportArgs", "ExcelExportTool"]
