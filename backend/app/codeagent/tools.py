"""代码代理自己的执行工具：describe_dataset / run_code，只挂给子代理的循环。

对模型暴露的 schema 就是这两个 @tool 函数；执行经 hooks（direct 直连 codereact 的
dataset / sandbox，remote 走独立部署的 HTTP 服务）。dataset 依赖 pymysql、sandbox
要起子进程 —— 重依赖都在函数体内按需 import：只装主依赖的环境 import 本模块不炸，
工具由 codeagent.available() 探测后再决定挂不挂。

run_code 的执行事实（RunResult）经 on_run 回调交给 runner 记档：给模型看的是
渲染后的文本，信封里的结构化结果与产物取自原始记录，不依赖模型复述。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

from langchain_core.tools import BaseTool, tool

from codereact.rendering import render_run

__all__ = ["CodeAgentHooks", "build_tools", "default_hooks"]

# 代码代理没有 get_artifact 工具：产物经信封交给上级代理转达
_ARTIFACT_HINT = "产物清单以上面为准；最终回复里请列文件名与内容说明。"


@dataclass
class CodeAgentHooks:
    """代码代理的执行面；测试注入假实现，生产用 default_hooks()。

    render：远端执行面已经渲染好「给模型看的文本」，用它而不是本地 render_run；
    留空（direct / 测试桩）时由 build_tools 本地渲染，保持同一套格式。
    """

    run_code: Callable[[str, int], Any]
    describe_dataset: Callable[[str, str], str]
    render: Callable[[Any], str] | None = None


def default_hooks(session_id: str | None = None) -> CodeAgentHooks:
    """按配置选执行面：remote 走独立沙箱 HTTP，direct 直连本机 codereact。

    session_id 一路带到沙箱，用于产物按会话隔离（远端一个进程服务多个用户）。
    """
    from app.config import get_app_settings

    settings = get_app_settings()
    if settings.codereact_transport.strip().lower() == "remote":
        from .remote_hooks import build_remote_hooks

        return build_remote_hooks(session_id or "", settings)

    def _run_code(code: str, timeout_s: int) -> Any:
        from codereact import sandbox

        return sandbox.run_code(code, timeout_s, session_id=session_id)

    def _describe(table: str, keyword: str) -> str:
        from codereact import dataset
        from codereact.rendering import render_table, render_table_list, search_tables

        if table.strip():
            return render_table(dataset.describe_table(table.strip()))
        kw = keyword.strip()
        if not kw:
            return render_table_list(dataset.list_tables(None, limit=20), None)
        rows, note = search_tables(kw, 20)
        if not rows:
            return "没有匹配「%s」的表。换个更贴近表注释的说法再试，或不带 keyword 看全清单。" % kw
        return render_table_list(rows, kw, note)

    return CodeAgentHooks(run_code=_run_code, describe_dataset=_describe)


def build_tools(
    hooks: CodeAgentHooks | None = None,
    on_run: Callable[[Any], None] | None = None,
) -> list[BaseTool]:
    """构造代码代理这一轮循环要用的工具体（每次运行一份，hooks 闭包互不干扰）。"""
    hooks = hooks or default_hooks()

    @tool
    async def describe_dataset(table: str = "", keyword: str = "") -> str:
        """查看目标库的表清单，或单张表的字段、行数与脱敏样例行。

        不知道该用哪张表时先用 keyword 按业务含义检索（如「应收」「出入库」「积分」）；
        拿到表名后传 table 看字段与样例行，确认字段名和取值格式后再写分析代码。
        传 table 时忽略 keyword。
        """
        try:
            return await asyncio.to_thread(hooks.describe_dataset, table, keyword)
        except Exception as exc:  # 工具内绝不抛异常：抛出去会作废整轮闭环
            return "查看数据集失败：%s。请确认目标库是否可达。" % exc

    @tool
    async def run_code(code: str, timeout_s: int = 30) -> str:
        """在受限沙箱里执行一段完整 Python 代码做取数与计算，返回输出、结构化结果与产物。

        可用名字（已预先注入命名空间，无需 import）：
        - q(sql, limit=1000)      执行只读 SQL，返回 list[dict]，原值不脱敏
        - df(sql, limit=1000)     同上，直接返回 pandas DataFrame
        - tables(keyword=None)    表清单
        - describe(table)         单表结构（含脱敏样例）
        - emit(key, value)        把结论放进结构化结果（优先用它而不是 print 大段数据）
        - artifact_path(name)     分配一个产物路径，写完文件后会被自动列在【产物】里
        - ARTIFACT_DIR            本次运行的产物目录（字符串）

        约束：只有 SELECT / WITH 能通过校验；单次 q() 默认 1000 行、上限 20000 行；
        默认禁止网络与创建子进程；文件只能写进本次产物目录；超时会被整组杀掉。
        每次执行都是全新进程，脚本必须自包含；产出 xlsx 请用 openpyxl，图表用 matplotlib。
        """
        try:
            result = await asyncio.to_thread(hooks.run_code, code, int(timeout_s))
        except Exception as exc:  # 工具内绝不抛异常
            return "执行失败：%s" % exc
        if on_run is not None:
            on_run(result)
        if hooks.render is not None:
            return hooks.render(result)
        return render_run(result, artifact_hint=_ARTIFACT_HINT)

    return [describe_dataset, run_code]
