"""texttosql 服务层：连接目标库、生成画像、持久化到主库。

存储模型（自 2026-12 起）：
- 画像不再放进程内内存缓存，而是落在主库 asksource_helper 的 texttosql_table_docs 表。
- 读接口只读库：首次进入（库里没有数据）返回空列表，不触发扫库。
- 只有管理员点「重建描述」（POST /texttosql/refresh）才真正扫目标库，并把结果 upsert 进库。

为什么这样拆：
整库扫描 34 张表要跑上百条 SQL（重叠度校验最贵），不能让任意一次页面打开都触发；
同时内存缓存跨重启即失效、多 worker 各存一份，落库后行为可预期。

目标库（默认 wms）只作为画像数据来源，本表不参与目标库读写。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.database import AsyncSessionLocal

from . import profiler
from .config import get_embedding_config, get_target_database, get_target_url
from .models import TextToSqlTableDoc
from .render import render_table
from .schemas import ColumnProfile, DatabaseProfile, RelationProfile, SampleRow, TableProfile

_engine: AsyncEngine | None = None

logger = logging.getLogger(__name__)


class TableNotFound(LookupError):
    """目标库里没有这张表（或库里还没有该表的文档）"""


def get_engine() -> AsyncEngine:
    """目标库异步引擎（只读扫描用），进程内复用。"""
    global _engine
    if _engine is None:
        _engine = create_async_engine(
            get_target_url(),
            pool_pre_ping=True,
            pool_recycle=3600,
            pool_size=4,
            max_overflow=2,
        )
    return _engine


def _now() -> datetime:
    return datetime.now()


def _now_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _known_fields(model: type) -> set[str]:
    """模型声明的字段名集合（pydantic v2 走 model_fields）。"""
    return set(getattr(model, "model_fields", {}) or {})


def _pick(model: type, payload: Any) -> dict[str, Any]:
    """只保留模型认识的键：旧版本写进 JSON 的字段被删掉后仍能还原，不 500。"""
    if not isinstance(payload, dict):
        return {}
    allowed = _known_fields(model)
    return {key: value for key, value in payload.items() if key in allowed}


def _row_to_profile(row: TextToSqlTableDoc) -> TableProfile:
    """库里的 JSON 还原成 TableProfile；字段缺失按默认值兜底，多出的字段丢弃。

    不做键过滤时，任一次 schema 字段调整都会让历史 profile_json 触发
    pydantic 校验错误，读接口整页 500。
    """
    raw: dict[str, Any] = row.profile_json or {}
    return TableProfile(
        table=row.table_name,
        comment=raw.get("comment", ""),
        summary=raw.get("summary", ""),
        row_count=raw.get("row_count", 0),
        time_range=raw.get("time_range", ""),
        primary_key=list(raw.get("primary_key") or []),
        columns=[ColumnProfile(**_pick(ColumnProfile, c)) for c in (raw.get("columns") or [])],
        relations=[RelationProfile(**_pick(RelationProfile, r)) for r in (raw.get("relations") or [])],
        samples=[SampleRow(**_pick(SampleRow, s)) for s in (raw.get("samples") or [])],
    )


def _profile_to_row(
    profile: TableProfile,
    database: str,
    generated_at: datetime,
    fingerprint: str = "",
) -> dict[str, Any]:
    """TableProfile 落库：结构化 JSON + 渲染好的 Markdown + 结构指纹"""
    payload = json.loads(profile.model_dump_json())
    return {
        "database_name": database,
        "table_name": profile.table,
        "profile_json": payload,
        "markdown": render_table(profile),
        "schema_fingerprint": fingerprint,
        "generated_at": generated_at,
    }


def _empty_diff() -> dict[str, list[str]]:
    """新建表没有列级明细时用这个空结构，保证前端可以无条件下标访问。"""
    return {
        "added": [],
        "removed": [],
        "type_changed": [],
        "comment_changed": [],
    }


def diff_columns(
    old: list[dict[str, Any]], new: list[dict[str, Any]]
) -> dict[str, Any]:
    """比对两份列定义，返回变更明细（增量同步 Milvus 与提示用）。"""

    def by_name(columns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """按列名建索引；没有名字的行（画像残缺）跳过，免得 None 混进差集。"""
        out: dict[str, dict[str, Any]] = {}
        for column in columns:
            name = column.get("name")
            if isinstance(name, str) and name:
                out[name] = column
        return out

    old_map = by_name(old)
    new_map = by_name(new)
    common = set(old_map) & set(new_map)
    return {
        "added": sorted(set(new_map) - set(old_map)),
        "removed": sorted(set(old_map) - set(new_map)),
        "type_changed": sorted(
            k for k in common if old_map[k].get("data_type") != new_map[k].get("data_type")
        ),
        "comment_changed": sorted(
            k for k in common if old_map[k].get("comment") != new_map[k].get("comment")
        ),
    }


def _column_dict(column: ColumnProfile) -> dict[str, Any]:
    """把 ColumnProfile 压成比对用的小字典（与 profile_json 里的形状一致）。"""
    return {
        "name": column.name,
        "data_type": column.data_type,
        "comment": column.comment,
    }


async def _upsert_rows(
    db: AsyncSession, rows: list[dict[str, Any]], database: str
) -> tuple[int, int]:
    """按 (database_name, table_name) upsert；返回 (新增, 更新)"""
    existing = {
        row.table_name: row
        for row in (
            await db.scalars(
                select(TextToSqlTableDoc).where(TextToSqlTableDoc.database_name == database)
            )
        ).all()
    }

    created = updated = 0
    for data in rows:
        current = existing.get(data["table_name"])
        if current is None:
            db.add(TextToSqlTableDoc(**data))
            created += 1
            continue
        for key, value in data.items():
            setattr(current, key, value)
        updated += 1

    # 目标库里已删除的表：一并清掉，避免列表出现幽灵条目
    stale = set(existing) - {data["table_name"] for data in rows}
    if stale:
        await db.execute(
            delete(TextToSqlTableDoc).where(
                TextToSqlTableDoc.database_name == database,
                TextToSqlTableDoc.table_name.in_(stale),
            )
        )

    await db.commit()
    return created, updated


async def _scan_database() -> tuple[list[TableProfile], dict[str, str]]:
    """真正扫目标库（最贵的一步）；顺带算出每张表的结构指纹。"""
    database = get_target_database()
    async with get_engine().connect() as conn:
        all_columns = await profiler.fetch_all_columns(conn, database)
        tables = await profiler.list_tables(conn, database)
        key_columns = await profiler.fetch_key_columns(conn, database)
        real_fks = await profiler.fetch_foreign_keys(conn, database)

        profiles: list[TableProfile] = []
        fingerprints: dict[str, str] = {}
        for table in tables:
            name = table["name"]
            raw_columns = all_columns.get(name) or []
            fingerprints[name] = profiler.schema_fingerprint(raw_columns)
            profiles.append(
                await profiler.profile_table(
                    conn,
                    database,
                    name,
                    table_comment=table["comment"] or "",
                    key_columns=key_columns,
                    real_fks=real_fks,
                    raw_columns=raw_columns,
                )
            )
    return profiles, fingerprints


async def rebuild_profile(db: AsyncSession | None = None) -> dict[str, Any]:
    """扫目标库 → 按结构指纹增量落库 → 只把变动的表增量同步进 Milvus。

    一次调用完成「重建描述 + 同步向量库」两件事：
    1) 指纹与 schema_fingerprint 相同：表结构没变，跳过画像重写；
    2) 指纹变了：重写 profile_json / markdown，并记入 changed（含增删列明细）；
    3) 还要同步向量的是「画像变了」或「上次向量同步失败（vector_fingerprint 落后）」的表。

    向量同步放在库提交之后：同步失败不会回滚已更新的画像，
    但 vector_fingerprint 保持不变，下次刷新会自动重试这批表。
    """
    from . import vector_index

    database = get_target_database()
    generated_at = _now()
    tables, fingerprints = await _scan_database()
    profiles = {profile.table: profile for profile in tables}

    # 内容哈希 = 渲染文本 + 注释 + embedding 签名；模型或维度变了也要重灌向量
    embed_cfg = get_embedding_config()
    embedding_sig = "%s/%s" % (embed_cfg["model"], embed_cfg["dim"])
    content_hashes = {
        profile.table: _content_hash(profile, embedding_sig) for profile in tables
    }

    async def _write(session: AsyncSession) -> dict[str, Any]:
        existing = {
            row.table_name: row
            for row in (
                await session.scalars(
                    select(TextToSqlTableDoc).where(
                        TextToSqlTableDoc.database_name == database
                    )
                )
            ).all()
        }

        created = updated = unchanged = 0
        changed: list[dict[str, Any]] = []
        pending_vectors: list[str] = []
        synced_hashes: dict[str, str] = {}

        for profile in tables:
            fingerprint = fingerprints[profile.table]
            current = existing.get(profile.table)
            content_hash = content_hashes[profile.table]

            if current is None:
                session.add(
                    TextToSqlTableDoc(
                        **_profile_to_row(profile, database, generated_at, fingerprint)
                    )
                )
                created += 1
                pending_vectors.append(profile.table)
                # 新建表也要记录内容哈希，否则首次同步成功后 vector_fingerprint 仍为空，
                # 下次刷新会把它当成「上次失败」再灌一遍
                synced_hashes[profile.table] = content_hash
                changed.append({"table": profile.table, "kind": "created", "columns": _empty_diff()})
                continue

            if current.schema_fingerprint != fingerprint:
                old_columns = (current.profile_json or {}).get("columns") or []
                diff = diff_columns(
                    old_columns, [_column_dict(c) for c in profile.columns]
                )
                for key, value in _profile_to_row(
                    profile, database, generated_at, fingerprint
                ).items():
                    setattr(current, key, value)
                updated += 1
                changed.append(
                    {"table": profile.table, "kind": "updated", "columns": diff}
                )
            else:
                unchanged += 1

            # 结构没变但内容或 embedding 变了，也要重灌；上次同步失败的同样补上
            if current.vector_fingerprint != content_hash:
                pending_vectors.append(profile.table)
                synced_hashes[profile.table] = content_hash

        stale = set(existing) - {profile.table for profile in tables}
        if stale:
            await session.execute(
                delete(TextToSqlTableDoc).where(
                    TextToSqlTableDoc.database_name == database,
                    TextToSqlTableDoc.table_name.in_(stale),
                )
            )

        await session.commit()
        return {
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "changed": changed,
            "removed": sorted(stale),
            "pending_vectors": pending_vectors,
            "synced_hashes": synced_hashes,
        }

    if db is not None:
        result = await _write(db)
    else:
        async with AsyncSessionLocal() as session:
            result = await _write(session)

    pending = result.pop("pending_vectors", [])
    synced_hashes = result.pop("synced_hashes", {})
    vector_result: dict[str, Any] = {}
    vector_error = ""
    try:
        items = [_vector_item(profiles[name]) for name in pending]
        vector_result = await vector_index.sync_tables(
            database, items, removed_tables=result.get("removed") or []
        )
        if pending:
            # 只有整批同步成功才推进 vector_fingerprint；抛异常时保持原值，下次自动重试
            await _mark_vector_synced(db, database, synced_hashes)
    except Exception as exc:
        logger.warning("Milvus 同步失败，已保留待同步标记：%s", exc)
        vector_error = "%s: %s" % (exc.__class__.__name__, exc)

    return {
        "database": database,
        "generated_at": _now_text(generated_at),
        "table_count": len(tables),
        **result,
        "vector": vector_result,
        "vector_error": vector_error,
    }


def _text_content_hash(text: str, comment: str, embedding_sig: str) -> str:
    """对「实际灌进 Milvus 的文本 + 注释 + embedding 签名」求哈希。"""
    payload = json.dumps(
        {
            "text": text,
            "comment": comment or "",
            "embedding": embedding_sig,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _content_hash(profile: TableProfile, embedding_sig: str) -> str:
    """表在当前 embedding 配置下的内容哈希，用作 vector_fingerprint。

    结构指纹只覆盖列定义；实际灌进 Milvus 的是渲染后的文本（含枚举、样例、
    注释）。脱敏规则或渲染格式一变，结构没变但内容变了，必须重新同步，
    所以这里对「渲染文本 + 表注释 + 模型签名」求哈希。
    """
    return _text_content_hash(render_table(profile), profile.comment or "", embedding_sig)


def _vector_item(profile: TableProfile) -> dict[str, Any]:
    """把 TableProfile 转成 vector_index 需要的最小输入。"""
    return {
        "table_name": profile.table,
        "table_comment": profile.comment or "",
        "profile_text": render_table(profile),
        "related_tables": sorted(
            {r.target_table for r in profile.relations if r.target_table}
        ),
    }


async def _mark_vector_synced(
    db: AsyncSession | None, database: str, fingerprints: dict[str, str]
) -> None:
    """批量推进 vector_fingerprint（内容哈希），表示这些表的向量已与当前内容一致。"""
    if not fingerprints:
        return

    async def _apply(session: AsyncSession) -> None:
        grouped: dict[str, list[str]] = {}
        for table, fingerprint in fingerprints.items():
            grouped.setdefault(fingerprint, []).append(table)
        for fingerprint, tables in grouped.items():
            await session.execute(
                update(TextToSqlTableDoc)
                .where(
                    TextToSqlTableDoc.database_name == database,
                    TextToSqlTableDoc.table_name.in_(tables),
                )
                .values(vector_fingerprint=fingerprint)
            )
        await session.commit()

    if db is not None:
        await _apply(db)
    else:
        async with AsyncSessionLocal() as session:
            await _apply(session)


async def list_table_profiles(db: AsyncSession) -> list[TableProfile]:
    """表清单：只读库，不扫目标库。首次进入库里为空就返回空列表。"""
    database = get_target_database()
    rows = (
        await db.scalars(
            select(TextToSqlTableDoc)
            .where(TextToSqlTableDoc.database_name == database)
            .order_by(TextToSqlTableDoc.table_name)
        )
    ).all()
    return [_row_to_profile(row) for row in rows]


async def get_table_profile(db: AsyncSession, table: str) -> TableProfile:
    """单表画像：只读库"""
    database = get_target_database()
    row = await db.scalar(
        select(TextToSqlTableDoc).where(
            TextToSqlTableDoc.database_name == database,
            TextToSqlTableDoc.table_name == table,
        )
    )
    if row is None:
        raise TableNotFound("表 %s 还没有生成画像，请先重建描述" % table)
    return _row_to_profile(row)


async def get_table_markdown(db: AsyncSession, table: str) -> str:
    """单表 Markdown：库里已渲染好，直接返回；老数据缺失时现渲染"""
    database = get_target_database()
    row = await db.scalar(
        select(TextToSqlTableDoc).where(
            TextToSqlTableDoc.database_name == database,
            TextToSqlTableDoc.table_name == table,
        )
    )
    if row is None:
        raise TableNotFound("表 %s 还没有生成画像，请先重建描述" % table)
    return row.markdown or render_table(_row_to_profile(row))


async def get_database_profile(db: AsyncSession) -> DatabaseProfile:
    """整库画像：只读库。generated_at 取库里最新的那条，库里没有则为空串。"""
    tables = await list_table_profiles(db)
    database = get_target_database()
    latest = max((row_generated for row_generated in await _generated_times(db)), default=None)
    return DatabaseProfile(
        database=database,
        generated_at=_now_text(latest) if latest else "",
        table_count=len(tables),
        tables=tables,
    )


async def _generated_times(db: AsyncSession) -> list[datetime]:
    database = get_target_database()
    rows = await db.scalars(
        select(TextToSqlTableDoc.generated_at).where(
            TextToSqlTableDoc.database_name == database
        )
    )
    return [value for value in rows.all() if value is not None]


async def build_vector_documents(db: AsyncSession) -> list[dict[str, Any]]:
    """把库里的 texttosql_table_docs 转成待写 Milvus 的条目（全量兜底用）。

    正常路径是 rebuild_profile 内的增量同步；这里只用于
    「画像已在库、Milvus 被清空需要整体补一遍」的场景。
    """
    database = get_target_database()
    rows = (
        await db.scalars(
            select(TextToSqlTableDoc).where(TextToSqlTableDoc.database_name == database)
        )
    ).all()

    items: list[dict[str, Any]] = []
    for row in rows:
        profile = _row_to_profile(row)
        related = sorted({r.target_table for r in profile.relations if r.target_table})
        items.append(
            {
                "table_name": row.table_name,
                "table_comment": profile.comment or "",
                "profile_text": row.markdown or render_table(profile),
                "related_tables": related,
            }
        )
    return items


async def resync_vector_index(db: AsyncSession) -> dict[str, Any]:
    """把库里已有的画像全量重灌 Milvus（向量库被清空 / 换 collection 后的兜底）。

    与 rebuild_profile 的区别：不扫目标库、不改画像，只读库重新向量化。
    成功后一并推进 vector_fingerprint，否则下次 refresh 又会把它们当成
    「上次同步失败」全量重灌一遍。
    """
    from . import vector_index

    database = get_target_database()
    embed_cfg = get_embedding_config()
    embedding_sig = "%s/%s" % (embed_cfg["model"], embed_cfg["dim"])

    rows = (
        await db.scalars(
            select(TextToSqlTableDoc).where(TextToSqlTableDoc.database_name == database)
        )
    ).all()
    if not rows:
        raise TableNotFound("库里还没有任何表画像，请先重建描述")

    items: list[dict[str, Any]] = []
    hashes: dict[str, str] = {}
    for row in rows:
        profile = _row_to_profile(row)
        text = row.markdown or render_table(profile)
        related = sorted({r.target_table for r in profile.relations if r.target_table})
        items.append(
            {
                "table_name": row.table_name,
                "table_comment": profile.comment or "",
                "profile_text": text,
                "related_tables": related,
            }
        )
        hashes[row.table_name] = _text_content_hash(text, profile.comment or "", embedding_sig)

    vector_result = await vector_index.sync_tables(database, items, removed_tables=[])
    await _mark_vector_synced(db, database, hashes)
    return {
        "database": database,
        "table_count": len(items),
        "vector": vector_result,
    }




