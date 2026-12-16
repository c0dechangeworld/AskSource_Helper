"""TextToSQL 的 ReAct 工具集：把 Table Profile 与只读查询暴露成模型可调用的工具。

分工：
- app/sqlcodeorchestrator/sql/service.py —— 画像的读库实现（表清单 / 单表 / 整库）
- app/sqlcodeorchestrator/sql/recall.py —— 两级召回（先表结构、再字段结构）
- app/sqlcodeorchestrator/sql/profiler.py —— 脱敏与标识符转义
- 本文件 —— 模型看到什么：工具名、description、入参、返回文本

四个工具构成一个闭环：
1. texttosql_list_tables   先看有哪些表，决定下一张要看的表或检索词；
2. texttosql_describe_table 看单表画像（字段 / 枚举 / 关联 / 样例）；
3. texttosql_search_docs   两级召回定位表与字段，问题跨表或不清楚表名时用；
4. texttosql_query         对目标库执行只读 SELECT，拿真实数据回答。

安全边界（query）：
- 只允许单条 SELECT / WITH，出现写操作或多语句直接拒绝；
- 强制套外层 LIMIT，并走独立只读引擎、语句超时；
- 结果按列语义脱敏（复用 profiler.mask_value）。

工具内绝不抛异常：ReAct 图里抛出的错误会作废整轮回答，失败一律返回说明文本。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, ClassVar

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.database import AsyncSessionLocal
from app.graph.tools import ToolCategory, register_tool

from . import recall
from . import service as texttosql_service
from .config import get_target_database, get_target_url
from .profiler import mask_value
from .render import render_table
from .schemas import TableProfile
from .service import TableNotFound

logger = logging.getLogger(__name__)

# 单表画像正文送给模型的上限：一张表的 Markdown 通常 1~3k 字，
# 再长就别整份塞了 —— 工具结果会留在消息里，之后每轮都要重发。
PROFILE_TEXT_LIMIT = 6000
# 两级召回结果整段预算与单行上限：命中结果会留在消息里反复重发
RECALL_TEXT_LIMIT = 4000
TABLE_HEAD_LIMIT = 160
TABLE_COMMENT_LIMIT = 80
FIELD_LINE_LIMIT = 140
FIELD_PER_TABLE = 5
TRUNCATED_NOTE = "…（结果已截断，可用 texttosql_describe_table 看完整字段）"
_MATCH_HEADER = "   匹配字段："
# 一次查询最多返回多少行，以及单行单元格的展示上限
QUERY_ROW_LIMIT = 50
QUERY_CELL_LIMIT = 80
# 表清单最多列多少张：全清单会留在消息里反复重发，超出部分引导去检索
LIST_TABLES_MAX_ROWS = 120
# 单表画像进程内短缓存：同一会话/同一轮重复 describe 不必再读库与重渲染
PROFILE_CACHE_TTL_SECONDS = 60.0
_PROFILE_CACHE: dict[str, tuple[float, str]] = {}
# 单条 SQL 的语句超时（秒），防止只读查询把目标库拖住
QUERY_TIMEOUT_SECONDS = 15
# 禁止出现在只读查询里的关键词（按词边界匹配，避免误伤 update_time 这类列名）。
# grant / revoke / call / set / lock / unlock 只可能出现在语句开头，而开头已被限制为
# SELECT / WITH、分号也已拦多语句，列进来只会误伤 `set_flag` 之外的独立列名（如 `set`）。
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
    "load",
    "load_file",
    "outfile",
    "dumpfile",
    "infile",
)
# 这三个同时是 MySQL 字符串函数：REPLACE(x,'a','b') / TRUNCATE(n,2) / INSERT(s,1,2,'x')
# 都是合法只读用法，只在「后面紧跟 (」时放行；REPLACE INTO / TRUNCATE TABLE 仍被拦。
_FUNCTION_SAFE_KEYWORDS = frozenset({"insert", "replace", "truncate"})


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
            "单条只读 SELECT 或 WITH 查询（目标库是 MySQL）；不要写 INSERT/UPDATE/DELETE/DDL，"
            "也不要写多条语句。字段未知时先用 texttosql_describe_table 看字段名再写。"
            "日期用 DATE_FORMAT/MONTH，不要用 SQLite 的 strftime；"
            "SELECT 非聚合表达式必须与 GROUP BY 一致；"
            "1:N JOIN 后不要直接 SUM 主表字段（会被明细行数放大）。"
            "问“哪些/是否有/算错了几个”这类需要全量判断的问题，"
            "用 COUNT/SUM(CASE WHEN)/GROUP BY 一条聚合 SQL 得出计数和结论，"
            "不要靠 LIMIT 分批翻页反复查询。"
        )
    )
    max_rows: int = Field(default=20, description="最多返回多少行，1~50，默认 20")


# ---------------------------------------------------------------- 序列化


def _format_profile(profile: TableProfile) -> str:
    """把单表画像压成给模型看的文本；正文超限时按行截断并说明。

    按行截断而不是按字符：样例值常是 JSON 代码块，字符截断会切在半个对象中间，
    模型会把残缺 JSON 当成真实结构去写 SQL。
    """
    # 复用 service 落库时的同一份 Markdown，避免两套渲染规则漂移
    body = render_table(profile)
    if len(body) <= PROFILE_TEXT_LIMIT:
        return body
    kept: list[str] = []
    used = 0
    for line in body.splitlines():
        if used + len(line) + 1 > PROFILE_TEXT_LIMIT:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept) + "\n…（表文档过长，已按整行截断；可用 texttosql_query 直接取数）"


def _cell(value: Any, column: str, table: str) -> str:
    """单元格展示：复用 profiler.mask_value 脱敏，再夹到展示上限。

    table 必须传真实表名：mask_value 里有按表名做的精确规则（如 sys_user.name），
    传库名会让这些规则永久失效。
    """
    masked = mask_value(table, column, value)
    if len(masked) > QUERY_CELL_LIMIT:
        return masked[:QUERY_CELL_LIMIT] + "…"
    return masked


def _format_rows(rows: list[dict[str, Any]], table: str = "*") -> str:
    """把查询结果压成「一行一条、列名: 值」的紧凑文本，模型好对齐。

    table 是 SQL 涉及的表名（结果列可能聚合自多表，取不清时传 "*"）；
    脱敏以列名为主要依据，表名只用于少数按表区分的规则。
    """
    if not rows:
        return "（查询成功，没有返回任何行）"
    columns = list(rows[0].keys())
    lines = ["共 %d 行，列：%s" % (len(rows), "、".join(columns))]
    for index, row in enumerate(rows, start=1):
        pairs = "; ".join("%s=%s" % (name, _cell(row.get(name), name, table)) for name in columns)
        lines.append("[%d] %s" % (index, pairs))
    return "\n".join(lines)


# ---------------------------------------------------------------- 两级召回渲染


def _format_field_line(field_hit: "recall.FieldHit") -> str:
    detail = (field_hit.comment or field_hit.text.replace("\n", " ")).strip()
    line = "   - %s (%s)：%s  [%.2f]" % (
        field_hit.column,
        field_hit.data_type,
        detail,
        field_hit.score,
    )
    return line[:FIELD_LINE_LIMIT]


def _format_recall(query: str, hits: list["recall.TableHit"]) -> str:
    """把两级召回结果压成有预算上限的文本：表头 + 命中字段 + 表说明。"""
    header = "检索「%s」命中 %d 张表（表级 + 字段级合并）：" % (query, len(hits))
    lines = [header]
    used = len(header)
    truncated = False

    for index, hit in enumerate(hits, start=1):
        # 先截表名/注释再拼分数，保证 [0.93] 不会被 TABLE_HEAD_LIMIT 裁掉。
        # 预留 12 而不是 10：head = "%d. "（最多 4 字符）+ name + "  [%.2f]"（8 字符），
        # 两位序号时 4 + 8 = 12，留 10 会让 head 超出 TABLE_HEAD_LIMIT 两个字符
        comment = (hit.comment or "")[:TABLE_COMMENT_LIMIT]
        name = hit.table + (" —— " + comment if comment else "")
        name = name[: max(1, TABLE_HEAD_LIMIT - 12)]
        head = "%d. %s  [%.2f]" % (index, name, hit.final_score)

        field_lines = [_format_field_line(item) for item in hit.fields[:FIELD_PER_TABLE]]
        summary_line = ""
        if hit.summary:
            summary_line = ("   表说明：%s" % hit.summary).replace("\n", "；")
            summary_line = summary_line[: FIELD_LINE_LIMIT * 2]

        # 单表超过预算时至少保留表头 + 前 2 个字段；连这个都放不下就整体停止
        must_use = len(head) + 1 + sum(len(line) + 1 for line in field_lines[:2])
        if field_lines:
            must_use += len(_MATCH_HEADER) + 1
        elif summary_line:
            must_use += len(summary_line) + 1
        if used + must_use > RECALL_TEXT_LIMIT:
            truncated = True
            break

        lines.append(head)
        used += len(head) + 1

        if field_lines:
            lines.append(_MATCH_HEADER)
            used += len(_MATCH_HEADER) + 1
            for line in field_lines:
                if used + len(line) + 1 > RECALL_TEXT_LIMIT:
                    truncated = True
                    break
                lines.append(line)
                used += len(line) + 1

        if truncated:
            break

        # 表说明放在字段列表之后，换行压成分号
        if summary_line:
            if used + len(summary_line) + 1 <= RECALL_TEXT_LIMIT:
                lines.append(summary_line)
                used += len(summary_line) + 1
            else:
                truncated = True
                break

    if truncated:
        lines.append(TRUNCATED_NOTE)
    return "\n".join(lines)


# ---------------------------------------------------------------- 只读校验


def _strip_comments(sql: str) -> str:
    """状态机剥注释：跳过字符串字面量内部的 `--` / `#` / `/*…*/`。

    支持 `--`（MySQL 要求后面跟空白/控制字符）、`#`、`/*…*/` 三种注释；
    引号内的内容原样保留，避免把带 `--` 的字面量截断成未闭合引号。
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    quote: str | None = None

    while index < length:
        char = sql[index]
        if quote is not None:
            out.append(char)
            if char == quote:
                # SQL 里 '' / "" 表示转义引号，两个连续的引号算一个字符
                if index + 1 < length and sql[index + 1] == quote:
                    out.append(quote)
                    index += 2
                    continue
                quote = None
            index += 1
            continue

        if char in ("'", '"'):
            quote = char
            out.append(char)
            index += 1
            continue

        if char == "#":
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline
            out.append(" ")
            continue

        if char == "-" and sql.startswith("--", index):
            # MySQL 只在 `--` 后跟空白/行尾时把它当注释；否则是 a--b 这类表达式
            following = sql[index + 2 : index + 3]
            if not following or following.isspace():
                newline = sql.find("\n", index)
                index = length if newline < 0 else newline
                out.append(" ")
                continue

        if char == "/" and sql.startswith("/*", index):
            close = sql.find("*/", index + 2)
            index = length if close < 0 else close + 2
            out.append(" ")
            continue

        out.append(char)
        index += 1

    return "".join(out)


def _blank_literals(sql: str) -> str:
    """把字符串字面量整体替换成 ''，只用于关键词/分号校验。"""
    bare = re.sub(r"'(?:''|[^'])*'", "''", sql)
    bare = re.sub(r'"(?:""|[^"])*"', '""', bare)
    bare = re.sub(r"`(?:``|[^`])*`", "``", bare)
    return bare


def _validate_readonly(sql: str) -> str:
    """校验并规范化只读 SQL；不合格直接抛 ValueError（由工具转成说明文本）。

    校验点：
    - 去注释后必须以 SELECT / WITH 开头；
    - 不允许分号夹带第二条语句；
    - 不允许写操作关键词（按词边界，字符串函数例外）；
    - 必须真的包含 SELECT（WITH 也可能接 UPDATE，拦掉）。

    注释剥离必须走状态机：只用正则删「/*…*/」「--…」会误删字符串里的 `--`，
    也会漏掉 MySQL 的 `#` 注释（注释里写 set 就会被误判成写操作）。
    """
    raw = sql.strip()
    if not raw:
        raise ValueError("SQL 不能为空")

    stripped = _strip_comments(raw).strip()
    stripped = stripped.rstrip(";").strip()

    if not re.match(r"^(select|with)\b", stripped, flags=re.I):
        raise ValueError("只允许 SELECT 或 WITH 开头的只读查询")

    # 执行层用的文本仍保留字符串字面量（值要原样进 SQL），
    # 但校验必须在「字面量已抽空」的 bare 上做：值里的 create/set
    # 不该被当写关键词，值里的分号也不该被当多语句分隔。
    bare = _blank_literals(stripped)

    # 抽掉字面量后仍含分号 = 多条语句
    if ";" in bare:
        raise ValueError("只允许单条语句，不能包含分号分隔的多条 SQL")

    lowered = bare.lower()
    if re.search(r"\bselect\b", lowered) is None:
        raise ValueError("查询里必须包含 SELECT")
    for keyword in _WRITE_KEYWORDS:
        if keyword in _FUNCTION_SAFE_KEYWORDS:
            # REPLACE( / TRUNCATE( / INSERT( 是只读字符串函数，放行；
            # REPLACE INTO、TRUNCATE TABLE 后面不是左括号，仍被拦。
            pattern = r"\b%s\b(?!\s*\()" % keyword
        else:
            pattern = r"\b%s\b" % keyword
        if re.search(pattern, lowered):
            raise ValueError("只读查询不允许出现 %s" % keyword.upper())

    return stripped


def _wrap_sql(sql: str, max_rows: int, *, hard_limit: int = QUERY_ROW_LIMIT) -> str:
    """对 SQL 做行数兜底：能解析到内层 LIMIT 就取较小值，否则追加 LIMIT。

    不使用 `SELECT * FROM (...) LIMIT n` 包裹：派生表要求列名唯一，
    `SELECT a.id, b.id FROM ...` 这类合法 SQL 会被数据库以 Duplicate column 拒绝；
    `WITH` 在 MySQL 5.7 也无法进派生表。执行层另有 fetchmany 限制，本函数只需守住
    「模型自己写了 LIMIT 9999」这种显式放大的情况，并在其余场景补一个上限。
    """
    limit = max(1, min(int(max_rows), hard_limit))
    match = re.search(r"\blimit\s+(\d+)\s*(?:offset\s+\d+\s*)?$", sql, flags=re.I)
    if match is None:
        match = re.search(r"\blimit\s+(\d+)\s*offset\s+\d+", sql, flags=re.I)
    if match is not None:
        inner = int(match.group(1))
        if inner <= limit:
            return sql
        start, end = match.span(1)
        return sql[:start] + str(limit) + sql[end:]
    return sql.rstrip() + " LIMIT %d" % limit


async def fetch_rows(sql: str, limit: int, *, timeout: float = QUERY_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """执行一条**已校验**的只读 SQL，取至多 limit 行（dict 记录，列序保持 SELECT 顺序）。

    抽成公共函数是为了让 texttosql_query 与 excel_export 共用同一套执行方式：
    服务端游标必须走 stream()（execute(stream_results=True) 会被 SQLAlchemy 拒绝），
    再异步 fetchmany。两套写法迟早会漂，导出尤其不能和查询取到不一样的数据。
    调用方负责只读校验与 LIMIT 兜底，这里不再重复。
    """
    engine = texttosql_service.get_engine()
    async with engine.connect() as conn:
        result = await asyncio.wait_for(conn.stream(text(sql)), timeout=timeout)
        rows = await asyncio.wait_for(result.mappings().fetchmany(limit), timeout=timeout)
    return [dict(row) for row in rows]


# ---------------------------------------------------------------- 工具


# available() 的实连探测结果缓存秒数：工具在每个模型调用前都要被探测一次，
# 不能每次都 ping 目标库；但又不能永久缓存，否则库恢复后工具不再出现。
AVAILABILITY_TTL_SECONDS = 120.0
_availability_cache: tuple[float, bool] | None = None


def _probe_target_database(timeout: float = 3.0) -> bool:
    """带 TTL 的目标库连通性探测；任何异常都当不可用。

    available() 是同步类方法，而建池发生在 lifespan / reload 的**运行中的事件循环**里，
    所以这里不能用 asyncio.run —— 它会直接抛 RuntimeError，被 tool_is_available 吞掉后
    三个 texttosql 工具会被误判为「缺密钥」而整体不挂载。改用 pymysql 同步连接做探测，
    既无事件循环冲突，也不会污染异步引擎的连接池（异步引擎留给真正的查询用）。
    """
    global _availability_cache
    now = time.monotonic()
    if _availability_cache is not None and now - _availability_cache[0] < AVAILABILITY_TTL_SECONDS:
        return _availability_cache[1]

    ok = False
    if get_target_database():
        try:
            import pymysql

            url = get_target_url()
            conn = pymysql.connect(
                host=url.host or "127.0.0.1",
                port=int(url.port or 3306),
                user=url.username or "",
                password=url.password or "",
                database=url.database or "",
                connect_timeout=timeout,
                read_timeout=timeout,
                write_timeout=timeout,
            )
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
            finally:
                conn.close()
            ok = True
        except Exception as exc:
            logger.debug("目标库探测失败：%s", exc)
    _availability_cache = (now, ok)
    return ok


def target_database_available() -> bool:
    """目标库可用性的公共入口（供编排器判断是否挂载），与工具探测共享 TTL 缓存。"""
    return _probe_target_database()


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="table",
    label="列出数据表",
    max_calls=3,
    # 只作为编排器 sql 节点的工具箱；主 agent 的入口是 data_orchestrator，
    # 不让四个工具各自暴露，避免模型绕开计划直接拼 SQL。
    enabled_by_default=False,
    example="texttosql_list_tables()",
)
class TextToSqlListTablesTool(BaseTool):
    """列出目标业务库有哪些表，供模型决定下一步看哪张表。"""

    name: str = "texttosql_list_tables"
    description: str = (
        "列出目标业务库的所有数据表及中文注释。"
        "在不知道表名、或需要目标库全表清单时用；"
        "已能从问题里认出表，或问题问的是业务口径（单据名、金额、数量）时，"
        "优先用 texttosql_search_docs 定位表，不必先列全表。"
        "确认表名后再用 texttosql_describe_table 看字段。"
    )
    args_schema: ClassVar[Any] = ListTablesArgs

    @classmethod
    def available(cls) -> bool:
        """目标库真连得上才挂进图（探测结果缓存 AVAILABILITY_TTL_SECONDS 秒）。"""
        return _probe_target_database()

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

        # 表多时只给前 LIST_TABLES_MAX_ROWS 行：全表清单会一直留在消息里，
        # 之后每轮都要重发，撑爆上下文比「少看几张表」代价大得多。
        shown = profiles[:LIST_TABLES_MAX_ROWS]
        lines = ["目标库 %s 共 %d 张表（表名：注释）：" % (database, len(profiles))]
        for profile in shown:
            comment = profile.comment or profile.summary or ""
            lines.append("- %s%s" % (profile.table, "：" + comment if comment else ""))
        remaining = len(profiles) - len(shown)
        if remaining > 0:
            lines.append(
                "…还有 %d 张表未列出。不要据此认定某张表不存在；"
                "用 texttosql_search_docs 按业务含义检索更准。" % remaining
            )
        return "\n".join(lines)

    def _run(self) -> str:  # type: ignore[override]
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="file-text",
    label="查看表画像",
    max_calls=6,
    enabled_by_default=False,
    example='texttosql_describe_table(table="po_order")',
)
class TextToSqlDescribeTableTool(BaseTool):
    """返回单表的字段、枚举、关联线索与脱敏样例。"""

    name: str = "texttosql_describe_table"
    description: str = (
        "查看一张表的完整画像：字段名与类型、中文注释、枚举取值、关联线索、脱敏样例。"
        "字段未知时先用它确认字段名和取值格式；已知信息里已经给出确认过的字段时可跳过，"
        "不要重复查看。表名可来自 texttosql_search_docs "
        "或 texttosql_list_tables 的返回值，不要凭猜测造表名。"
    )
    args_schema: ClassVar[Any] = DescribeTableArgs

    @classmethod
    def available(cls) -> bool:
        return _probe_target_database()

    async def _arun(self, table: str) -> str:
        table = (table or "").strip()
        if not table:
            return "表名不能为空，请传 texttosql_search_docs 或 texttosql_list_tables 返回的表名。"
        now = time.monotonic()
        cached = _PROFILE_CACHE.get(table)
        if cached is not None and now - cached[0] < PROFILE_CACHE_TTL_SECONDS:
            return cached[1]
        try:
            async with AsyncSessionLocal() as db:
                profile = await texttosql_service.get_table_profile(db, table)
        except TableNotFound as exc:
            return "%s。可先用 texttosql_search_docs 按业务含义找表，或用 texttosql_list_tables 核对表名。" % exc
        except Exception as exc:
            return "读取表画像失败：%s。" % exc
        rendered = _format_profile(profile)
        _PROFILE_CACHE[table] = (now, rendered)
        return rendered

    def _run(self, table: str) -> str:  # type: ignore[override]
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="search",
    label="检索表文档",
    max_calls=4,
    enabled_by_default=False,
    example='texttosql_search_docs(query="订单与客户关联", limit=3)',
)
class TextToSqlSearchDocsTool(BaseTool):
    """先表结构、再字段结构的两级召回。"""

    name: str = "texttosql_search_docs"
    description: str = (
        "先按业务含义召回表结构，再在候选表内召回字段结构，"
        "合并后返回最相关的表与命中字段。"
        "口语化的业务问题是首选入口：用户按单据名、业务口径描述要查的金额、数量、"
        "时间范围时，先用本工具定位表，不要先列全表；"
        "术语、字段名、表名这类精确词同样能命中。"
        "已知准确表名就直接用 texttosql_describe_table，"
        "本工具返回的表名也可直接传给 texttosql_describe_table；"
        "若后续要交给 analyze_data 做多步分析，把命中的表名与关键字段写进它的 background"
        " —— 子代理没有本工具，也看不到检索过程。"
    )
    args_schema: ClassVar[Any] = SearchDocsArgs

    @classmethod
    def available(cls) -> bool:
        """Milvus 配了地址就当可用；真连不上由调用时返回失败说明。

        不做实连探测：Milvus 不可达时仍有 BM25/稠密单路降级，直接摘掉工具反而让模型
        失去唯一的检索入口。
        """
        return bool(get_target_database())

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
            hits = await recall.search(query, get_target_database(), limit=count)
        except Exception as exc:
            # 任何一级抛错都在这里落地成说明文本，不往 ReAct 图外冒
            return (
                "表文档检索失败：%s。可先用 texttosql_list_tables 看清表名，"
                "再用 texttosql_describe_table 确认字段（这是降级路径，不是首选）。" % exc
            )

        if not hits:
            return (
                "没有检索到相关表文档。先换个更贴近表注释的说法再检索一次；"
                "仍无结果时再用 texttosql_list_tables 看全表清单。"
            )
        return _format_recall(query, hits)

    def _run(self, query: str, limit: int = 3) -> str:  # type: ignore[override]
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"


@register_tool(
    category=ToolCategory.DATA,
    tags=["data", "texttosql"],
    icon="play",
    label="只读查询",
    max_calls=5,
    enabled_by_default=False,
    example='texttosql_query(sql="SELECT order_no, status FROM po_order LIMIT 10")',
)
class TextToSqlQueryTool(BaseTool):
    """对目标库执行单条只读 SELECT，结果脱敏后返回。"""

    name: str = "texttosql_query"
    description: str = (
        "对目标业务库（MySQL）执行单条只读 SELECT / WITH 查询，返回少量脱敏后的行。"
        "字段未知时先用 texttosql_describe_table 确认表名与字段名，已知字段可直接写 SQL；"
        "只允许查询，不允许写入或改结构。行数会自动限制。"
        "日期用 DATE_FORMAT/MONTH 而非 strftime；1:N JOIN 后不要直接 SUM 主表字段。"
        "需要判断“哪些/全部/有没有算错”时，用聚合 SQL 一次拿到结论，不要分页反复查。"
        "聚合查询成功返回后直接汇总结论，不要为同一指标重复换写法重跑。"
    )
    args_schema: ClassVar[Any] = QueryArgs

    @classmethod
    def available(cls) -> bool:
        return _probe_target_database()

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

        statement = _wrap_sql(statement, rows_limit)

        try:
            rows = await fetch_rows(statement, rows_limit)
        except asyncio.TimeoutError:
            return "查询超时（超过 %d 秒），请缩小范围或加上更具体的过滤条件。" % QUERY_TIMEOUT_SECONDS
        except Exception as exc:
            return "查询执行失败：%s。请检查表名、字段名与语法。" % exc

        result = _format_rows(rows)
        if len(rows) >= rows_limit:
            result += (
                "\n（结果已达 max_rows=%d 上限，后面可能还有行。"
                "若要判断“哪些/全部/是否算错”，请用 COUNT / SUM(CASE WHEN) / GROUP BY "
                "写一条聚合 SQL 一次得出结论，不要靠 LIMIT 分批翻页。）" % rows_limit
            )
        return result

    def _run(self, sql: str, max_rows: int = 20) -> str:  # type: ignore[override]
        return "本工具需要在异步链路里执行（请用 ainvoke / astream）。"


__all__ = [
    "TextToSqlDescribeTableTool",
    "TextToSqlListTablesTool",
    "TextToSqlQueryTool",
    "TextToSqlSearchDocsTool",
]


















