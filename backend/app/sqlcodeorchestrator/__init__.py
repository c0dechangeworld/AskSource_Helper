"""SQL / Code Agent 编排器（Plan-ReAct）：texttosql 与 codereact 的统一入口。

对外只暴露三个东西：
- OrchestratorDeps / build_deps：一次编排的运行时依赖（模型、SQL 工具、代码执行面）；
- run_orchestrator：跑完 plan → (sql|code)* →（按需 replan）→ answer 的整条链路；
- render_result：把结果压成主 agent 能读的信封。

节点与路由细节见 nodes.py，图的形状见 graph.py，状态契约见 state.py。
"""

from __future__ import annotations

from .graph import (
    DEFAULT_DEADLINE_S,
    OrchestratorResult,
    build_graph,
    render_result,
    run_orchestrator,
)
from .journal import ENV_DIR, ENV_ENABLED, RunJournal, log_dir, logging_enabled
from .nodes import (
    NODE_ANSWER,
    NODE_CODE,
    NODE_PLAN,
    NODE_REPLAN,
    NODE_SQL,
    OrchestratorDeps,
    build_deps,
)
from .state import (
    MAX_ERROR_STREAK,
    MAX_REPLANS,
    MAX_SQL_TOOL_CALLS,
    MAX_SQL_TURNS,
    MAX_STEP_ATTEMPTS,
    MAX_STEPS,
    MAX_TOTAL_STEPS,
    STATUS_CONTRADICTION,
    STATUS_ERROR,
    STATUS_INSUFFICIENT,
    STATUS_OK,
    STEP_CODE,
    STEP_SQL,
    OrchestratorState,
    PlanStep,
    parse_plan,
    parse_step_verdict,
)

__all__ = [
    "DEFAULT_DEADLINE_S",
    "ENV_DIR",
    "ENV_ENABLED",
    "RunJournal",
    "log_dir",
    "logging_enabled",
    "MAX_ERROR_STREAK",
    "MAX_REPLANS",
    "MAX_SQL_TOOL_CALLS",
    "MAX_SQL_TURNS",
    "MAX_STEP_ATTEMPTS",
    "MAX_STEPS",
    "MAX_TOTAL_STEPS",
    "NODE_ANSWER",
    "NODE_CODE",
    "NODE_PLAN",
    "NODE_REPLAN",
    "NODE_SQL",
    "OrchestratorDeps",
    "OrchestratorResult",
    "OrchestratorState",
    "PlanStep",
    "STATUS_CONTRADICTION",
    "STATUS_ERROR",
    "STATUS_INSUFFICIENT",
    "STATUS_OK",
    "STEP_CODE",
    "STEP_SQL",
    "build_deps",
    "build_graph",
    "parse_plan",
    "parse_step_verdict",
    "render_result",
    "run_orchestrator",
]
