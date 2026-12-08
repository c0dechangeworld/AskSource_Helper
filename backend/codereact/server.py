"""MCP server（stdio）：对模型暴露三个粗粒度工具。

为什么是粗粒度（3 个）而不是把每条 SQL 包成一个工具：
- 细粒度映射等于把 texttosql 搬到另一个进程，只多一次 IPC，零收益；
- 代码执行的价值在于「一次调用里做多步」，工具边界应该按「一类任务」切，
  而不是按「一次查询」切；
- 工具少，模型的工具选择错误率也低。

三个工具的分工：
- describe_dataset  看清有哪些表、字段、样例行（回答前先摸清地形）
- run_analysis      写代码取数 + 计算，返回结论、结构化结果与产物
- get_artifact      按文件名取回产物（xlsx / png / csv）

stdout 是 JSON-RPC 帧，本模块禁止 print；日志一律写 stderr。
三个工具的实现都在 service.py（与传输无关），本文件只负责 MCP 注解与工具说明。
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from . import service

logger = logging.getLogger("codereact")
if not logger.handlers:
    # stdio 传输下 stdout 只能有 JSON-RPC 帧，日志必须走 stderr
    logger.addHandler(logging.StreamHandler(sys.stderr))
    # 不要再冒泡到 root：装了别的 handler 时会重复打印
    logger.propagate = False


def _build_server() -> Any:
    """构造 MCP server，兼容 SDK 1.x 与 2.x。

    mcp 2.x 把 `FastMCP` 改名为 `MCPServer`（`mcp.server.fastmcp` 只剩一个报错桩），
    而 `@server.tool()` 与 `server.run()` 的用法两代一致，所以这里只做类名适配，
    不引 `langchain-mcp-adapters` 那种额外的转换层——少一层就少一处版本坑。
    """
    try:  # mcp >= 2
        from mcp.server.mcpserver import MCPServer

        return MCPServer("codereact")
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP

        return FastMCP("codereact")


mcp = _build_server()


# ---------------------------------------------------------------- 工具


@mcp.tool()
def describe_dataset(table: str = "", keyword: str = "", limit: int = 20) -> str:
    """查看目标库（wms）的表清单，或单张表的字段、行数与样例行。

    当不知道该用哪张表时，先用 keyword 按业务含义检索（如「应收」「出入库」「积分」）；
    拿到表名后再传 table 看字段与样例行，确认字段名和取值格式后再写分析代码。
    传 table 时忽略 keyword 与 limit。
    """
    return service.describe_dataset(table, keyword, limit)


@mcp.tool()
def run_analysis(code: str, timeout_s: int = 30) -> str:
    """在受限沙箱里执行 Python 代码做多步取数与计算，返回输出、结构化结果与产物。

    可用名字（已预先注入命名空间，无需 import）：
    - q(sql, limit=1000)      执行只读 SQL，返回 list[dict]，原值不脱敏
    - df(sql, limit=1000)     同上，直接返回 pandas DataFrame
    - tables(keyword=None)    表清单
    - describe(table)         单表结构（含脱敏样例）
    - emit(key, value)        把结论放进结构化结果（优先用它而不是 print 大段数据）
    - artifact_path(name)     分配一个产物路径，写完文件后会被自动列在【产物】里
    - save_excel(rows, name, sheet="数据", title="")  把表格写成 .xlsx 产物
                              （list[dict] / list[list] / DataFrame 都行，格式与对话侧导出一致）
    - ARTIFACT_DIR            本次运行的产物目录（字符串）

    约束：只有 SELECT / WITH 能通过校验；单次 q() 默认 1000 行、上限 20000 行；
    默认禁止网络与创建子进程；文件只能写进本次产物目录，读不到 .env/私钥这类密钥文件；
    超时会被整组杀掉。单个产物上限 64MB。
    产出 xlsx 请用 openpyxl，图表可用 matplotlib（均已随 codereact 依赖安装）。
    """
    # 只回给模型看的文本；结构化 RunResult 由 service 保留给未来的 HTTP 端点
    return service.run_analysis(code, timeout_s)["rendered"]


@mcp.tool()
def get_artifact(name: str = "", include_history: bool = False) -> str:
    """按文件名取回 run_analysis 产出的文件；不传 name 时列出本次会话的产物。

    文本类文件（csv / json / txt / md）会直接贴出内容预览；
    二进制文件（xlsx / png / pdf）只给绝对路径，交给调用方下载。
    默认只看本次会话创建的产物：目录是共享的，翻历史会看到别的会话的文件；
    明确要找旧文件时才传 include_history=True。
    """
    return service.get_artifact(name, include_history)


def main() -> None:
    """stdio 入口：`codereact-mcp` 或 `python -m codereact.server`"""
    logger.info("codereact MCP server 启动（stdio）")
    mcp.run()


if __name__ == "__main__":
    main()
