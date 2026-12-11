"""目标库的同步只读访问层。

为什么用同步 pymysql 而不是 app 那套 aiomysql + SQLAlchemy：
本模块的主要调用方是**沙箱子进程**（runner.py），那里没有事件循环，也不需要连接池；
再引一套 async 栈只会让子进程的启动变慢。同步实现也更好在 `q()` 里被模型代码直接调。

只读保证来自三处：sqlguard 的词法校验、连接账号本身只读（部署侧负责）、
以及这里对语句设置的读超时。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import pymysql
from pymysql.cursors import DictCursor

from .config import get_database_config
from .masking import mask_value
from .sqlguard import ReadOnlyError, quote_ident, validate_readonly, wrap_limit

# DictCursor 取回的行是 dict，但 pymysql 的 stub 里 fetchall() 仍标成 tuple，
# 统一过一遍 _rows/_row 再访问字段，避免每处都写 type: ignore。
Row = dict[str, Any]


def _rows(rows: Any) -> list[Row]:
    return [dict(row) for row in rows]


def _row(row: Any) -> Row:
    return dict(row) if row else {}

__all__ = [
    "TableNotFound",
    "connect",
    "list_tables",
    "describe_table",
    "fetch_rows",
    "table_names",
    "DEFAULT_ROW_LIMIT",
    "HARD_ROW_LIMIT",
]

# 单次取数的默认/最大行数：沙箱里由代码自己聚合，不需要一次搬全表
DEFAULT_ROW_LIMIT = 1000
HARD_ROW_LIMIT = 20000
# 单条语句的读超时（秒）：防止一次全表扫描把目标库拖住
READ_TIMEOUT_SECONDS = 60
# 抽样展示的行数与单元格长度
SAMPLE_ROWS = 3
SAMPLE_CELL_LIMIT = 60


class TableNotFound(LookupError):
    """表名不在目标库里"""


@contextmanager
def connect() -> Iterator[pymysql.connections.Connection[Any]]:
    """建一条只读连接；用完即断（沙箱每次运行本就不长，不做池化）"""
    config = get_database_config()
    conn = pymysql.connect(
        host=config.host,
        port=config.port,
        user=config.user,
        password=config.password,
        database=config.database,
        charset=config.charset,
        cursorclass=DictCursor,
        connect_timeout=5,
        read_timeout=READ_TIMEOUT_SECONDS,
        write_timeout=READ_TIMEOUT_SECONDS,
        autocommit=True,
    )
    try:
        yield conn
    finally:
        conn.close()


def table_names() -> list[str]:
    """目标库的全部基表名（用于校验模型代码里出现的表名）"""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME AS t FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
                (get_database_config().database,),
            )
            return [row["t"] for row in _rows(cur.fetchall())]


def _require_table(table: str) -> str:
    """表名必须真实存在于目标库：既防注入，也让报错可读"""
    name = (table or "").strip()
    if not name:
        raise TableNotFound("表名不能为空")
    if name not in table_names():
        raise TableNotFound("目标库里没有表 %s" % name)
    return name


def list_tables(keyword: str | None = None, limit: int = 120) -> list[dict[str, Any]]:
    """表清单：表名 / 注释 / 估算行数，按行数降序。

    行数取 information_schema 的 TABLE_ROWS（估算值）：这是给模型判断「哪张表是
    主表」用的，不必精确；精确计数请用 describe_table 或直接 COUNT(*)。
    """
    count = max(1, min(int(limit), 300))
    sql = (
        "SELECT TABLE_NAME AS name, TABLE_COMMENT AS comment, TABLE_ROWS AS rows_est "
        "FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'"
    )
    params: list[Any] = [get_database_config().database]
    if keyword:
        sql += " AND (TABLE_NAME LIKE %s OR TABLE_COMMENT LIKE %s)"
        like = "%" + keyword.strip() + "%"
        params.extend([like, like])
    sql += " ORDER BY TABLE_ROWS DESC, TABLE_NAME ASC LIMIT %d" % count

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "name": row["name"],
                    "comment": row["comment"] or "",
                    "rows_est": int(row["rows_est"] or 0),
                }
                for row in _rows(cur.fetchall())
            ]


def _columns(conn: Any, table: str) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type, IS_NULLABLE AS nullable, "
            "COLUMN_KEY AS col_key, COLUMN_COMMENT AS comment, COLUMN_DEFAULT AS dflt "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "ORDER BY ORDINAL_POSITION",
            (get_database_config().database, table),
        )
        return _rows(cur.fetchall())


def _table_comment(conn: Any, table: str) -> str:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_COMMENT AS c FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (get_database_config().database, table),
        )
        row = cur.fetchone()
    return str(_row(row).get("c") or "")


def describe_table(table: str) -> dict[str, Any]:
    """单表结构 + 精确行数 + 脱敏样例行。

    样例行必须脱敏：它会原样回到模型上下文（见 masking.py 的说明），
    与 app 侧 Table Profile 的口径保持一致。
    """
    name = _require_table(table)
    take = SAMPLE_ROWS
    with connect() as conn:
        columns = _columns(conn, name)
        comment = _table_comment(conn, name)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM %s" % quote_ident(name))
            row = cur.fetchone()
        row_count = int(_row(row).get("c") or 0)

        samples: list[dict[str, str]] = []
        if take and row_count:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM %s LIMIT %d" % (quote_ident(name), take))
                for item in _rows(cur.fetchall()):
                    samples.append(
                        {
                            key: _clip(mask_value(name, key, value))
                            for key, value in item.items()
                        }
                    )

    return {
        "table": name,
        "comment": comment,
        "row_count": row_count,
        "columns": [
            {
                "name": col["name"],
                "type": col["type"],
                "nullable": col["nullable"] == "YES",
                "key": col["col_key"] or "",
                "comment": col["comment"] or "",
                "default": "" if col["dflt"] is None else str(col["dflt"]),
            }
            for col in columns
        ],
        "samples": samples,
    }


def _clip(text: str, limit: int = SAMPLE_CELL_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def fetch_rows(sql: str, limit: int = DEFAULT_ROW_LIMIT) -> list[dict[str, Any]]:
    """执行一条**已校验**的只读 SQL，取至多 limit 行（返回原值，不脱敏）。

    返回原值是刻意的：调用方是沙箱里的代码，脱敏后的数据算不出正确结果。
    出口处的脱敏由 server.py 统一做（只作用于回传文本）。
    """
    statement = validate_readonly(sql)
    rows_limit = max(1, min(int(limit), HARD_ROW_LIMIT))
    statement = wrap_limit(statement, rows_limit, hard_limit=HARD_ROW_LIMIT)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(statement)
            return [dict(row) for row in cur.fetchmany(rows_limit)]


__all__ += ["ReadOnlyError"]
