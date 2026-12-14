"""一级索引：表文档 collection（texttosql_table_docs_v2）。

一表一条，不切块：id = `{db}.{table}`，换 embedding 模型、改渲染措辞都不会改变 id，
delete + upsert 才能精确覆盖。索引正文是 `render_table_summary()` 的精简表描述，
不含字段清单全貌、枚举分布、抽样值、行数与时间范围。
"""

from __future__ import annotations

import logging

from pymilvus import DataType, Function, FunctionType, MilvusClient

from . import index_common as common
from .config import get_embedding_config, get_milvus_config

logger = logging.getLogger(__name__)

ID_MAX_BYTES = 1024
DB_NAME_MAX_BYTES = 255
TABLE_NAME_MAX_BYTES = 512
TABLE_COMMENT_MAX_BYTES = 4096
SUMMARY_TEXT_MAX_BYTES = 4096
RELATED_TABLE_MAX_BYTES = 512
RELATED_TABLES_MAX = 64

_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sales", ("sale", "order", "bill", "quote", "customer", "price", "delivery")),
    ("inventory", ("inventory", "stock", "warehouse", "goods", "product", "sku")),
    ("purchase", ("purchase", "supplier", "buy", "procure")),
    ("finance", ("finance", "account", "payment", "invoice", "cost", "settle", "voucher")),
    ("hr", ("staff", "employee", "salary", "attend", "personnel")),
    ("production", ("produce", "production", "bom", "craft", "workshop")),
)


def infer_domain(table_name: str, comment: str = "") -> str:
    """从表名与注释推断业务域；推断不出返回空串（不臆造）。"""
    haystack = ("%s %s" % (table_name, comment)).lower()
    for domain, keywords in _DOMAIN_KEYWORDS:
        if any(word in haystack for word in keywords):
            return domain
    return ""


def build_documents(database: str, items: list[dict]) -> list[dict]:
    """一表一条待写行（不含向量）；所有字符串按 schema 字节上限截断。"""
    documents: list[dict] = []
    # 库名也按 schema 上限截断：不截断时超长库名会让整批 upsert 被服务端拒绝
    db = common.truncate_utf8(database, DB_NAME_MAX_BYTES)
    for item in items:
        table = common.truncate_utf8(str(item["table_name"]), TABLE_NAME_MAX_BYTES)
        comment = common.truncate_utf8(
            str(item.get("table_comment") or ""), TABLE_COMMENT_MAX_BYTES
        )
        documents.append(
            {
                "id": common.truncate_utf8("%s.%s" % (db, table), ID_MAX_BYTES),
                "db_name": db,
                "table_name": table,
                "table_comment": comment,
                # domain 必须在这里推断；service 的 _table_doc_item 不单独传
                "domain": infer_domain(table, comment),
                "related_tables": [
                    common.truncate_utf8(str(name), RELATED_TABLE_MAX_BYTES)
                    for name in (item.get("related_tables") or [])
                ][:RELATED_TABLES_MAX],
                "summary_text": common.truncate_utf8(
                    str(item.get("summary_text") or ""), SUMMARY_TEXT_MAX_BYTES
                ),
            }
        )
    return documents


def build_schema(dim: int):
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.VARCHAR, is_primary=True, max_length=ID_MAX_BYTES)
    schema.add_field("db_name", DataType.VARCHAR, max_length=DB_NAME_MAX_BYTES)
    schema.add_field("table_name", DataType.VARCHAR, max_length=TABLE_NAME_MAX_BYTES)
    schema.add_field("table_comment", DataType.VARCHAR, max_length=TABLE_COMMENT_MAX_BYTES)
    schema.add_field("domain", DataType.VARCHAR, max_length=64)
    schema.add_field(
        "related_tables",
        DataType.ARRAY,
        element_type=DataType.VARCHAR,
        max_capacity=RELATED_TABLES_MAX,
        max_length=RELATED_TABLE_MAX_BYTES,
    )
    schema.add_field(
        "summary_text",
        DataType.VARCHAR,
        max_length=SUMMARY_TEXT_MAX_BYTES,
        enable_analyzer=True,
        analyzer_params=common.ANALYZER_PARAMS,
    )
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field("sparse_vector", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(
        Function(
            name="bm25",
            function_type=FunctionType.BM25,
            input_field_names=["summary_text"],
            output_field_names=["sparse_vector"],
        )
    )
    return schema


def build_index_params():
    params = MilvusClient.prepare_index_params()
    params.add_index(field_name="dense_vector", index_type="AUTOINDEX", metric_type="COSINE")
    params.add_index(
        field_name="sparse_vector", index_type="SPARSE_INVERTED_INDEX", metric_type="BM25"
    )
    return params


async def sync_tables(database: str, items: list[dict], removed_tables: list[str] | None = None):
    """把这一批表文档写进表级 collection；不修改 DB，指纹由调用方推进。

    顺序：ensure → build → embed → delete → upsert → flush/load。
    embedding 全部成功后才动 Milvus，任一失败整级抛错、旧索引保持不变。
    """
    cfg = get_milvus_config()
    dim = int(get_embedding_config()["dim"])
    collection = cfg["table_collection"]
    client = await common.get_client()
    await common.ensure_collection(
        client,
        collection,
        build_schema(dim),
        build_index_params(),
        dim,
        analyzer_field="summary_text",
    )

    documents = build_documents(database, items)
    vectors = await common.embed_texts([doc["summary_text"] for doc in documents])
    for doc, vector in zip(documents, vectors):
        doc["dense_vector"] = vector

    # 删除时也必须用写入时的截断口径，否则超长库名/表名会删不掉旧文档
    stale = [
        common.truncate_utf8(str(item["table_name"]), TABLE_NAME_MAX_BYTES)
        for item in items
    ] + [
        common.truncate_utf8(str(name), TABLE_NAME_MAX_BYTES)
        for name in (removed_tables or [])
    ]
    if stale:
        await common.delete_tables(
            client,
            collection,
            common.truncate_utf8(database, DB_NAME_MAX_BYTES),
            stale,
        )
    for start in range(0, len(documents), common.UPSERT_BATCH):
        await client.upsert(
            collection_name=collection,
            data=documents[start : start + common.UPSERT_BATCH],
        )
    if documents:
        await client.flush(collection_name=collection)
    try:
        await client.load_collection(collection_name=collection)
    except Exception as exc:  # 已加载时服务端会报错，忽略即可
        logger.debug("load_collection 失败（可能已加载）：%s", exc)

    embed_cfg = get_embedding_config()
    return {
        "collection": collection,
        "tables": len(items),
        "documents": len(documents),
        "removed_tables": len(removed_tables or []),
        # 必须与 embed_texts() 的分支条件一致（api_key AND base_url）：
        # 只配 key 不配 base_url 时实际走本地哈希，只判 api_key 会误报 openai-compatible
        "embedding": (
            "openai-compatible"
            if embed_cfg["api_key"] and embed_cfg["base_url"]
            else "local-hash"
        ),
    }


async def search(query: str, database: str, *, limit: int, query_vector=None) -> list[dict]:
    """一级召回：返回 RRF 融合顺序的候选表，一表一条。"""
    cfg = get_milvus_config()
    collection = cfg["table_collection"]
    client = await common.get_client()
    if not await client.has_collection(collection):
        return []

    hits, strategy = await common.hybrid_then_fallback(
        client,
        collection=collection,
        query=query,
        vectors=query_vector,
        expr='db_name == "%s"'
        % common.quote(common.truncate_utf8(database, DB_NAME_MAX_BYTES)),
        limit=max(1, limit),
        output_fields=[
            "table_name", "table_comment", "related_tables", "domain", "summary_text"
        ],
    )
    if strategy != "hybrid":
        logger.info("表级检索降级到 %s，命中 %d 条", strategy, len(hits))
    return hits
