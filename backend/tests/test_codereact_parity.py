"""防漂移测试：codereact 的 sqlguard / masking 是 app 侧实现的「有意副本」，
改一边忘另一边会制造「对话里被拒、沙箱里放行」「一边打码、一边漏人名」这类裂缝。
这里把两边的输入输出钉在一起，漂移会在第一时间被测试拦下。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app import excel_export as app_excel
from app.sqlcodeorchestrator.sql.profiler import _PERSON_COLS as APP_PERSON_COLS
from app.sqlcodeorchestrator.sql.profiler import mask_value as app_mask_value
from app.sqlcodeorchestrator.sql.tools import _WRITE_KEYWORDS as APP_WRITE_KEYWORDS
from app.sqlcodeorchestrator.sql.tools import _validate_readonly as app_validate_readonly
from app.sqlcodeorchestrator.sql.tools import _wrap_sql as app_wrap_sql
from codereact import excelio as cr_excel
from codereact import masking, rendering, service
from codereact.masking import _PERSON_COLS as CR_PERSON_COLS
from codereact.masking import mask_value as cr_mask_value
from codereact.sqlguard import _WRITE_KEYWORDS as CR_WRITE_KEYWORDS
from codereact.sqlguard import validate_readonly as cr_validate_readonly
from codereact.sqlguard import wrap_limit as cr_wrap_limit

OK_SQL = [
    "SELECT 1",
    " select * from po_order ; ",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT grant_amount FROM po_order",  # 列名带 grant 不该被误伤
    "SELECT * FROM t WHERE name = 'drop; delete from t'",
    "SELECT REPLACE(name,'a','b'), TRUNCATE(n,2), INSERT(s,1,2,'x') FROM t",
    "SELECT * FROM t LIMIT 5",
]

BAD_SQL = [
    "INSERT INTO po_order VALUES (1)",
    "update po_order set status = 1",
    "DELETE FROM po_order",
    "DROP TABLE po_order",
    "SELECT 1; DELETE FROM po_order",
    "WITH x AS (SELECT 1) UPDATE po_order SET status = 1",
    "SET @a = 1",
    "SELECT * INTO OUTFILE '/tmp/x' FROM po_order",
    "",
]

MASK_CASES = [
    ("sys_user", "name", "张三"),
    ("t", "patient_name", "张三"),
    ("t", "student_name", "张三"),
    ("t", "password", "plain"),
    ("t", "bank_no", "6222000011112222"),
    ("t", "mobile", "13800001111"),
    ("t", "email", "a@example.com"),
    ("t", "address", "上海市浦东新区某街道某号"),
    ("t", "remark", "x" * 200),
    ("t", "amount", 12),
    ("t", "note", None),
]


def test_rule_tables_are_in_sync():
    """关键词表与人名列名清单必须逐项一致（本仓库里唯一合法的差异是注释）"""
    assert tuple(CR_WRITE_KEYWORDS) == tuple(APP_WRITE_KEYWORDS)
    assert CR_PERSON_COLS == APP_PERSON_COLS


def test_validators_agree_on_accept_and_reject():
    for sql in OK_SQL:
        assert cr_validate_readonly(sql) == app_validate_readonly(sql), sql
    for sql in BAD_SQL:
        with pytest.raises(ValueError):
            cr_validate_readonly(sql)
        with pytest.raises(ValueError):
            app_validate_readonly(sql)


def test_limit_wrappers_agree():
    for sql in ("SELECT * FROM t", "SELECT * FROM t LIMIT 5", "SELECT * FROM t LIMIT 9999"):
        assert cr_wrap_limit(sql, 20) == app_wrap_sql(sql, 20, hard_limit=20), sql


def test_masking_agrees_case_by_case():
    for table, column, value in MASK_CASES:
        assert cr_mask_value(table, column, value) == app_mask_value(table, column, value), (
            table,
            column,
        )


def test_registered_secret_is_redacted_everywhere():
    masking.register_secret("SuperSecret123")
    masking.register_secret("short")  # 少于 6 字符不登记，避免误伤正常数据
    out = masking.redact_text("pwd=SuperSecret123 keep short and 13800001111")
    assert "SuperSecret123" not in out
    assert "***" in out
    assert "short" in out
    assert "138****1111" in out


# ---------------------------------------------------------------- 信封渲染对照
# app 主进程不再 import codereact 包（沙箱走 MCP），rendering / masking 是逐字副本。
# 下面把两边的输出钉在一起：改一边忘另一边，信封与子代理看到的文本就会分叉。


def test_app_text_masking_matches_sandbox():
    from app.sqlcodeorchestrator.code import masking as app_masking

    for secret in ("ParitySecret42", "short"):
        masking.register_secret(secret)
        app_masking.register_secret(secret)

    texts = [
        "pwd=ParitySecret42 keep short and 13800001111",
        "长数字 1234567890123456 与手机 19912345678",
        "普通文本，无敏感内容",
    ]
    for text in texts:
        assert app_masking.redact_text(text) == masking.redact_text(text), text


def test_app_clip_and_size_formatting_match_sandbox():
    from app.sqlcodeorchestrator.code import rendering as app_rendering

    text = "\n".join("第 %d 行数据 value=%d" % (i, i) for i in range(400))
    for limit in (10, 100, 6000, 20000):
        assert app_rendering.clip(text, limit) == rendering.clip(text, limit), limit
    for size in (0, 1023, 1024, 2048, 3 * 1024 * 1024 + 7):
        assert app_rendering.format_size(size) == rendering.format_size(size), size


RUN_TEXT_CASES = [
    {
        "ok": True,
        "stdout": "ok",
        "result": {"n": 1},
        "sql_calls": 2,
        "duration_ms": 1234,
        "artifacts": [{"name": "a.csv", "size_bytes": 2048}],
    },
    {"ok": False, "error": "NameError: x", "sql_calls": 0, "duration_ms": 30},
    {"ok": False, "stderr": "boom", "sql_calls": 1, "duration_ms": 5},
    {"ok": True},
]


def test_app_render_run_matches_sandbox():
    from app.sqlcodeorchestrator.code import rendering as app_rendering

    for raw in RUN_TEXT_CASES:
        assert app_rendering.render_run(raw) == rendering.render_run(raw), raw
        assert app_rendering.render_run(raw, artifact_hint="hint") == rendering.render_run(
            raw, artifact_hint="hint"
        ), raw


# ---------------------------------------------------------------- Excel 写盘对照


def _cell_style(cell):
    color = cell.font.color.rgb if cell.font and cell.font.color else None
    return (
        cell.value,
        cell.data_type,
        cell.number_format,
        bool(cell.font.bold),
        color,
        cell.fill.fgColor.rgb if cell.fill and cell.fill.patternType else None,
        bool(cell.alignment.wrap_text),
        cell.border.left.style if cell.border else None,
    )


def _snapshot(path: Path) -> dict:
    """把一个 xlsx 的「可观察行为」压成可比对的 dict：值、类型、格式、样式、列宽行高"""
    wb = load_workbook(path)
    ws = wb[wb.sheetnames[0]]
    return {
        "sheets": wb.sheetnames,
        "cells": [[_cell_style(c) for c in row] for row in ws.iter_rows()],
        "freeze": ws.freeze_panes,
        "filter": ws.auto_filter.ref,
        "merged": sorted(str(r) for r in ws.merged_cells.ranges),
        "widths": {k: round(v.width, 6) for k, v in ws.column_dimensions.items()},
        "heights": {k: v.height for k, v in ws.row_dimensions.items()},
    }


EXCEL_CASES = [
    pytest.param(
        [{"城市": "上海", "销量": 12}, {"城市": "北京", "备注": "缺数量"}],
        {"title": "月报"},
        id="ragged-records-with-title",
    ),
    pytest.param(
        [["名称", "名称"], ["a", "b"]],
        {"sheet_name": "销量"},
        id="duplicate-header-matrix",
    ),
    pytest.param(
        [
            {
                "时间": datetime(2026, 1, 2, 3, 4, 5),
                "日期": date(2026, 1, 2),
                "公式": "=SUM(A1:A2)",
                "空值": None,
                "嵌套": {"k": "v"},
                "长文本": "x" * 120,
            }
        ],
        {},
        id="types-and-injection-guard",
    ),
    pytest.param(
        {"columns": ["a", "b"], "rows": [[1, 2], [3]]},
        {"title": "t", "sheet_name": "明细"},
        id="columns-rows-payload",
    ),
]


@pytest.mark.parametrize("data,kwargs", EXCEL_CASES)
def test_excel_writers_agree_cell_by_cell(data, kwargs, tmp_path):
    """同一份输入，app 侧与 codereact 侧各写一个文件，逐格比对值/类型/样式"""
    p_app = tmp_path / "app.xlsx"
    p_cr = tmp_path / "cr.xlsx"
    app_excel.write_excel(data, p_app, **kwargs)
    cr_excel.write_excel(data, p_cr, **kwargs)
    assert _snapshot(p_app) == _snapshot(p_cr)


def test_excel_writers_agree_on_rejections(tmp_path):
    for writer, error_cls in ((app_excel.write_excel, app_excel.ExcelExportError),
                              (cr_excel.write_excel, cr_excel.ExcelExportError)):
        with pytest.raises(error_cls):
            writer([{"a": 1}], tmp_path / "bad.xls")
        with pytest.raises(ValueError):
            writer(object(), tmp_path / "bad.xlsx")

    with pytest.raises(cr_excel.ExcelExportError):
        # 副本刻意不支持文本解析（沙箱里模型拿的是真对象），行为差异要有测试兜住
        cr_excel.to_table('[{"a": 1}]')


def test_service_payload_and_mcp_text_share_one_result(monkeypatch):
    """远端契约不能另渲染一套：rendered 与结构化 result 必须同源、不篡改 RunResult。"""
    raw = {
        "ok": True,
        "stdout": "ok",
        "result": {"n": 1},
        "artifacts": [{"name": "a.csv", "size_bytes": 3}],
        "sql_calls": 1,
        "duration_ms": 10,
    }
    monkeypatch.setattr(service, "run_code", lambda *args, **kwargs: raw)

    payload = service.run_analysis("x")

    assert payload["rendered"] == rendering.render_run(raw)
    assert payload["result"]["result"] == {"n": 1}
    assert payload["result"]["artifacts"] == raw["artifacts"]
