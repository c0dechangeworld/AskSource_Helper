"""代码代理测试：修错闭环、预算收敛、信封渲染、模型上下文注入。

不真连库也不起沙箱：执行面（hooks）与模型都是脚本化的桩，钉住的是
「循环怎么收敛、事实怎么进信封、模型怎么经 ToolRuntime 送进子代理」这些编排逻辑。
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.sqlcodeorchestrator.code import CODE_MODEL_CONTEXT_KEY
from app.sqlcodeorchestrator.code.runner import CodeAgentResult, render_result, run_task
from app.sqlcodeorchestrator.code.tools import CodeAgentHooks, CodeAgentOutput, ToolSpec, build_tools
from codereact.sandbox import RunResult

# ---------------------------------------------------------------- 测试桩


class _ScriptedModel(BaseChatModel):
    """按脚本回放 AIMessage（可带 tool_calls）；脚本元素也可以是 Exception（抛出）。

    bind_tools 返回 self —— 桩不在乎工具，只要 run_task 能拿到可 ainvoke 的对象。
    """

    script: list = []
    seen: list = []
    bound: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):  # type: ignore[override]
        self.bound.append(list(tools))
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
        self.seen.append(list(messages))
        item = self.script.pop(0) if self.script else AIMessage(content="")
        if isinstance(item, Exception):
            raise item
        return ChatResult(generations=[ChatGeneration(message=item)])


def _call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


_RUN_SPEC = ToolSpec(
    name="run_code",
    description="在受限沙箱里执行 Python 代码，返回输出、结构化结果与产物。",
    input_schema={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "完整代码"},
            "timeout_s": {"type": "integer", "default": 30},
        },
        "required": ["code"],
    },
    kind="run",
)

_DESCRIBE_SPEC = ToolSpec(
    name="describe_dataset",
    description="按表名核对实时字段、行数与样例行。",
    input_schema={
        "type": "object",
        "properties": {"table": {"type": "string"}},
        "required": ["table"],
    },
    kind="describe",
)


class _FakeSandbox:
    """脚本化的沙箱：按调用次序回放 RunResult / describe 文本，并记录全部调用"""

    def __init__(self, runs: list, describes: list | None = None) -> None:
        self.runs = list(runs)
        self.describes = list(describes or [])
        self.calls: list[tuple] = []

    def run_code(self, code: str, timeout_s: int):
        self.calls.append(("run_code", code, timeout_s))
        result = self.runs.pop(0) if self.runs else RunResult(ok=False, error="脚本耗尽")
        return CodeAgentOutput(result=result)

    def describe_dataset(self, table: str) -> str:
        self.calls.append(("describe_dataset", table))
        return self.describes.pop(0) if self.describes else "表结构……"


def _hooks(sandbox: _FakeSandbox, rendered: str = "") -> CodeAgentHooks:
    def _call(name: str, arguments: dict):
        if name == _RUN_SPEC.name:
            output = sandbox.run_code(arguments.get("code", ""), int(arguments.get("timeout_s") or 30))
            return CodeAgentOutput(result=output.result, rendered=rendered)
        return CodeAgentOutput(
            rendered=sandbox.describe_dataset(str(arguments.get("table") or ""))
        )

    return CodeAgentHooks(
        call=_call, tools=(_DESCRIBE_SPEC, _RUN_SPEC), run_tool=_RUN_SPEC.name
    )


def _patch_hooks(monkeypatch, sandbox: _FakeSandbox) -> None:
    """把执行面换成脚本化沙箱：run_task 内部固定走 default_hooks，测试只从这里注入"""
    import app.sqlcodeorchestrator.code.runner as runner_module

    hooks = _hooks(sandbox)
    monkeypatch.setattr(runner_module, "default_hooks", lambda session_id=None: hooks)


# ---------------------------------------------------------------- 修错闭环


def test_fix_loop_feeds_error_back_and_collects_facts(monkeypatch):
    """报错 → 收到错误 → 修复重跑 → 出结论；事实（数字/产物）进信封而不是靠模型复述"""
    sandbox = _FakeSandbox(
        runs=[
            RunResult(ok=False, error="NameError: name 'sale' is not defined"),
            RunResult(
                ok=True,
                result={"sales": 420000},
                sql_calls=2,
                artifacts=[{"name": "out.xlsx", "size_bytes": 2048}],
            ),
        ]
    )
    model = _ScriptedModel(
        script=[
            _call("run_code", {"code": "print(sale)"}, "c1"),
            _call("run_code", {"code": "emit('sales', 420000)"}, "c2"),
            AIMessage(content="结论：6 月销售额 42 万。"),
        ]
    )

    _patch_hooks(monkeypatch, sandbox)
    result = asyncio.run(run_task("算销售额", "口径：含税", "结论", model=model))

    assert result.answer == "结论：6 月销售额 42 万。"
    assert result.stop_reason == "done" and not result.exhausted
    assert result.run_calls == 2 and result.failed_runs == 1 and result.turns == 3

    # 错误确实回喂给了模型（第二轮模型调用的输入里带着第一轮的报错）
    fed_back = [m.content for m in model.seen[1] if isinstance(m, ToolMessage)]
    assert any("NameError" in text for text in fed_back)

    envelope = render_result(result)
    assert "【结论】" in envelope and "42 万" in envelope
    assert "【结构化结果】" in envelope and "420000" in envelope
    assert "out.xlsx" in envelope
    assert "代码执行 2 次（其中 1 次报错）" in envelope


def test_run_budget_exhaustion_returns_partial_envelope(monkeypatch):
    """执行预算用尽且模型没收敛：如实标注预算耗尽，交回已完成部分而不是继续烧"""
    sandbox = _FakeSandbox(runs=[RunResult(ok=True, result={"step": 1}), RunResult(ok=True, result={"step": 2})])
    model = _ScriptedModel(
        script=[
            _call("run_code", {"code": "a"}, "c1"),
            _call("run_code", {"code": "b"}, "c2"),
            _call("run_code", {"code": "c"}, "c3"),
            _call("run_code", {"code": "d"}, "c4"),
        ]
    )

    _patch_hooks(monkeypatch, sandbox)
    result = asyncio.run(run_task("算", model=model, max_run_calls=2, max_turns=4))

    assert result.exhausted and result.stop_reason == "run_budget"
    assert result.run_calls == 2 and result.answer == ""
    # 超预算的调用没有真的执行，模型收到的是「预算已用尽」的说明（仍不收敛才停）
    assert len(sandbox.calls) == 2
    fed_back = [m.content for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert any("预算已用尽" in text for text in fed_back)

    envelope = render_result(result)
    assert "代码执行次数用尽" in envelope
    assert "未给出结论" in envelope
    assert "【结构化结果】" in envelope  # 已完成的结果仍交回


def test_run_budget_hit_still_allows_final_answer(monkeypatch):
    """预算用尽后允许模型基于已有结果收尾：信封按正常结论交付"""
    sandbox = _FakeSandbox(runs=[RunResult(ok=True, result={"n": 1})])
    model = _ScriptedModel(
        script=[
            _call("run_code", {"code": "a"}, "c1"),
            _call("run_code", {"code": "b"}, "c2"),
            AIMessage(content="结论：n=1。"),
        ]
    )

    _patch_hooks(monkeypatch, sandbox)
    result = asyncio.run(run_task("算", model=model, max_run_calls=1))

    assert result.stop_reason == "done" and not result.exhausted
    assert result.answer == "结论：n=1。"
    assert result.run_calls == 1


def test_question_passthrough_marks_uncertainty(monkeypatch):
    """语义不确定时子代理交回【待确认】问题，主 agent 据此追问而不是替用户猜"""
    model = _ScriptedModel(script=[AIMessage(content="【待确认】统计口径是含税还是不含税？")])

    _patch_hooks(monkeypatch, _FakeSandbox(runs=[]))
    result = asyncio.run(run_task("算销售额", model=model))

    assert result.stop_reason == "done"
    assert "【待确认】" in result.answer
    assert "【待确认】" in render_result(result)


def test_model_error_is_recorded_not_raised(monkeypatch):
    model = _ScriptedModel(script=[RuntimeError("上游 500")])

    _patch_hooks(monkeypatch, _FakeSandbox(runs=[]))
    result = asyncio.run(run_task("算", model=model))

    assert result.exhausted and result.stop_reason == "model_error"
    assert "上游 500" in result.last_error


def test_helper_calls_are_counted(monkeypatch):
    sandbox = _FakeSandbox(runs=[], describes=["表 po_order……"])
    model = _ScriptedModel(
        script=[
            _call("describe_dataset", {"table": "po_order"}, "d1"),
            AIMessage(content="【待确认】用哪张单据表？"),
        ]
    )

    _patch_hooks(monkeypatch, sandbox)
    result = asyncio.run(run_task("算", model=model))

    assert result.helper_calls == 1
    assert result.run_calls == 0
    assert sandbox.calls == [("describe_dataset", "po_order")]
    assert "辅助查询 1 次" in render_result(result)


# ---------------------------------------------------------------- 信封渲染


def test_render_result_redacts_registered_secrets():
    from app.sqlcodeorchestrator.code import masking

    masking.register_secret("TopSecret999")
    result = CodeAgentResult(
        answer="连接串 mysql://u:TopSecret999@h",
        turns=1,
        run_calls=1,
        failed_runs=1,
        runs=[RunResult(ok=True, result={"note": "TopSecret999"})],
        last_error="密码 TopSecret999 错误",
    )

    envelope = render_result(result)

    assert "TopSecret999" not in envelope
    assert "***" in envelope


# ---------------------------------------------------------------- 委托工具接线


def _analyze_tool():
    from app.tools.analyze_data import AnalyzeDataTool

    return AnalyzeDataTool()


def test_analyze_data_schema_hides_injected_runtime():
    """模型侧 schema 只有任务书三要素：runtime 是注入参数，不能暴露给模型"""
    schema = convert_to_openai_tool(_analyze_tool())
    params = schema["function"]["parameters"]

    assert set(params["properties"]) == {"goal", "background", "deliverable"}
    assert "runtime" not in params.get("required", [])


def test_analyze_data_tool_receives_model_via_toolruntime(monkeypatch):
    """走真实的 create_agent + ToolNode 注入路径：图上下文里的模型要到达 run_task"""
    captured: dict = {}

    async def fake_run_task(goal, background="", deliverable="", *, model, callbacks=None, **kw):
        captured["goal"] = goal
        captured["model"] = model
        return CodeAgentResult(answer="结论：42", turns=1)

    import app.tools.analyze_data as analyze_module

    monkeypatch.setattr(analyze_module, "run_task", fake_run_task)

    tool = _analyze_tool()
    model = _ScriptedModel(
        script=[
            _call("analyze_data", {"goal": "统计订单量", "background": "口径：按下单时间"}, "t1"),
            AIMessage(content="完成"),
        ]
    )
    from langchain.agents import create_agent

    agent = create_agent(model=model, tools=[tool])
    out = asyncio.run(
        agent.ainvoke(
            {"messages": [HumanMessage(content="分析一下订单量")]},
            context={CODE_MODEL_CONTEXT_KEY: model},
        )
    )

    assert captured["model"] is model
    assert captured["goal"] == "统计订单量"
    texts = [m.content for m in out["messages"] if isinstance(m, ToolMessage)]
    assert any("【结论】" in text and "42" in text for text in texts)


def test_analyze_data_without_context_returns_guidance():
    import asyncio as _asyncio

    out = _asyncio.run(_analyze_tool()._arun(goal="算一下"))
    assert "未挂载数据分析模型上下文" in out

    out = _asyncio.run(_analyze_tool()._arun(goal="   "))
    assert "请提供分析目标" in out


# ---------------------------------------------------------------- 模型上下文


class _CaptureGraph:
    """吞掉图事件，只记下 astream 收到的 context"""

    def __init__(self) -> None:
        self.context: dict[str, Any] | None = None

    async def astream_events(self, state, **kwargs):
        self.context = kwargs.get("context")
        return
        yield  # pragma: no cover —— 仅使其成为异步生成器


class _TaggedModel(BaseChatModel):
    tag: str = ""

    @property
    def _llm_type(self) -> str:
        return "tagged"

    def bind_tools(self, tools, **kwargs):  # type: ignore[override]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


def test_model_agent_puts_code_model_into_context(monkeypatch):
    """ModelAgent.astream 把本轮该用的模型（跟随思考档位）写进图上下文"""
    from app.chat import chat_manager as chat_manager_module

    def fake_build(platform, model, thinking, **_kwargs):
        return _TaggedModel(tag="on" if thinking else "off")

    monkeypatch.setattr(chat_manager_module, "build_model", fake_build)
    agent = chat_manager_module.ModelAgent("p", "m", supports_thinking=True, tools=[])

    graph = _CaptureGraph()
    agent.agent = graph

    async def drain(**kwargs):
        async for _ in agent.astream([], **kwargs):
            pass

    asyncio.run(drain(thinking=True))
    assert graph.context is not None
    assert graph.context["thinking"] is True
    assert graph.context[CODE_MODEL_CONTEXT_KEY] is agent.thinking_model
    assert graph.context[CODE_MODEL_CONTEXT_KEY].tag == "on"

    asyncio.run(drain(thinking=False))
    assert graph.context is not None
    assert graph.context[CODE_MODEL_CONTEXT_KEY] is agent.chat_model
    assert graph.context[CODE_MODEL_CONTEXT_KEY].tag == "off"


# ---------------------------------------------------------------- 独立部署链路


def test_orchestrator_model_defaults_to_fast_and_env_can_follow_thinking(monkeypatch):
    """编排器内部节点默认走快速档，SQLCODE_ORCHESTRATOR_THINKING=1 时才跟随深度档。"""
    from app.chat import chat_manager as chat_manager_module
    from app.graph.runtime_context import ORCHESTRATOR_MODEL_CONTEXT_KEY

    def fake_build(platform, model, thinking, **_kwargs):
        return _TaggedModel(tag="on" if thinking else "off")

    monkeypatch.setattr(chat_manager_module, "build_model", fake_build)
    monkeypatch.delenv("SQLCODE_ORCHESTRATOR_THINKING", raising=False)
    agent = chat_manager_module.ModelAgent("p", "m", supports_thinking=True, tools=[])
    graph = _CaptureGraph()
    agent.agent = graph

    async def drain(**kwargs):
        async for _ in agent.astream([], **kwargs):
            pass

    asyncio.run(drain(thinking=True))
    assert graph.context[ORCHESTRATOR_MODEL_CONTEXT_KEY] is agent.chat_model
    # 代码代理仍跟随深度档，不受编排器快速档影响
    assert graph.context[CODE_MODEL_CONTEXT_KEY] is agent.thinking_model

    monkeypatch.setenv("SQLCODE_ORCHESTRATOR_THINKING", "1")
    asyncio.run(drain(thinking=True))
    assert graph.context[ORCHESTRATOR_MODEL_CONTEXT_KEY] is agent.thinking_model


def test_model_agent_puts_session_id_into_context(monkeypatch):
    """会话 id 要进图上下文，供 analyze_data 传给沙箱做产物隔离"""
    from app.chat import chat_manager as chat_manager_module
    from app.sqlcodeorchestrator.code import CODE_SESSION_CONTEXT_KEY

    monkeypatch.setattr(
        chat_manager_module, "build_model", lambda *a, **kw: _TaggedModel(tag="x")
    )
    agent = chat_manager_module.ModelAgent("p", "m", tools=[])
    graph = _CaptureGraph()
    agent.agent = graph

    async def drain():
        async for _ in agent.astream([], session_id=42, user_id=7):
            pass

    asyncio.run(drain())
    assert graph.context is not None
    assert graph.context[CODE_SESSION_CONTEXT_KEY] == "42"


def test_render_result_embeds_download_links_when_session_is_known():
    result = CodeAgentResult(
        answer="结论",
        turns=1,
        run_calls=1,
        runs=[
            RunResult(
                ok=True,
                run_id="abc123",
                artifacts=[{"name": "月报.xlsx", "size_bytes": 2048}],
            )
        ],
    )

    plain = render_result(result)
    assert "月报.xlsx" in plain and "/artifacts/download" not in plain

    linked = render_result(result, session_id="42")
    assert "/artifacts/download?session_id=42&run_id=abc123" in linked
    assert "name=%E6%9C%88%E6%8A%A5.xlsx" in linked
    assert "原样呈现给用户" in linked


def test_resolve_artifact_checks_session_marker_and_blocks_traversal(tmp_path):
    from app.artifacts import resolve_artifact

    run_dir = tmp_path / "run-abc123"
    run_dir.mkdir()
    (run_dir / ".session").write_text("42", encoding="utf-8")
    (run_dir / "月报.xlsx").write_bytes(b"x")

    assert resolve_artifact(tmp_path, "42", "abc123", "月报.xlsx") == (run_dir / "月报.xlsx").resolve()
    assert resolve_artifact(tmp_path, "43", "abc123", "月报.xlsx") is None
    assert resolve_artifact(tmp_path, "42", "abc123", "../.session") is None
    assert resolve_artifact(tmp_path, "42", "abc123", ".session") is None
    assert resolve_artifact(tmp_path, "42", "bad/id", "月报.xlsx") is None
    assert resolve_artifact(tmp_path, "42", "abc123", "/etc/passwd") is None


def test_run_task_passes_session_id_and_uses_remote_render(monkeypatch):
    import app.sqlcodeorchestrator.code.runner as runner_module

    captured = {}

    def fake_default_hooks(session_id=None):
        captured["session_id"] = session_id
        sandbox = _FakeSandbox(runs=[RunResult(ok=True, result={"n": 1})])
        return _hooks(sandbox, rendered="远端渲染文本")

    monkeypatch.setattr(runner_module, "default_hooks", fake_default_hooks)
    model = _ScriptedModel(
        script=[_call("run_code", {"code": "print(1)"}, "c1"), AIMessage(content="完成")]
    )
    result = asyncio.run(run_task("目标", model=model, session_id="42"))

    assert captured["session_id"] == "42"
    assert result.run_calls == 1
    texts = [m.content for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert any("远端渲染文本" in t for t in texts)


def test_run_task_traces_tool_calls_with_session_metadata(monkeypatch):
    """工具调用要带观测配置：callbacks 原样透传，metadata 带会话与第几次执行"""
    from langchain_core.tools import tool

    import app.sqlcodeorchestrator.code.runner as runner_module

    seen: list[dict] = []

    @tool
    async def run_code(
        code: str,
        timeout_s: int = 30,
        config: RunnableConfig = None,  # pyright: ignore[reportArgumentType]  langchain 注入，默认值只为可调用
    ) -> str:
        """执行代码"""
        seen.append(dict(config or {}))
        return "执行成功"

    monkeypatch.setattr(runner_module, "build_tools", lambda hooks=None, on_run=None: [run_code])
    # 工具面已经被替换，发现逻辑没必要真的连容器
    monkeypatch.setattr(
        runner_module,
        "default_hooks",
        lambda session_id=None: CodeAgentHooks(
            call=lambda *a, **kw: CodeAgentOutput(), run_tool="run_code"
        ),
    )

    from langchain_core.callbacks import BaseCallbackHandler

    class _NoopHandler(BaseCallbackHandler):
        pass

    handler = _NoopHandler()
    model = _ScriptedModel(
        script=[_call("run_code", {"code": "print(1)"}, "c1"), AIMessage(content="完成")]
    )

    result = asyncio.run(run_task("目标", model=model, callbacks=[handler], session_id="42"))

    assert result.run_calls == 1
    config = seen[0]
    callbacks = config["callbacks"]
    assert handler in (callbacks.handlers if hasattr(callbacks, "handlers") else callbacks)
    assert config["metadata"]["langfuse_session_id"] == "42"
    assert config["metadata"]["langfuse_trace_name"] == "code_agent"
    assert config["metadata"]["code_agent_tool"] == "run_code"
    assert config["metadata"]["code_agent_attempt"] == 1


def test_analyze_data_passes_session_id_through_to_download_link(monkeypatch):
    from app.sqlcodeorchestrator.code import CODE_SESSION_CONTEXT_KEY

    captured = {}

    async def fake_run_task(goal, background="", deliverable="", *, model, callbacks=None, **kw):
        captured["session_id"] = kw.get("session_id")
        return CodeAgentResult(
            answer="结论",
            turns=1,
            runs=[RunResult(ok=True, run_id="r1", artifacts=[{"name": "a.csv", "size_bytes": 10}])],
        )

    import app.tools.analyze_data as analyze_module

    monkeypatch.setattr(analyze_module, "run_task", fake_run_task)

    tool = _analyze_tool()
    model = _ScriptedModel(
        script=[_call("analyze_data", {"goal": "统计"}, "t1"), AIMessage(content="完成")]
    )
    from langchain.agents import create_agent

    agent = create_agent(model=model, tools=[tool])
    out = asyncio.run(
        agent.ainvoke(
            {"messages": [HumanMessage(content="分析")]},
            context={CODE_MODEL_CONTEXT_KEY: model, CODE_SESSION_CONTEXT_KEY: "42"},
        )
    )

    assert captured["session_id"] == "42"
    texts = [m.content for m in out["messages"] if isinstance(m, ToolMessage)]
    assert any("/artifacts/download?session_id=42&run_id=r1" in t for t in texts)


def test_mcp_hooks_discover_tools_and_call(monkeypatch):
    """工具面来自 list_tools：调用方只按名字调，会话与鉴权走请求头"""
    from app.sqlcodeorchestrator.code import mcp_hooks
    from app.config import Settings

    seen: list[tuple] = []

    monkeypatch.setattr(mcp_hooks, "_discover", lambda cfg: (_DESCRIBE_SPEC, _RUN_SPEC))

    def fake_invoke(settings, tool, arguments, *, read_timeout, session_id=""):
        seen.append((tool, arguments, read_timeout, session_id))
        if tool == "run_code":
            return {"ok": True, "run_id": "r1"}, "MCP 渲染文本"
        return None, "表结构……"

    monkeypatch.setattr(mcp_hooks, "_invoke", fake_invoke)

    cfg = Settings(codereact_mcp_url="http://sandbox:8765/mcp", codereact_token="tk")
    hooks = mcp_hooks.build_mcp_hooks("42", cfg)

    assert [spec.name for spec in hooks.tools] == ["describe_dataset", "run_code"]
    assert hooks.run_tool == "run_code"

    output = hooks.call("run_code", {"code": "print(1)", "timeout_s": 7})

    assert output.result == {"ok": True, "run_id": "r1"}
    assert output.rendered == "MCP 渲染文本"
    assert seen[0][0] == "run_code"
    assert seen[0][1] == {"code": "print(1)", "timeout_s": 7}
    assert seen[0][2] >= 30
    assert seen[0][3] == "42"

    assert hooks.call("describe_dataset", {"table": "po_order"}).rendered == "表结构……"


def test_mcp_hooks_reject_missing_structured_result(monkeypatch):
    """run 类工具只回文本、没有 structuredContent 时按失败处理，不拿渲染文本去猜结果"""
    from app.sqlcodeorchestrator.code import mcp_hooks
    from app.config import Settings

    monkeypatch.setattr(mcp_hooks, "_discover", lambda cfg: (_RUN_SPEC,))
    monkeypatch.setattr(mcp_hooks, "_invoke", lambda *a, **kw: (None, "只有文本"))

    hooks = mcp_hooks.build_mcp_hooks("42", Settings(codereact_mcp_url="http://x/mcp"))
    try:
        hooks.call("run_code", {"code": "print(1)", "timeout_s": 5})
    except RuntimeError as exc:
        assert "未返回结构化运行结果" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("缺 structuredContent 时必须报错")


def test_build_tools_follows_discovered_schema():
    """服务端加工具/改默认值不用改客户端；artifact 类按策略排除"""
    extra = ToolSpec(
        name="explain_plan",
        description="解释执行计划",
        input_schema={
            "type": "object",
            "properties": {"goal": {"type": "string", "description": "目标"}},
            "required": ["goal"],
        },
        kind="describe",
    )
    artifact = ToolSpec(
        name="get_artifact",
        description="取产物",
        input_schema={"type": "object", "properties": {}},
        kind="artifact",
    )
    hooks = CodeAgentHooks(
        call=lambda *a, **kw: CodeAgentOutput(rendered="ok"),
        tools=(_DESCRIBE_SPEC, _RUN_SPEC, extra, artifact),
        run_tool="run_code",
    )

    tools = build_tools(hooks)

    assert [t.name for t in tools] == ["describe_dataset", "run_code", "explain_plan"]
    run = next(t for t in tools if t.name == "run_code")
    assert set(run.args) == {"code", "timeout_s"}
    assert run.args["timeout_s"]["default"] == 30


def test_mcp_health_check_requires_endpoint_and_swallows_errors(monkeypatch):
    from app.sqlcodeorchestrator.code import mcp_hooks
    from app.config import Settings

    assert mcp_hooks.health_check(Settings(codereact_mcp_url="", codereact_token="tk")) is False

    called: dict = {}

    def fake_probe(cfg):
        called["url"] = cfg.codereact_mcp_url

    monkeypatch.setattr(mcp_hooks, "_probe", fake_probe)
    # 无 token 也允许探活：容器部署关闭鉴权后 app 仍要能挂上工具
    assert mcp_hooks.health_check(Settings(codereact_mcp_url="http://x/mcp", codereact_token="")) is True
    assert called["url"] == "http://x/mcp"
    assert mcp_hooks.health_check(Settings(codereact_mcp_url="http://x/mcp", codereact_token="tk")) is True

    def boom(cfg):
        raise RuntimeError("连不上")

    monkeypatch.setattr(mcp_hooks, "_probe", boom)
    assert mcp_hooks.health_check(Settings(codereact_mcp_url="http://x/mcp", codereact_token="tk")) is False
