"""Backend 应用入口（FastAPI）

app 与 auth 是两个独立的微服务：
- auth 服务（backend/auth，默认 8001）负责注册/登录/令牌签发与内省
- app 服务（本模块，默认 8000）负责业务功能，鉴权靠远程调用 auth 的 /auth/introspect

两者共用同一个 MySQL 物理库，但各自持有独立的 engine、Base 与 Alembic 迁移链。
本模块不再挂载 auth 路由：前端需分别访问两个服务，或由网关统一转发。
"""

import asyncio
import contextlib
import logging
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from .agents.router import router as agents_router
from .artifacts import router as artifacts_router
from .chat import ChatManager
from .chat import interrupt_service
from .chat.checkpoint import open_checkpointer
from .chat.router import router as chat_router
from .config import get_app_settings
from .context.router import router as context_router
from .database import AsyncSessionLocal
from .graph.hitl import build_middleware, hitl_enabled
from .session.router import router as session_router
from .settings.router import router as settings_router
from .sqlcodeorchestrator.sql.router import router as texttosql_router
from .workspace.router import router as workspace_router

logger = logging.getLogger(__name__)


async def interrupt_sweeper() -> None:
    """每 60s 扫一次：过期/停滞的审批置 expired，并删掉对应 checkpoint。"""
    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                threads = await interrupt_service.expire(db)
            # 只标记确认删除成功的 thread；删除失败的行保持 thread_deleted_at IS NULL，
            # 下一轮 expire 的第 3 段会再次返回它们重试
            deleted = [tid for tid in threads if await ChatManager.forget_thread(tid)]
            if deleted:
                async with AsyncSessionLocal() as db:
                    await interrupt_service.mark_thread_deleted(db, deleted)
        except Exception:
            logger.exception("审批清扫失败，下一轮继续")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时预热模型池：管理员每接入一个模型就各建一个 ReAct 图。

    缺配置只记日志不抛，不能因为模型没配好就起不来服务（登录、会话都还得用）。
    预热失败或裸 TestClient(app)（不跑 lifespan）都不影响正确性：
    对话路径靠 ChatManager.get() 的懒构建兜底，管理员保存配置靠 ChatManager.reload() 重建。
    HITL 开启时额外打开 checkpointer 并启动过期清扫任务；关闭时与改造前完全一致。
    """
    settings = get_app_settings()
    stack = AsyncExitStack()
    saver = None
    sweeper: asyncio.Task | None = None
    try:
        if hitl_enabled():
            saver = await stack.enter_async_context(open_checkpointer(settings))
            ChatManager.set_runtime(saver, build_middleware())
        try:
            async with AsyncSessionLocal() as db:
                pool = await ChatManager.get(db)
            logger.info("模型池预热完成：%s", pool)
        except Exception as exc:
            logger.warning("模型池预热失败，首次对话时会再试一次：%s: %s", exc.__class__.__name__, exc)
        if hitl_enabled():
            # 只有开启 HITL 才启动清扫；HITL_ENABLED=0 时保持与改造前完全一致
            sweeper = asyncio.create_task(interrupt_sweeper())
        yield
    finally:
        if sweeper is not None:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
        ChatManager.reset()
        await stack.aclose()


# 注意：认证路由不在此挂载。登录/注册/刷新/内省都在 auth 服务（auth.main:app）。
app = FastAPI(title="AskSource Helper API", version="0.1.0", lifespan=lifespan)

# 挂载设置路由（/settings/model-providers）
app.include_router(settings_router)

# 挂载 agent 路由（/agents、/agents/{id}/prompts）
app.include_router(agents_router)

# 挂载上下文段路由（/context/agent-bindings、/context/user-docs）
app.include_router(context_router)

# 挂载会话路由（/sessions、/sessions/{id}/messages）
app.include_router(session_router)

# 挂载对话路由（/chat，SSE 流式）
app.include_router(chat_router)

# 挂载工作区路由（/workspaces，会话分组）
app.include_router(workspace_router)

# 挂载 texttosql 路由（/texttosql，目标库表结构文档与样例数据）
app.include_router(texttosql_router)

# 挂载产物下载路由（/artifacts/download，需登录且按会话归属校验）
app.include_router(artifacts_router)


@app.get("/", tags=["health"])
def health() -> dict[str, str]:
    """健康检查"""
    return {"status": "ok"}


def main() -> None:
    """开发启动：uvicorn app.main:app --reload 亦可"""
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)


if __name__ == "__main__":
    main()
