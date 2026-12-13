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
import logging
import math
import re
from typing import Any

from pymilvus import (
    AnnSearchRequest,
    AsyncMilvusClient,
    RRFRanker,
)

from .config import get_embedding_config, get_milvus_config

logger = logging.getLogger(__name__)

EMBED_BATCH = 64
UPSERT_BATCH = 200
DELETE_BATCH = 64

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


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """OpenAI 路径按 EMBED_BATCH 分批生成稠密向量；本地哈希回退一次性生成。"""
    if not texts:
        return []
    cfg = get_embedding_config()
    dim = int(cfg["dim"])
    vectors: list[list[float]] = []

    if cfg["api_key"] and cfg["base_url"]:
        from langchain_openai import OpenAIEmbeddings

        # 不传 dimensions：硅基流动等 OpenAI 兼容服务对 bge-m3 会直接返回 400。
        # 维度由下面的 len(vector) != dim 校验兜底。
        embeddings = OpenAIEmbeddings(
            model=cfg["model"],
            api_key=cfg["api_key"],
            base_url=cfg["base_url"],
            check_embedding_ctx_length=False,
        )
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            vectors.extend(await embeddings.aembed_documents(batch))
    else:
        logger.warning("未配置 EMBEDDING_API_KEY/BASE_URL，dense_vector 回退本地哈希向量")
        vectors = _local_embed(texts, dim)

    for vector in vectors:
        if len(vector) != dim:
            raise ValueError(
                "embedding 维度不一致：模型返回 %d，配置为 %d" % (len(vector), dim)
            )
    return vectors


async def ensure_collection(
    client: AsyncMilvusClient, collection: str, schema: Any, index_params: Any, dim: int
) -> None:
    """库不存在则建库；collection 不存在则按当前 schema 建，已存在只校验维度。

    维度不一致直接抛 ValueError，不自动 drop、不自动重建：
    换维度必须换 collection 名或显式重建，避免误删已同步数据。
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
                if field.get("name") == "dense_vector":
                    existing = int(field.get("params", {}).get("dim") or 0)
                    if existing and existing != dim:
                        raise ValueError(
                            "Milvus collection %s 的 dense_vector 维度是 %d，"
                            "与当前 EMBEDDING_DIM=%d 不一致；请改回原维度，"
                            "或换个 collection 名重建索引" % (collection, existing, dim)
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
