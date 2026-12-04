"""app 服务的身份解析层（鉴权适配层）

app 服务不持有 JWT 密钥、不直连 users 表：每个请求把 Bearer token 原样转发给
auth 服务的 `POST /auth/introspect`，换取一份用户快照（CurrentUser）。
校验逻辑只存在于 auth 侧，app 侧只做转发 + 短 TTL 缓存。

调用关系：
    get_current_user / get_current_admin（FastAPI 依赖）
        -> introspect_token（HTTP 内省，异常映射为 IdentityRejected / IdentityUnavailable）
        -> auth 服务 /auth/introspect
"""

from __future__ import annotations

import time

import httpx
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, ConfigDict

from app.config import get_app_settings


class CurrentUser(BaseModel):
    """app 侧的用户快照 DTO

    由 auth 服务的 /auth/introspect 返回；app 不持有 users 表，
    因此这里的字段与 auth 的 UserOut 对齐（去掉 created_at 这类 app 用不到的字段）。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str
    nickname: str = ""
    avatar: str = ""
    is_active: bool
    is_admin: bool = False


# app 自身不实现登录：tokenUrl 只是为了让 Swagger 的 Authorize 按钮指向 auth 的登录端点
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


class IdentityRejected(Exception):
    """凭证无效或用户已被禁用（auth 返回 401/403）"""


class IdentityUnavailable(Exception):
    """auth 服务异常或不可用（超时、连接失败、5xx 等）"""


# ---------------- 内省结果缓存 ----------------
# token -> (用户快照, 过期时刻 monotonic)
# 权衡：TTL 越短越安全（禁号 / 降权立即生效），越长 RPC 越少；
# 默认 15 秒——管理操作几乎即时可见，同时把高频接口的鉴权 RPC 摊薄。
# 只缓存成功结果，被拒绝或 auth 不可用都不缓存。
_identity_cache: dict[str, tuple[CurrentUser, float]] = {}


def clear_identity_cache() -> None:
    """清空内省缓存（测试与管理操作使用，例如强制让禁号立即生效）"""
    _identity_cache.clear()


def _cache_get(token: str) -> CurrentUser | None:
    entry = _identity_cache.get(token)
    if entry is None:
        return None
    user, expires_at = entry
    if expires_at <= time.monotonic():
        _identity_cache.pop(token, None)
        return None
    return user


def _cache_put(token: str, user: CurrentUser) -> None:
    settings = get_app_settings()
    now = time.monotonic()
    if len(_identity_cache) >= settings.introspect_cache_max_entries:
        # 先清过期项；仍超限就整体清空，实现简单且不会无限增长
        for key in [k for k, (_, exp) in _identity_cache.items() if exp <= now]:
            _identity_cache.pop(key, None)
        if len(_identity_cache) >= settings.introspect_cache_max_entries:
            _identity_cache.clear()
    _identity_cache[token] = (user, now + settings.introspect_cache_ttl_seconds)


async def introspect_token(token: str) -> CurrentUser:
    """把 token 转发给 auth 服务内省，返回用户快照

    - 200：解析为 CurrentUser
    - 401/403：IdentityRejected（token 无效 / 用户被禁用）
    - 其它非 200：IdentityUnavailable（auth 异常）
    - 超时 / 网络错误：IdentityUnavailable
    """
    settings = get_app_settings()
    url = f"{settings.auth_service_url}/auth/introspect"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=settings.introspect_timeout_seconds) as client:
            resp = await client.post(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise IdentityUnavailable("内省请求超时") from exc
    except httpx.HTTPError as exc:
        raise IdentityUnavailable("内省请求失败") from exc

    if resp.status_code == 200:
        return CurrentUser.model_validate(resp.json())
    if resp.status_code in (401, 403):
        raise IdentityRejected("凭证无效或用户已禁用")
    raise IdentityUnavailable(f"auth 服务返回 {resp.status_code}")


async def get_current_user(token: str = Depends(oauth2_scheme)) -> CurrentUser:
    """FastAPI 依赖：解析当前登录用户

    app 不做本地 JWT 校验，一律以 auth 服务的内省结果为准（带短 TTL 缓存）。
    """
    cached = _cache_get(token)
    if cached is not None:
        return cached
    try:
        user = await introspect_token(token)
    except IdentityRejected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效或过期的凭证",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except IdentityUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务暂不可用，请稍后重试",
        )
    _cache_put(token, user)
    return user


async def get_current_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """FastAPI 依赖：要求当前用户是管理员

    同样不做本地校验：是否管理员以 auth 服务内省返回的 is_admin 为准。
    """
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员权限",
        )
    return current_user
