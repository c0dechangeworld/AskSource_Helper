"""产物下载端点（带鉴权）：把沙箱落在共享卷上的文件交给浏览器。

归属校验不依赖 codereact 的进程内会话字典（重启即失效、多 worker 不共享）：
每个 run 目录里的 .session 落盘记录 session_id，这里逐次比对；
再叠加 DB 的会话归属校验，跨用户一律 404。

app 侧只读共享卷，不 import codereact 包 —— 独立部署时主进程不需要沙箱的重依赖。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_app_settings
from app.database import get_db
from app.identity import CurrentUser, get_current_user

router = APIRouter(prefix="/artifacts", tags=["artifacts"])

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_NAME_LEN = 200


def artifact_root() -> Path:
    """共享卷在 app 侧的挂载点；空则回落到 codereact 的默认目录（同机部署）。"""
    raw = get_app_settings().codereact_artifact_dir.strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / "var" / "codereact"


def resolve_artifact(root: Path, session_id: str, run_id: str, name: str) -> Path | None:
    """纯函数：校验 run_id / 文件名 / 会话归属，返回可下载文件；任何不合法返回 None。

    隐藏文件（.run_result.json / .session / matplotlib 缓存）一律拒绝，
    路径穿越与 run 目录外的符号链接也挡在这里。
    """
    if not _RUN_ID_RE.fullmatch(run_id or ""):
        return None
    clean = (name or "").strip().replace("\\", "/")
    if not clean or len(clean) > _MAX_NAME_LEN or clean.startswith("/"):
        return None
    parts = clean.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    run_dir = (root / ("run-" + run_id)).resolve()
    try:
        if (run_dir / ".session").read_text(encoding="utf-8").strip() != session_id:
            return None
        path = (run_dir / clean).resolve()
        if not path.is_relative_to(run_dir) or not path.is_file():
            return None
    except (OSError, ValueError):
        return None
    return path


@router.get("/download")
async def download_artifact(
    session_id: int = Query(...),
    run_id: str = Query(...),
    name: str = Query(...),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """按 run_id + 文件名下载；会话归属与 run 归属双重校验，失败一律 404。"""
    from app.session.service import get_session  # 延迟导入，避免与 session 路由的包初始化互相牵扯

    session = await get_session(db, session_id, current_user.id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    path = resolve_artifact(artifact_root(), str(session_id), run_id, name)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="产物不存在或已过期")
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")
