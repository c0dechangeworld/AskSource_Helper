"""texttosql 路由：把 Table Profile 以 API 形式暴露出来。

- GET /texttosql/tables                 表清单（读库，首次为空）
- GET /texttosql/tables/{table}         单表 Table Profile（读库）
- GET /texttosql/tables/{table}/markdown 单表文档（读库）
- GET /texttosql/profile                整库结构化画像（读库）
- GET /texttosql/markdown               整库 Markdown 文档（读库）
- POST /texttosql/refresh               扫目标库并持久化（管理员）
- POST /texttosql/vector-index          不扫库，把已有画像全量重灌向量库（管理员）

读接口登录可读且**只读库**：库里没有数据就返回空，不会触发目标库扫描。
只有管理员点「重建描述」才真正扫库并 upsert 到 texttosql_table_docs。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.identity import CurrentUser, get_current_admin, get_current_user

from . import service as texttosql_service
from .render import render_database
from .schemas import DatabaseProfile, TableProfile

router = APIRouter(prefix="/texttosql", tags=["texttosql"])


@router.get("/tables", summary="目标库表清单（读库，登录可读）")
async def list_tables(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    profiles = await texttosql_service.list_table_profiles(db)
    return [
        {
            "table": p.table,
            "comment": p.comment,
            "row_count": p.row_count,
            "column_count": len(p.columns),
            "relation_count": len(p.relations),
            "time_range": p.time_range,
        }
        for p in profiles
    ]


@router.get(
    "/tables/{table}",
    response_model=TableProfile,
    summary="单表 Table Profile（读库，登录可读）",
)
async def get_table(
    table: str,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> TableProfile:
    try:
        return await texttosql_service.get_table_profile(db, table)
    except texttosql_service.TableNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/tables/{table}/markdown",
    response_class=PlainTextResponse,
    summary="单表 Markdown 文档（读库，登录可读）",
)
async def get_table_markdown(
    table: str,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> str:
    try:
        return await texttosql_service.get_table_markdown(db, table)
    except texttosql_service.TableNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/profile",
    response_model=DatabaseProfile,
    summary="整库 Table Profile（读库，登录可读）",
)
async def get_profile(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> DatabaseProfile:
    return await texttosql_service.get_database_profile(db)


@router.get(
    "/markdown",
    response_class=PlainTextResponse,
    summary="整库 Markdown 文档（读库，登录可读）",
)
async def get_markdown(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> str:
    profile = await texttosql_service.get_database_profile(db)
    return render_database(profile)


@router.post("/refresh", summary="增量重建描述并同步向量库（管理员）")
async def refresh(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_admin),
) -> dict:
    return await texttosql_service.rebuild_profile(db)


@router.post("/vector-index", summary="把已有画像全量重灌向量库（管理员）")
async def rebuild_vector_index(
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_admin),
) -> dict:
    """不扫目标库，只把 texttosql_table_docs 里已有的画像重新写进 Milvus。

    用于「向量库被清空 / 换 collection / 上次同步整批失败」的恢复场景。
    """
    try:
        return await texttosql_service.resync_vector_index(db)
    except texttosql_service.TableNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="向量库同步失败：%s: %s" % (exc.__class__.__name__, exc),
        ) from exc


@router.get("/judge-alerts", summary="字段类别判官的失败告警（管理员）")
async def list_judge_alerts(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_admin),
) -> list[dict]:
    """判官不做静默降级：主备模型都失败或回复格式不合规时在这里留痕。

    error_type=format 说明提示词或解析代码有问题，需要管理员改代码；
    error_type=unavailable 说明模型不可用，需要修配置或等服务恢复。
    """
    return await texttosql_service.list_judge_alerts(db, limit=limit)
