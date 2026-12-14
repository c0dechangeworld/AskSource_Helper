"""两级召回编排：表结构 → 字段结构 → 合并。

一级只回答「哪些表可能相关」，二级只回答「这些表里哪些字段相关」，
合并后按「表级排名分 0.6 + 字段排名分 0.3 + 非技术字段覆盖度 0.1」重排。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from . import column_index, table_index
from .index_common import embed_texts

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 3
STAGE1_CANDIDATES = 12
STAGE2_TABLE_LIMIT = 6
STAGE2_CANDIDATES_PER_TABLE = 8
STAGE2_MIN_CANDIDATES = 40
# 一级为空时的全局字段兜底候选数。必须明显大于 STAGE2_MIN_CANDIDATES：
# 兜底没有候选表做前置过滤，34 张表 800 个字段里只取 24 条字段，
# 反推出来的表集会严重偏向字段多的大表，长尾表根本进不来。
GLOBAL_FIELD_CANDIDATES = 40
FIELD_PER_TABLE = 5

W_TABLE = 0.6
W_FIELD = 0.3
W_COVERAGE = 0.1
TECHNICAL_FIELD_WEIGHT = 0.7


COVERAGE_FIELDS = 3          # 3 个非技术字段算满覆盖度


@dataclass(slots=True)
class FieldHit:
    table: str
    column: str
    comment: str
    data_type: str
    kind: str
    score: float          # 由 merge_recall 按全局排名分算出，不从 Milvus 读
    text: str

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "FieldHit":
        # Milvus 命中只回 entity（没有 score / distance），分数一律在合并时算
        return cls(
            table=str(row.get("table_name") or ""),
            column=str(row.get("column_name") or ""),
            comment=str(row.get("column_comment") or ""),
            data_type=str(row.get("data_type") or ""),
            # 缺省必须是 unknown 而不是 business：判官失败时字段没有类别，
            # 默认成 business 等于悄悄把未判定的字段当成业务字段
            kind=str(row.get("column_kind") or "unknown"),
            score=0.0,
            text=str(row.get("field_text") or ""),
        )


@dataclass(slots=True)
class TableHit:
    table: str
    comment: str
    summary: str
    table_score: float
    field_score: float
    coverage: float
    fields: list[FieldHit] = field(default_factory=list)
    final_score: float = 0.0
    degraded: bool = False


def _rank_score(rank: int, total: int) -> float:
    """第 rank 名（从 0 开始）的归一化分：1.0 → 1/total。"""
    return 1.0 - rank / float(max(1, total))


def _field_sort_key(hit: FieldHit) -> tuple:
    """业务/关联字段在前，technical 一律沉底，再按权重、字段名。

    只靠乘 0.7 挡不住技术字段：created_at 排第 0 得 0.7，仍高于排第 1 的业务字段 0.5。
    """
    return (1 if hit.kind == "technical" else 0, -hit.score, hit.column)


def merge_recall(
    table_hits: list[dict],
    field_hits: list[dict],
    *,
    limit: int,
    field_per_table: int = FIELD_PER_TABLE,
) -> list[TableHit]:
    """把一级表命中与二级字段命中合成表级结果，纯函数，便于单测。"""
    if not table_hits:
        return []

    total_tables = len(table_hits)
    merged: dict[str, TableHit] = {}
    for rank, row in enumerate(table_hits):
        table = str(row.get("table_name") or "")
        if not table or table in merged:
            continue
        merged[table] = TableHit(
            table=table,
            comment=str(row.get("table_comment") or ""),
            summary=str(row.get("summary_text") or ""),
            table_score=_rank_score(rank, total_tables),
            field_score=0.0,
            coverage=0.0,
        )

    # 先按全局顺序去重（同表同列只算一次），再统一算权重。
    # 用「表内位置」归一化时，每张有命中的表第一名恒为 1.0，
    # field_score 会退化成「有没有命中」的布尔量，字段级精排失效。
    eligible: list[FieldHit] = []
    seen: set[tuple[str, str]] = set()
    for row in field_hits:
        hit = FieldHit.from_row(row)
        key = (hit.table, hit.column)
        if not hit.table or not hit.column or hit.table not in merged or key in seen:
            continue
        seen.add(key)
        eligible.append(hit)

    total_fields = max(1, len(eligible))
    grouped: dict[str, list[FieldHit]] = {}
    for rank, hit in enumerate(eligible):
        hit.score = _rank_score(rank, total_fields)
        if hit.kind == "technical":
            hit.score *= TECHNICAL_FIELD_WEIGHT
        grouped.setdefault(hit.table, []).append(hit)

    for table, hits in grouped.items():
        hits.sort(key=_field_sort_key)
        picked = hits[:field_per_table]
        target = merged[table]
        target.fields = picked
        target.field_score = picked[0].score if picked else 0.0
        # technical 不计入覆盖度：否则 create_time 这类字段能凭空凑满 1.0。
        # unknown（判官没跑过 / 失败）按非技术字段算：不降权、不排除，
        # 保证判官缺席时字段仍可被检索到，而不是被静默当成技术字段沉底
        covered = sum(1 for hit in picked if hit.kind != "technical")
        target.coverage = min(1.0, covered / float(COVERAGE_FIELDS))

    results = list(merged.values())
    for hit in results:
        hit.final_score = (
            W_TABLE * hit.table_score
            + W_FIELD * hit.field_score
            + W_COVERAGE * hit.coverage
        )
    results.sort(key=lambda hit: (-hit.final_score, -hit.table_score, hit.table))
    return results[: max(1, limit)]


def _rescue_by_fields(field_hits: list[dict], limit: int) -> list[TableHit]:
    """一级为空时，用字段命中反推表；只保留第一次出现的顺序。

    反推出的表按「首次出现顺序」参与 _rank_score，顺序等价于全局字段排名，
    所以兜底路径的 table_score 同样有区分度，不是所有表都从 1.0 起。
    """
    table_rows: list[dict] = []
    seen: set[str] = set()
    for row in field_hits:
        table = str(row.get("table_name") or "")
        if table and table not in seen:
            seen.add(table)
            table_rows.append(
                {
                    "table_name": table,
                    "table_comment": row.get("table_comment") or "",
                }
            )
    hits = merge_recall(table_rows, field_hits, limit=limit)
    for hit in hits:
        hit.degraded = True
    return hits


async def search(query: str, database: str, *, limit: int = DEFAULT_LIMIT) -> list[TableHit]:
    query = (query or "").strip()
    if not query:
        return []

    vectors = None
    try:
        vectors = await embed_texts([query])
    except Exception as exc:
        logger.warning("两级召回：embedding 失败，将走 BM25 单路：%s", exc)

    stage1 = await table_index.search(
        query,
        database,
        limit=max(STAGE1_CANDIDATES, limit * 3),
        query_vector=vectors,
    )

    tables = [
        str(row.get("table_name") or "")
        for row in stage1
        if row.get("table_name")
    ]
    tables = tables[: min(STAGE2_TABLE_LIMIT, max(limit * 2, 4))]

    fields: list[dict] = []
    degraded = False
    if tables:
        try:
            fields = await column_index.search(
                query,
                database,
                tables,
                limit=max(STAGE2_MIN_CANDIDATES, len(tables) * STAGE2_CANDIDATES_PER_TABLE),
                query_vector=vectors,
            )
        except Exception as exc:
            degraded = True
            logger.warning("两级召回：字段级检索失败，退化为表级：%s", exc)

    hits = merge_recall(stage1, fields, limit=limit)
    if hits:
        if degraded:
            for hit in hits:
                hit.degraded = True
        return hits

    # 兜底判定用「合并后是否为空」，不是「stage1 是否为空」：
    # stage1 有命中但每行都缺 table_name 时，merge_recall 会返回空列表，
    # 用 not stage1 判定就永远进不到兜底，工具直接报「没有检索到」。
    try:
        global_fields = await column_index.search_global(
            query,
            database,
            limit=max(GLOBAL_FIELD_CANDIDATES, limit * 6),
            query_vector=vectors,
        )
    except Exception as exc:
        # 兜底路径下 stage1 本来就是空的，字段级再失败没有任何结果可退：
        # 这里吞掉异常返回空列表，由工具转成说明文本，不往 ReAct 图外抛
        logger.warning("两级召回：全局字段兜底失败，返回空结果：%s", exc)
        return []
    return _rescue_by_fields(global_fields, limit)
