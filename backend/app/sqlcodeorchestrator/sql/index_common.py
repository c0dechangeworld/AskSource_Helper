"""两个 collection 共用的 Milvus 基础设施。

表级（texttosql_table_docs_v2）与字段级（texttosql_column_docs_v1）两条链路
结构完全同构：ensure → build → embed → delete → upsert → flush/load。
差异只在 collection 名、schema、文档构造函数与统计字段，所以把客户端、embedding、
UTF-8 截断、建 collection、删除、hybrid 降级抽到这里，两边只留各自 schema。

Milvus 版本要求：内置 BM25 需 2.5+。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from typing import Any

from pymilvus import (
    AnnSearchRequest,
    AsyncMilvusClient,
    RRFRanker,
)

from app.failover import CircuitBreaker, Slot, default_classify, run_failover

from .config import get_embedding_config, get_milvus_config

logger = logging.getLogger(__name__)

EMBED_BATCH = 64
UPSERT_BATCH = 200
DELETE_BATCH = 64

# 两级 BM25 文本字段共用的分词配置，改这里等于同时改两个 collection。
# - jieba + mode=search：长词再拆一层（「订单号」同时出「订单」「单号」「订单号」），召回更宽；
# - hmm=True：词典外的业务词按概率切分，不会碎成单字；
# - removepunct：jieba 把下划线、括号、箭头都留成独立 token（po_order → po/_/order），
#   不去掉会往 BM25 词表里灌一堆无意义符号；
# - lowercase：PO20250001 与 po20250001 落到同一个 token。
# 不要往 dict 里塞自定义词条：实测加入 po_order / bill_no / shop_no 后，
# shop_no 整个消失、po_order_entry 只剩 entry，召回反而变差。
ANALYZER_PARAMS: dict[str, Any] = {
    "tokenizer": {"type": "jieba", "dict": ["_default_"], "mode": "search", "hmm": True},
    "filter": ["removepunct", "lowercase"],
}

_client: AsyncMilvusClient | None = None
_client_loop_id: int | None = None


async def get_client() -> AsyncMilvusClient:
    """进程内复用 AsyncMilvusClient；事件循环变化时重建（TestClient 等场景）。"""
    global _client, _client_loop_id
    loop_id = id(asyncio.get_running_loop())
    if _client is not None and _client_loop_id == loop_id:
        return _client
    if _client is not None:
        try:
            await _client.close()
        except Exception:
            pass
    cfg = get_milvus_config()
    _client = AsyncMilvusClient(uri=cfg["url"], token=cfg["token"], db_name=cfg["db_name"])
    _client_loop_id = loop_id
    return _client


def truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限截断，不切断多字节字符。

    Milvus 的 VARCHAR max_length 是字节数，中文一个字 3 字节，
    按字符数截断会溢出并导致整批 upsert 失败。
    """
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _local_embed(texts: list[str], dim: int) -> list[list[float]]:
    """无 Embedding 密钥时的确定性兜底：按词哈希到固定维度并归一化。

    只保证「同文本同向量、可检索」，不保证语义质量；生产请配真实模型。
    """
    vectors: list[list[float]] = []
    for text in texts:
        vec = [0.0] * dim
        for token in re.findall(r"\w+", text.lower()):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % dim
            vec[index] += 1.0 if digest[4] % 2 == 0 else -1.0
        norm = math.sqrt(sum(value * value for value in vec)) or 1.0
        vectors.append([value / norm for value in vec])
    return vectors


class EmbeddingUnavailable(Exception):
    """主备 embedding 模型都不可用。

    绝不静默回退本地哈希向量：配了真实模型却写进一批哈希向量，
    会让整个 collection 的语义检索失效，而且没人会发现。
    """


def _classify_embedding_error(exc: BaseException) -> tuple[str, str, str]:
    """维度不符是「模型与 collection 契约不一致」，归 format：照样尝试备用模型。"""
    if isinstance(exc, EmbeddingUnavailable):
        return ("unavailable", str(exc), "")
    if isinstance(exc, ValueError):
        return ("format", str(exc), "")
    return default_classify(exc)


def _validate_dim(vectors: list[list[float]], dim: int) -> list[list[float]]:
    for vector in vectors:
        if len(vector) != dim:
            raise ValueError(
                "embedding 维度不一致：模型返回 %d，配置为 %d" % (len(vector), dim)
            )
    return vectors


async def _embed_batch(slot: Slot, batch: list[str], timeout: float) -> list[list[float]]:
    from langchain_openai import OpenAIEmbeddings

    payload = slot.payload or {}
    # 不传 dimensions：硅基流动等 OpenAI 兼容服务对 bge-m3 会直接返回 400。
    # 维度由 _validate_dim 兜底。
    embeddings = OpenAIEmbeddings(
        model=payload.get("model", ""),
        api_key=payload.get("api_key", ""),
        base_url=payload.get("base_url", ""),
        check_embedding_ctx_length=False,
    )
    try:
        return await asyncio.wait_for(
            embeddings.aembed_documents(batch), timeout=timeout
        )
    except asyncio.TimeoutError as exc:
        raise EmbeddingUnavailable("调用超时（%.0fs）" % timeout) from exc
    except Exception as exc:  # 网络 / 鉴权 / 5xx 一律当不可用，交给备用模型
        raise EmbeddingUnavailable("%s: %s" % (exc.__class__.__name__, exc)) from exc


async def embed_texts(
    texts: list[str], *, breaker: CircuitBreaker | None = None
) -> list[list[float]]:
    """按 EMBED_BATCH 分批生成稠密向量：主模型 → 备用模型，主备都失败即抛错。

    主备降级、超时、熔断统一走 app.failover；本函数只负责「怎么调 embedding」
    和「怎么校验维度」。熔断默认每次调用新建（跨批共享），也可由调用方传入
    以跨多次调用复用。
    """
    if not texts:
        return []
    cfg = get_embedding_config()
    dim = int(cfg["dim"])

    primary = cfg.get("primary") or {
        "base_url": cfg.get("base_url", ""),
        "api_key": cfg.get("api_key", ""),
        "model": cfg.get("model", ""),
    }
    if not (primary.get("api_key") and primary.get("base_url")):
        # 只有「一个模型都没配」才回退本地哈希；配了却失败绝不回退
        logger.warning("未配置 EMBEDDING_API_KEY/BASE_URL，dense_vector 回退本地哈希向量")
        return _local_embed(texts, dim)

    slots = [Slot(role="primary", name=primary.get("model", ""), payload=primary)]
    if cfg.get("backup_configured"):
        backup = cfg["backup"]
        slots.append(Slot(role="backup", name=backup.get("model", ""), payload=backup))

    timeout = float(cfg.get("timeout") or 60.0)
    if breaker is None:
        breaker = CircuitBreaker(threshold=int(cfg.get("breaker_threshold") or 2))

    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        batch = texts[start : start + EMBED_BATCH]
        outcome = await run_failover(
            slots,
            lambda slot, batch=batch: _embed_batch(slot, batch, timeout),
            transform=lambda raw, dim=dim: _validate_dim(raw, dim),
            breaker=breaker,
            classify=_classify_embedding_error,
            context="embedding 第 %d 批" % (start // EMBED_BATCH + 1),
        )
        if not outcome.ok:
            raise EmbeddingUnavailable(
                "embedding 主备都失败：%s"
                % "；".join(
                    "%s/%s: %s" % (a.role, a.error_type, a.message)
                    for a in outcome.attempts
                )
            )
        vectors.extend(outcome.value)
    return vectors


def _analyzer_mismatch(existing: Any, expected: dict[str, Any]) -> bool:
    """已存在字段的分词配置是否与当前 ANALYZER_PARAMS 不一致。

    describe_collection 回的 analyzer_params 是 JSON 字符串，解析失败按不一致处理：
    宁可让人重建 collection，也不要在分词器没生效的情况下静默继续。
    """
    if isinstance(existing, str):
        try:
            existing = json.loads(existing)
        except ValueError:
            return True
    if not isinstance(existing, dict):
        return True
    return existing != expected


async def ensure_collection(
    client: AsyncMilvusClient,
    collection: str,
    schema: Any,
    index_params: Any,
    dim: int,
    *,
    analyzer_field: str = "",
) -> None:
    """库不存在则建库；collection 不存在则按当前 schema 建，已存在则校验维度与分词器。

    维度或分词器不一致直接抛 ValueError，不自动 drop、不自动重建：
    换维度 / 换分词器必须换 collection 名或显式重建，避免误删已同步数据。
    analyzer_field 传空串表示不校验分词器（仅维度）。
    """
    cfg = get_milvus_config()
    if cfg["db_name"] and cfg["db_name"] != "default":
        try:
            await client.create_database(cfg["db_name"])
        except Exception as exc:
            logger.debug("Milvus 库已存在或不需创建：%s", exc)
        await client.using_database(cfg["db_name"])

    if await client.has_collection(collection):
        try:
            info = await client.describe_collection(collection)
            for field in info.get("fields") or []:
                params = field.get("params") or {}
                if field.get("name") == "dense_vector":
                    existing = int(params.get("dim") or 0)
                    if existing and existing != dim:
                        raise ValueError(
                            "Milvus collection %s 的 dense_vector 维度是 %d，"
                            "与当前 EMBEDDING_DIM=%d 不一致；请改回原维度，"
                            "或换个 collection 名重建索引" % (collection, existing, dim)
                        )
                if analyzer_field and field.get("name") == analyzer_field:
                    # 分词器建在 schema 上，改不了已存在的 collection：
                    # 不校验就会「代码改了 jieba、线上仍按旧分词器建索引」，且没有任何报错
                    if _analyzer_mismatch(params.get("analyzer_params"), ANALYZER_PARAMS):
                        raise ValueError(
                            "Milvus collection %s 的 %s 分词器与当前 ANALYZER_PARAMS 不一致"
                            "（已存在：%s）；分词器无法在线修改，请换 collection 名或先 drop 该 "
                            "collection 再重建索引" % (collection, analyzer_field, params.get("analyzer_params"))
                        )
        except ValueError:
            raise
        except Exception as exc:
            logger.warning("读取 collection schema 失败，跳过维度校验：%s", exc)
        return

    await client.create_collection(
        collection_name=collection, schema=schema, index_params=index_params
    )
    logger.info("Milvus collection 已创建：%s (dim=%d)", collection, dim)


def quote(value: str) -> str:
    """Milvus 过滤表达式里的字符串转义。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


async def delete_tables(
    client: AsyncMilvusClient, collection: str, database: str, tables: list[str]
) -> int:
    """按 (db_name, table_name) 删除整表文档，返回成功处理的批次数。

    表名多时过滤表达式会超长，按 DELETE_BATCH 分批；
    删除失败直接抛出，交给调用方整级失败（吞掉会留下新旧并存的幽灵行）。
    """
    unique = list(dict.fromkeys(name for name in tables if name))
    if not unique:
        return 0
    batches = 0
    for start in range(0, len(unique), DELETE_BATCH):
        chunk = unique[start : start + DELETE_BATCH]
        quoted = ", ".join('"%s"' % quote(name) for name in chunk)
        await client.delete(
            collection_name=collection,
            filter='db_name == "%s" and table_name in [%s]'
            % (quote(database), quoted),
        )
        batches += 1
    return batches


def hit_fields(hit: dict) -> dict[str, Any]:
    """统一命中行的字段位置：pymilvus 有的版本把输出字段放在 entity 里。"""
    entity = hit.get("entity")
    return entity if isinstance(entity, dict) else hit


async def hybrid_then_fallback(
    client: AsyncMilvusClient,
    *,
    collection: str,
    query: str,
    vectors: list[list[float]] | None,
    expr: str,
    limit: int,
    output_fields: list[str],
) -> tuple[list[dict], str]:
    """hybrid → dense → BM25，返回 (命中, 实际使用的策略)。

    不提供 group_by_field：两级都是「一表一条 / 一列一条」，不需要服务端分组
    （§7.1、§7.2）。留这个参数只会让人以为某处还依赖分组。
    """
    attempts: list[tuple[str, Any]] = []

    if vectors:
        def hybrid():
            kwargs = dict(
                collection_name=collection,
                reqs=[
                    AnnSearchRequest(
                        data=vectors,
                        anns_field="dense_vector",
                        param={"metric_type": "COSINE"},
                        limit=limit,
                        expr=expr,
                    ),
                    AnnSearchRequest(
                        data=[query],
                        anns_field="sparse_vector",
                        param={"metric_type": "BM25"},
                        limit=limit,
                        expr=expr,
                    ),
                ],
                ranker=RRFRanker(),
                limit=limit,
                output_fields=output_fields,
            )
            return client.hybrid_search(**kwargs)

        attempts.append(("hybrid", hybrid))
        attempts.append(
            (
                "dense",
                lambda: client.search(
                    collection_name=collection,
                    data=vectors,
                    anns_field="dense_vector",
                    param={"metric_type": "COSINE"},
                    limit=limit,
                    expr=expr,
                    output_fields=output_fields,
                ),
            )
        )

    attempts.append(
        (
            "bm25",
            lambda: client.search(
                collection_name=collection,
                data=[query],
                anns_field="sparse_vector",
                param={"metric_type": "BM25"},
                limit=limit,
                expr=expr,
                output_fields=output_fields,
            ),
        )
    )

    try:
        await client.load_collection(collection_name=collection)
    except Exception as exc:
        logger.debug("load_collection 失败（可能已加载）：%s", exc)

    last_error: Exception | None = None
    attempted = False
    for name, call in attempts:
        try:
            result = await call()
        except Exception as exc:
            last_error = exc
            logger.warning("%s 检索 %s 路失败：%s", collection, name, exc)
            continue
        attempted = True
        hits = list(result[0]) if result else []
        if hits:
            return [hit_fields(hit) for hit in hits], name
    # 只要有一路成功（哪怕 0 命中），就不是故障；只有全部尝试都异常才抛
    if not attempted and last_error is not None:
        raise last_error
    return [], "empty"
