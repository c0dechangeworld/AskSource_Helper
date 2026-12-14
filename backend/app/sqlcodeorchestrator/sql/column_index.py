"""二级索引：字段文档 collection（texttosql_column_docs_v1）。

一列一条，不切块：id = `{db}.{table}.{column}`。索引正文是
`render_column_doc()` 的详细字段描述，自带表上下文，不含样例与枚举计数。
"""

from __future__ import annotations

import logging

from pymilvus import DataType, Function, FunctionType, MilvusClient

from . import index_common as common
from .config import get_embedding_config, get_milvus_config

logger = logging.getLogger(__name__)

# 255 + 1 + 512 + 1 + 256 = 1025，取 2048 留余量。
# 不能写 768：长表名下 id 会被截断，不同列算出同一个主键，upsert 直接互相覆盖。
ID_MAX_BYTES = 2048
DB_NAME_MAX_BYTES = 255
TABLE_NAME_MAX_BYTES = 512
TABLE_COMMENT_MAX_BYTES = 4096
COLUMN_NAME_MAX_BYTES = 256
COLUMN_COMMENT_MAX_BYTES = 2048
DATA_TYPE_MAX_BYTES = 256
FIELD_TEXT_MAX_BYTES = 8192


def build_documents(database: str, items: list[dict]) -> list[dict]:
    """items 是「一列一条」的扁平列表，由 service._column_doc_items() 展开。

    不做 {table_name, columns: [...]} 的嵌套：嵌套时调用方要拼两层，
    很容易传成 list[list[dict]]，在 item["table_name"] 处直接 TypeError。
    """
    documents: list[dict] = []
    db = common.truncate_utf8(database, DB_NAME_MAX_BYTES)
    for item in items:
        table = common.truncate_utf8(str(item["table_name"]), TABLE_NAME_MAX_BYTES)
        table_comment = common.truncate_utf8(
            str(item.get("table_comment") or ""), TABLE_COMMENT_MAX_BYTES
        )
        name = common.truncate_utf8(str(item["column_name"]), COLUMN_NAME_MAX_BYTES)
        documents.append(
            {
                "id": common.truncate_utf8(
                    "%s.%s.%s" % (db, table, name), ID_MAX_BYTES
                ),
                "db_name": db,
                "table_name": table,
                "table_comment": table_comment,
                "column_name": name,
                "column_comment": common.truncate_utf8(
                    str(item.get("comment") or ""), COLUMN_COMMENT_MAX_BYTES
                ),
                "data_type": common.truncate_utf8(
                    str(item.get("data_type") or ""), DATA_TYPE_MAX_BYTES
                ),
                "column_kind": common.truncate_utf8(
                    # 缺省 unknown：判官没跑过 / 失败时不能冒充 business
                    str(item.get("column_kind") or "unknown"), 32
                ),
                "is_primary": bool(item.get("is_primary")),
                "is_foreign": bool(item.get("is_foreign")),
                "field_text": common.truncate_utf8(
                    str(item.get("field_text") or ""), FIELD_TEXT_MAX_BYTES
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
    schema.add_field("column_name", DataType.VARCHAR, max_length=COLUMN_NAME_MAX_BYTES)
    schema.add_field("column_comment", DataType.VARCHAR, max_length=COLUMN_COMMENT_MAX_BYTES)
    schema.add_field("data_type", DataType.VARCHAR, max_length=DATA_TYPE_MAX_BYTES)
    schema.add_field("column_kind", DataType.VARCHAR, max_length=32)
    schema.add_field("is_primary", DataType.BOOL)
    schema.add_field("is_foreign", DataType.BOOL)
    schema.add_field(
        "field_text",
        DataType.VARCHAR,
        max_length=FIELD_TEXT_MAX_BYTES,
        enable_analyzer=True,
        analyzer_params=common.ANALYZER_PARAMS,
    )
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field("sparse_vector", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(
        Function(
            name="bm25",
            function_type=FunctionType.BM25,
            input_field_names=["field_text"],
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


OUTPUT_FIELDS = [
    "table_name", "table_comment", "column_name", "column_comment",
    "data_type", "column_kind", "field_text",
]


async def sync_columns(database: str, items: list[dict], removed_tables: list[str] | None = None):
    """把这一批字段文档写进字段级 collection；不修改 DB，指纹由调用方推进。"""
    cfg = get_milvus_config()
    dim = int(get_embedding_config()["dim"])
    collection = cfg["column_collection"]
    client = await common.get_client()
    await common.ensure_collection(
        client,
        collection,
        build_schema(dim),
        build_index_params(),
        dim,
        analyzer_field="field_text",
    )

    documents = build_documents(database, items)
    vectors = await common.embed_texts([doc["field_text"] for doc in documents])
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
        # items 是字段行，直接 len() 会把「800 个字段」当成「800 张表」
        "tables": len({item["table_name"] for item in items}),
        "documents": len(documents),
        "removed_tables": len(removed_tables or []),
        # 必须与 embed_texts() 的分支条件一致（api_key AND base_url）
        "embedding": (
            "openai-compatible"
            if embed_cfg["api_key"] and embed_cfg["base_url"]
            else "local-hash"
        ),
    }


async def _search(expr: str, query: str, *, limit: int, query_vector=None) -> list[dict]:
    cfg = get_milvus_config()
    collection = cfg["column_collection"]
    client = await common.get_client()
    if not await client.has_collection(collection):
        return []
    hits, strategy = await common.hybrid_then_fallback(
        client,
        collection=collection,
        query=query,
        vectors=query_vector,
        expr=expr,
        limit=max(1, limit),
        output_fields=OUTPUT_FIELDS,
    )
    if strategy != "hybrid":
        logger.info("字段级检索降级到 %s，命中 %d 条", strategy, len(hits))
    return hits


async def search(
    query: str, database: str, tables: list[str], *, limit: int, query_vector=None
) -> list[dict]:
    """二级召回：只在一级候选表集合内检索字段。参数顺序与 table_index.search 一致。"""
    tables = list(dict.fromkeys(name for name in tables if name))
    if not tables:
        return []
    quoted = ", ".join(
        '"%s"' % common.quote(common.truncate_utf8(name, TABLE_NAME_MAX_BYTES))
        for name in tables
    )
    expr = 'db_name == "%s" and table_name in [%s]' % (
        common.quote(common.truncate_utf8(database, DB_NAME_MAX_BYTES)),
        quoted,
    )
    return await _search(expr, query, limit=limit, query_vector=query_vector)


async def search_global(
    query: str, database: str, *, limit: int, query_vector=None
) -> list[dict]:
    """一级为空时的兜底：去掉表名过滤，全局检索字段后反推表。"""
    expr = 'db_name == "%s"' % common.quote(
        common.truncate_utf8(database, DB_NAME_MAX_BYTES)
    )
    return await _search(expr, query, limit=limit, query_vector=query_vector)
