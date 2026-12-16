"""Plan-ReAct 编排（app.sqlcodeorchestrator）测试：路由、计划解析、重规划触发条件、代码/ SQL 步骤收敛。

不连库、不起沙箱：模型与执行面都是脚本化桩，钉住的是编排逻辑本身 ——
特别是「只在缺数据 / 逻辑反转 / 报错超限时重规划」这条纪律。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from app.sqlcodeorchestrator.code.runner import CodeAgentResult
from app.sqlcodeorchestrator import (
    MAX_REPLANS,
    NODE_ANSWER,
    NODE_CODE,
    NODE_REPLAN,
    NODE_SQL,
    OrchestratorDeps,
    parse_plan,
    parse_step_verdict,
    render_result,
    run_orchestrator,
)
from app.sqlcodeorchestrator.nodes import route_after_plan, route_after_step
from app.sqlcodeorchestrator.prompts import (
    ANSWER_SYSTEM,
    PLAN_SYSTEM,
    REPLAN_SYSTEM,
    SQL_STEP_SYSTEM,
)
from app.sqlcodeorchestrator.state import (
    STATUS_CONTRADICTION,
    STATUS_DEADLINE,
    STATUS_ERROR,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    OrchestratorState,
    PlanStep,
    new_step,
)


@pytest.fixture(autouse=True)
def _silence_run_log(monkeypatch):
    """默认关闭落盘：编排用例不往 backend/var 里写文件；验证日志的用例自己打开。"""
    monkeypatch.setenv("SQLCODE_LOG", "0")


# ---------------------------------------------------------------- 测试桩


class _Router:
    """按系统提示词分派的模型桩：规划/重规划/汇总走文本，SQL 步按脚本回放。

    只实现 bind_tools 与 ainvoke —— 编排器对模型只用这两个能力，没必要伪装成
    BaseChatModel，也就不用处理 pydantic 字段校验。
    """

    def __init__(self, *, plan, replan="{", sql=None, answer="汇总结论"):
        self.plan = plan
        self.replan = replan
        self.sql = list(sql or [])
        self.answer = answer
        self.systems: list[str] = []
        self.user_prompts: list[str] = []
        self.sql_messages: list[list] = []
        self.bound: list = []

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001
        self.bound.append(list(tools))
        return self

    async def ainvoke(self, messages, config=None):  # noqa: ANN001
        system = messages[0].content
        self.systems.append(system)
        if system.startswith(PLAN_SYSTEM):
            return AIMessage(content=self.plan)
        if system.startswith(SQL_STEP_SYSTEM):
            self.sql_messages.append(list(messages))
            if len(messages) > 1:
                self.user_prompts.append(str(messages[1].content))
            item = self.sql.pop(0) if self.sql else "STATUS: ok"
            if isinstance(item, Exception):
                raise item
            return item if isinstance(item, AIMessage) else AIMessage(content=item)
        if system.startswith(REPLAN_SYSTEM):
            return AIMessage(content=self.replan)
        if system.startswith(ANSWER_SYSTEM):
            return AIMessage(content=self.answer)
        raise AssertionError("未预期的系统提示词：%s" % system[:40])


class _FakeTool:
    """编排器只用 name + 异步 ainvoke；把调用记录下来即可验证工具回路。"""

    def __init__(self, name: str, output: str = "ok"):
        self.name = name
        self.output = output
        self.calls: list[dict] = []

    async def ainvoke(self, args, config=None):  # noqa: ANN001
        self.calls.append(dict(args))
        return self.output


def _plan(*steps) -> str:
    return json.dumps({"steps": [dict(step) for step in steps]}, ensure_ascii=False)


def _run(coro):
    return asyncio.run(coro)


# 默认给一个可调用的 SQL 工具：生产链路里 sql 节点必有工具箱，
# 空工具箱会被编排器判定为配置缺失（直接收尾），测试也照这个契约来。
_DEFAULT_SQL_TOOL = _FakeTool("texttosql_query", "共 1 行")


def _deps(model, *, sql_tools=None, run_task=None) -> OrchestratorDeps:
    return OrchestratorDeps(
        model=model,
        sql_tools=list(sql_tools) if sql_tools is not None else [_DEFAULT_SQL_TOOL],
        run_code_task=run_task or _ok_run_task,
    )


async def _ok_run_task(goal, background="", deliverable="", **kwargs):  # noqa: ANN001
    return CodeAgentResult(answer="代码步结论 42", runs=[], elapsed_ms=1)


# ---------------------------------------------------------------- 计划解析


def test_parse_plan_tolerates_fence_and_extra_text():
    text = '说明文字\n```json\n{"steps": [{"kind": "sql", "goal": "统计订单数"}]}\n```\n后记'
    steps = parse_plan(text)
    assert len(steps) == 1
    assert steps[0]["kind"] == "sql"
    assert steps[0]["id"] == 1
    assert steps[0]["status"] == "pending"
    assert steps[0]["attempt"] == 1


def test_parse_plan_guesses_kind_and_drops_empty_goals():
    text = json.dumps(
        {
            "plan": [
                {"goal": "统计各店铺订单数量"},
                {"goal": "按成本流水递推重算结存"},
                {"kind": "code", "goal": "  "},
            ]
        }
    )
    steps = parse_plan(text)
    assert [s["kind"] for s in steps] == ["sql", "code"]


def test_parse_plan_returns_empty_on_invalid_json():
    assert parse_plan("我不打算给 JSON") == []


def test_parse_step_verdict_reads_last_marker_only():
    status, body = parse_step_verdict("共 3 张表\nSTATUS: ok\n（备注）")
    assert status == STATUS_OK
    assert "STATUS" not in body and "共 3 张表" in body

    status, body = parse_step_verdict("检索不到表\nstatus: insufficient_data")
    assert status == STATUS_INSUFFICIENT
    assert body == "检索不到表"


# ---------------------------------------------------------------- 路由纪律


def _state(
    plan: list[PlanStep],
    cursor: int,
    status: str,
    *,
    retry: bool = False,
    replans: int = 0,
    streak: int = 0,
) -> OrchestratorState:
    return {
        "plan": plan,
        "cursor": cursor,
        "last_status": status,
        "retry_pending": retry,
        "replans": replans,
        "error_streak": streak,
    }


def test_route_advances_on_ok_without_replanning():
    plan = [new_step(step_id=1, kind="sql", goal="a"), new_step(step_id=2, kind="code", goal="b")]
    state = _state(plan, 1, STATUS_OK)
    assert route_after_step(state) == NODE_CODE  # 下一步按类型走，不经过 replan
    state = _state(plan, 2, STATUS_OK)
    assert route_after_step(state) == NODE_ANSWER


def test_route_retries_same_node_when_error_not_exhausted():
    plan = [new_step(step_id=1, kind="sql", goal="a")]
    assert route_after_step(_state(plan, 0, STATUS_ERROR, retry=True)) == NODE_SQL


def test_route_replans_only_on_the_three_signals():
    plan = [new_step(step_id=1, kind="sql", goal="a")]
    for status in (STATUS_INSUFFICIENT, STATUS_CONTRADICTION, STATUS_ERROR):
        assert route_after_step(_state(plan, 1, status)) == NODE_REPLAN

    # 重规划预算用尽 → 直接收尾，不能无限改计划
    assert route_after_step(_state(plan, 1, STATUS_ERROR, replans=MAX_REPLANS)) == NODE_ANSWER
    # 超时也直接收尾
    assert route_after_step(_state(plan, 0, STATUS_DEADLINE)) == NODE_ANSWER


def test_route_after_plan_without_steps_goes_to_answer():
    assert route_after_plan(_state([], 0, "")) == NODE_ANSWER
    assert route_after_plan(_state([new_step(step_id=1, kind="code", goal="x")], 0, "")) == NODE_CODE


# ---------------------------------------------------------------- 端到端


def test_single_sql_step_plan_runs_sql_then_answer():
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "统计订单总数", "tables": ["po_order"]}),
        sql=["先聚合查询\nSTATUS: ok"],
    )
    result = _run(run_orchestrator("订单一共多少", "口径：全部状态", deps=_deps(model)))

    assert result.replans == 0
    assert result.stop_reason == "done"
    assert [s["status"] for s in result.history] == [STATUS_OK]
    # 单步 SQL 成功直接采用步骤结论，不再额外调用汇总模型
    assert result.answer == "先聚合查询"
    assert ANSWER_SYSTEM not in model.systems
    # 生成的计划里保住了表名与口径：执行节点只能读到任务书
    assert result.history[0]["kind"] == "sql"


def test_sql_node_executes_tool_calls_before_final_answer():
    tool = _FakeTool("texttosql_query", "共 1 行")
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查订单数"}),
        sql=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "texttosql_query",
                        "args": {"sql": "SELECT COUNT(*) FROM po_order"},
                        "id": "c1",
                    }
                ],
            ),
            "共 1 行\nSTATUS: ok",
        ],
    )
    result = _run(run_orchestrator("订单数", deps=_deps(model, sql_tools=[tool])))

    assert tool.calls == [{"sql": "SELECT COUNT(*) FROM po_order"}]
    assert model.bound and model.bound[0] == [tool]
    assert result.history[0]["status"] == STATUS_OK


def test_insufficient_data_triggers_one_replan_then_finishes():
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查不存在表"}),
        sql=["表不存在，查不到\nSTATUS: insufficient_data", "换表后查到 8 条\nSTATUS: ok"],
        replan=_plan({"kind": "sql", "goal": "先检索可用的订单表"}),
    )
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.replans == 1
    assert [s["status"] for s in result.history] == [STATUS_INSUFFICIENT, STATUS_OK]
    assert result.stop_reason == "done"


def test_logic_contradiction_triggers_replan():
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "核对两表金额是否相等"}),
        sql=["差 22%，并不相等\nSTATUS: contradiction"],
        replan=_plan({"kind": "code", "goal": "按差异率分桶后给结论"}),
    )

    async def _code(goal, background="", deliverable="", **kwargs):  # noqa: ANN001
        return CodeAgentResult(answer="结论：差额集中在 SALE 单据", runs=[], elapsed_ms=1)

    result = _run(
        run_orchestrator(
            "两表金额对得上吗",
            deps=OrchestratorDeps(
                model=model, sql_tools=[_DEFAULT_SQL_TOOL], run_code_task=_code
            ),
        )
    )
    assert result.replans == 1
    assert [s["kind"] for s in result.history] == ["sql", "code"]
    assert result.history[0]["status"] == STATUS_CONTRADICTION


def test_sql_error_retries_within_budget_then_succeeds():
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查订单数"}),
        sql=[RuntimeError("上游抖动"), "第二次成功\nSTATUS: ok"],
    )
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.replans == 0
    assert len(result.history) == 1
    assert result.history[0]["status"] == STATUS_OK
    assert result.history[0]["attempt"] == 2


def test_repeated_sql_errors_exceed_budget_and_replan():
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查订单数"}),
        sql=[RuntimeError("坏 SQL"), RuntimeError("还是坏"), "重规划后成功\nSTATUS: ok"],
        replan=_plan({"kind": "sql", "goal": "换一种写法查订单数"}),
    )
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.replans == 1
    assert [s["status"] for s in result.history] == [STATUS_ERROR, STATUS_OK]


def test_code_step_exhaustion_replans_and_empty_replan_finishes_partially():
    model = _Router(
        plan=_plan({"kind": "code", "goal": "重算成本"}),
        replan="{",  # 重规划给不出合法步骤
        answer="",  # 也让汇总模型给不出结论，验证走兜底信封
    )

    async def _exhausted(goal, background="", deliverable="", **kwargs):  # noqa: ANN001
        return CodeAgentResult(
            answer="部分结果", exhausted=True, stop_reason="run_budget", runs=[]
        )

    result = _run(
        run_orchestrator(
            "成本对不对", deps=OrchestratorDeps(model=model, run_code_task=_exhausted)
        )
    )
    assert result.replans == 1
    assert result.history[0]["status"] == STATUS_ERROR
    assert result.stop_reason == "partial"
    # 预算用尽但沙箱已经产出的结论必须留在步骤结果里，不能被一句「失败」顶掉
    assert "部分结果" in result.answer


def test_code_step_pending_questions_mark_insufficient():
    model = _Router(
        plan=_plan({"kind": "code", "goal": "对账"}),
        replan=_plan({"kind": "sql", "goal": "先确认表结构"}),
        sql=["确认完毕\nSTATUS: ok"],
    )

    async def _asking(goal, background="", deliverable="", **kwargs):  # noqa: ANN001
        return CodeAgentResult(
            answer="【待确认】统计口径按付款还是下单？", runs=[], elapsed_ms=1
        )

    result = _run(
        run_orchestrator(
            "对账",
            deps=OrchestratorDeps(
                model=model, sql_tools=[_DEFAULT_SQL_TOOL], run_code_task=_asking
            ),
        )
    )
    assert result.history[0]["status"] == STATUS_INSUFFICIENT
    assert result.replans == 1


def test_plan_parse_failure_degrades_to_single_code_step():
    model = _Router(plan="我不会输出 JSON")
    result = _run(run_orchestrator("随便问一个数据问题", deps=_deps(model)))

    assert [s["kind"] for s in result.history] == ["code"]
    assert result.history[0]["status"] == STATUS_OK


def test_total_step_budget_stops_before_second_step(monkeypatch):
    """跨计划的硬上限：重规划后每份计划各自有 8 步，必须另有全程执行次数预算。"""
    import app.sqlcodeorchestrator.nodes as nodes

    monkeypatch.setattr(nodes, "MAX_TOTAL_STEPS", 1)
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "第一步"}, {"kind": "sql", "goal": "第二步"}),
        sql=["第一步完成\nSTATUS: ok", "第二步不该被执行\nSTATUS: ok"],
    )
    result = _run(run_orchestrator("两步任务", deps=_deps(model)))

    assert len(result.history) == 1
    assert [s["goal"] for s in result.remaining] == ["第二步"]
    assert result.stop_reason == "partial"


def test_deadline_stop_keeps_unexecuted_step_in_remaining(monkeypatch):
    """超时不能把游标推到末尾：未执行的步骤要如实出现在 remaining 里，且不能报 done。"""
    import app.sqlcodeorchestrator.nodes as nodes

    monkeypatch.setattr(nodes, "_past_deadline", lambda state: True)
    model = _Router(plan=_plan({"kind": "sql", "goal": "统计订单"}))
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.history == []
    assert [s["goal"] for s in result.remaining] == ["统计订单"]
    assert result.stop_reason == "failed"
    assert "未能完成" in result.answer and "预算" in result.answer


def test_render_result_reports_progress_artifacts_and_pending_steps():
    from app.sqlcodeorchestrator import OrchestratorResult

    step: PlanStep = new_step(step_id=1, kind="code", goal="出报表")
    step.update(
        {
            "status": STATUS_OK,
            "result": "共 12 行",
            "artifacts": [{"name": "sales.xlsx", "run_id": "r1", "size_bytes": 2048}],
        }
    )
    result = OrchestratorResult(
        answer="结论：销售额 100",
        history=[step],
        remaining=[new_step(step_id=2, kind="sql", goal="补充环比")],
        replans=1,
        stop_reason="partial",
        elapsed_ms=2500,
    )
    text = render_result(result, session_id="s1")

    assert "【结论】" in text and "销售额 100" in text
    assert "重规划 1 次" in text
    assert "完成" in text
    assert "sales.xlsx" in text and "/artifacts/download?session_id=s1" in text
    assert "【未执行步骤】" in text and "补充环比" in text


def test_sql_prompt_pins_dialect_and_fanout_rules():
    assert "MySQL" in SQL_STEP_SYSTEM and "strftime" in SQL_STEP_SYSTEM
    assert "1:N JOIN" in SQL_STEP_SYSTEM and "only_full_group_by" in SQL_STEP_SYSTEM
    assert "最大业务日期" in ANSWER_SYSTEM
    assert "不要再排「检索并确认表结构」" in PLAN_SYSTEM


def test_sql_duplicate_query_is_blocked_and_returns_hint():
    tool = _FakeTool("texttosql_query", "共 1 行：42")
    call = AIMessage(
        content="",
        tool_calls=[{"name": "texttosql_query", "args": {"sql": "SELECT 42"}, "id": "c1"}],
    )
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查答案"}),
        sql=[call, call, "结果 42\nSTATUS: ok"],
    )
    result = _run(run_orchestrator("答案是多少", deps=_deps(model, sql_tools=[tool])))

    assert len(tool.calls) == 1, "相同 SQL 不应重复执行"
    assert result.history[0]["status"] == STATUS_OK


def test_sql_near_duplicate_query_gets_advisory_hint():
    tool = _FakeTool("texttosql_query", "共 1 行：42")
    first = "SELECT SUM(e.entry_amount) FROM wh_order o JOIN wh_order_entry e ON e.bill_no=o.bill_no WHERE o.bill_type='采购入库'"
    second = "SELECT ROUND(SUM(e.entry_amount),2) FROM wh_order o JOIN wh_order_entry e ON e.bill_no=o.bill_no WHERE o.bill_type='采购入库'"
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查金额"}),
        sql=[
            AIMessage(content="", tool_calls=[{"name": "texttosql_query", "args": {"sql": first}, "id": "c1"}]),
            AIMessage(content="", tool_calls=[{"name": "texttosql_query", "args": {"sql": second}, "id": "c2"}]),
            "结果 42\nSTATUS: ok",
        ],
    )
    result = _run(run_orchestrator("金额是多少", deps=_deps(model, sql_tools=[tool])))

    assert result.history[0]["status"] == STATUS_OK
    assert len(tool.calls) == 2
    tool_messages = [m for m in model.sql_messages[-1] if getattr(m, "type", "") == "tool"]
    assert any("高度相似" in str(m.content) for m in tool_messages)


def test_sql_retry_prompt_carries_previous_error_and_partial(monkeypatch):
    import app.sqlcodeorchestrator.nodes as nodes

    monkeypatch.setattr(nodes, "MAX_SQL_TURNS", 1)
    tool = _FakeTool("texttosql_query", "共 1 行：42")
    call = AIMessage(
        content="",
        tool_calls=[{"name": "texttosql_query", "args": {"sql": "SELECT 42"}, "id": "c1"}],
    )
    model = _Router(
        plan=_plan({"kind": "sql", "goal": "查答案"}),
        sql=[call, "基于已有结果完成\nSTATUS: ok"],
    )
    result = _run(run_orchestrator("答案是多少", deps=_deps(model, sql_tools=[tool])))

    assert result.history[0]["status"] == STATUS_OK
    assert result.history[0]["attempt"] == 2
    retry_prompt = model.user_prompts[1]
    assert "上一次失败原因" in retry_prompt
    assert "已取得的有效数据" in retry_prompt and "42" in retry_prompt


def test_exhausted_sql_keeps_partial_when_retry_blocked_by_deadline(monkeypatch):
    import app.sqlcodeorchestrator.nodes as nodes

    monkeypatch.setattr(nodes, "MAX_SQL_TURNS", 1)
    # 第一次进入时不超时，进入重试时才超时（模拟步骤 2 跑完 6 轮后整体预算已耗尽）
    monkeypatch.setattr(nodes, "_past_deadline", lambda state: bool(state.get("retry_pending")))
    tool = _FakeTool("texttosql_query", "共 1 行：42")
    call = AIMessage(
        content="",
        tool_calls=[{"name": "texttosql_query", "args": {"sql": "SELECT 42"}, "id": "c1"}],
    )
    model = _Router(plan=_plan({"kind": "sql", "goal": "查答案"}), sql=[call])
    result = _run(run_orchestrator("答案是多少", deps=_deps(model, sql_tools=[tool])))

    assert result.stop_reason == "partial"
    assert result.remaining == [], "已尝试的步骤不能出现在未执行步骤里"
    assert len(result.history) == 1
    assert result.history[0]["status"] == STATUS_ERROR
    assert "42" in result.history[0]["result"]
    assert "部分结果" in result.history[0]["result"] or "42" in result.history[0]["result"]


def test_render_result_skips_duplicate_step_body_when_same_as_answer():
    from app.sqlcodeorchestrator import OrchestratorResult

    step: PlanStep = new_step(step_id=1, kind="sql", goal="统计订单")
    step.update({"status": STATUS_OK, "result": "| 月份 | 金额 |\n|---|---|\n| 1月 | 100 |"})
    result = OrchestratorResult(answer=step["result"], history=[step], stop_reason="done")
    text = render_result(result)

    assert text.count("| 1月 | 100 |") == 1
    assert "结论见上" in text


def test_render_result_marks_attempted_remaining_step():
    from app.sqlcodeorchestrator import OrchestratorResult

    step = new_step(step_id=1, kind="sql", goal="统计订单")
    step.update({"attempt": 2, "error": "SQL 步在 6 轮工具调用内没有给出结论"})
    result = OrchestratorResult(answer="未完成", remaining=[step], stop_reason="partial")
    text = render_result(result)

    assert "【未执行步骤】" in text
    assert "已尝试 2 次未完成" in text
    assert "6 轮" in text


# ---------------------------------------------------------------- 运行日志


def test_run_journal_records_each_node_state(tmp_path, monkeypatch):
    """每个节点都要留下「看到的 state」与「返回的 update」，外加入口与收尾。"""
    monkeypatch.setenv("SQLCODE_LOG", "1")
    monkeypatch.setenv("SQLCODE_LOG_DIR", str(tmp_path))

    model = _Router(
        plan=_plan({"kind": "sql", "goal": "统计订单数"}, {"kind": "code", "goal": "出报表"}),
        sql=["共 7957 单\nSTATUS: ok"],
        answer="7957 单，报表已生成。",
    )

    async def _code(goal, background="", deliverable="", **kwargs):  # noqa: ANN001
        return CodeAgentResult(answer="报表已生成", runs=[], elapsed_ms=1)

    result = _run(
        run_orchestrator(
            "各店铺订单数",
            "口径：全部状态",
            deps=OrchestratorDeps(
                model=model, sql_tools=[_DEFAULT_SQL_TOOL], run_code_task=_code
            ),
        )
    )

    assert result.run_id and result.log_path
    path = Path(result.log_path)
    assert path.exists()
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events = [(row["event"], row.get("node")) for row in records]

    assert events[0] == ("run_start", None)
    assert ("node_start", "plan") in events
    assert ("node_end", "sql") in events
    assert ("node_end", "code") in events
    assert ("node_end", "answer") in events
    assert events[-1] == ("run_end", None)

    sql_start = next(r for r in records if r["event"] == "node_start" and r["node"] == "sql")
    assert sql_start["state"]["question"] == "各店铺订单数"
    assert sql_start["state"]["plan"][0]["goal"] == "统计订单数"

    sql_end = next(r for r in records if r["event"] == "node_end" and r["node"] == "sql")
    assert sql_end["duration_ms"] >= 0
    assert sql_end["update"]["history"][0]["status"] == STATUS_OK

    run_end = records[-1]
    assert run_end["stop_reason"] == "done"
    assert run_end["state"]["final_answer"] == "7957 单，报表已生成。"
    assert run_end["executed"] == 2


def test_run_journal_write_failure_does_not_break_run(tmp_path, monkeypatch):
    """日志是观测：目录建不出来时只降级，编排结果照常返回。"""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("SQLCODE_LOG", "1")
    monkeypatch.setenv("SQLCODE_LOG_DIR", str(blocker))

    model = _Router(plan=_plan({"kind": "sql", "goal": "查订单数"}), sql=["1 条\nSTATUS: ok"])
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.answer == "1 条"
    assert result.log_path == ""
    assert result.history[0]["status"] == STATUS_OK


def test_run_journal_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLCODE_LOG", "0")
    monkeypatch.setenv("SQLCODE_LOG_DIR", str(tmp_path))

    model = _Router(plan=_plan({"kind": "sql", "goal": "查订单数"}), sql=["1 条\nSTATUS: ok"])
    result = _run(run_orchestrator("订单数", deps=_deps(model)))

    assert result.log_path == ""
    assert list(tmp_path.glob("run-*.jsonl")) == []
