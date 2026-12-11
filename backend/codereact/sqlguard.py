"""只读 SQL 校验：沙箱里的 `q()` 只放行单条 SELECT / WITH。

这份实现是 app/sqlcodeorchestrator/sql/tools.py 里 `_strip_comments` / `_blank_literals` /
`_validate_readonly` / `_wrap_sql` 的**有意副本**。理由见包 docstring：沙箱侧不能
import app.*，所以哪怕逻辑一样也要留一份。改这里的规则时，记得同步那边的实现，
否则「模型在对话里被拒、在沙箱里放行」这种裂缝会很难查。

校验点与那边保持一致：
- 去注释后必须以 SELECT / WITH 开头；
- 不允许分号夹带第二条语句；
- 不允许写操作关键词（INSERT / REPLACE / TRUNCATE 后紧跟左括号时视为字符串函数放行）；
- 必须真的包含 SELECT（WITH 也可能接 UPDATE，拦掉）。
"""

from __future__ import annotations

import re

__all__ = ["ReadOnlyError", "quote_ident", "validate_readonly", "wrap_limit"]


class ReadOnlyError(ValueError):
    """查询被拒绝（语法不合规 / 疑似写操作）"""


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
# grant / revoke 不列进来：它们只可能出现在语句开头，而开头已被限定成 SELECT / WITH，
# 列进来只会误伤 `grant_amount` 这类同名列（与 app/sqlcodeorchestrator/sql/tools.py 同一条结论）。
# 这两份关键词表由 tests/test_codereact_parity.py 钉死一致，改任一边都会被测试拦下。
# 这三个同时是 MySQL 字符串函数，后面紧跟 ( 时放行
_FUNCTION_SAFE_KEYWORDS = frozenset({"insert", "replace", "truncate"})


def strip_comments(sql: str) -> str:
    """状态机剥注释：跳过字符串字面量内部的 `--` / `#` / `/*…*/`。

    只用正则删注释会误删字面量里的 `--`，也会漏掉 MySQL 的 `#` 注释。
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


def blank_literals(sql: str) -> str:
    """把字符串字面量整体替换成空串，只用于关键词与分号校验"""
    bare = re.sub(r"'(?:''|[^'])*'", "''", sql)
    bare = re.sub(r'"(?:""|[^"])*"', '""', bare)
    bare = re.sub(r"`(?:``|[^`])*`", "``", bare)
    return bare


def validate_readonly(sql: str) -> str:
    """校验并规范化只读 SQL；不合格抛 ReadOnlyError"""
    raw = (sql or "").strip()
    if not raw:
        raise ReadOnlyError("SQL 不能为空")

    stripped = strip_comments(raw).strip().rstrip(";").strip()
    if not re.match(r"^(select|with)\b", stripped, flags=re.I):
        raise ReadOnlyError("只允许 SELECT 或 WITH 开头的只读查询")

    bare = blank_literals(stripped)
    if ";" in bare:
        raise ReadOnlyError("只允许单条语句，不能包含分号分隔的多条 SQL")

    lowered = bare.lower()
    if re.search(r"\bselect\b", lowered) is None:
        raise ReadOnlyError("查询里必须包含 SELECT")

    for keyword in _WRITE_KEYWORDS:
        if keyword in _FUNCTION_SAFE_KEYWORDS:
            pattern = r"\b%s\b(?!\s*\()" % keyword
        else:
            pattern = r"\b%s\b" % keyword
        if re.search(pattern, lowered):
            raise ReadOnlyError("只读查询不允许出现 %s" % keyword.upper())

    return stripped


def wrap_limit(sql: str, max_rows: int, *, hard_limit: int = 20000) -> str:
    """行数兜底：能解析到内层 LIMIT 就取较小值，否则追加 LIMIT。

    不用 `SELECT * FROM (...) LIMIT n` 包裹：派生表要求列名唯一，
    `SELECT a.id, b.id FROM ...` 这类合法 SQL 会被库以 Duplicate column 拒绝。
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


def quote_ident(name: str) -> str:
    """反引号包裹标识符；名字来自 information_schema，仍需防注入"""
    return "`%s`" % str(name).replace("`", "``")
