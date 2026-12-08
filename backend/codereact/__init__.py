"""codereact：把「写代码取数并计算」这件事做成独立进程，对模型暴露三个 MCP 工具。

为什么不放在 app 下面、为什么要平级：
- 这里的代码要跑任意 Python，必须能在子进程里被限制（CPU / 内存 / 文件大小 / 网络），
  放进 FastAPI 进程就等于沙箱失效；
- 它依赖 pandas / matplotlib / mcp，而后端主依赖刻意不引这些（pyproject 里单列
  codereact extra）；openpyxl 两边都装但用途不同（后端只为 app/excel_export 落盘）；
- 因此本包**不 import app.*** —— 这句不是风格要求，是隔离要求。需要共享的逻辑
  （只读 SQL 校验、脱敏、连接配置）都在这里各留一份副本，宁可重复也不要反向依赖。

分工：
- config.py   目标库连接（只读 .env / 环境变量，不碰 app.config）
- sqlguard.py 只读 SQL 校验 + LIMIT 兜底 + 标识符转义
- masking.py  列语义脱敏（与 app/texttosql/profiler.py 保持同一套规则）
- dataset.py  同步只读取数（表清单 / 表结构 / 执行查询）
- sandbox.py  子进程执行、超时、输出上限、产物目录
- runner.py   子进程入口（被 sandbox.spawn 拉起，不直接被外部调用）
- service.py  与传输无关的执行契约（rendered 文本 + 结构化 RunResult），MCP / HTTP 共用
- server.py   MCP server（stdio），入口脚本 codereact-mcp
- http_server.py  独立部署时的 HTTP JSON 服务，入口脚本 codereact-http
"""

from __future__ import annotations

__all__ = ["RESULT_FILENAME", "__version__"]

__version__ = "0.1.0"

# 沙箱结果协议：runner 把结果写进产物目录下的这个隐藏文件，sandbox 从那里读。
# 为什么不用 stdout：用户代码可以 sys.stdout = sys.__stdout__ 或 os.write(1, ...)
# 往协议流里写垃圾，一次意外 print 就会打坏整次运行（实测会）。
RESULT_FILENAME = ".run_result.json"
