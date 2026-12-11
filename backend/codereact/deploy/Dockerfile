# CodeReAct 沙箱镜像：以 MCP streamable HTTP 对外提供三个工具。
# 构建上下文必须是 backend/（本文件上两级），在 backend/ 下执行：
#   docker build -f codereact/deploy/Dockerfile -t codereact-mcp .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MPLBACKEND=Agg \
    CODEREACT_MCP_TRANSPORT=streamable-http \
    CODEREACT_MCP_HOST=0.0.0.0 \
    CODEREACT_MCP_PORT=8765 \
    CODEREACT_MCP_PATH=/mcp \
    CODEREACT_ARTIFACT_DIR=/var/codereact

# libgomp1: matplotlib 运行时依赖；fonts-noto-cjk: 图表中文不乱码
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 fonts-noto-cjk \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
# 只复制源码，绝不把宿主机 codereact/.env 带进镜像（容器配置只走环境变量）
COPY codereact/*.py ./codereact/

# 主依赖含 mcp；codereact extra 含 pandas/pymysql/openpyxl/matplotlib。
RUN pip install --no-cache-dir ".[codereact]"

RUN mkdir -p /var/codereact && chown -R 10001:10001 /var/codereact
USER 10001:10001
EXPOSE 8765
ENTRYPOINT ["codereact-mcp"]
