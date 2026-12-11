"""数据分析代码代理：主 agent 与沙箱之间的「生成 → 执行 → 报错修复」闭环层。

分工（见 docs/wms-codereact-scenarios.md §五「与产品对话链路的关系」）：
- 主 agent（app/chat）只做意图理解、下发 data_orchestrator 工具、结果解释与追问；
  编排器的 code 节点再调用本包（app.sqlcodeorchestrator/nodes.py 的 code_node）；
- 本包持有代码生成-报错-修改的完整循环（runner.run_task）与专用系统提示词，
  修错过程不进主对话上下文，只回一个信封（结论/结构化结果/产物/待确认问题）；
- 执行面是容器里的 codereact MCP server：工具面按服务端 `list_tools` 发现，
  客户端不维护工具 schema；主进程只当 MCP 客户端，也完全不 import codereact 包。
- 渲染/打码规则（rendering.py / masking.py）是 codereact 侧的逐字副本，
  两边由 tests/test_codereact_parity.py 钉死，避免格式与打码口径漂移。

CODE_MODEL_CONTEXT_KEY：主 agent 的图上下文里「本轮编排器/代码代理该用哪个模型实例」的键。
由 ModelAgent.astream 写入（跟随本轮思考档位），data_orchestrator 工具经 ToolRuntime 读出。
CODE_SESSION_CONTEXT_KEY：本轮会话 id，用于产物按会话隔离与下载归属校验。
"""

from __future__ import annotations

from .prompt import build_brief, build_system_prompt
from .runner import CodeAgentResult, render_result, run_task

CODE_MODEL_CONTEXT_KEY = "code_model"
CODE_SESSION_CONTEXT_KEY = "code_session_id"


def available() -> bool:
    """执行面是否可用；编排器据此决定 code 步能否执行（不可用就只剩 SQL 能力）。

    执行面是沙箱容器里的 MCP 端点：握手 + 列工具探活，连不上就不挂。
    探活自身炸掉（缺依赖 / 配置非法）也由 health_check 统一按不可用处理。
    """
    from .mcp_hooks import health_check

    return health_check()


__all__ = [
    "CODE_MODEL_CONTEXT_KEY",
    "CODE_SESSION_CONTEXT_KEY",
    "CodeAgentResult",
    "available",
    "build_brief",
    "build_system_prompt",
    "render_result",
    "run_task",
]
