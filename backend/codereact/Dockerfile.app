# 主后端 + auth 共用的镜像：只装 pyproject.toml 主依赖（不含 pandas/pymysql）。
# 构建上下文必须是 backend/：
#   docker build -f codereact/Dockerfile.app -t asksource-backend ..
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY auth ./auth
COPY alembic ./alembic
COPY codereact/*.py ./codereact/
RUN pip install --no-cache-dir .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
