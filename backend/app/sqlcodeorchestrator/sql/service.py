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
from .config import (
    get_embedding_config,
    get_judge_config,
    get_target_database,
    get_target_url,
)
from .models import TextToSqlJudgeAlert, TextToSqlTableDoc
from .render import column_kind, render_column_doc, render_table, render_table_summary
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


async def _load_kind_cache(db: AsyncSession, database: str) -> dict[str, dict[str, tuple[str, str]]]:
    """读出库里已判定的字段类别：{表名: {字段名: (kind, signature)}}。

    判定结果必须跨刷新复用：模型输出有抖动，每次重判都会改 kind →
    内容哈希变化 → 两级向量反复全量重灌。
    """
    rows = (
        await db.scalars(
            select(TextToSqlTableDoc).where(TextToSqlTableDoc.database_name == database)
        )
    ).all()
    cache: dict[str, dict[str, tuple[str, str]]] = {}
    for row in rows:
        columns = (row.profile_json or {}).get("columns") or []
        bucket = cache.setdefault(row.table_name, {})
        for column in columns:
            name = column.get("name")
            kind = column.get("kind") or ""
            signature = column.get("kind_signature") or ""
            if isinstance(name, str) and name and kind and signature:
                bucket[name] = (kind, signature)
    return cache


def _apply_kind_cache(
    profiles: list[TableProfile], cache: dict[str, dict[str, tuple[str, str]]]
) -> None:
    """把库里的判定结果贴回刚扫出来的画像（按表名 + 字段名）。"""
    for profile in profiles:
        bucket = cache.get(profile.table) or {}
        for column in profile.columns:
            cached = bucket.get(column.name)
            if cached:
                column.kind, column.kind_signature = cached


def _alert_fields(alert: dict[str, Any]) -> dict[str, Any]:
    """通用组件的告警 → 落库/前端用的告警结构（name 改叫 model）。"""
    return {
        "role": alert.get("role", ""),
        "model": alert.get("name", ""),
        "error_type": alert.get("error_type", ""),
        "message": alert.get("message", ""),
        "raw": alert.get("raw", ""),
    }


async def _judge_kinds(
    profiles: list[TableProfile],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """对签名失效的字段重新判定；返回 (统计, 告警列表)。

    不做静默降级：主模型不可用换备用模型，主备都失败或格式错误就产生告警，
    字段保持 unknown，由管理员修配置 / 提示词 / 解析代码后重跑。

    不做重试（SDK 已有 2 次退避重试），但做熔断：同一模型连续失败达到阈值，
    剩余表不再尝试它——网关黑洞时最坏耗时是 阈值 × 超时，而不是 表数 × 2 × 超时。
    """
    from app.failover import CircuitBreaker

    from . import kind_judge

    cfg = get_judge_config()
    breaker = CircuitBreaker(threshold=int(cfg.get("breaker_threshold") or 2))
    stats = {
        "configured": bool(cfg.get("judge_configured")),
        "backup_configured": bool(cfg.get("backup_configured")),
        "breaker_threshold": breaker.threshold,
        "tables_judged": 0,
        "tables_cached": 0,
        "tables_failed": 0,
        "tables_skipped_by_breaker": 0,
        "columns_judged": 0,
        "columns_unknown": 0,
    }
    alerts: list[dict[str, Any]] = []

    for profile in profiles:
        pending = [column for column in profile.columns if kind_judge.needs_judge(column)]
        if not pending:
            stats["tables_cached"] += 1
            continue

        result = await kind_judge.judge_table(
            profile, pending, config=cfg, breaker=breaker
        )
        for attempt in result.alerts:
            # 通用组件回的是 name，落库字段叫 model，这里统一成告警结构
            alerts.append({"table": profile.table, **_alert_fields(attempt)})

        if result.ok:
            stats["tables_judged"] += 1
            stats["columns_judged"] += kind_judge.apply_result(pending, result)
        else:
            stats["tables_failed"] += 1
            if result.skipped:
                stats["tables_skipped_by_breaker"] += 1

    # 熔断告警按角色各一条，不按表刷屏
    for alert in breaker.tripped_alerts(
        {
            "primary": cfg.get("primary", {}).get("model", ""),
            "backup": cfg.get("backup", {}).get("model", ""),
        }
    ):
        alerts.append({"table": "*", **_alert_fields(alert)})

    stats["columns_unknown"] = sum(
        1
        for profile in profiles
        for column in profile.columns
        if (column.kind or "").strip().lower() not in kind_judge.ALLOWED_KINDS
    )
    return stats, alerts


def _kinds_changed(old_columns: list[dict[str, Any]], profile: TableProfile) -> bool:
    """字段类别或判定签名是否与库里不同（决定要不要重写 profile_json）。"""
    old = {
        column.get("name"): (column.get("kind") or "", column.get("kind_signature") or "")
        for column in old_columns
        if isinstance(column.get("name"), str)
    }
    for column in profile.columns:
        if old.get(column.name, ("", "")) != (column.kind or "", column.kind_signature or ""):
            return True
    return False


async def rebuild_profile(db: AsyncSession | None = None) -> dict[str, Any]:
    """扫目标库 → 判定字段类别 → 按结构指纹与内容哈希增量落库 → 两级各自同步 Milvus。

    一次调用完成「重建描述 + 字段判定 + 同步两级向量库」：
    1) 字段类别按签名缓存，只对签名失效的字段调判官；
    2) schema_fingerprint / 摘要文本 / 字段类别任一变化：重写 profile_json 与 markdown；
    3) 表级、字段级各自比对 vector_fingerprint / column_vector_fingerprint，
       各自同步、各自推进指纹，互不阻塞。

    向量同步放在库提交之后：同步失败不会回滚已更新的画像，
    对应级别的指纹保持不变，下次刷新会自动重试这批表。
    """
    from . import column_index, table_index

    database = get_target_database()
    generated_at = _now()
    tables, fingerprints = await _scan_database()
    profiles = {profile.table: profile for profile in tables}

    # 判定必须发生在算内容哈希之前：kind 会进表摘要与字段文档，
    # 判完再算哈希，指纹才与最终写入的文本一致
    if db is not None:
        _apply_kind_cache(tables, await _load_kind_cache(db, database))
    else:
        async with AsyncSessionLocal() as session:
            _apply_kind_cache(tables, await _load_kind_cache(session, database))
    judge_stats, judge_alerts = await _judge_kinds(tables)
    await _save_judge_alerts(db, database, judge_alerts)

    # 内容哈希 = 渲染文本 + 注释 + embedding 签名；模型或维度变了也要重灌向量
    embed_cfg = get_embedding_config()
    embedding_sig = "%s/%s" % (embed_cfg["model"], embed_cfg["dim"])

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
        pending_tables: list[str] = []
        pending_columns: list[str] = []
        table_hashes: dict[str, str] = {}
        column_hashes: dict[str, str] = {}

        for profile in tables:
            fingerprint = fingerprints[profile.table]
            current = existing.get(profile.table)
            table_hash = _table_content_hash(profile, embedding_sig)
            column_hash = _column_content_hash(profile, embedding_sig)

            if current is None:
                session.add(
                    TextToSqlTableDoc(
                        **_profile_to_row(profile, database, generated_at, fingerprint)
                    )
                )
                created += 1
                pending_tables.append(profile.table)
                pending_columns.append(profile.table)
                # 新建表也要记录内容哈希，否则首次同步成功后指纹仍为空，
                # 下次刷新会把它当成「上次失败」再灌一遍
                table_hashes[profile.table] = table_hash
                column_hashes[profile.table] = column_hash
                changed.append({"table": profile.table, "kind": "created", "columns": _empty_diff()})
                continue

            # schema_fingerprint 只看列元数据，relations 变化不在其中；
            # 落库条件必须同时看内容哈希，否则会出现「向量索引已更新、
            # profile_json/markdown 还是旧画像」，resync_vector_index() 再把旧内容灌回去。
            schema_changed = current.schema_fingerprint != fingerprint
            # 画像落库看「表摘要文本」是否有变化，不把 embedding 签名算进来：
            # 换模型只需要重灌向量，不应该重写 profile_json / markdown
            content_changed = (
                render_table_summary(_row_to_profile(current))
                != render_table_summary(profile)
            )
            # 字段类别是独立判据：判官重判后 kind / 签名会变，但表摘要可能恰好不变
            #（technical 字段本来就不进摘要），不单独判就会丢掉新判定结果
            kinds_changed = _kinds_changed(
                (current.profile_json or {}).get("columns") or [], profile
            )
            if schema_changed or content_changed or kinds_changed:
                old_columns = (current.profile_json or {}).get("columns") or []
                diff = (
                    diff_columns(old_columns, [_column_dict(c) for c in profile.columns])
                    if schema_changed
                    else _empty_diff()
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

            # 向量同步：两级各自独立判断
            if current.vector_fingerprint != table_hash:
                pending_tables.append(profile.table)
                table_hashes[profile.table] = table_hash
            if current.column_vector_fingerprint != column_hash:
                pending_columns.append(profile.table)
                column_hashes[profile.table] = column_hash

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
            "pending_tables": pending_tables,
            "pending_columns": pending_columns,
            "table_hashes": table_hashes,
            "column_hashes": column_hashes,
        }

    if db is not None:
        result = await _write(db)
    else:
        async with AsyncSessionLocal() as session:
            result = await _write(session)

    pending_tables = result.pop("pending_tables", [])
    pending_columns = result.pop("pending_columns", [])
    table_hashes = result.pop("table_hashes", {})
    column_hashes = result.pop("column_hashes", {})
    vector_result: dict[str, Any] = {}
    vector_error = ""

    # 两级各自 try：表级抛错不能让字段级完全不执行（I5）。
    # 否则字段级指纹永远停在旧值。
    try:
        # 表级结果直接铺在 vector 顶层，保持前端 vector.tables / vector.documents 的读法
        vector_result = await table_index.sync_tables(
            database,
            [_table_doc_item(profiles[name]) for name in pending_tables],
            removed_tables=result.get("removed") or [],
        )
        if pending_tables:
            # 只有整批同步成功才推进指纹；抛异常时保持原值，下次自动重试
            await _mark_vector_synced(
                db, database, "vector_fingerprint", table_hashes
            )
    except Exception as exc:
        logger.warning("表级向量同步失败：%s", exc)
        vector_error += "table: %s; " % exc

    try:
        vector_result["column"] = await column_index.sync_columns(
            database,
            # 一列一条的扁平列表。不要再包一层 list：build_documents 会按
            # item["table_name"] 取值，传成 list[list[dict]] 直接 TypeError
            [row for name in pending_columns for row in _column_doc_items(profiles[name])],
            removed_tables=result.get("removed") or [],
        )
        if pending_columns:
            await _mark_vector_synced(
                db, database, "column_vector_fingerprint", column_hashes
            )
    except Exception as exc:
        logger.warning("字段级向量同步失败：%s", exc)
        vector_error += "column: %s; " % exc

    return {
        "database": database,
        "generated_at": _now_text(generated_at),
        "table_count": len(tables),
        **result,
        "vector": vector_result,
        "vector_error": vector_error,
        "judge": judge_stats,
        # 告警必须出现在返回体里：前端与管理员靠它知道「判官没跑成」，
        # 而不是从「字段都还是 unknown」这种间接现象去猜
        "judge_alerts": judge_alerts,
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
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _table_content_hash(profile: TableProfile, embedding_sig: str) -> str:
    """表级内容哈希：精简表描述全文 + 表注释 + embedding 签名。

    渲染函数是哈希的唯一文本来源：不要另写一套「给哈希用」的渲染，
    否则写进索引的文本和计算指纹的文本会漂移。
    """
    return _text_content_hash(
        render_table_summary(profile), profile.comment or "", embedding_sig
    )


def _column_content_hash(profile: TableProfile, embedding_sig: str) -> str:
    """字段级内容哈希：全部字段文档按列名排序拼接 + 表注释 + embedding 签名。

    排序是刻意的：数据库列顺序变化（ALTER TABLE ... AFTER）不应该让
    800 条字段文档全部重灌。
    """
    payload = "\n".join(
        render_column_doc(profile, column)
        for column in sorted(profile.columns, key=lambda item: item.name)
    )
    return _text_content_hash(payload, profile.comment or "", embedding_sig)


def _table_doc_item(profile: TableProfile) -> dict[str, Any]:
    """把 TableProfile 转成 table_index 需要的最小输入。"""
    return {
        "table_name": profile.table,
        "table_comment": profile.comment or "",
        "summary_text": render_table_summary(profile),
        "related_tables": sorted(
            {r.target_table for r in profile.relations if r.target_table}
        ),
    }


def _column_doc_items(profile: TableProfile) -> list[dict[str, Any]]:
    """把 TableProfile 展开成「一列一条」的 column_index 输入。"""
    return [
        {
            "table_name": profile.table,
            "table_comment": profile.comment or "",
            "column_name": column.name,
            "comment": column.comment,
            "data_type": column.data_type,
            "column_kind": column_kind(column),
            "is_primary": column.is_primary,
            "is_foreign": column.is_foreign,
            "field_text": render_column_doc(profile, column),
        }
        for column in profile.columns
    ]


_VECTOR_FIELDS = {"vector_fingerprint", "column_vector_fingerprint"}


async def _mark_vector_synced(
    db: AsyncSession | None,
    database: str,
    field_name: str,
    fingerprints: dict[str, str],
) -> None:
    """批量推进指定级别的内容指纹，表示这批表的该级向量已与当前内容一致。"""
    if field_name not in _VECTOR_FIELDS:
        raise ValueError("未知的向量指纹字段：%s" % field_name)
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
                .values(**{field_name: fingerprint})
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


async def resync_vector_index(db: AsyncSession) -> dict[str, Any]:
    """把库里已有的画像全量重灌两级 Milvus（向量库被清空 / 换 collection 后的兜底）。

    与 rebuild_profile 的区别：不扫目标库、不改画像，只读库重新向量化。
    成功后一并推进两级指纹，否则下次 refresh 又会把它们当成
    「上次同步失败」全量重灌一遍。

    两级必须各自 try/except：表级抛错不能连带字段级不执行，
    否则字段级指纹永远停在旧值。任一级失败都记进 vector_error，
    让前端能看见「部分成功」而不是被一个 502 吞掉。
    """
    from . import column_index, table_index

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

    table_items: list[dict[str, Any]] = []
    column_items: list[dict[str, Any]] = []
    table_hashes: dict[str, str] = {}
    column_hashes: dict[str, str] = {}

    for row in rows:
        profile = _row_to_profile(row)
        # 索引文本必须与 _table_content_hash 同一口径（render_table_summary），
        # 用 row.markdown 会让指纹一直「自认为已同步」
        table_items.append(_table_doc_item(profile))
        column_items.extend(_column_doc_items(profile))
        table_hashes[row.table_name] = _table_content_hash(profile, embedding_sig)
        column_hashes[row.table_name] = _column_content_hash(profile, embedding_sig)

    vector: dict[str, Any] = {}
    vector_error = ""

    try:
        vector = await table_index.sync_tables(database, table_items, removed_tables=[])
        await _mark_vector_synced(db, database, "vector_fingerprint", table_hashes)
    except Exception as exc:
        logger.warning("表级向量全量重灌失败：%s", exc)
        vector_error += "table: %s; " % exc

    try:
        vector["column"] = await column_index.sync_columns(
            database, column_items, removed_tables=[]
        )
        await _mark_vector_synced(db, database, "column_vector_fingerprint", column_hashes)
    except Exception as exc:
        logger.warning("字段级向量全量重灌失败：%s", exc)
        vector_error += "column: %s; " % exc

    return {
        "database": database,
        "table_count": len(table_items),
        "vector": vector,
        "vector_error": vector_error,
    }


# ---------------------------------------------------------------- 判官告警


async def _save_judge_alerts(
    db: AsyncSession | None, database: str, alerts: list[dict[str, Any]]
) -> None:
    """把判官失败告警落库；写失败只记日志，不影响重建本身。"""
    if not alerts:
        return

    async def _apply(session: AsyncSession) -> None:
        for alert in alerts:
            session.add(
                TextToSqlJudgeAlert(
                    database_name=database,
                    table_name=str(alert.get("table") or ""),
                    role=str(alert.get("role") or ""),
                    model=str(alert.get("model") or ""),
                    error_type=str(alert.get("error_type") or ""),
                    message=str(alert.get("message") or "")[:512],
                    raw_response=str(alert.get("raw") or "")[:2000],
                )
            )
        await session.commit()

    try:
        if db is not None:
            await _apply(db)
        else:
            async with AsyncSessionLocal() as session:
                await _apply(session)
    except Exception as exc:
        logger.warning("判官告警落库失败（告警本身仍在返回体里）：%s", exc)


async def list_judge_alerts(db: AsyncSession, limit: int = 50) -> list[dict[str, Any]]:
    """最近的判官告警，按时间倒序；管理员据此修配置 / 提示词 / 解析代码。"""
    database = get_target_database()
    rows = (
        await db.scalars(
            select(TextToSqlJudgeAlert)
            .where(TextToSqlJudgeAlert.database_name == database)
            .order_by(TextToSqlJudgeAlert.id.desc())
            .limit(max(1, min(int(limit), 200)))
        )
    ).all()
    return [
        {
            "id": row.id,
            "table": row.table_name,
            "role": row.role,
            "model": row.model,
            "error_type": row.error_type,
            "message": row.message,
            "raw_response": row.raw_response,
            "created_at": _now_text(row.created_at) if row.created_at else "",
        }
        for row in rows
    ]




