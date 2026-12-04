"""应用入口测试：FastAPI 装配与健康检查（不依赖 MySQL）

拆成两个微服务后，auth 路由不再挂在 app 上：
- app 服务只暴露业务接口，鉴权靠远程内省
- auth 服务（auth.main:app）单独提供 /auth/*
"""

from fastapi.testclient import TestClient

from app.main import app
from auth.main import app as auth_app

client = TestClient(app)


def test_health_endpoint():
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_auth_routes_not_mounted_on_app():
    """auth 是独立服务：app 不应再暴露 /auth/*，否则两套服务边界不清。"""
    paths = set(app.openapi()["paths"].keys())
    assert not any(p.startswith("/auth") for p in paths), (
        "app 服务不应挂载 auth 路由，实际有：%s" % sorted(p for p in paths if p.startswith("/auth"))
    )


def test_auth_service_exposes_auth_routes():
    """登录/注册/内省这些能力都归属 auth 服务。"""
    paths = set(auth_app.openapi()["paths"].keys())
    assert "/auth/register" in paths
    assert "/auth/login" in paths
    assert "/auth/me" in paths
    assert "/auth/password" in paths
    assert "/auth/introspect" in paths


def test_app_business_routes_registered():
    paths = set(app.openapi()["paths"].keys())
    assert "/agents" in paths
    assert "/chat" in paths
    assert "/sessions" in paths
    assert "/workspaces" in paths
    assert "/texttosql/tables" in paths


def test_auth_service_requires_token():
    """auth 服务自身仍是本地校验：未带凭证直接 401。"""
    auth_client = TestClient(auth_app)
    assert auth_client.get("/auth/me").status_code == 401
    assert auth_client.post("/auth/introspect").status_code == 401
