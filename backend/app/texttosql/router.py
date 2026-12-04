"""texttosql 路由：把 Table Profile 以 API 形式暴露出来。

- GET /texttosql/tables                 表清单（轻量，给前端做导航）
- GET /texttosql/tables/{table}         单表 Table Profile（结构化 JSON）
- GET /texttosql/tables/{table}/markdown 单表文档（可直接灌向量库）
- GET /texttosql/profile                整库结构化画像
- GET /texttosql/markdown               整库 Markdown 文档
- POST /texttosql/refresh               清缓存并重建（管理员）

读接口登录可读：目标库表结构属于分析用的元数据，不含业务数据原文
（样例值已脱敏），与 /settings/models 的开放级别一致。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse

from app.identity import CurrentUser, get_current_admin, get_current_user

from . import service as texttosql_service
from .render import render_database, render_table
from .schemas import DatabaseProfile, TableProfile

router = APIRouter(prefix="/texttosql", tags=["texttosql"])


@router.get("/tables", summary="目标库表清单（登录可读）")
async def list_tables(
    refresh: bool = Query(False, description="是否强制重新扫描库结构"),
    current_user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    profiles = await texttosql_service.list_table_profiles(refresh=refresh)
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
    summary="单表 Table Profile（登录可读）",
)
async def get_table(
    table: str,
    refresh: bool = Query(False, description="是否强制重新扫描"),
    current_user: CurrentUser = Depends(get_current_user),
) -> TableProfile:
    try:
        return await texttosql_service.get_table_profile(table, refresh=refresh)
    except texttosql_service.TableNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/tables/{table}/markdown",
    response_class=PlainTextResponse,
    summary="单表 Markdown 文档（登录可读）",
)
async def get_table_markdown(
    table: str,
    refresh: bool = Query(False, description="是否强制重新扫描"),
    current_user: CurrentUser = Depends(get_current_user),
) -> str:
    try:
        profile = await texttosql_service.get_table_profile(table, refresh=refresh)
    except texttosql_service.TableNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return render_table(profile)


@router.get(
    "/profile",
    response_model=DatabaseProfile,
    summary="整库 Table Profile（登录可读）",
)
async def get_profile(
    refresh: bool = Query(False, description="是否强制重新扫描"),
    current_user: CurrentUser = Depends(get_current_user),
) -> DatabaseProfile:
    return await texttosql_service.get_database_profile(refresh=refresh)


@router.get(
    "/markdown",
    response_class=PlainTextResponse,
    summary="整库 Markdown 文档（登录可读）",
)
async def get_markdown(
    refresh: bool = Query(False, description="是否强制重新扫描"),
    current_user: CurrentUser = Depends(get_current_user),
) -> str:
    profile = await texttosql_service.get_database_profile(refresh=refresh)
    return render_database(profile)


@router.post("/refresh", summary="清空缓存并重建画像（管理员）")
async def refresh(
    current_user: CurrentUser = Depends(get_current_admin),
) -> dict:
    profile = await texttosql_service.get_database_profile(refresh=True)
    return {
        "database": profile.database,
        "generated_at": profile.generated_at,
        "table_count": profile.table_count,
    }
