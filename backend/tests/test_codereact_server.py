"""server 层测试：工具结果渲染、会话级产物视图、密钥兜底打码。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from codereact import masking, rendering, sandbox, server, service


def test_split_keyword_handles_compact_chinese():
    terms = rendering.split_keyword("出入库")
    assert "出入" in terms and "入库" in terms

    merged = rendering.split_keyword("应收应付")
    assert "应收" in merged and "应付" in merged

    assert rendering.split_keyword("应收、应付") == ["应收", "应付"]


def test_get_artifact_lists_and_inlines_within_session(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "get_artifact_dir", lambda: tmp_path)
    run_dir = tmp_path / "run-abc"
    run_dir.mkdir()
    (run_dir / "report.csv").write_text("city,sales\n上海,12\n", encoding="utf-8")
    monkeypatch.setattr(sandbox, "_SESSION_RUNS", ["run-abc"])

    assert "report.csv" in server.get_artifact()
    assert "上海,12" in server.get_artifact("report.csv")

    # 换一个会话就看不到（也不该看到）
    monkeypatch.setattr(sandbox, "_SESSION_RUNS", [])
    assert "还没有任何产物" in server.get_artifact()
    assert "没有找到产物" in server.get_artifact("report.csv")
    assert "report.csv" in server.get_artifact("report.csv", include_history=True)


def test_render_run_scrubs_registered_secrets():
    masking.register_secret("TopSecret999")
    result = {
        "ok": True,
        "stdout": "connected with TopSecret999",
        "result": {"note": "TopSecret999"},
        "sql_calls": 1,
        "artifacts": [],
    }

    text = rendering.render_run(result)

    assert "TopSecret999" not in text
    assert "***" in text


def test_describe_dataset_returns_readable_error(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("目标库不可达")

    monkeypatch.setattr(service.dataset, "list_tables", boom)

    out = server.describe_dataset()
    assert "查看数据集失败" in out and "目标库不可达" in out


def test_service_run_analysis_keeps_raw_result_beside_rendered_text(monkeypatch):
    raw = {
        "ok": True,
        "stdout": "hi",
        "result": {"total": 12},
        "artifacts": [{"name": "a.csv", "size_bytes": 10}],
        "run_id": "run-1",
        "duration_ms": 5,
        "sql_calls": 1,
    }
    seen = {}

    def fake_run_code(code, timeout_s, **kwargs):
        seen.update(kwargs)
        return raw

    monkeypatch.setattr(service, "run_code", fake_run_code)

    payload = service.run_analysis("print('hi')", 5, session_id="s1")

    assert "执行成功" in payload["rendered"]
    assert payload["result"]["result"] == {"total": 12}
    assert payload["result"]["artifacts"] == raw["artifacts"]
    assert payload["result"]["run_id"] == "run-1"
    assert seen["session_id"] == "s1"


def test_service_result_is_json_safe_and_redacted(monkeypatch):
    masking.register_secret("DbPass123456")
    raw = {
        "ok": True,
        "result": {
            "when": datetime(2026, 1, 2),
            "path": Path("/tmp/x"),
            "secret": "DbPass123456",
            "tel": "13800001111",
        },
        "not_a_number": float("nan"),
    }
    monkeypatch.setattr(service, "run_code", lambda *args, **kwargs: raw)

    payload = service.run_analysis("x")
    text = json.dumps(payload["result"], ensure_ascii=False)  # 不抛 = 能直接过 HTTP JSON

    out = payload["result"]["result"]
    assert out["when"] == str(datetime(2026, 1, 2))
    assert out["path"] == "/tmp/x"
    assert "DbPass123456" not in text
    assert "138****1111" in out["tel"]
    assert isinstance(payload["result"]["not_a_number"], str)


def test_server_run_analysis_still_returns_text(monkeypatch):
    monkeypatch.setattr(
        service,
        "run_analysis",
        lambda code, timeout_s, **kwargs: {"rendered": "RENDERED", "result": {}},
    )
    assert server.run_analysis("x") == "RENDERED"


# ---------------------------------------------------------------- 独立部署 HTTP 契约


def test_http_dispatch_requires_token(monkeypatch):
    from codereact import http_server

    monkeypatch.setenv("CODEREACT_HTTP_TOKEN", "s3cret")
    status, body = http_server.dispatch("GET", "/health", {}, "wrong")
    assert status == 401 and "未授权" in body["error"]
    assert http_server.dispatch("GET", "/health", {}, "s3cret")[1]["ok"] is True


def test_http_dispatch_run_returns_structured_payload(monkeypatch):
    from codereact import http_server

    monkeypatch.setenv("CODEREACT_HTTP_TOKEN", "s3cret")
    seen = {}

    def fake_run_analysis(code, timeout_s, **kwargs):
        seen.update(code=code, timeout_s=timeout_s, **kwargs)
        return {"rendered": "执行成功", "result": {"ok": True, "run_id": "r1"}}

    monkeypatch.setattr(http_server.service, "run_analysis", fake_run_analysis)

    status, body = http_server.dispatch(
        "POST", "/run", {"code": "print(1)", "timeout_s": 7, "session_id": "s1"}, "s3cret"
    )
    assert status == 200
    assert body == {"rendered": "执行成功", "result": {"ok": True, "run_id": "r1"}}
    assert seen == {"code": "print(1)", "timeout_s": 7, "session_id": "s1"}


def test_http_dispatch_never_leaks_exception(monkeypatch):
    from codereact import http_server

    monkeypatch.setenv("CODEREACT_HTTP_TOKEN", "s3cret")

    def boom(*args, **kwargs):
        raise RuntimeError("目标库不可达")

    monkeypatch.setattr(http_server.service, "run_analysis", boom)
    status, body = http_server.dispatch("POST", "/run", {"code": "x"}, "s3cret")
    assert status == 200 and "目标库不可达" in body["error"]
    assert http_server.dispatch("POST", "/nope", {}, "s3cret")[0] == 404
