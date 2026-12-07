"""从 information_schema 抽取表结构 + 抽样数据，生成 Table Profile。

设计取舍：
- 不把 CREATE TABLE 原文交给模型：那里有大量存储引擎、字符集、ROW_FORMAT 噪声，
  而且没有业务语义（枚举含义、关联关系、真实取值格式）。
- 结构信息一律来自 information_schema；业务语义靠三处补齐：
  1) COLUMN_COMMENT 里已经写好的枚举说明（如「0：禁用 1：正常」）；
  2) 真实外键 + 列名/唯一键匹配推断出的隐式关联；
  3) 抽样值，让模型看到单号前缀、日期格式、状态码的真实长相。

本模块依赖一个异步 SQLAlchemy AsyncConnection（aiomysql 驱动），
所有读取函数都是 async，供 API 与 CLI 直接 await，不需要线程池。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .schemas import ColumnProfile, RelationProfile, SampleRow, TableProfile

# 每张表抽几行样例
SAMPLE_ROWS = 3
# 低基数列最多展示多少个枚举值；超过就认为不是枚举
MAX_ENUM_VALUES = 12
# 每列最多展示几个代表性取值
MAX_SAMPLE_VALUES = 5
# 单元格最大长度，超出截断
MAX_VALUE_LEN = 80
# 关联推断时，源列去重取值最多取多少个（控制大表开销）
MAX_DISTINCT_FOR_OVERLAP = 2000
# 数据重叠率低于此值不认为存在关联
MIN_OVERLAP = 0.6
# 源列去重后至少要有这么多个取值，否则重叠率没有统计意义
MIN_DISTINCT_SAMPLES = 5

# ---------------------------------------------------------------- 脱敏

# 这些列名（含子串）一律打码
_SECRET_TOKENS = ("password", "passwd", "pwd", "secret", "api_key", "apikey", "token")
_PHONE_TOKENS = ("mobile", "phone", "tel")
_EMAIL_TOKENS = ("email", "mail")
_ADDRESS_TOKENS = ("address", "addr")
# 证件号 / 银行卡 / 第三方账号：整体打码，连格式都不留
_IDENTIFIER_TOKENS = (
    "id_card", "idcard", "cert_no", "certificate_no", "identity_no", "id_no",
    "bank_no", "bank_card", "account_no", "openid", "unionid", "credit_card",
)
# 人名类列（按列名精确匹配，避免误伤商品名/店铺名）
_PERSON_COLS = {
    "contacts", "nick", "author", "biller_name", "operator_name", "audit_name",
    "check_name", "debtor_name", "consumer_name", "user_name", "target_name",
    "customer_name", "member_name", "patient_name", "student_name",
    "contact_name", "linkman", "real_name", "full_name",
}
# 长文本类列，只截断不脱敏
_LONG_TEXT_COLS = {"content", "params", "remark", "remarks", "digest", "description"}
# 邮箱判定只认完整地址，避免任何带 @ 的普通取值（如 @昵称、SQL 拼接串）被误打码
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _as_text(value: Any) -> str:
    """把驱动返回的值转成稳定、可读的字符串。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _truncate(text_value: str, limit: int = MAX_VALUE_LEN) -> str:
    return text_value if len(text_value) <= limit else text_value[:limit] + "…"


def mask_value(table: str, column: str, value: Any) -> str:
    """按列语义脱敏/截断。

    目标是「保留格式信息、去掉可识别信息」：手机号留前后段、邮箱留域名、
    地址留到城市级、密钥整体打码。数值与日期原样保留，因为模型需要看格式。
    """
    if value is None:
        return "NULL"
    raw = _as_text(value)
    name = column.lower()

    if any(tok in name for tok in _SECRET_TOKENS):
        return "***"

    if any(tok in name for tok in _IDENTIFIER_TOKENS):
        return "***"

    if any(tok in name for tok in _EMAIL_TOKENS) or _EMAIL_RE.fullmatch(raw):
        if "@" in raw:
            local, _, domain = raw.partition("@")
            return "%s***@%s" % (local[:1], domain)
        return "***"

    if any(tok in name for tok in _PHONE_TOKENS) or re.fullmatch(r"1\d{10}", raw):
        digits = re.sub(r"\D", "", raw)
        if len(digits) >= 7:
            return digits[:3] + "****" + digits[-4:]
        return "***"

    if any(tok in name for tok in _ADDRESS_TOKENS):
        return raw[:6] + "***" if len(raw) > 6 else "***"

    if name in _PERSON_COLS or (table == "sys_user" and name == "name"):
        return raw[:1] + "**"

    if name in _LONG_TEXT_COLS or len(raw) > MAX_VALUE_LEN:
        return _truncate(raw)

    return raw


def mask_for_export(column: str, value: Any) -> Any:
    """导出到文件用的脱敏：只打掉绝不该落盘的密钥/证件类字段，其余保持原值与类型。

    与 mask_value 的区别：那个函数产出的是给模型看的展示文本 —— 数值转字符串、
    NULL 写成 "NULL"、长文本截到 80 字。导出 Excel 时这些加工会让数字没法求和、
    丢掉长备注，所以这里只做「类型无感」的打码：命中密钥/证件类列名就整体替换成
    "***"，其他列原样返回（含 None / 数值 / 日期）。
    """
    if value is None:
        return None
    name = str(column).lower()
    if any(tok in name for tok in _SECRET_TOKENS) or any(tok in name for tok in _IDENTIFIER_TOKENS):
        return "***"
    return value


# ---------------------------------------------------------------- 工具

def quote_ident(name: str) -> str:
    """反引号包裹标识符；名字来自 information_schema，仍需防注入。"""
    return "`%s`" % name.replace("`", "``")


async def _exec(conn: AsyncConnection, sql: str, **params) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), params)
    return [dict(row) for row in result.mappings().all()]


# ---------------------------------------------------------------- 结构读取

async def list_tables(conn: AsyncConnection, database: str) -> list[dict[str, Any]]:
    return await _exec(
        conn,
        """
        SELECT TABLE_NAME AS name, TABLE_COMMENT AS comment
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = :db AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME
        """,
        db=database,
    )


async def fetch_columns(conn: AsyncConnection, database: str, table: str) -> list[dict[str, Any]]:
    return await _exec(
        conn,
        """
        SELECT COLUMN_NAME AS name, COLUMN_TYPE AS data_type, COLUMN_COMMENT AS comment,
               IS_NULLABLE AS nullable, COLUMN_DEFAULT AS default_value,
               COLUMN_KEY AS col_key, EXTRA AS extra
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = :db AND TABLE_NAME = :table
        ORDER BY ORDINAL_POSITION
        """,
        db=database,
        table=table,
    )


async def fetch_all_columns(
    conn: AsyncConnection, database: str
) -> dict[str, list[dict[str, Any]]]:
    """一次取全库列信息，按表名分组。

    增量重建时先算指纹判断结构有没有变，只有变了的表才走 profile_table，
    所以这里必须一次拿全，不能对每张表各查一遍。
    """
    rows = await _exec(
        conn,
        """
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS name, COLUMN_TYPE AS data_type,
               COLUMN_COMMENT AS comment, IS_NULLABLE AS nullable,
               COLUMN_DEFAULT AS default_value, COLUMN_KEY AS col_key, EXTRA AS extra
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = :db
        ORDER BY TABLE_NAME, ORDINAL_POSITION
        """,
        db=database,
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        table = row.pop("table_name")
        grouped.setdefault(table, []).append(row)
    return grouped


def _norm(value: Any) -> str:
    """指纹规范化：None 用占位符区分空串，类型/注释统一小写并折叠空白。

    括号、逗号两侧的空白一并去掉，`varchar( 50 )` 与 `varchar(50)` 视为同一列。
    """
    if value is None:
        return "∅"
    text = " ".join(str(value).split()).lower()
    return re.sub(r"\s*([(),])\s*", r"\1", text)


# 规范化规则版本：规则调整时 +1，避免把「规则升级」误报成「表结构变了」
FINGERPRINT_VERSION = 1


def schema_fingerprint(columns: list[dict[str, Any]]) -> str:
    """对一张表的结构元数据算 sha256；列顺序变化不算结构变更。

    只取结构维度（列名/类型/注释/可空/默认/索引标记/额外属性），
    枚举取值、抽样值、行数都是数据维度的产物，进指纹会天天误报。
    """
    payload = [
        (
            _norm(c.get("name")),
            _norm(c.get("data_type")),
            _norm(c.get("comment")),
            _norm(c.get("nullable")),
            _norm(c.get("default_value")),
            _norm(c.get("col_key")),
            _norm(c.get("extra")),
        )
        for c in sorted(columns, key=lambda c: _norm(c.get("name")))
    ]
    raw = json.dumps([FINGERPRINT_VERSION, payload], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def fetch_foreign_keys(conn: AsyncConnection, database: str) -> list[dict[str, Any]]:
    return await _exec(
        conn,
        """
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name,
               REFERENCED_TABLE_NAME AS target_table,
               REFERENCED_COLUMN_NAME AS target_column
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = :db AND REFERENCED_TABLE_NAME IS NOT NULL
        """,
        db=database,
    )


async def fetch_key_columns(conn: AsyncConnection, database: str) -> dict[str, set[str]]:
    """每张表「可作为关联目标」的列：主键、唯一索引列，以及业务编号列。"""
    rows = await _exec(
        conn,
        """
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name,
               INDEX_NAME AS idx, NON_UNIQUE AS non_unique
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = :db
        """,
        db=database,
    )
    keys: dict[str, set[str]] = {}
    for row in rows:
        bucket = keys.setdefault(row["table_name"], set())
        if row["idx"] == "PRIMARY" or row["non_unique"] == 0:
            bucket.add(row["column_name"])
        elif row["column_name"] in ("no", "stock_no"):
            # 业务编号即使没建唯一索引，也几乎必然是被引用的键。
            # 注意不含 bill_no：单号是主表自己的唯一标识，分录表引用它时
            # 方向是「分录 -> 主表」，把 bill_no 当目标会推成反向关联。
            bucket.add(row["column_name"])
    return keys


# ---------------------------------------------------------------- 枚举与取值

_ENUM_COMMENT_RE = re.compile(r"(\d+)\s*[:：]\s*([^\s,，;；、/]+)")


def parse_enum_hint(comment: str) -> str:
    """从列注释里解析「0：禁用 1：正常」这类说明，原样保留给模型。"""
    if not comment:
        return ""
    pairs = _ENUM_COMMENT_RE.findall(comment)
    if len(pairs) < 2:
        return ""
    return " ".join("%s=%s" % (value, label) for value, label in pairs)


def _is_enum_candidate(column: dict[str, Any]) -> bool:
    name = (column["name"] or "").lower()
    data_type = (column["data_type"] or "").lower()
    if column["col_key"] == "PRI" or "auto_increment" in (column["extra"] or ""):
        return False
    if name.endswith(("_id", "_no")) or name in ("id", "bill_no", "stock_no", "no"):
        return False
    if any(tok in data_type for tok in ("date", "time", "text", "blob", "json")):
        return False
    if data_type.startswith(("tinyint", "smallint", "int", "bigint", "char", "varchar", "enum")):
        # 长字符串（地址、名称）不可能是枚举
        match = re.search(r"\((\d+)\)", data_type)
        if match and data_type.startswith(("char", "varchar")) and int(match.group(1)) > 64:
            return False
        return True
    return False


async def collect_enum_values(
    conn: AsyncConnection, table: str, column: dict[str, Any]
) -> dict[str, int]:
    """低基数列的取值分布；超过 MAX_ENUM_VALUES 种则视为非枚举，返回空。"""
    if not _is_enum_candidate(column):
        return {}
    col = quote_ident(column["name"])
    try:
        rows = await _exec(
            conn,
            "SELECT {col} AS v, COUNT(*) AS c FROM {table} "
            "WHERE {col} IS NOT NULL GROUP BY {col} ORDER BY c DESC, v ASC LIMIT :limit".format(
                col=col, table=quote_ident(table)
            ),
            limit=MAX_ENUM_VALUES + 1,
        )
    except Exception:
        return {}
    if not rows or len(rows) > MAX_ENUM_VALUES:
        return {}
    return {_as_text(row["v"]): int(row["c"]) for row in rows}


async def sample_rows(
    conn: AsyncConnection, table: str, columns: list[str], row_count: int
) -> list[dict[str, Any]]:
    """按表名确定性取 2~3 行；用 OFFSET 而不是 ORDER BY RAND()，避免大表全表排序。

    随机 offset 会让每次扫描抽到不同的行，样例进而进入内容哈希，导致结构没变
    也反复重灌向量；这里改用表名做种子，同表同库每次抽到同一批行。
    """
    if not columns or row_count <= 0:
        return []
    limit = min(SAMPLE_ROWS, row_count)
    offset = max(0, row_count - limit)
    if offset:
        offset = int(hashlib.sha256(table.encode("utf-8")).hexdigest(), 16) % (offset + 1)
    try:
        return await _exec(
            conn,
            "SELECT {cols} FROM {table} LIMIT :limit OFFSET :offset".format(
                cols=",".join(quote_ident(c) for c in columns),
                table=quote_ident(table),
            ),
            limit=limit,
            offset=offset,
        )
    except Exception:
        return []


async def column_sample_values(
    conn: AsyncConnection, table: str, column: dict[str, Any]
) -> list[str]:
    """单列的代表性取值（去重），让模型看到真实格式。"""
    col = quote_ident(column["name"])
    try:
        rows = await _exec(
            conn,
            "SELECT DISTINCT {col} AS v FROM {table} WHERE {col} IS NOT NULL "
            "AND {col} <> '' LIMIT :limit".format(col=col, table=quote_ident(table)),
            limit=MAX_SAMPLE_VALUES,
        )
    except Exception:
        return []
    return [mask_value(table, column["name"], row["v"]) for row in rows]


# ---------------------------------------------------------------- 关联推断

# 列名 -> 可能的关联目标（wms 里的固定业务语义）
ALIAS_RELATIONS: dict[str, list[tuple[str, str]]] = {
    "shop_no": [("data_shop", "no")],
    "stock_no": [("data_stock", "stock_no")],
    "vendor_id": [("data_vendor", "no")],
    "vendor_no": [("data_vendor", "no")],
    "consumer_id": [("data_consumer", "no")],
    "consumer_no": [("data_consumer", "no")],
    "customer_id": [("data_consumer", "no")],
    "account": [("data_account", "no")],
    "settle_account": [("data_account", "no")],
    "dept_id": [("sys_dept", "dept_id")],
    "role_id": [("sys_role", "role_id")],
    "menu_id": [("sys_menu", "menu_id")],
    "pic_id": [("sys_file", "id")],
    "notify_id": [("oa_notify", "id")],
    "product_no": [("data_product", "no")],
    "entry_id": [("data_product", "no")],
    "category_id": [("data_category", "category_id")],
    "parent_id": [
        ("data_category", "category_id"),
        ("sys_dept", "dept_id"),
        ("sys_menu", "menu_id"),
    ],
    "user_id": [("sys_user", "user_id")],
    "create_user": [("sys_user", "user_id")],
    "update_user": [("sys_user", "user_id")],
    "create_by": [("sys_user", "user_id")],
    "update_by": [("sys_user", "user_id")],
    "biller_id": [("sys_user", "user_id")],
    "audit_id": [("sys_user", "user_id")],
    "check_id": [("sys_user", "user_id")],
    "operator_id": [("sys_user", "user_id")],
    "user_id_create": [("sys_user", "user_id")],
    "relate_no": [("po_order", "bill_no"), ("se_order", "bill_no"), ("wh_order", "bill_no")],
    "request_bill_no": [("po_order", "bill_no")],
    "src_bill_no": [("po_order", "bill_no"), ("se_order", "bill_no")],
    "bill_no": [
        ("po_order", "bill_no"),
        ("se_order", "bill_no"),
        ("wh_order", "bill_no"),
        ("rp_order", "bill_no"),
    ],
}


async def _overlap(
    conn: AsyncConnection, table: str, column: str, target_table: str, target_column: str
) -> tuple[int, int]:
    """返回 (源列去重取值数, 能在目标表命中的个数)。

    两侧各取最多 MAX_DISTINCT_FOR_OVERLAP 个不同值：目标表侧若不限行，
    一张百万行的主表会在每一列、每一个候选目标上各做一次全表 DISTINCT。
    """
    sql = """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN y.v IS NOT NULL THEN 1 ELSE 0 END) AS matched
        FROM (SELECT DISTINCT {col} AS v FROM {table} WHERE {col} IS NOT NULL LIMIT :limit) x
        LEFT JOIN (
            SELECT DISTINCT {tcol} AS v FROM {ttable} WHERE {tcol} IS NOT NULL LIMIT :limit
        ) y
               ON x.v = y.v
    """.format(
        col=quote_ident(column),
        table=quote_ident(table),
        tcol=quote_ident(target_column),
        ttable=quote_ident(target_table),
    )
    try:
        row = (await _exec(conn, sql, limit=MAX_DISTINCT_FOR_OVERLAP))[0]
    except Exception:
        return 0, 0
    return int(row["total"] or 0), int(row["matched"] or 0)


async def infer_relations(
    conn: AsyncConnection,
    table: str,
    columns: list[dict[str, Any]],
    key_columns: dict[str, set[str]],
    real_fks: list[dict[str, Any]],
) -> list[RelationProfile]:
    relations: list[RelationProfile] = []
    seen: set[tuple[str, str, str]] = set()

    # 1) 真实外键，置信度 1.0
    for fk in real_fks:
        if fk["table_name"] != table:
            continue
        relations.append(
            RelationProfile(
                column=fk["column_name"],
                target_table=fk["target_table"],
                target_column=fk["target_column"],
                kind="foreign_key",
                confidence=1.0,
                evidence="数据库外键约束",
            )
        )
        seen.add((fk["column_name"], fk["target_table"], fk["target_column"]))

    # 2) 命名/唯一键推断，再用数据重叠率校验
    for column in columns:
        name = column["name"]
        # 自增主键只能作为被引用目标，不可能是关联源：否则 id 会命中所有表的 id
        if "auto_increment" in (column["extra"] or ""):
            continue

        candidates: list[tuple[str, str]] = list(ALIAS_RELATIONS.get(name.lower(), []))
        for other_table, cols in key_columns.items():
            # 自关联（如树形表的 parent_id）保留，但同表同列的 bill_no 不是关联
            if other_table == table and name not in cols:
                continue
            if other_table == table and name in ("bill_no", "no", "id"):
                continue
            if other_table != table and name in cols:
                candidates.append((other_table, name))
        # 别名表里也可能给出同表的 bill_no 之类的自指，一并剔除
        if name.lower() in ("bill_no", "no", "id"):
            candidates = [c for c in candidates if c[0] != table]
        if not candidates:
            continue

        best: RelationProfile | None = None
        for target_table, target_column in candidates:
            if (name, target_table, target_column) in seen:
                continue
            total, matched = await _overlap(conn, table, name, target_table, target_column)
            # 去重后只有一两个取值时，重叠率再高也没有说服力（如 create_user 恒为 1）
            if total < MIN_DISTINCT_SAMPLES:
                continue
            ratio = matched / total
            if ratio < MIN_OVERLAP:
                continue
            candidate = RelationProfile(
                column=name,
                target_table=target_table,
                target_column=target_column,
                kind="inferred",
                confidence=min(round(0.6 + 0.35 * ratio, 2), 0.99),
                evidence="列名匹配 %s.%s，数据重叠 %.0f%%（%d/%d）"
                % (target_table, target_column, ratio * 100, matched, total),
            )
            if best is None or candidate.confidence > best.confidence:
                best = candidate
        if best is not None:
            relations.append(best)
            seen.add((best.column, best.target_table, best.target_column))

    relations.sort(key=lambda r: (r.kind != "foreign_key", -r.confidence, r.column))
    return relations


# ---------------------------------------------------------------- 时间范围

_TIME_COLUMN_HINTS = (
    "bill_date", "trade_time", "cost_date", "create_time", "gmt_create",
    "create_date", "date", "update_time", "gmt_modified",
)


async def detect_time_range(
    conn: AsyncConnection, table: str, columns: list[dict[str, Any]]
) -> str:
    datetime_cols = [
        c["name"] for c in columns
        if any(tok in (c["data_type"] or "").lower() for tok in ("datetime", "timestamp", "date"))
    ]
    if not datetime_cols:
        return ""
    ordered = sorted(
        datetime_cols,
        key=lambda name: next(
            (i for i, hint in enumerate(_TIME_COLUMN_HINTS) if name.lower() == hint),
            len(_TIME_COLUMN_HINTS),
        ),
    )
    for column in ordered[:2]:
        try:
            row = (
                await _exec(
                    conn,
                    "SELECT MIN({col}) AS lo, MAX({col}) AS hi FROM {table}".format(
                        col=quote_ident(column), table=quote_ident(table)
                    ),
                )
            )[0]
        except Exception:
            continue
        if row["lo"] is None or row["hi"] is None:
            continue
        return "%s ~ %s" % (_as_text(row["lo"])[:10], _as_text(row["hi"])[:10])
    return ""


# ---------------------------------------------------------------- 主入口

async def profile_table(
    conn: AsyncConnection,
    database: str,
    table: str,
    *,
    table_comment: str = "",
    key_columns: dict[str, set[str]] | None = None,
    real_fks: list[dict[str, Any]] | None = None,
    raw_columns: list[dict[str, Any]] | None = None,
) -> TableProfile:
    """生成单表 Table Profile。

    raw_columns 由调用方传入时可复用 fetch_all_columns 的结果，
    增量重建时避免对每张表再查一次 information_schema。
    """
    key_columns = (
        key_columns
        if key_columns is not None
        else await fetch_key_columns(conn, database)
    )
    real_fks = (
        real_fks if real_fks is not None else await fetch_foreign_keys(conn, database)
    )
    if raw_columns is None:
        raw_columns = await fetch_columns(conn, database, table)

    try:
        row_count = int(
            (await _exec(conn, "SELECT COUNT(*) AS c FROM %s" % quote_ident(table)))[0]["c"]
        )
    except Exception:
        row_count = 0

    relations = await infer_relations(conn, table, raw_columns, key_columns, real_fks)
    relation_cols = {r.column for r in relations}

    columns: list[ColumnProfile] = []
    for raw in raw_columns:
        columns.append(
            ColumnProfile(
                name=raw["name"],
                data_type=raw["data_type"],
                comment=raw["comment"] or "",
                nullable=(raw["nullable"] == "YES"),
                default=None if raw["default_value"] is None else str(raw["default_value"]),
                key=raw["col_key"] or "",
                extra=raw["extra"] or "",
                is_primary=raw["col_key"] == "PRI",
                is_foreign=raw["name"] in relation_cols,
                enum_values=await collect_enum_values(conn, table, raw),
                enum_hint=parse_enum_hint(raw["comment"] or ""),
                sample_values=await column_sample_values(conn, table, raw),
            )
        )

    samples = [
        SampleRow(
            values={key: mask_value(table, key, value) for key, value in row.items()}
        )
        for row in await sample_rows(conn, table, [c["name"] for c in raw_columns], row_count)
    ]

    comment = table_comment or ""
    summary = "%s —— %s" % (table, comment) if comment else "%s —— 未填写表注释" % table

    return TableProfile(
        table=table,
        comment=comment,
        summary=summary,
        row_count=row_count,
        time_range=await detect_time_range(conn, table, raw_columns),
        primary_key=[c.name for c in columns if c.is_primary],
        columns=columns,
        relations=relations,
        samples=samples,
    )


async def profile_database(conn: AsyncConnection, database: str) -> list[TableProfile]:
    """生成整库画像；结构类元数据只查一次，逐表复用。"""
    tables = await list_tables(conn, database)
    key_columns = await fetch_key_columns(conn, database)
    real_fks = await fetch_foreign_keys(conn, database)
    return [
        await profile_table(
            conn,
            database,
            table["name"],
            table_comment=table["comment"] or "",
            key_columns=key_columns,
            real_fks=real_fks,
        )
        for table in tables
    ]





