"""HITL 策略与工具声明的单元测试（不连库、不建图）。"""

from types import SimpleNamespace

import pytest
from langchain_core.tools import BaseTool

import app.tools  # noqa: F401  填充工具注册表
from app.graph.hitl import _when, default_gated_tools, gated_tool_names, thread_id_of
from app.graph.tools import all_tool_names, register_tool, unregister_tool


def test_default_gated_tools_comes_from_registry():
    default = default_gated_tools()
    assert "analyze_data" in default
    assert "data_orchestrator" not in default
    assert "web_search" not in default


def test_custom_tool_with_requires_approval_enters_default_without_editing_constant():
    @register_tool(name="approval_probe_tool", requires_approval=True)
    class ProbeTool(BaseTool):
        name: str = "approval_probe_tool"
        description: str = "probe"

        def _run(self, query: str = "") -> str:  # type: ignore[override]
            return query

    try:
        assert "approval_probe_tool" in default_gated_tools()
        assert "approval_probe_tool" in all_tool_names()
    finally:
        unregister_tool("approval_probe_tool")


def test_gated_tool_names_three_states():
    # 缺省 / None → 注册表默认
    assert gated_tool_names({}) == default_gated_tools()
    assert gated_tool_names({"hitl_tools": None}) == default_gated_tools()
    # 显式关闭
    assert gated_tool_names({"hitl_tools": []}) == ()
    # 点名，可扩到默认名单之外
    assert gated_tool_names({"hitl_tools": ["web_search"]}) == ("web_search",)
    assert gated_tool_names({"hitl_tools": ["web_search", ""]}) == ("web_search",)


def _req(name: str, context):
    return SimpleNamespace(
        runtime=SimpleNamespace(context=context),
        tool_call={"name": name},
    )


def test_when_uses_request_context_and_fails_closed_without_context():
    assert _when(_req("analyze_data", {})) is True
    assert _when(_req("web_search", {})) is False
    assert _when(_req("analyze_data", {"hitl_tools": []})) is False
    assert _when(_req("web_search", {"hitl_tools": ["web_search"]})) is True
    # 没有 runtime.context 时按 {} 走默认策略（fail-closed），不静默放行默认 gated 工具
    assert _when(SimpleNamespace(runtime=SimpleNamespace(context=None), tool_call={"name": "analyze_data"})) is True
    assert _when(SimpleNamespace(runtime=SimpleNamespace(context=None), tool_call={"name": "web_search"})) is False


def test_thread_id_of_requires_turn_id():
    assert thread_id_of(7, 3) == "7:3"
    with pytest.raises(ValueError):
        thread_id_of(7, None)
