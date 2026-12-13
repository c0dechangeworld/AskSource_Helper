"""server 层测试：工具结果渲染、会话级产物视图、密钥兜底打码。"""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from mcp.types import TextContent

from codereact import masking, rendering, sandbox, server, service


def _texts(content: Any) -> list[str]:
    """MCP 的 content 是文本/图片/资源块的联合类型，断言只看文本块。"""
    return [block.text for block in content if isinstance(block, TextContent)]


def _meta(tool: Any) -> dict[str, Any]:
    """工具 meta 是可选的，用例断言前先确认存在。"""
    assert tool.meta is not None
    return tool.meta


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

    monkeypatch.setattr(service.dataset, "describe_table", boom)

    out = server.describe_dataset("po_order")
    assert "查看数据集失败" in out and "目标库不可达" in out


def test_describe_dataset_requires_table_and_does_not_find_tables():
    assert "表名不能为空" in server.describe_dataset("")
    assert "keyword" not in server.describe_dataset.__name__
    assert "keyword" not in str(inspect.signature(server.describe_dataset))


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


def test_server_run_code_separates_text_and_structured_result(monkeypatch):
    """MCP 结果同时给两份：content 给模型看，structuredContent 给信封取原始事实"""
    seen = {}

    def fake_run_analysis(code, timeout_s, **kwargs):
        seen.update(code=code, timeout_s=timeout_s, **kwargs)
        return {"rendered": "RENDERED", "result": {"ok": True, "run_id": "r1"}}

    monkeypatch.setattr(service, "run_analysis", fake_run_analysis)

    token = server._SESSION_ID.set("s1")
    try:
        out = server.run_code("print(1)", 7)
    finally:
        server._SESSION_ID.reset(token)

    assert _texts(out.content) == ["RENDERED"]
    assert out.structured_content == {"ok": True, "run_id": "r1"}
    assert out.is_error is False
    assert seen == {"code": "print(1)", "timeout_s": 7, "session_id": "s1"}


def test_server_get_artifact_reads_session_from_context(monkeypatch):
    seen = {}

    def fake_get_artifact(name, include_history, **kwargs):
        seen.update(name=name, include_history=include_history, **kwargs)
        return "产物清单"

    monkeypatch.setattr(service, "get_artifact", fake_get_artifact)

    token = server._SESSION_ID.set("s1")
    try:
        assert server.get_artifact("a.csv", True) == "产物清单"
    finally:
        server._SESSION_ID.reset(token)

    assert seen == {"name": "a.csv", "include_history": True, "session_id": "s1"}


def test_mcp_tool_meta_marks_kinds():
    """meta 是客户端做策略的唯一依据：run / describe / artifact"""
    import asyncio

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

    assert _meta(tools["run_code"])["codereact/kind"] == "run"
    describe = tools["describe_dataset"]
    assert _meta(describe)["codereact/kind"] == "describe"
    assert set(describe.input_schema["properties"]) == {"table"}
    assert "keyword" not in describe.input_schema["properties"]
    assert _meta(tools["get_artifact"])["codereact/kind"] == "artifact"
    # 会话是传输上下文，不该出现在模型可见的参数里
    assert "session_id" not in tools["run_code"].input_schema["properties"]


def test_mcp_client_receives_text_and_structured_content(monkeypatch):
    """用 mcp 的 in-process 客户端跑一遍真实工具注册与结果封包，钉住线上契约"""
    import asyncio

    from mcp import Client

    monkeypatch.setattr(
        service,
        "run_analysis",
        lambda code, timeout_s, **kwargs: {"rendered": "R", "result": {"ok": True, "n": 1}},
    )

    async def call():
        async with Client(server.mcp) as client:
            return await client.call_tool("run_code", {"code": "x", "timeout_s": 1})

    result = asyncio.run(call())

    assert result.is_error is False
    assert _texts(result.content) == ["R"]
    assert result.structured_content == {"ok": True, "n": 1}


def test_streamable_http_requires_bearer_and_serves_structured_result(monkeypatch):
    """容器部署路径：/mcp 过 Bearer 鉴权，工具结果经 HTTP 传输后仍带 structuredContent"""
    import asyncio

    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    seen: dict = {}

    def fake_run_analysis(code, timeout_s, **kwargs):
        seen.update(code=code, timeout_s=timeout_s, **kwargs)
        return {"rendered": "R", "result": {"ok": True, "n": 1}}

    monkeypatch.setattr(service, "run_analysis", fake_run_analysis)

    async def call(header: str):
        inner = server.mcp.streamable_http_app(stateless_http=True, host="0.0.0.0")
        app = server._BearerAuthApp(inner, "s3cret")
        headers = {"Authorization": header, "X-CodeReAct-Session": "s1"} if header else {}
        async with inner.router.lifespan_context(inner):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=cast(Any, app)),
                base_url="http://127.0.0.1",
                headers=headers,
            ) as http_client:
                health = await http_client.get("/health")
                transport = streamable_http_client("http://127.0.0.1/mcp", http_client=http_client)
                async with Client(transport, read_timeout_seconds=10) as client:
                    listed = {tool.name: tool for tool in (await client.list_tools()).tools}
                    result = await client.call_tool("run_code", {"code": "x", "timeout_s": 1})
        return health.status_code, result, listed

    status, result, listed = asyncio.run(call("Bearer s3cret"))
    assert status == 200
    assert _texts(result.content) == ["R"]
    assert result.structured_content == {"ok": True, "n": 1}
    # 会话标识经传输头进了 ContextVar，工具执行时读到同一个值
    assert seen["session_id"] == "s1"
    # meta 与 schema 都过得了线上传输：客户端据此做策略，不靠本地写死
    assert _meta(listed["run_code"])["codereact/kind"] == "run"
    assert _meta(listed["get_artifact"])["codereact/kind"] == "artifact"
    assert "session_id" not in listed["run_code"].input_schema["properties"]

    async def unauthenticated():
        inner = server.mcp.streamable_http_app(stateless_http=True, host="0.0.0.0")
        app = server._BearerAuthApp(inner, "s3cret")
        async with inner.router.lifespan_context(inner):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=cast(Any, app)), base_url="http://127.0.0.1"
            ) as http_client:
                return await http_client.get("/health")

    assert asyncio.run(unauthenticated()).status_code == 401


# ---------------------------------------------------------------- 容器部署的鉴权


def test_bearer_token_check():
    assert server._token_ok("Bearer s3cret", "s3cret") is True
    assert server._token_ok("bearer s3cret", "s3cret") is True
    assert server._token_ok("Bearer wrong", "s3cret") is False
    assert server._token_ok("", "s3cret") is False
    assert server._token_ok("Bearer s3cret", "") is False


def test_auth_disabled_env(monkeypatch):
    for value in ("off", "0", "false", "no", "OFF"):
        monkeypatch.setenv("CODEREACT_MCP_AUTH", value)
        assert server._auth_disabled() is True
    for value in ("1", "on", "", "true"):
        monkeypatch.setenv("CODEREACT_MCP_AUTH", value)
        assert server._auth_disabled() is False

