"""数据分析代码代理：主 agent 与沙箱之间的「生成 → 执行 → 报错修复」闭环层。

分工（见 docs/wms-codereact-scenarios.md §五「与产品对话链路的关系」）：
- 主 agent（app/chat）只做意图理解、任务下发（analyze_data 工具）、结果解释与追问；
- 本包持有代码生成-报错-修改的完整循环（runner.run_task）与专用系统提示词，
  修错过程不进主对话上下文，只回一个信封（结论/结构化结果/产物/待确认问题）；
- 执行面是 codereact 沙箱（tools.py 的 describe_dataset / run_code），本包不绕过它。

CODE_MODEL_CONTEXT_KEY：主 agent 的图上下文里「本轮代码代理该用哪个模型实例」的键。
由 ModelAgent.astream 写入（跟随本轮思考档位），analyze_data 工具经 ToolRuntime 读出。
CODE_SESSION_CONTEXT_KEY：本轮会话 id，用于产物按会话隔离与下载归属校验。
"""

from __future__ import annotations

from .prompt import CODE_AGENT_SYSTEM_PROMPT, build_brief
from .runner import CodeAgentResult, render_result, run_task

CODE_MODEL_CONTEXT_KEY = "code_model"
CODE_SESSION_CONTEXT_KEY = "code_session_id"


def available() -> bool:
    """执行面是否可用；不可用时不挂载 analyze_data（调了只会白烧一轮 token）。

    remote 探活独立沙箱 HTTP 服务，direct 才检查本机包与只读库配置。
    """
    from app.config import get_app_settings

    settings = get_app_settings()
    if settings.codereact_transport.strip().lower() == "remote":
        from .remote_hooks import health_check

        return health_check(settings)
    try:
        from codereact import dataset  # noqa: F401  依赖 pymysql，缺了就整体不可用
        from codereact.config import get_database_config

        get_database_config()
    except Exception:
        return False
    return True


__all__ = [
    "CODE_AGENT_SYSTEM_PROMPT",
    "CODE_MODEL_CONTEXT_KEY",
    "CODE_SESSION_CONTEXT_KEY",
    "CodeAgentResult",
    "available",
    "build_brief",
    "render_result",
    "run_task",
]
