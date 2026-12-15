#!/usr/bin/env bash
# ============================================================
# AskSource_Helper · 全栈一键启动
#
# 同时拉起：
#   auth           http://127.0.0.1:8001
#   app            http://127.0.0.1:8000
#   frontend       http://127.0.0.1:5173       (Vite dev server)
#
# codereact 沙箱不在这里启动：它走 Docker 部署（backend/codereact/deploy/），
# app 通过 CODEREACT_MCP_URL 连过去；沙箱没起时只是不挂 analyze_data 等工具。
#
# 用法：
#   ./start_all.sh                     # 全栈启动
#   ./start_all.sh --no-frontend       # 只起两个后端
#   ./start_all.sh --services app,auth # 只起指定服务
#   ./start_all.sh --no-reload         # 关闭 uvicorn 热重载
#   RELOAD=0 ./start_all.sh            # 同上
#
# PyCharm 里用同名 Run Configuration「AskSource Full Stack (Run)」，
# 本质也是调这个脚本，所以两边的行为完全一致。
# ============================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

# 优先用后端虚拟环境，避免系统 Python 缺依赖
if [[ -x "backend/.venv/bin/python" ]]; then
  PY="backend/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
else
  printf '\033[31m[ERR]\033[0m 未检测到 Python，请先安装 Python >= 3.10\n' >&2
  exit 1
fi

# LangGraph checkpoint 反序列化严格模式：必须在 langgraph import 前写进进程环境，
# 不能写进 app/.env（pydantic-settings 不会把它注入 os.environ）。
export LANGGRAPH_STRICT_MSGPACK="${LANGGRAPH_STRICT_MSGPACK:-true}"

exec "$PY" scripts/run_stack.py "$@"
