"""dataset 层测试：假连接覆盖取数上限、只读校验与样例脱敏，不碰真实数据库。"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from codereact import dataset
from codereact.config import DatabaseConfig
from codereact.sqlguard import ReadOnlyError


class FakeCursor:
    def __init__(self, router):
        self.router = router
        self._rows: list[dict] = []
        self.sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql = sql
        self._rows = list(self.router(sql, params))

    def fetchall(self):
        return list(self._rows)

    def fetchmany(self, n):
        out = self._rows[:n]
        self._rows = self._rows[n:]
        return out

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None


class FakeConn:
    def __init__(self, router):
        self.router = router
        self.statements: list[str] = []

    def cursor(self):
        cur = FakeCursor(self.router)
        original_execute = cur.execute

        def execute(sql, params=None):
            self.statements.append(sql)
            original_execute(sql, params)

        cur.execute = execute
        return cur


def _install(monkeypatch, router):
    conn = FakeConn(router)

    @contextmanager
    def fake_connect():
        yield conn

    monkeypatch.setattr(dataset, "connect", fake_connect)
    # 连库配置也用假的：单测不该依赖 codereact/.env 是否存在（那是本地/部署侧的配置）
    monkeypatch.setattr(
        dataset,
        "get_database_config",
        lambda: DatabaseConfig(host="127.0.0.1", port=3306, user="u", password="p", database="wms"),
    )
    return conn


def test_fetch_rows_clamps_limit_and_refuses_writes(monkeypatch):
    conn = _install(monkeypatch, lambda sql, params: [{"a": 1}, {"a": 2}])

    rows = dataset.fetch_rows("SELECT * FROM po_order", 999999)

    assert rows == [{"a": 1}, {"a": 2}]
    assert "LIMIT 20000" in conn.statements[-1], "行数必须被 clamp 到 HARD_ROW_LIMIT"
    with pytest.raises(ReadOnlyError):
        dataset.fetch_rows("DELETE FROM po_order")


def test_describe_table_masks_sample_rows(monkeypatch):
    def router(sql, params):
        if "TABLE_NAME AS t" in sql:
            return [{"t": "sys_user"}]
        if "COLUMN_NAME" in sql:
            return [
                {"name": "id", "type": "int", "nullable": "NO", "col_key": "PRI", "comment": "", "dflt": None},
                {"name": "patient_name", "type": "varchar(50)", "nullable": "YES", "col_key": "", "comment": "", "dflt": None},
            ]
        if "TABLE_COMMENT AS c" in sql:
            return [{"c": "用户"}]
        if "COUNT(*)" in sql:
            return [{"c": 1}]
        return [{"id": 1, "patient_name": "张三"}]

    _install(monkeypatch, router)

    profile = dataset.describe_table("sys_user")

    assert profile["table"] == "sys_user" and profile["row_count"] == 1
    assert profile["columns"][0]["key"] == "PRI"
    assert profile["samples"][0]["patient_name"] == "张**", "样例行必须按列脱敏后才进模型上下文"
    assert profile["samples"][0]["id"] == "1"


def test_list_tables_keyword_filters_and_unknown_table_raises(monkeypatch):
    def router(sql, params):
        if "TABLE_NAME AS t" in sql:  # _require_table 用的表名核对
            return [{"t": "po_order"}]
        return [{"name": "po_order", "comment": "订单", "rows_est": 10}]

    _install(monkeypatch, router)

    rows = dataset.list_tables("订单", limit=5)
    assert rows[0]["name"] == "po_order" and rows[0]["rows_est"] == 10

    with pytest.raises(dataset.TableNotFound):
        dataset.describe_table("nope_table")
