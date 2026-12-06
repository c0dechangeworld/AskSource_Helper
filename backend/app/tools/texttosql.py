"""TextToSQL 的 ReAct 工具集：把 Table Profile 与只读查询暴露成模型可调用的工具。

分工：
- app/texttosql/service.py —— 画像的读库实现（表清单 / 单表 / 整库）
- app/texttosql/vector_index.py —— 表文档的 Milvus 混合检索
- app/texttosql/profiler.py —— 脱敏与标识符转义
- 本文件 —— 模型看到什么：工具名、description、入参、返回文本

四个工具构成一个闭环：
1. texttosql_list_tables   先看有哪些表，决定下一张要看的表或检索词；
2. texttosql_describe_table 看单表画像（字段 / 枚举 / 关联 / 样例）；
3. texttosql_search_docs   混合检索表文档（向量 + BM25），问题跨表或不清楚表名时用；
4. texttosql_query         对目标库执行只读 SELECT，拿真实数据回答。

安全边界（query）：
- 只允许单条 SELECT / WITH，出现写操作或多语句直接拒绝；
- 强制套外层 LIMIT，并走独立只读引擎、语句超时；
- 结果按列语义脱敏（复用 profiler.mask_value）。

工具内绝不抛异常：ReAct 图里抛出的错误会作废整轮回答，失败一律返回说明文本。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, ClassVar

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.database import AsyncSessionLocal
from app.graph.tools import ToolCategory, register_tool

from app.texttosql import service as texttosql_service
from app.texttosql import vector_index
from app.texttosql.config import get_target_database
from app.texttosql.profiler import mask_value
from app.texttosql.render import render_table
from app.texttosql.schemas import TableProfile
from app.texttosql.service import TableNotFound

# 单表画像正文送给模型的上限：一张表的 Markdown 通常 1~3k 字，
# 再长就别整份塞了 —— 工具结果会留在消息里，之后每轮都要重发。
PROFILE_TEXT_LIMIT = 6000
# 检索命中后，每张表最多附多少字画像片段
SEARCH_SNIPPET_LIMIT = 800
# 一次查询最多返回多少行，以及单行单元格的展示上限
QUERY_ROW_LIMIT = 50
QUERY_CELL_LIMIT = 80
# 单条 SQL 的语句超时（秒），防止只读查询把目标库拖住
QUERY_TIMEOUT_SECONDS = 15
# 禁止出现在只读查询里的关键词（按词边界匹配，避免误伤 update_time 这类列名）
_WRITE_KEYWORDS = (
    "insert",
    "update",
    "delete",
    "drop",
    "truncate",
    "alter",
    "create",
    "replace",
    "rename",
    "grant",
    "revoke",
    "call",
    "load",
    "outfile",
    "infile",
    "lock",
    "unlock",
    "set",
)


# ---------------------------------------------------------------- 入参


class ListTablesArgs(BaseModel):
    """表清单不需要参数；保留 schema 是为了统一装饰与展示。"""


class DescribeTableArgs(BaseModel):
    table: str = Field(description="目标表名，先用 texttosql_list_tables 查到的名字")


class SearchDocsArgs(BaseModel):
    query: str = Field(description="检索词，尽量具体，描述你要找的数据或业务含义")
    limit: int = Field(default=3, description="返回几张表，1~6 张，默认 3 张")


class QueryArgs(BaseModel):
    sql: str = Field(
        description=(
            "单条只读 SELECT 或 WITH 查询；不要写 INSERT/UPDATE/DELETE/DDL，"
            "也不要写多条语句。可以先用 texttosql_describe_table 看字段名再写。"
        )
    )
    max_rows: int = Field(default=20, description="最多返回多少行，1~50，默认 20")


# ---------------------------------------------------------------- 序列化


def _format_profile(profile: TableProfile) -> str:
    """把单表画像压成给模型看的文本；正文超限时截断并说明。"""
    # 复用 service 落库时的同一份 Markdown，避免两套渲染规则漂移
    body = render_table(profile)
    if len(body) <= PROFILE_TEXT_LIMIT:
        return body
    return body[:PROFILE_TEXT_LIMIT] + "\n…（表文档过长，已截断；可用 texttosql_query 直接取数）"


def _cell(value: Any, column: str, table: str) -> str:
    """单元格展示：复用 profiler.mask_value 脱敏，再夹到展示上限。"""
    masked = mask_value(table, column, value)
    if len(masked) > QUERY_CELL_LIMIT:
        return masked[:QUERY_CELL_LIMIT] + "…"
    return masked


def _format_rows(rows: list[dict[str, Any]], table: str) -> str:
    """把查询结果压成「一行一条、列名: 值」的紧凑文本，模型好对齐。"""
    if not rows:
        return "（查询成功，没有返回任何行）"
    columns = list(rows[0].keys())
    lines = ["共 %d 行，列：%s" % (len(rows), "、".join(columns))]
    for index, row in enumerate(rows, start=1):
        pairs = "; ".join("%s=%s" % (name, _cell(row.get(name), name, table)) for name in columns)
        lines.append("[%d] %s" % (index, pairs))
    return "\n".join(lines)


# ---------------------------------------------------------------- 只读校验


def _validate_readonly(sql: str) -> str:
    """校验并规范化只读 SQL；不合格直接抛 ValueError（由工具转成说明文本）。

    校验点：
    - 去注释后必须以 SELECT / WITH 开头；
    - 不允许分号夹带第二条语句；
    - 不允许写操作关键词（按词边界）；
    - 必须真的包含 SELECT（WITH 也可能接 UPDATE，拦掉）。
    """
    raw = sql.strip()
    if not raw:
        raise ValueError("SQL 不能为空")

    # 去掉行注释与块注释，避免用注释绕过前缀校验
    stripped = re.sub(r"/\*.*?\*/", " ", raw, flags=re.S)
    stripped = re.sub(r"--[^\n]*", " ", stripped).strip()
    stripped = stripped.rstrip(";").strip()

    if not re.match(r"^(select|with)\b", stripped, flags=re.I):
        raise ValueError("只允许 SELECT 或 WITH 开头的只读查询")

    # 字符串字面量与反引号标识符先整体抽掉：值里的 create/set、值里的分号
    # 都不该被当成写关键词或多语句分隔
    bare = re.sub(r"'(?:''|[^'])*'", "''", stripped)
    bare = re.sub(r'"(?:""|[^"])*"', '""', bare)
    bare = re.sub(r"`(?:``|[^`])*`", "``", bare)

    # 抽掉字面量后仍含分号 = 多条语句
    if ";" in bare:
        raise ValueError("只允许单条语句，不能包含分号分隔的多条 SQL")

    lowered = bare.lower()
    if re.search(r"\bselect\b", lowered) is None:
        raise ValueError("查询里必须包含 SELECT")
    for keyword in _WRITE_KEYWORDS:
        if re.search(r"\b%s\b" % keyword, lowered):
            raise ValueError("只读查询不允许出现 %s" % keyword.upper())

    return stripped


def _wrap_sql(sql: str, max_rows: int) -> str:
    """套外层 LIMIT 兜底：模型自己写了 LIMIT 也不怕，外层再夹一次。"""
    return "SELECT * FROM (%s) AS _texttosql_readonly_sub LIMIT %d" % (sql, max_rows)


# ---------------------------------------------------------------- 工具


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="table",
    label="列出数据表",
    max_calls=3,
    example="texttosql_list_tables()",
)
class TextToSqlListTablesTool(BaseTool):
    """列出目标业务库有哪些表，供模型决定下一步看哪张表。"""

    name: str = "texttosql_list_tables"
    description: str = (
        "列出目标业务库的所有数据表及中文注释。"
        "回答任何数据问题之前，先用本工具确认有哪些表、表名怎么拼；"
        "不要凭猜测写表名。"
    )
    args_schema: ClassVar[Any] = ListTablesArgs

    @classmethod
    def available(cls) -> bool:
        """目标库连接串在配置里就当作可用；真正连不上由调用时返回说明。"""
        return bool(get_target_database())

    async def _arun(self) -> str:
        database = get_target_database()
        try:
            async with AsyncSessionLocal() as db:
                profiles = await texttosql_service.list_table_profiles(db)
        except Exception as exc:
            return (
                "读取表清单失败：%s。可以稍后再试，或让管理员先重建表描述。" % exc
            )

        if not profiles:
            return (
                "目标库 %s 还没有生成任何表描述。请让管理员点「重建描述」后再试；"
                "在此之前不要凭猜测回答。" % database
            )

        lines = ["目标库 %s 共 %d 张表（表名：注释）：" % (database, len(profiles))]
        for profile in profiles:
            comment = profile.comment or profile.summary or ""
            lines.append("- %s%s" % (profile.table, "：" + comment if comment else ""))
        return "\n".join(lines)

    def _run(self) -> str:  # type: ignore[override]
        raise NotImplementedError("texttosql_list_tables 只提供异步实现，请用 ainvoke/astream")


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="file-text",
    label="查看表画像",
    max_calls=6,
    example='texttosql_describe_table(table="po_order")',
)
class TextToSqlDescribeTableTool(BaseTool):
    """返回单表的字段、枚举、关联线索与脱敏样例。"""

    name: str = "texttosql_describe_table"
    description: str = (
        "查看一张表的完整画像：字段名与类型、中文注释、枚举取值、关联线索、脱敏样例。"
        "写查询前先用它确认字段名和取值格式；表名必须来自 texttosql_list_tables。"
    )
    args_schema: ClassVar[Any] = DescribeTableArgs

    @classmethod
    def available(cls) -> bool:
        return bool(get_target_database())

    async def _arun(self, table: str) -> str:
        table = (table or "").strip()
        if not table:
            return "表名不能为空，请传 texttosql_list_tables 返回的表名。"
        try:
            async with AsyncSessionLocal() as db:
                profile = await texttosql_service.get_table_profile(db, table)
        except TableNotFound as exc:
            return "%s。可以先用 texttosql_list_tables 确认表名。" % exc
        except Exception as exc:
            return "读取表画像失败：%s。" % exc
        return _format_profile(profile)

    def _run(self, table: str) -> str:  # type: ignore[override]
        raise NotImplementedError("texttosql_describe_table 只提供异步实现，请用 ainvoke/astream")


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="search",
    label="检索表文档",
    max_calls=4,
    example='texttosql_search_docs(query="订单与客户关联", limit=3)',
)
class TextToSqlSearchDocsTool(BaseTool):
    """在表描述文档上做稠密 + BM25 混合检索。"""

    name: str = "texttosql_search_docs"
    description: str = (
        "混合检索表描述文档（向量语义 + BM25 关键词，服务端 RRF 融合），"
        "返回最相关的若干张表的画像片段；结果是表级去重后的。"
        "适合口语化的业务概念、不确定命中哪张表时先用它；"
        "术语、字段名、表名这类精确词同样能命中。"
        "已知表名就直接用 texttosql_describe_table。"
    )
    args_schema: ClassVar[Any] = SearchDocsArgs

    @classmethod
    def available(cls) -> bool:
        """Milvus 配置默认指向本机；不可达时工具仍挂上，调用时返回失败说明。"""
        return True

    async def _arun(self, query: str, limit: int = 3) -> str:
        query = (query or "").strip()
        if not query:
            return "检索词不能为空。"
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 3
        count = max(1, min(count, 6))

        try:
            hits = await vector_index.search_table_docs(
                query, get_target_database(), limit=count
            )
        except Exception as exc:
            return (
                "表文档检索失败：%s。可以改用 texttosql_list_tables + "
                "texttosql_describe_table 逐张确认。" % exc
            )

        if not hits:
            return "没有检索到相关表文档。可以换个说法，或先用 texttosql_list_tables 看全表清单。"

        lines = ["检索「%s」命中 %d 张表：" % (query, len(hits))]
        for hit in hits:
            table = str(hit.get("table_name") or "")
            comment = str(hit.get("table_comment") or "")
            text_body = str(hit.get("profile_text") or "")
            head = "- %s%s" % (table, "：" + comment if comment else "")
            if text_body:
                head += "\n  " + text_body[:SEARCH_SNIPPET_LIMIT].replace("\n", "\n  ")
            lines.append(head)
        return "\n".join(lines)

    def _run(self, query: str, limit: int = 3) -> str:  # type: ignore[override]
        raise NotImplementedError("texttosql_search_docs 只提供异步实现，请用 ainvoke/astream")


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="play",
    label="只读查询",
    max_calls=5,
    example='texttosql_query(sql="SELECT order_no, status FROM po_order LIMIT 10")',
)
class TextToSqlQueryTool(BaseTool):
    """对目标库执行单条只读 SELECT，结果脱敏后返回。"""

    name: str = "texttosql_query"
    description: str = (
        "对目标业务库执行单条只读 SELECT / WITH 查询，返回少量脱敏后的行。"
        "写 SQL 前先用 texttosql_describe_table 确认表名与字段名；"
        "只允许查询，不允许写入或改结构。行数会自动限制。"
    )
    args_schema: ClassVar[Any] = QueryArgs

    @classmethod
    def available(cls) -> bool:
        return bool(get_target_database())

    async def _arun(self, sql: str, max_rows: int = 20) -> str:
        try:
            statement = _validate_readonly(sql)
        except ValueError as exc:
            return "查询被拒绝：%s。" % exc

        try:
            rows_limit = int(max_rows)
        except (TypeError, ValueError):
            rows_limit = 20
        rows_limit = max(1, min(rows_limit, QUERY_ROW_LIMIT))

        database = get_target_database()
        engine = texttosql_service.get_engine()
        wrapped = _wrap_sql(statement, rows_limit)

        try:
            async with engine.connect() as conn:
                result = await asyncio.wait_for(
                    conn.execute(text(wrapped)), timeout=QUERY_TIMEOUT_SECONDS
                )
                rows = [dict(row) for row in result.mappings().all()]
        except asyncio.TimeoutError:
            return "查询超时（超过 %d 秒），请缩小范围或加上更具体的过滤条件。" % QUERY_TIMEOUT_SECONDS
        except Exception as exc:
            return "查询执行失败：%s。请检查表名、字段名与语法。" % exc

        return _format_rows(rows, database)

    def _run(self, sql: str, max_rows: int = 20) -> str:  # type: ignore[override]
        raise NotImplementedError("texttosql_query 只提供异步实现，请用 ainvoke/astream")


__all__ = [
    "TextToSqlDescribeTableTool",
    "TextToSqlListTablesTool",
    "TextToSqlQueryTool",
    "TextToSqlSearchDocsTool",
]