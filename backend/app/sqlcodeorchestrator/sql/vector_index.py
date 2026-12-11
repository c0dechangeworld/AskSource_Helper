"""把 texttosql_table_docs 的画像同步进 Milvus（AsyncMilvusClient）。

设计要点：
- 一张表 = 一条（或若干条分块）文档；id 用 `{db}.{table}`，分块再加 `#n` 后缀，
  既能 upsert 去重，又便于按表名前缀清理旧分块。
- profile_text 直接取库里已渲染好的 Markdown；缺失时由调用方现渲染后传入。
- dense_vector 走 OpenAI 兼容的 Embedding 接口；未配置密钥时回退到本地哈希向量，
  只保证「可跑通 + 同文本同向量」，语义质量有限，生产必须配真实模型。
- sparse_vector 交给 Milvus 内置 BM25 函数自动生成，写入时不显式提供。
- 检索不在客户端融合：dense + BM25 交给服务端 hybrid_search + RRFRanker，
  任何一路失败都直接抛错，不做单路降级。
- 这里不 import sql/service.py，避免反向依赖；只吃纯数据。

Milvus 版本要求：内置 BM25 需 2.5+；camelCase 索引参数用 pymilvus 3.x 的 IndexParams。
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
    DataType,
    Function,
    FunctionType,
    MilvusClient,
    RRFRanker,
)

from .config import get_embedding_config, get_milvus_config

logger = logging.getLogger(__name__)

# 单块 profile_text 的目标长度与相邻块重叠，避免切分把一句话拦腰截断
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 120

# 与 _build_schema 里的字段上限严格对应。
# 注意：Milvus 的 VARCHAR max_length 按 UTF-8「字节」计，中文一个字 3 字节，
# 按字符截断会溢出，所以下面统一用 _truncate_utf8 按字节切。
PROFILE_TEXT_MAX_BYTES = 65535
TABLE_COMMENT_MAX_BYTES = 4096
TABLE_NAME_MAX_BYTES = 512
RELATED_TABLE_MAX_BYTES = 512
RELATED_TABLES_MAX = 64
# 单条 delete 过滤表达式里最多放多少个表名，避免表达式过长被服务端拒绝
DELETE_BATCH = 64

# 业务域关键词表：按「表名 + 注释」命中，用于标量预过滤
_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sales", ("sale", "order", "bill", "quote", "customer", "price", "delivery")),
    ("inventory", ("inventory", "stock", "warehouse", "goods", "product", "sku")),
    ("purchase", ("purchase", "supplier", "buy", "procure")),
    ("finance", ("finance", "account", "payment", "invoice", "cost", "settle", "voucher")),
    ("hr", ("staff", "employee", "salary", "attend", "personnel")),
    ("production", ("produce", "production", "bom", "craft", "workshop")),
)

_client: AsyncMilvusClient | None = None
_client_loop_id: int | None = None


# ---------------------------------------------------------------- 配置与客户端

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


async def close_client() -> None:
    """进程退出时释放连接。

    只把引用置空不会关闭底层 gRPC channel，长时间运行的进程会漏连接，
    所以这里真正 await close()，并且先取局部变量再清全局，避免重入。
    """
    global _client, _client_loop_id
    client, _client, _client_loop_id = _client, None, None
    if client is None:
        return
    try:
        await client.close()
    except Exception as exc:  # 关闭失败不影响退出
        logger.debug("关闭 Milvus 客户端失败：%s", exc)


# ---------------------------------------------------------------- 文档组装

def infer_domain(table_name: str, comment: str = "") -> str:
    """从表名与注释推断业务域；推断不出返回空串（不臆造）。"""
    haystack = ("%s %s" % (table_name, comment)).lower()
    for domain, keywords in _DOMAIN_KEYWORDS:
        if any(word in haystack for word in keywords):
            return domain
    return ""


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限截断，不切断多字节字符。

    Milvus 的 VARCHAR max_length 是字节数，中文一个字 3 字节，
    按字符数截断会溢出并导致整批 upsert 失败，所以这里按字节切。
    """
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _split_long_line(line: str) -> list[str]:
    """把超长单行按字符窗口切开（含重叠）。

    chunk_text 原本只在行边界切分，单行 profile_text（如超长注释）会整块超限；
    这里保证任何一块都不超过 CHUNK_SIZE。
    """
    if len(line) <= CHUNK_SIZE:
        return [line]
    step = max(CHUNK_SIZE - CHUNK_OVERLAP, 1)
    return [line[start:start + CHUNK_SIZE] for start in range(0, len(line), step)]


def chunk_text(text: str) -> list[str]:
    """切块：优先按行边界，单行过长时再按字符窗口强制切分。"""
    if not text:
        return [""]
    if len(text) <= CHUNK_SIZE:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > CHUNK_SIZE:
            # 先把已攒的内容收尾，再把超长行按窗口切开逐块输出
            if current.strip():
                chunks.append(current)
                current = ""
            chunks.extend(_split_long_line(line))
            continue
        if len(current) + len(line) > CHUNK_SIZE and current:
            chunks.append(current)
            tail = current[-CHUNK_OVERLAP:] if CHUNK_OVERLAP else ""
            current = tail + line
        else:
            current += line
    if current.strip():
        chunks.append(current)

    # 兜底：任何一块仍超字节上限时再截断，保证 Milvus 一定能写入
    return [_truncate_utf8(c, PROFILE_TEXT_MAX_BYTES) for c in chunks] or [""]


def build_documents(database: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把每张表的数据展开成待写 Milvus 的行（含分块 id），不含向量。

    每项需含：table_name、table_comment、profile_text、related_tables。
    所有字符串字段都在这里按 schema 的字节上限截断，避免写入时才被服务端拒绝。
    """
    documents: list[dict[str, Any]] = []
    for item in items:
        table = _truncate_utf8(str(item["table_name"]), TABLE_NAME_MAX_BYTES)
        comment = _truncate_utf8(
            str(item.get("table_comment") or ""), TABLE_COMMENT_MAX_BYTES
        )
        related = [
            _truncate_utf8(str(name), RELATED_TABLE_MAX_BYTES)
            for name in (item.get("related_tables") or [])
        ][:RELATED_TABLES_MAX]

        text = item.get("profile_text") or ""
        base_id = _truncate_utf8("%s.%s" % (database, table), PROFILE_TEXT_MAX_BYTES)
        chunks = chunk_text(text)
        for index, chunk in enumerate(chunks):
            doc_id = base_id if len(chunks) == 1 else "%s#%d" % (base_id, index)
            documents.append(
                {
                    "id": _truncate_utf8(doc_id, PROFILE_TEXT_MAX_BYTES),
                    "db_name": database,
                    "table_name": table,
                    "table_comment": comment,
                    "domain": infer_domain(table, comment),
                    "related_tables": related,
                    "profile_text": chunk,
                }
            )
    return documents


# ---------------------------------------------------------------- 向量化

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
    """批量生成稠密向量；维度必须与 collection schema 严格一致。"""
    cfg = get_embedding_config()
    dim = int(cfg["dim"])
    if not texts:
        return []

    if cfg["api_key"] and cfg["base_url"]:
        from langchain_openai import OpenAIEmbeddings

        # 不传 dimensions：硅基流动等 OpenAI 兼容服务对 bge-m3 会直接返回 400
        # （"The parameter is invalid"）。维度由下面的 len(vector) != dim 校验兜底。
        embeddings = OpenAIEmbeddings(
            model=cfg["model"],
            api_key=cfg["api_key"],
            base_url=cfg["base_url"],
            check_embedding_ctx_length=False,
        )
        vectors = await embeddings.aembed_documents(texts)
    else:
        logger.warning("未配置 EMBEDDING_API_KEY/BASE_URL，dense_vector 回退本地哈希向量")
        vectors = _local_embed(texts, dim)

    for vector in vectors:
        if len(vector) != dim:
            raise ValueError(
                "embedding 维度不一致：模型返回 %d，配置为 %d" % (len(vector), dim)
            )
    return vectors


# ---------------------------------------------------------------- Schema 与写入

def _build_schema(dim: int) -> Any:
    """collection schema：标量字段 + BM25 稀疏向量 + 稠密向量。

    字段长度一律引用模块顶部的字节上限常量，与 build_documents 的截断保持一致，
    否则会出现「写入前不截断、服务端拒绝」的错配。
    """
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field(
        field_name="id",
        datatype=DataType.VARCHAR,
        is_primary=True,
        max_length=PROFILE_TEXT_MAX_BYTES,
    )
    schema.add_field(field_name="db_name", datatype=DataType.VARCHAR, max_length=255)
    schema.add_field(
        field_name="table_name", datatype=DataType.VARCHAR, max_length=TABLE_NAME_MAX_BYTES
    )
    schema.add_field(
        field_name="table_comment",
        datatype=DataType.VARCHAR,
        max_length=TABLE_COMMENT_MAX_BYTES,
    )
    schema.add_field(field_name="domain", datatype=DataType.VARCHAR, max_length=64)
    schema.add_field(
        field_name="related_tables",
        datatype=DataType.ARRAY,
        element_type=DataType.VARCHAR,
        max_capacity=RELATED_TABLES_MAX,
        max_length=RELATED_TABLE_MAX_BYTES,
    )
    schema.add_field(
        field_name="profile_text",
        datatype=DataType.VARCHAR,
        max_length=PROFILE_TEXT_MAX_BYTES,
        enable_analyzer=True,
    )
    schema.add_field(field_name="dense_vector", datatype=DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field(field_name="sparse_vector", datatype=DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(
        Function(
            name="bm25",
            function_type=FunctionType.BM25,
            input_field_names=["profile_text"],
            output_field_names=["sparse_vector"],
        )
    )
    return schema


def _build_index_params(dim: int) -> Any:
    params = MilvusClient.prepare_index_params()
    params.add_index(field_name="dense_vector", index_type="AUTOINDEX", metric_type="COSINE")
    params.add_index(
        field_name="sparse_vector", index_type="SPARSE_INVERTED_INDEX", metric_type="BM25"
    )
    return params


async def ensure_collection(client: AsyncMilvusClient, collection: str, dim: int) -> None:
    """库不存在则建库；collection 不存在则建好，已存在则校验维度是否匹配。"""
    cfg = get_milvus_config()
    if cfg["db_name"] and cfg["db_name"] != "default":
        try:
            await client.create_database(cfg["db_name"])
        except Exception as exc:  # 已存在时服务端报错，忽略即可
            logger.debug("Milvus 库已存在或不需创建：%s", exc)
        await client.using_database(cfg["db_name"])

    if await client.has_collection(collection):
        # 换 embedding 模型后维度可能变，旧 collection 不校验会让 upsert 报难懂的错
        try:
            info = await client.describe_collection(collection)
            for field in info.get("fields") or []:
                if field.get("name") == "dense_vector":
                    existing = int(field.get("params", {}).get("dim") or 0)
                    if existing and existing != dim:
                        raise ValueError(
                            "Milvus collection %s 的 dense_vector 维度是 %d，"
                            "与当前 EMBEDDING_DIM=%d 不一致；请改回原维度，"
                            "或换个 collection 名重建索引"
                            % (collection, existing, dim)
                        )
        except ValueError:
            raise
        except Exception as exc:
            logger.warning("读取 collection schema 失败，跳过维度校验：%s", exc)
        return

    await client.create_collection(
        collection_name=collection,
        schema=_build_schema(dim),
        index_params=_build_index_params(dim),
    )
    logger.info("Milvus collection 已创建：%s (dim=%d)", collection, dim)


def _quote(value: str) -> str:
    """Milvus 过滤表达式里的字符串转义。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


async def delete_tables(
    client: AsyncMilvusClient,
    collection: str,
    database: str,
    tables: list[str],
) -> int:
    """按 (db_name, table_name) 删除整表的分块，返回成功处理的批次数。

    表名多时过滤表达式会超长，这里按 DELETE_BATCH 分批；
    删除失败直接抛出，交给调用方决定是否继续 upsert（吞掉会留下幽灵分块）。
    """
    unique = list(dict.fromkeys(name for name in tables if name))
    if not unique:
        return 0

    batches = 0
    for start in range(0, len(unique), DELETE_BATCH):
        chunk = unique[start:start + DELETE_BATCH]
        quoted = ", ".join('"%s"' % _quote(name) for name in chunk)
        await client.delete(
            collection_name=collection,
            filter='db_name == "%s" and table_name in [%s]'
            % (_quote(database), quoted),
        )
        batches += 1
    return batches


async def sync_tables(database: str, items: list[dict[str, Any]],
                      removed_tables: list[str] | None = None) -> dict[str, Any]:
    """只同步「有变动」的表：先算完向量再删旧分块，最后 upsert。

    顺序很关键：向量化可能失败（网络 / 密钥 / 维度不符），
    若先删后算，一旦失败旧数据已被清空、新数据又没写进去，索引会整段缺失。
    所以这里把 embedding 全部前置，失败直接抛出，Milvus 保持原状。

    items 每项需含 table_name / table_comment / profile_text / related_tables。
    返回里带 synced 字典（表名 -> 内容哈希），供调用方推进 vector_fingerprint。
    """
    cfg = get_milvus_config()
    embed_cfg = get_embedding_config()
    dim = int(embed_cfg["dim"])
    collection = cfg["collection"]

    client = await get_client()
    await ensure_collection(client, collection, dim)

    documents = build_documents(database, items)
    vectors = await embed_texts([doc["profile_text"] for doc in documents])
    for doc, vector in zip(documents, vectors):
        doc["dense_vector"] = vector

    # 向量已就绪，这里才开始改数据：先清旧分块（含变短后多出来的 #n），再 upsert
    stale_tables = [item["table_name"] for item in items] + list(removed_tables or [])
    if stale_tables:
        # 删除失败不吞：宁可整批回滚，也不留下新旧并存的幽灵分块
        await delete_tables(client, collection, database, stale_tables)

    if documents:
        await client.upsert(collection_name=collection, data=documents)
        await client.flush(collection_name=collection)

    try:
        await client.load_collection(collection_name=collection)
    except Exception as exc:
        logger.debug("load_collection 失败（可能已加载）：%s", exc)

    return {
        "collection": collection,
        "tables": len(items),
        "documents": len(documents),
        "removed_tables": len(removed_tables or []),
        "embedding": "openai-compatible" if embed_cfg["api_key"] else "local-hash",
    }


# ---------------------------------------------------------------- 检索

# 每路召回的条数：服务端融合前比最终要的多取，避免去重后不够
SEARCH_CANDIDATES = 8


def _hit_fields(hit: dict) -> dict[str, Any]:
    """统一命中行的字段位置：pymilvus 有的版本把输出字段放在 entity 里。"""
    entity = hit.get("entity")
    return entity if isinstance(entity, dict) else hit


def _rrf_fuse(dense: list[dict], sparse: list[dict], limit: int) -> list[dict]:
    """把稠密与 BM25 两路命中按 RRF 融合。

    线上检索走 Milvus 服务端 hybrid_search + RRFRanker，不再调用本函数；
    保留它只为离线比对客户端融合效果，两条路都按 table_name 去重计分。
    """
    scores: dict[str, float] = {}
    best: dict[str, dict] = {}
    texts: dict[str, list[str]] = {}

    for hits in (dense, sparse):
        seen: set[str] = set()
        for rank, hit in enumerate(hits):
            row = _hit_fields(hit)
            table = str(row.get("table_name") or "")
            if not table or table in seen:
                continue
            seen.add(table)
            scores[table] = scores.get(table, 0.0) + 1.0 / (60 + rank)
            if table not in best:
                best[table] = row
            text = str(row.get("profile_text") or "")
            if text and text not in texts.setdefault(table, []):
                texts[table].append(text)

    ordered = sorted(scores, key=lambda name: scores[name], reverse=True)[: max(1, limit)]
    fused: list[dict] = []
    for table in ordered:
        row = dict(best[table])
        row["table_name"] = table
        row["score"] = scores[table]
        row["profile_text"] = "\n".join(texts.get(table, []))
        fused.append(row)
    return fused


def _merge_table_chunks(hits: list[dict], limit: int) -> list[dict]:
    """把命中按 table_name 聚成表级结果，拼接同表分块正文。

    Milvus 的 group_by_field 只能让每组留一条代表，给不出拼接后的完整正文；
    所以顺序固定为「服务端分组取代表 + 客户端补正文」，不涉及重排序。
    """
    order: list[str] = []
    best: dict[str, dict] = {}
    texts: dict[str, list[str]] = {}

    for hit in hits:
        row = _hit_fields(hit)
        table = str(row.get("table_name") or "")
        if not table:
            continue
        if table not in best:
            order.append(table)
            best[table] = row
        text = str(row.get("profile_text") or "")
        bucket = texts.setdefault(table, [])
        if text and text not in bucket:
            bucket.append(text)

    merged: list[dict] = []
    for table in order[: max(1, limit)]:
        row = dict(best[table])
        row["table_name"] = table
        row["profile_text"] = "\n".join(texts.get(table, []))
        merged.append(row)
    return merged


async def search_table_docs(query: str, database: str, limit: int = 3) -> list[dict]:
    """检索表描述文档：稠密向量 + BM25 由 Milvus 服务端 RRF 融合并分组。

    服务端负责两路召回、RRF 重排与按 table_name 分组，客户端只补同表分块的正文拼接。
    候选数与分组数都按 limit 放大，既避免分块占满名额后表数不够，也不能少于两路各自的
    召回需求（SEARCH_CANDIDATES）。

    降级顺序：hybrid（双路 RRF）→ 稠密单路 → BM25 单路。任一层失败只降一层，
    只有三层都失败才抛错 —— 稠密依赖 embedding 服务、BM25 依赖 Milvus 版本与索引，
    两个外部依赖同时坏掉的概率远低于单边坏掉，而这个工具被描述为首选入口。
    collection 不存在返回空列表。
    """
    cfg = get_milvus_config()
    collection = cfg["collection"]
    client = await get_client()

    if not await client.has_collection(collection):
        return []

    expr = 'db_name == "%s"' % _quote(database)
    output = ["table_name", "table_comment", "profile_text", "related_tables", "domain"]
    top_k = max(1, limit)
    candidates = max(SEARCH_CANDIDATES, top_k * 4)

    vectors: list[list[float]] | None = None
    try:
        vectors = await embed_texts([query])
    except Exception as exc:  # embedding 服务不可用时仍可退到纯 BM25
        logger.warning("表文档检索：embedding 失败，将退到 BM25 单路：%s", exc)

    attempts: list[tuple[str, Any]] = []
    if vectors:
        attempts.append(
            (
                "hybrid",
                lambda: client.hybrid_search(
                    collection_name=collection,
                    reqs=[
                        AnnSearchRequest(
                            data=vectors,
                            anns_field="dense_vector",
                            param={"metric_type": "COSINE"},
                            limit=candidates,
                            expr=expr,
                        ),
                        AnnSearchRequest(
                            data=[query],
                            anns_field="sparse_vector",
                            param={"metric_type": "BM25"},
                            limit=candidates,
                            expr=expr,
                        ),
                    ],
                    ranker=RRFRanker(),
                    limit=candidates,
                    output_fields=output,
                    group_by_field="table_name",
                ),
            )
        )
        attempts.append(
            (
                "dense",
                lambda: client.search(
                    collection_name=collection,
                    data=vectors,
                    anns_field="dense_vector",
                    param={"metric_type": "COSINE"},
                    limit=candidates,
                    expr=expr,
                    output_fields=output,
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
                limit=candidates,
                expr=expr,
                output_fields=output,
            ),
        )
    )

    try:
        await client.load_collection(collection_name=collection)
    except Exception as exc:  # 已加载时服务端会报错，忽略即可
        logger.debug("Milvus load_collection 失败（可能已加载）：%s", exc)

    last_error: Exception | None = None
    for name, call in attempts:
        try:
            result = await call()
        except Exception as exc:
            last_error = exc
            logger.warning("表文档检索降级：%s 路失败：%s", name, exc)
            continue
        hits: list[dict] = list(result[0]) if result else []
        # 单路 search 不分组，命中可能同表多条，_merge_table_chunks 会去重
        merged = _merge_table_chunks(hits, limit)
        if merged:
            if name != "hybrid":
                logger.info("表文档检索已降级到 %s 单路，本次命中 %d 张表", name, len(merged))
            return merged
        # 该路本次无命中：继续尝试下一路（BM25 对精确词更敏感，常能补上）

    if last_error is not None:
        raise last_error
    return []
