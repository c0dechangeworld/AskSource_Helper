# texttosql 召回重构：表级定位 → 字段级定位

> 日期：2026-12-12  
> 状态：待评审  
> 修订：2026-12-12 修正字段得分归一化口径（改为全局排名）、`ID_MAX_BYTES`、technical 字段排序、前端返回体兼容、提示词路径与其余代码骨架问题  
> 范围：`backend/app/sqlcodeorchestrator/sql/` 下 texttosql 表检索链路  
> 关联代码：`vector_index.py`、`service.py`、`render.py`、`tools.py`、`config.py`、`models.py`

---

## 0. 结论

把现在「一张表一份长文档、表字段混在一起检索」改成**两个独立索引、两次召回、一次合并**：

1. **一级召回（表结构）**：索引「精简表描述」，一表一条，不带完整字段清单和样例，先定位候选表。
2. **二级召回（字段结构）**：索引「详细字段描述」，一列一条，只在一级候选表集合内检索，定位具体字段。
3. **合并**：按「表级得分 0.6 + 字段级得分 0.3 + 非技术字段覆盖度 0.1」重排，输出「表 + 命中的字段」给模型。
4. **写入**：表级、字段级各一个内容指纹，独立增量同步；字段文档不切块，表文档也不切块。

一句话公式：

```text
final_score = 0.6 * 表级排名分
            + 0.3 * 最高字段排名分（按全量字段命中列表的位置归一化）
            + 0.1 * 非技术字段覆盖度
```

这样做的直接收益：

- 口语化问题先在「表是干什么的」层面命中，不会被字段名和样例数据带偏；
- 「供应商编码在哪张表」这类字段级问题可以精确落到 `table.column`；
- 索引文本不再包含抽样数据，减少内容哈希抖动，也避免把业务数据发给外部 embedding 服务；
- 两级各自降级、各自重试，一级坏了不影响用字段级兜底，字段级坏了退化成纯表级召回。

---

## 1. 现状与问题

### 1.1 现在的链路

```text
refresh
  └─ profile_table() 生成 TableProfile（全部字段 + 枚举 + 关联 + 脱敏样例）
       └─ render_table() 渲染整表 Markdown（字段清单 + 关联 + 样例）
            └─ build_documents() 按 1200 字切块
                 └─ texttosql_table_docs（单 collection）

search
  └─ search_table_docs()
       ├─ dense + BM25 → Milvus hybrid_search + RRFRanker
       ├─ group_by_field="table_name"（每表只留代表 chunk）
       └─ _merge_table_chunks() 客户端拼接同表 chunk 正文
            └─ 工具截前 800 字返回模型
```

对应代码：

- `backend/app/sqlcodeorchestrator/sql/vector_index.py:169` `build_documents()`：整表 Markdown 切块；
- `backend/app/sqlcodeorchestrator/sql/vector_index.py:514` `search_table_docs()`：服务端 hybrid + 分组；
- `backend/app/sqlcodeorchestrator/sql/vector_index.py:570` `group_by_field="table_name"`；
- `backend/app/sqlcodeorchestrator/sql/tools.py:545` 命中正文只截 800 字；
- `backend/app/sqlcodeorchestrator/sql/render.py:45` `render_table()`：字段、关联、样例全塞一份文档；
- `backend/app/sqlcodeorchestrator/sql/service.py:379` `_content_hash()`：对整份渲染文本求哈希。

### 1.2 具体问题

| 问题 | 现象 | 后果 |
| --- | --- | --- |
| 表级语义被稀释 | 表文档里既有业务描述，又有几十个字段名、枚举和样例 JSON | 问「采购订单」时，向量可能被某张明细表的字段注释吸走 |
| 字段级信号丢失 | 切块后同表只保留一个代表 chunk，其余 chunk 靠客户端拼接，不参与排序 | 命中字段的那一块可能根本没进最终结果 |
| 字段定位靠碰运气 | 字段信息埋在整表文档里，没有独立的 `column` 粒度 | 问「供应商编码在哪个表」只能返回整张表，模型还要自己翻 |
| 样例参与向量化 | `render_table()` 含脱敏样例，样例值每天变化 | 内容哈希漂移，每次刷新都可能重灌整表向量 |
| 数据外发 | 样例值随文档进入 embedding 请求 | 脱敏后的业务数据仍被送到第三方模型服务 |
| 输出被截断 | 工具只取前 800 字，常切在字段列表中间 | 模型看到半张表，容易漏字段或猜字段 |
| 单一指纹 | `vector_fingerprint` 只记录整表同步状态 | 表级或字段级任一侧失败，只能整表重来 |

---

## 2. 目标与非目标

### 2.1 目标

- 一级召回只回答「哪些表可能相关」，文档短、语义集中。
- 二级召回只回答「这些表里哪些字段相关」，字段粒度一条记录。
- 两级结果合并后，输出既保留表级上下文，又给出命中字段。
- 表级、字段级索引可独立增量同步、独立重建、独立降级。
- 现有工具名 `texttosql_search_docs` 不变，模型侧调用方式不变。

### 2.2 非目标

- 不改 `texttosql_query` 的只读校验与执行链路。
- 不改 `texttosql_describe_table` 的完整画像返回；它仍是「看全表」的入口。
- 不引入新的向量数据库；继续用 Milvus 2.5+ 的 hybrid_search + BM25。
- 不做多租户隔离；仍以 `db_name` 作为过滤维度。
- 不在本轮做 LLM 查询改写；先用原始 query 跑通两级召回。

---

## 3. 总体架构

```text
                        用户问题 query
                              │
                              │ embed 一次，两个 collection 复用
                              ▼
        ┌─────────────────────────────────────────┐
        │ 一级：表文档 collection                  │
        │ texttosql_table_docs_v2                 │
        │ 一表一条：summary_text                  │
        │ dense + BM25 → RRF → top N 表           │
        └───────────────────┬─────────────────────┘
                            │ 候选表名集合（默认 6 张）
                            ▼
        ┌─────────────────────────────────────────┐
        │ 二级：字段文档 collection                │
        │ texttosql_column_docs_v1                │
        │ 一列一条：field_text                    │
        │ expr: table_name in (候选表)             │
        │ dense + BM25 → RRF → top M 字段          │
        └───────────────────┬─────────────────────┘
                            │ 字段命中（带 table_name）
                            ▼
        ┌─────────────────────────────────────────┐
        │ 合并与重排                               │
        │ 表级排名分 + 字段排名分 + 覆盖度          │
        │ 去重、截断、预算渲染                      │
        └───────────────────┬─────────────────────┘
                            ▼
              模型看到：表 + 命中字段 + 表注释
```

设计原则：

- **索引文本只放稳定、非敏感内容**：不放抽样值、不放枚举计数、不放行数。
- **一级定范围，二级做精排**：二级默认不引入一级之外的新表；只有一级完全无结果时才做全局字段兜底。
- **两级各自有限降级**：hybrid → dense → BM25，任一层失败只降一层。
- **一表一条、一列一条**：不切块，ID 稳定，upsert 与删除都简单。

---

## 4. 数据模型

### 4.1 一级：表文档 collection

collection 名：`texttosql_table_docs_v2`（可用 `MILVUS_TABLE_COLLECTION` 覆盖）

| 字段 | 类型 | 上限 | 说明 |
| --- | --- | --- | --- |
| `id` | VARCHAR / PK | 1024 B | `{db}.{table}`，一表一条；上限需覆盖 `DB_NAME_MAX_BYTES(255) + 1 + TABLE_NAME_MAX_BYTES(512)` = 768 B，余量给到 1024 |
| `db_name` | VARCHAR | 255 B | 目标库名，检索必带过滤；写入前按 255 B 截断（`DB_NAME_MAX_BYTES`），与 schema 上限一致 |
| `table_name` | VARCHAR | 512 B | 表名 |
| `table_comment` | VARCHAR | 4096 B | 中文表注释 |
| `domain` | VARCHAR | 64 B | 业务域，保留现有 `infer_domain()` 逻辑 |
| `related_tables` | ARRAY<VARCHAR> | 64 × 512 B | 关联表名，供展示与扩展过滤 |
| `summary_text` | VARCHAR | 4096 B | **精简表描述**，开启 analyzer |
| `dense_vector` | FLOAT_VECTOR | dim | embedding 维度与配置一致 |
| `sparse_vector` | SPARSE_FLOAT_VECTOR | - | BM25 函数生成 |

BM25 函数：

```python
Function(
    name="bm25",
    function_type=FunctionType.BM25,
    input_field_names=["summary_text"],
    output_field_names=["sparse_vector"],
)
```

### 4.2 二级：字段文档 collection

collection 名：`texttosql_column_docs_v1`（可用 `MILVUS_COLUMN_COLLECTION` 覆盖）

> 版本号按**各自 collection 的 schema 代际**编号，不跟功能版本对齐：
> 表文档旧 collection 是 `texttosql_table_docs`（等价 v1），新 schema 与旧结构不兼容，所以用 v2；
> 字段文档此前不存在，`v1` 就是它的首版。两个 collection 不要求同号。

| 字段 | 类型 | 上限 | 说明 |
| --- | --- | --- | --- |
| `id` | VARCHAR / PK | 2048 B | `{db}.{table}.{column}`；上限需覆盖 255 + 1 + 512 + 1 + 256 = 1025 B，**不能取 768**：截断主键后不同列会算出同一个 id，upsert 互相覆盖 |
| `db_name` | VARCHAR | 255 B | 目标库名；写入前按 255 B 截断（`DB_NAME_MAX_BYTES`） |
| `table_name` | VARCHAR | 512 B | 所属表 |
| `table_comment` | VARCHAR | 4096 B | 表注释，字段命中时补上下文 |
| `column_name` | VARCHAR | 256 B | 字段名 |
| `column_comment` | VARCHAR | 2048 B | 字段中文注释 |
| `data_type` | VARCHAR | 256 B | 类型，如 `decimal(12,2)` |
| `column_kind` | VARCHAR | 32 B | `business` / `relation` / `technical` |
| `is_primary` | BOOL | - | 是否主键 |
| `is_foreign` | BOOL | - | 是否外键或推断关联字段 |
| `field_text` | VARCHAR | 8192 B | **详细字段描述**，开启 analyzer |
| `dense_vector` | FLOAT_VECTOR | dim | 与表级共用同一 embedding 配置 |
| `sparse_vector` | SPARSE_FLOAT_VECTOR | - | BM25 函数生成 |

`column_kind` 规则（放在 `render.py`，同步与召回共用）：

```python
_TECHNICAL_COLUMNS = frozenset({
    "id", "created_at", "updated_at", "create_time", "update_time",
    "deleted", "is_deleted", "version", "tenant_id",
})

def column_kind(column) -> str:
    if column.is_foreign:
        return "relation"
    if column.name.lower() in _TECHNICAL_COLUMNS:
        return "technical"
    return "business"
```

`technical` 字段仍入库，但在合并时乘 `0.7` 权重，避免 `create_time` 这类字段在每张表上都拿满分。

### 4.3 为什么用两个 collection

| 维度 | 两个 collection（推荐） | 一个 collection + `doc_type` |
| --- | --- | --- |
| schema | 各自只保留需要的字段，无大量空列 | 需要并集字段，表级行带一堆空字段 |
| 召回 | 一级、二级可分别过滤、分别限制条数 | 一次检索混排，字段文档容易淹没表文档 |
| 增量 | 表级、字段级指纹独立推进 | 只能共用一个同步状态 |
| 降级 | 字段索引坏了退化成纯表级 | 同一 collection 一起坏 |
| 运维 | 多一个 collection，但可独立重建 | 少一个 collection，但重建粒度粗 |

代价是查询时多一次 Milvus 往返、多一套 collection 生命周期；以当前 34 张表、约 800 个字段的规模，这个代价可接受。

---

## 5. 文档渲染规范

### 5.1 一级：精简表描述

目标长度 200～600 字，硬上限 1200 字。只回答「这张表是干什么的、主键是什么、有哪些关键字段、和谁关联」。

示例：

```text
表 po_order —— 采购订单主表
主键：id
关键字段：supplier_id(供应商)、status(订单状态 0=草稿 1=已审核)、order_date(下单日期)、order_no(采购订单号)、total_amount(订单总金额)
关联：supplier_id -> supplier.id；warehouse_id -> warehouse.id
```

规则：

- 包含表名、表注释、主键、最多 10 个关键字段、最多 8 条关联。
- 关键字段优先级：关联字段 → 有 `enum_hint` → 注释命中业务词（金额/数量/状态/单号/日期/客户/供应商/仓库等）→ 其余非技术字段；主键单独写在「主键」行，不在关键字段里重复。
- 「业务」行只在 `profile.comment` 非空、且 `profile.summary` 与标题串（`表名 —— 表注释`）不同时输出。当前 `profiler.py:656` 生成的 `summary` 就是该串，所以默认不输出，避免同一句注释在 BM25 里被算两遍。表没有注释时 `profiler.py:656` 生成的是 `表名 —— 未填写表注释`，与标题串不同，但实现里额外要求 `profile.comment` 非空 —— 这是刻意的：把「未填写表注释」这种占位文案灌进索引只会污染 BM25。
- **不放**：完整字段清单、字段类型（关键字段缺注释时才用类型兜底）、枚举分布、抽样值、行数、时间范围。
- 行数与时间范围放在完整 Markdown / `describe_table` 里；它们每天变化，放进索引会导致无意义重灌。

实现位置：`backend/app/sqlcodeorchestrator/sql/render.py`，新增 `render_table_summary(profile)`。

### 5.2 二级：详细字段描述

目标长度 80～300 字，硬上限 800 字。一条记录必须自带表上下文，否则单独命中一个 `status` 无法判断属于哪张表。

示例：

```text
表 po_order（采购订单主表）字段 supplier_id
类型：bigint，非空，索引 MUL
含义：供应商ID，关联供应商主表
枚举：0=草稿 1=已审核
关联：supplier_id -> supplier.id（外键）
```

规则：

- 每条以「表名 + 表注释」开头，再写字段名。
- 写类型、非空、索引、默认值（有则写）、字段注释、`enum_hint`、关联目标。
- **不放**：`enum_values` 的出现次数、`sample_values`、整表其他字段。
- 原因：枚举计数和样例每天变化，会让字段内容哈希抖动；样例即使脱敏也不应发给外部 embedding 服务。

实现位置：`render.py`，新增 `render_column_doc(profile, column)`。

---

## 6. 写入与增量同步

### 6.1 总体数据流与不变量

写入分两段：**画像落库** 和 **向量同步**；向量同步再分表级、字段级两条独立链路。画像库是源，Milvus 是派生索引，任何时刻都允许用画像库重建索引。

```text
目标库扫描
  └─ profiles + schema_fingerprint
       ├─ 内容哈希：table_hash / column_hash
       ├─ 与库里的 vector_fingerprint / column_vector_fingerprint 比对
       ├─ 需要时重写 texttosql_table_docs，并 commit
       ├─ 表级：ensure → build → embed → delete → upsert → flush/load → mark
       └─ 字段级：同上，独立失败、独立推进指纹
```

所有实现必须守住下面 8 条不变量：

| 编号 | 不变量 | 原因 |
| --- | --- | --- |
| I1 | 先 commit 画像，再同步向量 | 向量失败不能回滚已扫描出的画像；指纹保持旧值，下次刷新重试 |
| I2 | embedding 全部成功后才执行 delete | 先删后算一旦 embedding 失败，会留下「旧数据已清、新数据没写」的空洞 |
| I3 | delete 只删本次要重建的表，随后 upsert | 未变动的表不参与删除，避免每次刷新全量重建 |
| I4 | 指纹只在对应级别成功后推进 | 失败后保留旧指纹，下一次 refresh 能准确补上 |
| I5 | 表级失败不阻塞字段级，反之亦然 | 两级是独立 collection、独立生命周期；一级坏掉时另一级仍可服务 |
| I6 | 同一批输入重复执行结果一致 | delete + 按确定性 id upsert 是幂等的，失败重试不会产生重复行 |
| I7 | 写入、删除、检索使用同一套 UTF-8 截断口径 | 否则超长库名/表名会写进去却删不掉、查不到 |
| I8 | 索引文本不含样例值、枚举计数、行数、时间范围 | 这些是数据维度，天天变；放进文档会让内容哈希无意义抖动，也会把业务数据发给外部 embedding 服务 |

### 6.2 单级写入顺序

表级和字段级结构完全同构，只是 collection、schema、文档构造函数和统计字段不同。以表级为例：

| 步骤 | 表级 | 字段级 | 失败后的状态 |
| --- | --- | --- | --- |
| 1. `ensure_collection` | `table_collection` | `column_collection` | 建库/建 collection 可能已发生，但没有写入数据；无指纹推进 |
| 2. `build_documents` | 一表一条，`summary_text` | 一列一条，`field_text` | 纯内存操作，Milvus 不变 |
| 3. `embed_texts` | 对全部 `summary_text` 求向量 | 对全部 `field_text` 求向量 | **旧索引原样保留**；不执行 delete |
| 4. `delete_tables` | 按 `db_name + table_name` 清旧表文档 | 按 `db_name + table_name` 清旧字段文档 | 可能只删掉前几批；不执行 upsert；指纹不推进 |
| 5. `upsert` | 按 `UPSERT_BATCH` 分批写 | 同左 | 可能只写入前几批；指纹不推进 |
| 6. `flush` / `load_collection` | 刷盘并加载；**`flush` 只在 `documents` 非空时执行** | 同左 | 数据可能已写入，只是不可见/未加载；指纹不推进 |
| 7. 返回统计 | `tables` / `documents` / `removed_tables` | 同左 | 调用方据此决定是否推进指纹 |

具体约束：

1. **ensure 只做两件事**：collection 不存在则按当前 schema 建；存在则校验 `dense_vector.dim` 与 `EMBEDDING_DIM` 一致。维度不一致直接抛 `ValueError`，不自动 drop、不自动重建——换维度必须换 collection 名或显式重建，避免误删已同步数据。
2. **文档 id 必须稳定且不含分块后缀**：表级 `{db}.{table}`，字段级 `{db}.{table}.{column}`。表级与字段级都不切块，一表一条、一列一条；换 embedding 模型、改渲染措辞都不会改变 id，delete + upsert 才能精确覆盖。
3. **build 阶段完成全部截断**：`db_name`、`table_name`、`column_name`、注释、文档正文都按 schema 的字节上限截断。截断只在 `build_documents` 里做一次；delete 和 search 的过滤条件必须复用同一组常量，不能拿原始名去删截断后的行。
4. **embedding 必须整批完成再动 Milvus**：任一文本向量化失败，整级同步直接抛错，旧索引保持不变。禁止「边算边删」或「每张表算完就删」。
5. **delete 的范围**：`pending_tables`/`pending_columns` 对应的表 + `removed_tables`。之所以连本次要重建的表也先删，是为了清掉「列被删掉后残留的旧字段行」以及旧版本可能留下的 `#n` 分块；同一张表的旧行不删，upsert 只能覆盖同 id，删掉的列会永远留在索引里。
6. **upsert 前必须已经挂上 `dense_vector`**；`sparse_vector` 由 Milvus 的 BM25 function 从 `summary_text`/`field_text` 自动生成，写入行里不要显式提供。
7. **flush 和 load 分开**：`flush` 保证数据落盘；`load_collection` 让 collection 可检索。加载失败只记 debug（可能已经加载），检索侧 `hybrid_then_fallback` 还会再 load 一次，不能因为 load 失败回滚已写入的数据。`flush` 只在 `documents` 非空时执行：纯删除路径（`pending_*` 为空但 `removed` 非空）没有新行要落盘，Milvus 的 delete 走 delta channel 生效，不需要 flush。**如果上线后实测发现纯删除后检索仍命中旧行，再把 flush 改成无条件**。
8. **指纹推进在 sync 函数之外**：`sync_tables()` / `sync_columns()` 只负责「把这一批文档写进去」，不修改 DB；`rebuild_profile()` / `resync_vector_index()` 在拿到成功返回后才调用 `_mark_vector_synced()`。这样同一个 sync 函数可以被增量刷新和全量重建复用。

> 表级与字段级是两次调用，不是一次事务。表级失败时字段级仍继续，`vector_error` 里记录 `table: …; column: …`；反过来也一样。**不要把两级塞进同一个 `try`** —— `rebuild_profile` 和 `resync_vector_index` 两处都要各自包 try，否则表级抛错会让字段级完全不执行，字段级指纹永远停在旧值。

### 6.3 增量判定

`rebuild_profile()` 先扫目标库，拿到全量 `profiles` 与 `schema_fingerprints`，再和 `texttosql_table_docs` 现有行逐表比对。判定逻辑如下：

```python
for profile in tables:
    fingerprint = fingerprints[profile.table]
    current = existing.get(profile.table)
    table_hash = _table_content_hash(profile, embedding_sig)
    column_hash = _column_content_hash(profile, embedding_sig)

    if current is None:
        # 新表：插入画像，两级都入待同步集合
        pending_tables.append(profile.table)
        pending_columns.append(profile.table)
        table_hashes[profile.table] = table_hash
        column_hashes[profile.table] = column_hash
        continue

    schema_changed = current.schema_fingerprint != fingerprint
    # 画像落库看「表摘要文本」是否有变化，不把 embedding 签名算进来：
    # 换模型只需要重灌向量，不应该重写 profile_json / markdown
    content_changed = (
        render_table_summary(_row_to_profile(current))
        != render_table_summary(profile)
    )

    # 画像落库：结构变了，或渲染内容变了（比如 relations）
    if schema_changed or content_changed:
        rewrite_profile_json_and_markdown()
        updated += 1
    else:
        unchanged += 1

    # 向量同步：各自独立判断
    if current.vector_fingerprint != table_hash:
        pending_tables.append(profile.table)
        table_hashes[profile.table] = table_hash
    if current.column_vector_fingerprint != column_hash:
        pending_columns.append(profile.table)
        column_hashes[profile.table] = column_hash

removed = set(existing) - {profile.table for profile in tables}
```

各变更对「画像落库 / 表级同步 / 字段级同步」的影响：

| 变更 | `schema_fingerprint` | `table_hash` | `column_hash` | 画像落库 | 表级同步 | 字段级同步 |
| --- | --- | --- | --- | --- | --- | --- |
| 新表 | 不适用 | 新算 | 新算 | 插入 | 是 | 是 |
| 删表 | 不适用 | 不适用 | 不适用 | 删除该行 | 删除旧表 | 删除旧字段 |
| 加列 / 删列 | 变 | 可能变（关键字段或关联变化） | 变 | 是 | 视 `table_hash` | 是 |
| 列类型/注释/可空/默认/索引/extra | 变 | 可能变（被选入关键字段时） | 变 | 是 | 视 `table_hash` | 是 |
| 表注释 | **不变** | 变 | 变 | 是（内容哈希触发） | 是 | 是 |
| 外键/推断关联变化（落在 summary 前 8 条内） | **不变** | 变（summary 的关联行） | 变（字段文档的关联行） | 是（内容哈希触发） | 是 | 是 |
| 外键/推断关联变化（落在 summary 前 8 条**之外**） | **不变** | **不变** | 变（字段文档不限条数） | **否** | 否 | 是 |
| 渲染规则改版（影响 summary / 字段文档） | 不变 | 通常变 | 通常变 | 否（仅当 summary 文本变化时重写；markdown 全文的纯渲染改版需单独刷新） | 是 | 是 |
| embedding 模型/维度 | 不变 | 变（签名入哈希） | 变（签名入哈希） | 否 | 是 | 是 |
| `enum_values` 分布 / 抽样值 / 行数 / 时间范围 | 不变 | 不变 | 不变 | **否** | 否 | 否 |

最后一行是刻意的：这些是数据维度，索引里不放，也不参与内容哈希。代价是 `describe_table` 看到的样例、行数、时间范围可能停留在上一次结构性变更那一版；如果要求这些字段也实时，需要另外引入 `profile_fingerprint`（对整个 `profile_json` 求哈希）来单独驱动画像重写，而不是把它们塞回向量文档。当前设计不引入第三个指纹，优先保证索引稳定。

`removed` 必须同时传给表级和字段级：表级删除整表文档，字段级删除该表全部字段行。只在 `removed` 里出现、不在任何 `pending_*` 里的表，也要执行删除。

**关联变化那两行必须按「前 8 条内外」拆开看**：`content_changed` 比的是 `render_table_summary()` 的输出，而它对关联做了 `sorted(...)[:8]`（§9.1）；`render_column_doc()` 按字段查关系、不限条数。所以第 9 条之后的关联变化会让 `column_hash` 变、字段索引更新，但 `profile_json` 不重写 —— 画像库里仍是旧 relations，下一次 `resync_vector_index()` 会把旧关联重新灌回字段索引，索引与画像库长期不一致。

两个处理方向，选一个：

- **接受**（当前设计按这个写）：把 `render_table_summary` 的关联上限提到与实际关联数同量级，让 summary 覆盖全部关联，这条边界自然消失。上线前先用日志确认单表最大关联数；
- **补指纹**：落库条件同时比 `_column_content_hash` 的 payload（不带 embedding 签名），让「字段文档文本变了」也驱动画像重写。

如果实测发现单表关联数会超过 8，切到第二个方向。

### 6.4 内容指纹

#### 6.4.1 计算方式

```python
def _text_content_hash(text: str, comment: str, embedding_sig: str) -> str:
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
    return _text_content_hash(
        render_table_summary(profile), profile.comment or "", embedding_sig
    )


def _column_content_hash(profile: TableProfile, embedding_sig: str) -> str:
    payload = "\n".join(
        render_column_doc(profile, column)
        for column in sorted(profile.columns, key=lambda item: item.name)
    )
    return _text_content_hash(payload, profile.comment or "", embedding_sig)
```

- 表级哈希 = `render_table_summary()` 全文 + 表注释 + embedding 签名；
- 字段级哈希 = 全部字段文档按**列名排序**拼接 + 表注释 + embedding 签名；
- 字段级排序是刻意的：数据库列顺序变化（`ALTER TABLE ... AFTER`）不应该让 800 条字段文档全部重灌；
- `sort_keys=True` 保证 JSON 序列化稳定；换 Python 版本或字典插入顺序不影响哈希。

#### 6.4.2 包含与排除

| 进入哈希 | 不进入哈希 |
| --- | --- |
| 表名、表注释、主键、关键字段及顺序、关联目标 | 抽样值 `samples` |
| 字段名、类型、非空、索引、默认值、extra、注释、`enum_hint` | `enum_values` 的取值计数 |
| 关联的 `target_table` / `target_column`（两级都进）；**kind 只有字段级进** | `row_count`、`time_range` |
| embedding `model` + `dim`（签名） | `schema_fingerprint` 本身 |
| 渲染函数输出（措辞、标点、排序） | Milvus 的 collection 名、db_name |

**kind 不是两级都进哈希**：`render_table_summary()` 的关联行只输出 `column -> target_table.target_column`，不含 kind；只有 `render_column_doc()` 输出「（外键）」/「（推断关联）」。所以真实外键改成推断关联时，`table_hash` 不变、`column_hash` 变。

`render_table_summary()` 和 `render_column_doc()` 是哈希的**唯一文本来源**，不要另写一套「给哈希用」的渲染；否则写进索引的文本和计算指纹的文本会漂移。

> 唯一的冗余项：`_table_content_hash()` / `_column_content_hash()` 都额外把 `profile.comment` 传进 `_text_content_hash()`，而两个渲染函数本身已经包含表注释。这是为了沿用现有 `_text_content_hash(text, comment, embedding_sig)` 的签名（`service.py:365`），不影响正确性，但**不要再往里加第三个文本来源**。

#### 6.4.3 稳定性要求

1. **关键字段选择必须确定性**：`_summary_fields` 按优先级分组取字段；组内按列名排序，避免数据库列顺序变化导致表级哈希抖动。
2. **关联输出必须确定性**：`render_table_summary` 输出关联时按 `(target_table, target_column)` 排序后取前 8 条；不能沿用 `infer_relations` 的 `confidence` 顺序——置信度由数据重叠率算出，每天可能变，虽然不写进文本，但会改变关联行的顺序。
3. **字段关联选择必须确定性**：同一字段对应多条关系时，按 `(target_table, target_column)` 排序后取第一条。
4. **渲染规则变更**：修改措辞、标点、字段顺序都会改变哈希，上线后所有表重灌一次是预期行为；这是保证「索引内容 == 当前代码渲染结果」的代价，不要跳过哈希或手工改指纹。
5. **embedding 签名**：当前是 `model/dim`。如果更换了 `base_url` 但模型名和维度没变，向量分布可能已经不同而哈希不变，索引不会重建。生产换供应商时，建议把 `base_url` 或一个显式的 `EMBEDDING_SIGNATURE` 加进签名，或手工执行一次全量重建。

### 6.5 失败、重试与并发

| 失败点 | 索引状态 | DB 状态 | 指纹 | 下一次 refresh |
| --- | --- | --- | --- | --- |
| `ensure_collection` | collection 可能刚建/仍为空 | 画像已提交 | 旧值 | 重新 ensure，不会重复建 |
| `build_documents` | 不变 | 画像已提交 | 旧值 | 重新 build |
| `embed_texts` | **旧索引完整** | 画像已提交 | 旧值 | 重新 embedding；不会误删 |
| `delete_tables` 中途失败 | 已删批次缺失，未删批次还在 | 画像已提交 | 旧值 | 重新 delete + upsert；幂等 |
| `upsert` 中途失败 | 部分新行已写，部分表仍缺 | 画像已提交 | 旧值 | 重新 delete + upsert；幂等 |
| `flush` / `load` 失败 | 数据可能已写入但未加载 | 画像已提交 | 旧值 | 下次 refresh 重试；检索侧也会 load |
| `_mark_vector_synced` 失败 | 已写入完整 | 画像已提交 | 旧值 | 重新同步一遍；delete + upsert 幂等 |
| 表级失败 | 表索引可能部分更新 | 画像已提交 | 表级旧值 | 字段级继续；下次只补表级 |
| 字段级失败 | 字段索引可能部分更新 | 画像已提交 | 字段级旧值 | 表级已推进；下次只补字段级 |

要点：

- **没有跨 collection 事务，也没有跨批事务**。delete 是分批的，中途失败会留下部分旧行被删、部分未被删的状态；因为指纹没有推进，下一次 refresh 会把同一批表重新 delete + upsert，最终收敛。这个窗口内检索召回会下降，属于可接受的管理操作代价。
- **不要吞掉 delete 异常继续 upsert**。删除失败时 upsert 可能写出新旧并存的幽灵行；正确做法是整级失败，交给下一次重试。
- **并发刷新**：当前只有管理员入口，前端有 `refreshing` 单飞，但服务端没有分布式锁。两个 worker 同时刷新会重复 embedding 和写入；由于 id 确定性、delete + upsert 幂等，最终索引一致，但会浪费资源。后续可以在 DB 加 advisory lock 或任务表做单飞；当前先按「管理员不要并发点」运维。
- **降级与重试策略**：当前单级内部不自动重试 embedding/upsert，失败即整级抛出，由下一次 refresh 或 `POST /texttosql/vector-index` 补偿。不要对 delete 做「失败后跳过继续 upsert」的局部重试；要么整级重来，要么不动索引。

### 6.6 批量与限额

| 参数 | 默认 | 作用 | 说明 |
| --- | --- | --- | --- |
| `EMBED_BATCH` | 64 | 单次 embedding 请求文本数 | OpenAI 路径按批循环；本地哈希回退一次性生成 |
| `UPSERT_BATCH` | 200 | 单次 Milvus upsert 行数 | 字段级 800 条约 4 批 |
| `DELETE_BATCH` | 64 | 单条删除表达式里的表名上限 | 表达式过长会被服务端拒绝 |
| `SUMMARY_TEXT_MAX_BYTES` | 4096 | 表文档正文上限 | UTF-8 字节，不是字符 |
| `FIELD_TEXT_MAX_BYTES` | 8192 | 字段文档正文上限 | 同上 |
| `DB_NAME_MAX_BYTES` | 255 | `db_name` 字段上限 | schema、写入、删除、检索共用 |
| `TABLE_NAME_MAX_BYTES` | 512 | 表名上限 | 表级/字段级 collection 共用 |
| `COLUMN_NAME_MAX_BYTES` | 256 | 字段名上限 | 字段级 id 的组成部分 |
| `ID_MAX_BYTES` | 表级 1024 / 字段级 2048 | 主键上限 | 必须覆盖拼接后的最大字节数，不能截断后撞 id |

容量估算：34 张表、约 800 个字段时，表级 34 条、字段级 800 条；字段文档按 8 KB 上限估算约 6.4 MB 文本，向量按 1024 维 float32 估算约 3.3 MB，单次全量同步的内存和请求量都在可控范围。

### 6.7 首次上线与全量重建

1. **加列**：执行 Alembic revision，给 `texttosql_table_docs` 加 `column_vector_fingerprint`：

```python
column_vector_fingerprint: Mapped[str] = mapped_column(
    String(64), nullable=False, default="", server_default=""
)
```

不回填：空串天然表示「从未同步」，首次 refresh 会当作待同步。
2. **建新 collection**：使用新名字 `texttosql_table_docs_v2` / `texttosql_column_docs_v1`，不动旧 `texttosql_table_docs`；旧代码回滚时仍读旧 collection。
3. **全量重建**：调用 `POST /texttosql/vector-index`，先表级后字段级；两级各自 delete + upsert + mark。表级失败不影响字段级，反之亦然。
4. **预期结果**：首次刷新所有表 `vector_fingerprint` 为空、所有字段 `column_vector_fingerprint` 为空，因此 34 张表 + 约 800 个字段全部重灌；这是唯一一次全量，之后只同步变动表。
5. **失败处理**：全量重建中途失败，已成功的表指纹会推进，失败的表保持旧指纹；再次调用 `/vector-index` 会全量重灌（幂等），也可以直接再点一次 `refresh` 只补失败的表。
6. **验证**：`describe_collection` 检查字段与索引；`search` 抽查 5 条问题；确认 `vector_error` 为空、`vector.documents` 与表数/字段数一致。

### 6.8 回滚

- **回滚代码即可**：旧代码读 `MILVUS_COLLECTION`，默认指向旧 collection；新加的两列旧代码不认识，但 `nullable=False default=""` 不会影响读写。
- **不要让新代码指向旧 collection**：旧 collection 没有 `summary_text`，新代码 upsert 会直接报字段不存在；新 collection 名与旧 collection 必须隔离。
- **新 collection 可随时 drop**：画像库是源，drop 后调用 `/vector-index` 即可重建，不影响 `texttosql_table_docs`。
- **旧 collection 保留两周**：影子比对和回滚都需要它；稳定后再删，`MILVUS_COLLECTION` 兼容键也随旧模块一起删除。

### 6.9 同步验收

单元测试（不连 Milvus）：

1. **哈希稳定性**：同一 profile 两次调用哈希相同；改表注释、字段注释、类型、关联目标会变；改 `samples`、`enum_values` 计数、`row_count`、`time_range` 不变。
2. **列顺序无关**：打乱 `profile.columns` 顺序，`_column_content_hash` 不变；`render_table_summary` 的关键字段顺序也不变。
3. **增量判定**：新表 → 两级 pending；只改表注释 → 两级 pending；只改字段注释 → 字段 pending（表级视是否进入关键字段）；只改样例 → 两级都不 pending。
4. **失败顺序**：mock `embed_texts` 抛错，断言 `delete_tables` / `upsert` 未被调用；mock `delete_tables` 抛错，断言 `upsert` 未被调用。
5. **幂等**：连续两次相同输入的 `sync_tables`，第二次 upsert 行数相同、指纹推进结果相同。
6. **删除**：删列 → 字段级 delete 覆盖该表；删表 → 两级都按 `removed_tables` 删除。

集成测试（可选，`TEXTTOSQL_TEST_MILVUS=1`）：建两级 collection → 写入 2 表 6 字段 → 再刷新一次应为 0 变动 → 删一列/一表后确认旧行消失 → drop collection 后 `/vector-index` 能恢复。

---

## 7. 检索流程

### 7.1 一级召回

```python
async def search(query, database, *, limit, query_vector=None) -> list[dict]:
    # expr: db_name == "{database}"
    # hybrid: dense + BM25, ranker=RRFRanker(), limit=候选数
    # 输出: table_name / table_comment / related_tables / domain
    ...
```

参数：

- 候选数 `stage1_candidates = max(12, limit * 3)`；
- 一表一条，不需要 `group_by_field`；
- 返回顺序即 RRF 融合顺序；
- 降级顺序：hybrid → dense → BM25，沿用现有 `search_table_docs()` 的三层策略。

### 7.2 二级召回

```python
async def search(query, database, tables, *, limit, query_vector=None) -> list[dict]:
    # expr: db_name == "{database}" and table_name in ["t1", "t2", ...]
    # hybrid: dense + BM25, ranker=RRFRanker(), limit=候选数
    # 输出: table_name / table_comment / column_name / column_comment /
    #       data_type / column_kind / field_text
    ...
```

参数：

- 参数顺序与一级保持一致：`(query, database, ...)`，`tables` 作为可选过滤追加在后面。两个模块用同一顺序，避免调用方把 `database` 和 `tables` 传反；
- 参与二级的表：一级结果前 `min(6, max(4, limit * 2))` 张；
- 字段候选数：`max(40, 参与表数 * 8)`；
- 不分组、不做 `group_by_field`，一列一条，客户端按 `table_name` 聚合；
- 表名列表最多 6 个，远低于 Milvus 表达式长度上限；若未来放宽，按 `DELETE_BATCH` 的方式分批。

**全局字段兜底**：**合并后为空**时，去掉 `table_name in (...)` 过滤，在字段索引里全局检索一次，用命中字段反推表。这条路径只在「一级为空」时触发，正常链路仍保持严格的两级顺序。

- 触发条件是 `merge_recall()` 返回空列表，**不是** `stage1` 为空列表。两者不等价：`stage1` 有命中但每行都缺 `table_name` 时，`merge_recall` 里的 `if not table: continue` 会把结果清空，用 `not stage1` 判定就永远进不到兜底，工具直接报「没有检索到」。
- 候选数 `max(GLOBAL_FIELD_CANDIDATES, limit * 6)`，默认 `max(40, 18) = 40`。不能沿用 `STAGE1_CANDIDATES * 2 = 24`：兜底没有候选表做前置过滤，24 条字段在 800 个字段里反推出来的表集会严重偏向字段多的大表。
- `search_global` 必须包 try/except 并在失败时返回空列表：兜底路径下 stage1 本来就是空的，字段级再失败没有任何结果可退，裸调用会让异常冒到工具层作废整轮回答。

### 7.3 合并与排序

合并输入：

- 一级命中：有序表列表（RRF 融合顺序）；
- 二级命中：有序字段列表（RRF 融合顺序），每条带 `table_name`。

第一步，排名分归一化。RRF 的原始分数只有 `1/60` 量级，且第一名与第二名差距很小，直接 min-max 会把噪声放大，所以用排名分：

```python
def _rank_score(rank: int, total: int) -> float:
    """第 rank 名（从 0 开始）的归一化分：1.0 → 1/total。"""
    return 1.0 - rank / float(max(1, total))
```

第二步，按表聚合字段：

- 同一表的字段保持全局融合顺序；
- 每个字段的权重 = `_rank_score(rank, total)`，**`rank` 取该字段在全量字段命中列表里的位置，`total` 取去重后的字段命中总数**（不是这一张表里的位置和条数）；
- 不能用「表内位置」归一化：那样每张有命中的表，第一名恒为 `1.0`，`field_score` 退化成「有没有命中」的布尔量，字段级精排完全失效；
- `column_kind == "technical"` 再乘 `0.7`；
- 同表内排序键：`(是否是 technical, -权重, 字段名)`。**technical 必须显式排在最后**——`0.7` 只能压低分数，压不过一个排名更靠后的业务字段（如 `created_at` 排第 0 得 0.7、`amount` 排第 1 得 0.5），只靠乘系数挡不住技术字段抢榜首；
- 每表最多保留 5 个字段；
- `field_score = 排序后第一名的权重`（有业务字段时就是业务字段，不再被技术字段顶替）；
- `coverage = min(1.0, 非技术字段数 / 3)`：technical 不计入覆盖度，否则 `create_time` 这类字段能凭空凑满 1.0。

第三步，计算最终分并排序：

```python
final_score = 0.6 * table_score + 0.3 * field_score + 0.1 * coverage
```

- 排序键：`(-final_score, -table_score, table_name)`，保证同分时一级排名靠前的表优先；
- 一级没有字段命中时，`field_score=0`、`coverage=0`，最终分只剩 `0.6 * table_score`；
- 权重是初始值，必须用离线评测集调。调的时候保持三项合计 = 1.0，否则 `[%.2f]` 会打出大于 1.00 的分数：如果发现字段证据过度提权，改成 `0.65 / 0.25 / 0.1`，或把参与二级的表数从 6 降到 5；如果反过来发现字段证据太弱，改成 `0.55 / 0.35 / 0.1`。

第四步，输出结构：

```python
@dataclass(slots=True)
class FieldHit:
    table: str
    column: str
    comment: str
    data_type: str
    kind: str
    score: float
    text: str

@dataclass(slots=True)
class TableHit:
    table: str
    comment: str
    summary: str          # 一级命中的 summary_text，渲染时作为「表说明」输出
    table_score: float
    field_score: float
    coverage: float
    fields: list[FieldHit]
    final_score: float = 0.0
    degraded: bool = False
```

### 7.4 预算与渲染

工具返回给模型的文本有硬预算，避免检索结果在后续每轮重复计费：

| 常量 | 默认 | 说明 |
| --- | --- | --- |
| `RECALL_TEXT_LIMIT` | 4000 字符 | 整段检索结果上限 |
| `TABLE_HEAD_LIMIT` | 160 字符 | 每张表标题 + 注释 |
| `TABLE_COMMENT_LIMIT` | 80 字符 | 标题里表注释先截断，保证 `[0.93]` 这类分数不被裁掉 |
| `FIELD_LINE_LIMIT` | 140 字符 | 每个字段一行 |
| `FIELD_PER_TABLE` | 5 | 每表最多展示字段 |

输出示例：

```text
检索「供应商编码在哪个表」命中 3 张表（表级 + 字段级合并）：

1. supplier —— 供应商主表  [0.93]
   匹配字段：
   - supplier_code (varchar(32))：供应商编码，业务唯一键  [1.00]
   - supplier_name (varchar(128))：供应商名称  [0.67]
   表说明：表 supplier —— 供应商主表；主键 id；关键字段 supplier_code、supplier_name…

2. po_order —— 采购订单主表  [0.71]
   匹配字段：
   - supplier_id (bigint)：供应商ID，关联 supplier.id  [0.88]
```

渲染规则：

- 表按 `final_score` 降序；
- 字段按「业务/关联在前、technical 在后，再按权重」降序；
- 有 `summary` 就在字段列表后补一行「表说明：…」，把换行压成分号；没有字段命中的表至少还有这行，不会只剩「表名 + 注释」；
- 单张表的内容超过预算时，先保留表头与前 2 个字段，再逐行追加；
- 总预算用尽后停止追加，**末尾统一补一行**「…（结果已截断，可用 texttosql_describe_table 看完整字段）」，包括「表头就放不下」而直接跳出的情况。

### 7.5 降级矩阵

| 场景 | 行为 | 返回给模型 |
| --- | --- | --- |
| 表级 hybrid 失败 | 表级退 dense，再退 BM25 | 正常结果，日志记录降级 |
| 表级三路都失败 | `recall.search` 抛错，由工具 try/except 转说明文本 | 「表文档检索失败，可先用 list_tables」 |
| 表级无命中（或合并后为空） | 字段索引全局兜底 | 字段反推的表列表，标记 `degraded` |
| 字段级 hybrid 失败 | 字段级退 dense，再退 BM25 | 正常合并结果 |
| 字段级全部失败（一级有命中） | 只用表级结果合并，标记 `degraded` | 表列表照常返回，字段区为空 |
| **字段级全部失败（一级无命中）** | **兜底路径也没有表级结果可退：`recall.search` 吞掉异常返回空列表** | **工具转「没有检索到相关表文档」，引导换说法或走 `list_tables`** |
| embedding 失败 | 两级都走 BM25 单路 | 正常结果，日志记录 |
| Milvus 不可达 | 工具返回失败说明 | 引导走 `list_tables` + `describe_table` |

工具内绝不抛异常：与现有 `tools.py:20` 的约定保持一致，所有失败都转成说明文本。**这条约定必须落到 §9.7 `_arun` 的 try/except 上** —— `recall.search` 不是永不抛的函数（表级三路全失败、Milvus 不可达都会抛），工具层是唯一的兜底。

---

## 8. 代码改造清单

### 8.1 文件级改动

| 文件 | 动作 | 内容 |
| --- | --- | --- |
| `sql/index_common.py` | 新增 | Milvus 客户端、embedding 批量、UTF-8 截断、建 collection、删除、hybrid 降级 |
| `sql/table_index.py` | 新增 | 表文档 schema、`build_documents`、`sync_tables`、`search` |
| `sql/column_index.py` | 新增 | 字段文档 schema、`build_documents`、`sync_columns`、`search`、`search_global` |
| `sql/recall.py` | 新增 | 两级编排、`merge_recall`、字段兜底 |
| `sql/vector_index.py` | 最终删除 | 能力拆到上面四个文件；上线步骤 1 先保留旧模块，仅作影子比对脚本的调用目标（工具不再调用它），步骤 6 再删 |
| `sql/render.py` | 修改 | 新增 `render_table_summary`、`render_column_doc`、`column_kind` |
| `sql/service.py` | 修改 | 双指纹、双增量同步；画像落库同时看内容哈希，避免 relations 变化只更新向量不更新画像；`resync_vector_index` 同步两级；`vector` 顶层沿用旧形状（`collection` / `tables` / `documents` / `removed_tables` / `embedding`），字段级结果放 `vector.column` |
| `sql/models.py` | 修改 | 新增 `column_vector_fingerprint` |
| `sql/config.py` | 修改 | 新增 `table_collection` / `column_collection`；暂时保留 `collection` 供旧模块影子比对，步骤 6 删除 |
| `sql/tools.py` | 修改 | 调用 `recall.search()`，新增 `_format_recall()` 做预算渲染；`tools.py:39` 的 `from . import vector_index` 换成 `from . import recall`（模块级，不能留到步骤 6） |
| `app/sqlcodeorchestrator/prompts.py` | 修改 | 第 64 行的工具说明从「混合检索表文档」改为「先表后字段两级召回」。注意路径：提示词不在 `sql/` 下 |
| `app/tools/analyze_data.py` | 修改 | 第 45、47、86 行仍写着「混合检索定位表」，同步改为「两级召回定位表与字段」，否则子代理的提示与工具行为不一致 |
| `frontend/src/api/texttosql.ts` | 修改 | `VectorSyncResult`（第 189 行）增加 `column?: { collection?: string; tables?: number; documents?: number }`；`RefreshResult` 增加 `vector_error?: string`（`rebuild_profile` 已有，`resync_vector_index` 新增） |
| `frontend/src/components/TextToSqlStage.vue` | 修改 | 第 88-90 行的条件与文案改为同时看两级：`result.vector.documents \|\| result.vector.column?.documents \|\| result.vector.removed_tables`，文案用 `已同步 ${vector.tables} 张表 / ${vector.documents} 条表文档 + ${vector.column?.documents ?? 0} 条字段文档到 ${vector.collection}`。`removed_tables` 那一项不能省：只删表不写文档时 `documents` 为 0，不加会误报「结构无变化」 |
| `sql/router.py` | 不变 | `refresh` / `vector-index` 语义自动覆盖两级 |
| `app/alembic/versions/` | 新增 | 加 `column_vector_fingerprint` 列 |
| `tests/test_texttosql_recall.py` | 新增 | 渲染、合并、降级、截断 |
| `tests/test_texttosql.py` | 修改 | 旧 `chunk_text` / `build_documents` / `_content_hash` 断言迁移到新模块 |
| `tests/test_texttosql_tools.py` | 修改 | 删除 `_merge_table_chunks` / `_rrf_fuse` 的导入与用例，改用 `merge_recall` |
| `tests/test_texttosql_sync.py` | 新增 | 内容哈希、增量判定、删除/失败顺序、幂等；对应 §6.9 |

**删除 `vector_index.py`（步骤 6）时必须一起清理的导入点**，漏一处就是 `ModuleNotFoundError`：

| 位置 | 内容 |
| --- | --- |
| `sql/tools.py:39` | 模块级 `from . import vector_index` → 换成 `from . import recall` |
| `sql/tools.py:5` | 模块 docstring 里指向 `vector_index.py` 的那一行 |
| `sql/service.py:242` | `rebuild_profile()` 内的延迟 `from . import vector_index` |
| `sql/service.py:529` | `resync_vector_index()` 内的延迟 `from . import vector_index` |
| `sql/service.py:390` | `_vector_item()` 的 docstring |
| `sql/config.py` | `get_milvus_config()` 里的 `collection` 兼容键 |
| `tests/test_texttosql_tools.py:23` | `from ...vector_index import _merge_table_chunks, _rrf_fuse` |
| `tests/test_texttosql.py:313` / `:321` | `from ...sql import vector_index`（`chunk_text` / `build_documents` 用例） |

### 8.2 配置改动

`sql/config.py:58` 的 `get_milvus_config()`（第 57 行是它的 `@lru_cache` 装饰器）改为：

```python
@lru_cache
def get_milvus_config() -> dict[str, str]:
    return {
        "url": os.getenv("MILVUS_URL", "http://127.0.0.1:19530"),
        "token": os.getenv("MILVUS_TOKEN", ""),
        "db_name": os.getenv("MILVUS_DB_NAME", "default"),
        # 新表级 collection 必须用 v2 schema；不要回落到旧 MILVUS_COLLECTION，
        # 旧 collection 没有 summary_text 字段，混用会在 upsert 时直接报错。
        "table_collection": os.getenv(
            "MILVUS_TABLE_COLLECTION", "texttosql_table_docs_v2"
        ),
        "column_collection": os.getenv(
            "MILVUS_COLUMN_COLLECTION", "texttosql_column_docs_v1"
        ),
        # 只给步骤 5 的影子比对和旧 vector_index.py 用；新模块不读这个键。
        # 步骤 6 删除旧模块时一起删掉，避免两套配置长期并存。
        "collection": os.getenv("MILVUS_COLLECTION", "texttosql_table_docs"),
    }
```

现有 `cfg["collection"]` 的两处使用（`vector_index.py` 的 sync/search）只保留给旧模块的影子比对；新代码改读 `table_collection` / `column_collection`。等步骤 6 删除旧模块后再移除这个兼容键。

> 升级注意：旧代码读 `MILVUS_COLLECTION`，新代码只读 `MILVUS_TABLE_COLLECTION`。如果部署环境显式设过
> `MILVUS_COLLECTION=texttosql_table_docs`，不要把它映射到新代码；保持旧值给回滚后的旧代码用即可。
> 新代码首次启动会按默认值创建 `texttosql_table_docs_v2`。

---

## 9. 关键实现骨架

### 9.1 `render.py` 新增

```python
SUMMARY_MAX_CHARS = 1200
COLUMN_DOC_MAX_CHARS = 800
SUMMARY_MAX_FIELDS = 10

_BUSINESS_HINTS = (
    "金额", "数量", "单价", "状态", "类型", "单号", "编号", "名称",
    "日期", "时间", "客户", "供应商", "仓库", "部门", "物料", "批次",
)

_TECHNICAL_COLUMNS = frozenset({
    "id", "created_at", "updated_at", "create_time", "update_time",
    "deleted", "is_deleted", "version", "tenant_id",
})


def column_kind(column) -> str:
    """字段分类：relation 优先，其次技术字段，其余按业务字段。

    技术字段名单里的 id 仍算 technical；order_no 这类不在名单里的业务主键
    归 business，是高频检索目标。
    """
    if column.is_foreign:
        return "relation"
    if column.name.lower() in _TECHNICAL_COLUMNS:
        return "technical"
    return "business"


def _clip_text(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _summary_fields(profile: TableProfile) -> list:
    """选出最能代表这张表的字段，最多 SUMMARY_MAX_FIELDS 个。"""
    picked: list = []
    seen: set[str] = set()

    def add(column) -> None:
        # 主键已单独写在「主键」行；只有主键同时是关联字段时才在关键字段里保留
        if column.is_primary and not column.is_foreign:
            return
        if column.name not in seen:
            seen.add(column.name)
            picked.append(column)

    for column in sorted(profile.columns, key=lambda item: item.name):  # 关联字段优先
        if column.is_foreign:
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 有枚举说明的业务字段
        if column.enum_hint and column_kind(column) != "technical":
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 注释命中业务词
        comment = column.comment or ""
        if column_kind(column) != "technical" and any(
            word in comment for word in _BUSINESS_HINTS
        ):
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 兜底补足
        # 必须用 column_kind() 而不是 `name not in _TECHNICAL_COLUMNS`：
        # 两个判据对「既是外键、名字又在技术名单里」的字段（如 tenant_id）结论相反，
        # 混用会让 technical 名单扩容时出现漏判
        if column_kind(column) != "technical":
            add(column)
    return picked[:SUMMARY_MAX_FIELDS]


def _summary_field_label(column) -> str:
    """关键字段的展示文本：注释（缺失时用类型）+ 枚举说明。"""
    detail = (column.comment or column.data_type).rstrip("。")
    if column.enum_hint:
        detail = "%s %s" % (detail, column.enum_hint)
    return "%s(%s)" % (column.name, detail)


def render_table_summary(profile: TableProfile) -> str:
    """一级召回用的精简表描述：只讲表是什么、主键、关键字段、关联。"""
    title_summary = (
        "%s —— %s" % (profile.table, profile.comment)
        if profile.comment
        else profile.table
    )
    lines = ["表 %s" % title_summary]
    # profiler 生成的 summary 就是「表名 —— 表注释」，与标题相同；
    # 只有 summary 变成真正的业务描述句时才输出，避免同一句注释被 BM25 算两遍
    if profile.comment and profile.summary and profile.summary != title_summary:
        lines.append("业务：%s" % profile.summary.rstrip("。"))
    if profile.primary_key:
        lines.append("主键：%s" % "、".join(profile.primary_key))

    fields = _summary_fields(profile)
    if fields:
        lines.append(
            "关键字段：%s"
            % "、".join(_summary_field_label(column) for column in fields)
        )

    if profile.relations:
        # 按目标表/列排序，不沿用 infer_relations 的 confidence 顺序：
        # 置信度由数据重叠算出，每天可能变，会改变关联行顺序导致表级哈希抖动
        relations = sorted(
            profile.relations,
            key=lambda item: (item.target_table, item.target_column, item.column),
        )[:8]
        lines.append(
            "关联：%s"
            % "；".join(
                "%s -> %s.%s"
                % (relation.column, relation.target_table, relation.target_column)
                for relation in relations
            )
        )
    return _clip_text("\n".join(lines), SUMMARY_MAX_CHARS)


def render_column_doc(profile: TableProfile, column) -> str:
    """二级召回用的字段描述：自带表上下文，不写样例与枚举计数。"""
    head = "表 %s%s 字段 %s" % (
        profile.table,
        "（%s）" % profile.comment.rstrip("。") if profile.comment else "",
        column.name,
    )
    flags = [column.data_type]
    if not column.nullable:
        flags.append("非空")
    if column.key:
        flags.append("索引 " + column.key)
    if column.default is not None and column.default != "":
        flags.append("默认 " + str(column.default))
    if column.extra:
        flags.append(column.extra)

    lines = [head, "类型：%s" % "，".join(flags)]
    if column.comment:
        lines.append("含义：%s" % column.comment.rstrip("。"))
    if column.enum_hint:
        lines.append("枚举：%s" % column.enum_hint)

    relation = next(
        (
            item
            for item in sorted(
                profile.relations,
                key=lambda rel: (rel.target_table, rel.target_column),
            )
            if item.column == column.name
        ),
        None,
    )
    if relation is not None:
        lines.append(
            "关联：%s -> %s.%s（%s）"
            % (
                relation.column,
                relation.target_table,
                relation.target_column,
                "外键" if relation.kind == "foreign_key" else "推断关联",
            )
        )
    return _clip_text("\n".join(lines), COLUMN_DOC_MAX_CHARS)
```

### 9.2 `index_common.py`

```python
"""两个 collection 共用的 Milvus 基础设施。"""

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
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _local_embed(texts: list[str], dim: int) -> list[list[float]]:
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
                            "与当前 EMBEDDING_DIM=%d 不一致" % (collection, existing, dim)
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
    return value.replace("\\", "\\\\").replace('"', '\\"')


async def delete_tables(
    client: AsyncMilvusClient, collection: str, database: str, tables: list[str]
) -> int:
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
```

### 9.3 `table_index.py`

```python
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
    """从表名与注释推断业务域；推断不出返回空串，沿用旧实现。"""
    haystack = ("%s %s" % (table_name, comment)).lower()
    for domain, keywords in _DOMAIN_KEYWORDS:
        if any(word in haystack for word in keywords):
            return domain
    return ""


def build_documents(database: str, items: list[dict]) -> list[dict]:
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
    cfg = get_milvus_config()
    dim = int(get_embedding_config()["dim"])
    collection = cfg["table_collection"]
    client = await common.get_client()
    await common.ensure_collection(
        client, collection, build_schema(dim), build_index_params(), dim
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

    return {
        "collection": collection,
        "tables": len(items),
        "documents": len(documents),
        "removed_tables": len(removed_tables or []),
        # 必须与 embed_texts() 的分支条件一致（api_key AND base_url）：
        # 只配 key 不配 base_url 时实际走本地哈希，只判 api_key 会误报 openai-compatible
        "embedding": (
            "openai-compatible"
            if get_embedding_config()["api_key"] and get_embedding_config()["base_url"]
            else "local-hash"
        ),
    }


async def search(query: str, database: str, *, limit: int, query_vector=None) -> list[dict]:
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
```

### 9.4 `column_index.py`

```python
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
    很容易像最初那样传成 list[list[dict]]，在 item["table_name"] 处直接 TypeError。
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
                    str(item.get("column_kind") or "business"), 32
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
    cfg = get_milvus_config()
    dim = int(get_embedding_config()["dim"])
    collection = cfg["column_collection"]
    client = await common.get_client()
    await common.ensure_collection(
        client, collection, build_schema(dim), build_index_params(), dim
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

    return {
        "collection": collection,
        # items 是字段行，直接 len() 会把「800 个字段」当成「800 张表」
        "tables": len({item["table_name"] for item in items}),
        "documents": len(documents),
        "removed_tables": len(removed_tables or []),
        # 必须与 embed_texts() 的分支条件一致（api_key AND base_url）：
        # 只配 key 不配 base_url 时实际走本地哈希，只判 api_key 会误报 openai-compatible
        "embedding": (
            "openai-compatible"
            if get_embedding_config()["api_key"] and get_embedding_config()["base_url"]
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
    """参数顺序与 table_index.search 一致：query 在前，过滤条件在后。"""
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
    expr = 'db_name == "%s"' % common.quote(
        common.truncate_utf8(database, DB_NAME_MAX_BYTES)
    )
    return await _search(expr, query, limit=limit, query_vector=query_vector)
```

### 9.5 `recall.py`

```python
"""两级召回编排：表结构 → 字段结构 → 合并。"""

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
            kind=str(row.get("column_kind") or "business"),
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
        # technical 不计入覆盖度：否则 create_time 这类字段能凭空凑满 1.0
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
```

> `search_global` 必须包 try：`hybrid_then_fallback` 末尾会 `raise last_error`（Milvus 不可达 / 三路全挂时），兜底路径没有表级结果可以退，裸调用会让整个 `recall.search` 抛到工具层。

### 9.6 `service.py` 改动

`service.py` 顶部把 `render_table` 的导入扩展为 `render_table_summary` / `render_column_doc` / `column_kind`。

`rebuild_profile()`（当前 `service.py:231`）的核心循环放在 `_write()` 里，维护两个待同步集合，并由 `_write()` 返回给外层：

```python
async def _write(session: AsyncSession) -> dict[str, Any]:
    ...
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
        if schema_changed or content_changed:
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
            changed.append({"table": profile.table, "kind": "updated", "columns": diff})
        else:
            unchanged += 1

        if current.vector_fingerprint != table_hash:
            pending_tables.append(profile.table)
            table_hashes[profile.table] = table_hash
        if current.column_vector_fingerprint != column_hash:
            pending_columns.append(profile.table)
            column_hashes[profile.table] = column_hash

    ...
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
```

`_write()` 提交后，外层先 pop 出四个集合再分别同步，互不阻塞：

```python
pending_tables = result.pop("pending_tables", [])
pending_columns = result.pop("pending_columns", [])
table_hashes = result.pop("table_hashes", {})
column_hashes = result.pop("column_hashes", {})
vector_result: dict[str, Any] = {}
vector_error = ""

try:
    # 表级结果直接铺在 vector 顶层，保持前端 vector.tables / vector.documents 的读法
    vector_result = await table_index.sync_tables(
        database,
        [_table_doc_item(profiles[name]) for name in pending_tables],
        removed_tables=result.get("removed") or [],
    )
    if pending_tables:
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
```

`_mark_vector_synced` 增加字段名参数，并保留原有 `db is None` 时自建 session、按 fingerprint 分组和 commit 的语义：

```python
_VECTOR_FIELDS = {"vector_fingerprint", "column_vector_fingerprint"}


async def _mark_vector_synced(
    db: AsyncSession | None,
    database: str,
    field_name: str,
    fingerprints: dict[str, str],
) -> None:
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
```

两个条目构造函数：

```python
def _table_doc_item(profile: TableProfile) -> dict[str, Any]:
    return {
        "table_name": profile.table,
        "table_comment": profile.comment or "",
        "summary_text": render_table_summary(profile),
        "related_tables": sorted(
            {r.target_table for r in profile.relations if r.target_table}
        ),
    }


def _column_doc_items(profile: TableProfile) -> list[dict[str, Any]]:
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
```

`resync_vector_index()`（当前 `service.py:522`）同步改造。注意它现在拿 `row.markdown` 当向量文本（完整 Markdown），新链路必须换成 `render_table_summary(profile)`，否则灌进索引的内容与 `_table_content_hash` 计算的内容不是一个口径，指纹会一直「自认为已同步」。

两级必须各自 try/except（I5、§6.2 末尾、§6.7 步骤 3）：`/vector-index` 是全量重建入口，表级抛错不能连带字段级不执行，否则字段级指纹永远停在旧值。任一级失败都要记进 `vector_error`，与 `rebuild_profile` 的形状保持一致，前端才能看见「部分成功」。

```python
database = get_target_database()
embed_cfg = get_embedding_config()          # 别漏：现有 service.py:532 就有这一行
embedding_sig = "%s/%s" % (embed_cfg["model"], embed_cfg["dim"])

rows = (await db.scalars(
    select(TextToSqlTableDoc).where(TextToSqlTableDoc.database_name == database)
)).all()
if not rows:
    raise TableNotFound("库里还没有任何表画像，请先重建描述")

table_items: list[dict[str, Any]] = []
column_items: list[dict[str, Any]] = []
table_hashes: dict[str, str] = {}
column_hashes: dict[str, str] = {}

for row in rows:
    profile = _row_to_profile(row)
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
```

> 路由层 `router.py:116` 的 `rebuild_vector_index` 仍按原样捕获 `Exception` 转 502。两级都失败时这里不再抛（返回 `vector_error`），所以 502 只在 `TableNotFound` 之外的意外错误上出现；这是刻意的：全量重灌的部分成功必须让人看见，而不是被一个 502 吞掉。


`build_vector_documents()`（当前 `service.py:494`）当前无调用方（已核对：只有定义，没有调用点），建议直接删除，避免维护第三套文档组装逻辑。

### 9.7 `tools.py` 改动

`TextToSqlSearchDocsTool._arun()`（当前 `tools.py:512`）改为。**必须保留 try/except 与 limit 钳制**：`recall.search()` 在 Milvus 不可达、两级全路失败时会抛，而 `tools.py:20` 的模块契约是「工具内绝不抛异常：ReAct 图里抛出的错误会作废整轮回答」；`SearchDocsArgs.limit`（`tools.py:97`）也没有 ge/le 约束，模型传 100 时 `merge_recall` 会返回 100 张表。

```python
from . import recall

# 模块级导入；替换掉现有的 `from . import vector_index`（tools.py:39）


class TextToSqlSearchDocsTool(BaseTool):
    async def _arun(self, query: str, limit: int = 3) -> str:
        query = (query or "").strip()
        if not query:
            return "检索词不能为空。"
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 3
        count = max(1, min(count, 6))

        try:
            hits = await recall.search(query, get_target_database(), limit=count)
        except Exception as exc:
            # 任何一级抛错都在这里落地成说明文本，不往 ReAct 图外冒
            return (
                "表文档检索失败：%s。可先用 texttosql_list_tables 看清表名，"
                "再用 texttosql_describe_table 确认字段（这是降级路径，不是首选）。" % exc
            )

        if not hits:
            return (
                "没有检索到相关表文档。先换个更贴近表注释的说法再检索一次；"
                "仍无结果时再用 texttosql_list_tables 看全表清单。"
            )
        return _format_recall(query, hits)
```

新增渲染函数：

```python
RECALL_TEXT_LIMIT = 4000
TABLE_HEAD_LIMIT = 160
TABLE_COMMENT_LIMIT = 80
FIELD_LINE_LIMIT = 140
FIELD_PER_TABLE = 5
TRUNCATED_NOTE = "…（结果已截断，可用 texttosql_describe_table 看完整字段）"
_MATCH_HEADER = "   匹配字段："


def _format_field_line(field_hit: recall.FieldHit) -> str:
    detail = (field_hit.comment or field_hit.text.replace("\n", " ")).strip()
    line = "   - %s (%s)：%s  [%.2f]" % (
        field_hit.column,
        field_hit.data_type,
        detail,
        field_hit.score,
    )
    return line[:FIELD_LINE_LIMIT]


def _format_recall(query: str, hits: list[recall.TableHit]) -> str:
    header = "检索「%s」命中 %d 张表（表级 + 字段级合并）：" % (query, len(hits))
    lines = [header]
    used = len(header)
    truncated = False

    for index, hit in enumerate(hits, start=1):
        # 先截表名/注释再拼分数，保证 [0.93] 不会被 TABLE_HEAD_LIMIT 裁掉。
        # 预留 12 而不是 10：head = "%d. "（最多 4 字符）+ name + "  [%.2f]"（8 字符），
        # 两位序号时 4 + 8 = 12，留 10 会让 head 超出 TABLE_HEAD_LIMIT 两个字符
        comment = (hit.comment or "")[:TABLE_COMMENT_LIMIT]
        name = hit.table + (" —— " + comment if comment else "")
        name = name[: max(1, TABLE_HEAD_LIMIT - 12)]
        head = "%d. %s  [%.2f]" % (index, name, hit.final_score)

        field_lines = [_format_field_line(item) for item in hit.fields[:FIELD_PER_TABLE]]
        summary_line = ""
        if hit.summary:
            summary_line = ("   表说明：%s" % hit.summary).replace("\n", "；")
            summary_line = summary_line[: FIELD_LINE_LIMIT * 2]

        # 单表超过预算时至少保留表头 + 前 2 个字段；连这个都放不下就整体停止
        must_use = len(head) + 1 + sum(len(line) + 1 for line in field_lines[:2])
        if field_lines:
            must_use += len(_MATCH_HEADER) + 1
        elif summary_line:
            must_use += len(summary_line) + 1
        if used + must_use > RECALL_TEXT_LIMIT:
            truncated = True
            break

        lines.append(head)
        used += len(head) + 1

        if field_lines:
            lines.append(_MATCH_HEADER)
            used += len(_MATCH_HEADER) + 1
            for line in field_lines:
                if used + len(line) + 1 > RECALL_TEXT_LIMIT:
                    truncated = True
                    break
                lines.append(line)
                used += len(line) + 1

        if truncated:
            break

        # 表说明放在字段列表之后，换行压成分号
        if summary_line:
            if used + len(summary_line) + 1 <= RECALL_TEXT_LIMIT:
                lines.append(summary_line)
                used += len(summary_line) + 1
            else:
                truncated = True
                break

    if truncated:
        lines.append(TRUNCATED_NOTE)
    return "\n".join(lines)
```

工具 description 同步改为：

```text
先按业务含义召回表结构，再在候选表内召回字段结构，合并后返回最相关的表与命中字段。
口语化问题首选；已知准确表名时直接用 texttosql_describe_table 看完整字段。
```

`SEARCH_SNIPPET_LIMIT`（当前 `tools.py:52`）不再使用，删除。

---

## 10. 测试与验收

### 10.1 单元测试

新增 `backend/tests/test_texttosql_recall.py`，全部不连 Milvus / MySQL：

```python
from app.sqlcodeorchestrator.sql.recall import merge_recall
from app.sqlcodeorchestrator.sql.render import (
    column_kind,
    render_column_doc,
    render_table_summary,
)
from app.sqlcodeorchestrator.sql.schemas import ColumnProfile, RelationProfile, TableProfile


def _profile() -> TableProfile:
    return TableProfile(
        table="po_order",
        comment="采购订单主表",
        primary_key=["id"],
        columns=[
            ColumnProfile(name="id", data_type="bigint", comment="主键", is_primary=True),
            ColumnProfile(name="order_no", data_type="varchar(32)", comment="采购订单号"),
            ColumnProfile(name="supplier_id", data_type="bigint", comment="供应商ID", is_foreign=True),
            ColumnProfile(name="created_at", data_type="datetime", comment="创建时间"),
        ],
        relations=[
            RelationProfile(
                column="supplier_id",
                target_table="supplier",
                target_column="id",
                kind="foreign_key",
                confidence=1.0,
            )
        ],
    )


def test_render_table_summary_is_compact_and_has_no_samples():
    text = render_table_summary(_profile())
    assert "采购订单主表" in text
    assert "主键：id" in text
    assert "supplier_id" in text
    assert "```json" not in text
    assert "业务：" not in text
    assert "created_at" not in text      # technical 字段不因注释含「时间」混入关键字段
    assert len(text) <= 1200


def test_render_table_summary_business_line_only_when_summary_differs():
    """`_profile()` 没设 summary，上面那条 `not in` 断言恒真，测不到 §5.1 的逻辑。
    这条用例显式构造两种 summary，把「与标题串相同 / 不同」两条分支都走到。"""
    profile = _profile()

    # profiler.py:656 默认生成的就是「表名 —— 表注释」，与标题串相同 → 不输出
    profile.summary = "%s —— %s" % (profile.table, profile.comment)
    assert "业务：" not in render_table_summary(profile)

    # summary 变成真正的业务描述句 → 输出
    profile.summary = "记录采购订单主单据"
    assert "业务：记录采购订单主单据" in render_table_summary(profile)

    # 表没有注释时，即使 summary 与标题串不同也不输出（不把「未填写表注释」灌进索引）
    profile.comment = ""
    assert "业务：" not in render_table_summary(profile)


def test_render_column_doc_keeps_table_context():
    profile = _profile()
    column = profile.columns[2]
    text = render_column_doc(profile, column)
    assert "po_order" in text
    assert "supplier_id" in text
    assert "supplier.id" in text
    assert column_kind(column) == "relation"


def test_merge_recall_promotes_table_with_field_evidence():
    tables = [
        {"table_name": "a", "table_comment": "表 A"},
        {"table_name": "b", "table_comment": "表 B"},
    ]
    fields = [
        {"table_name": "b", "column_name": "code", "column_kind": "business",
         "column_comment": "编码", "data_type": "varchar(32)"},
        {"table_name": "b", "column_name": "name", "column_kind": "business",
         "column_comment": "名称", "data_type": "varchar(64)"},
        {"table_name": "b", "column_name": "status", "column_kind": "business",
         "column_comment": "状态", "data_type": "tinyint"},
    ]
    hits = merge_recall(tables, fields, limit=2)
    assert hits[0].table == "b"
    assert len(hits[0].fields) == 3
    assert hits[0].coverage == 1.0


def test_merge_recall_without_fields_keeps_stage1_order():
    tables = [
        {"table_name": "a", "table_comment": ""},
        {"table_name": "b", "table_comment": ""},
    ]
    hits = merge_recall(tables, [], limit=2)
    assert [hit.table for hit in hits] == ["a", "b"]


def test_technical_field_gets_lower_weight():
    """created_at 排第 0（1.0 * 0.7 = 0.7）仍然高于排第 1 的业务字段（0.5），
    所以靠的不是乘系数，而是排序键把 technical 沉底。"""
    tables = [{"table_name": "a", "table_comment": ""}]
    fields = [
        {"table_name": "a", "column_name": "created_at", "column_kind": "technical",
         "column_comment": "创建时间", "data_type": "datetime"},
        {"table_name": "a", "column_name": "amount", "column_kind": "business",
         "column_comment": "金额", "data_type": "decimal(12,2)"},
    ]
    hits = merge_recall(tables, fields, limit=1)
    assert hits[0].fields[0].column == "amount"
    assert hits[0].field_score == 0.5      # 取业务字段的权重，不被技术字段顶替
    assert hits[0].coverage == 1 / 3       # technical 不计入覆盖度


def test_field_score_uses_global_rank_not_table_rank():
    """5 个 a 表字段 + 1 个 b 表字段：b 的字段排全局第 5，得分必须远低于 1.0。
    若按表内位置归一化，b 的第一名会拿满 1.0，这条断言会失败。"""
    tables = [{"table_name": "a"}, {"table_name": "b"}]
    fields = [
        {"table_name": "a", "column_name": "c%d" % i, "column_kind": "business"}
        for i in range(5)
    ]
    fields.append({"table_name": "b", "column_name": "code", "column_kind": "business"})

    hits = merge_recall(tables, fields, limit=2)
    by_table = {hit.table: hit for hit in hits}
    assert by_table["a"].field_score == 1.0
    assert by_table["b"].field_score < 0.3


def test_format_recall_shows_summary_and_truncation_note():
    from app.sqlcodeorchestrator.sql.recall import FieldHit, TableHit
    from app.sqlcodeorchestrator.sql.tools import _format_recall

    hit = TableHit(
        table="supplier",
        comment="供应商主表",
        summary="表 supplier —— 供应商主表；主键 id",
        table_score=1.0,
        field_score=1.0,
        coverage=1.0,
        fields=[FieldHit("supplier", "supplier_code", "供应商编码", "varchar(32)",
                         "business", 1.0, "")],
        final_score=1.0,
    )
    text = _format_recall("供应商编码在哪个表", [hit])
    assert "表说明：" in text
    assert "supplier_code" in text
    assert "supplier_code (varchar(32))：供应商编码  [1.00]" in text  # 字段分数要保留
    assert text.index("supplier_code") < text.index("表说明：")       # 表说明在字段之后
    assert "[1.00]" in text          # 分数不许被表头截断吃掉

    many = [hit] * 40                # 40 条 ≈ 4.6k 字符，必然超过 4000
    assert "结果已截断" in _format_recall("q", many)
```

另外保留并迁移现有断言：

- `test_build_documents_truncates_by_utf8_bytes` → `table_index.build_documents` + `column_index.build_documents`；
- `test_chunk_text_splits_overlong_single_line` → 删除，不再切块，改为断言 `summary_text` / `field_text` 按字节截断；
- `test_texttosql_tools.py` 中对 `_merge_table_chunks` / `_rrf_fuse` 的引用 → 改为 `merge_recall`。

#### 同步链路单测（`tests/test_texttosql_sync.py`）

对应 §6.9 的六条同步验收，全部不连 Milvus / MySQL。项目没有装 `pytest-asyncio`（见 `backend/pyproject.toml` 的 dev 依赖），异步用例统一用 `asyncio.run()`，与 `test_texttosql.py:118` 的现有写法一致。

```python
"""同步链路单测：内容哈希、增量判定、删除与失败顺序、幂等。全部不连 Milvus / MySQL。"""

import asyncio

from app.sqlcodeorchestrator.sql import column_index, index_common, table_index
from app.sqlcodeorchestrator.sql.render import render_column_doc, render_table_summary
from app.sqlcodeorchestrator.sql.schemas import (
    ColumnProfile,
    RelationProfile,
    SampleRow,
    TableProfile,
)
from app.sqlcodeorchestrator.sql.service import (
    _column_content_hash,
    _table_content_hash,
)

SIG = "bge-m3/1024"
DIM = 8


def _profile() -> TableProfile:
    return TableProfile(
        table="po_order",
        comment="采购订单主表",
        primary_key=["id"],
        columns=[
            ColumnProfile(name="id", data_type="bigint", comment="主键", is_primary=True),
            ColumnProfile(name="order_no", data_type="varchar(32)", comment="采购订单号"),
            ColumnProfile(name="supplier_id", data_type="bigint", comment="供应商ID", is_foreign=True),
            ColumnProfile(name="created_at", data_type="datetime", comment="创建时间"),
        ],
        relations=[
            RelationProfile(
                column="supplier_id",
                target_table="supplier",
                target_column="id",
                kind="foreign_key",
                confidence=1.0,
            )
        ],
    )


# ---------------------------------------------------------------- §6.9-1 哈希稳定性

def test_content_hash_ignores_data_dimensions():
    base = _profile()
    assert _table_content_hash(base, SIG) == _table_content_hash(base, SIG)
    assert _column_content_hash(base, SIG) == _column_content_hash(base, SIG)

    noisy = _profile()
    noisy.row_count = 987654
    noisy.time_range = "2020-01 ~ 2026-12"
    noisy.samples = [SampleRow(values={"order_no": "PO-0001"})]
    noisy.columns[1].enum_values = {"0": 12345, "1": 67890}
    noisy.columns[1].sample_values = ["PO-0001", "PO-0002"]

    assert _table_content_hash(noisy, SIG) == _table_content_hash(base, SIG)
    assert _column_content_hash(noisy, SIG) == _column_content_hash(base, SIG)


def test_content_hash_tracks_structure_and_embedding_signature():
    base = _profile()

    # 关键字段的注释变了：两级都要重灌
    commented = _profile()
    commented.columns[1].comment = "改过的订单号"
    assert _table_content_hash(commented, SIG) != _table_content_hash(base, SIG)
    assert _column_content_hash(commented, SIG) != _column_content_hash(base, SIG)

    # 类型只出现在字段文档里（关键字段有注释时表摘要用注释兜底），只影响字段级
    retyped = _profile()
    retyped.columns[1].data_type = "varchar(64)"
    assert _column_content_hash(retyped, SIG) != _column_content_hash(base, SIG)

    # 换 embedding 签名：两级都要重灌
    assert _table_content_hash(base, "bge-m3/768") != _table_content_hash(base, SIG)
    assert _column_content_hash(base, "bge-m3/768") != _column_content_hash(base, SIG)


# ---------------------------------------------------------------- §6.9-2 列顺序无关

def test_content_hash_is_column_order_independent():
    base = _profile()
    shuffled = _profile()
    shuffled.columns = list(reversed(shuffled.columns))
    assert _column_content_hash(shuffled, SIG) == _column_content_hash(base, SIG)
    assert render_table_summary(shuffled) == render_table_summary(base)


# ---------------------------------------------------------------- §6.9-3 增量判定

def test_pending_decision_matches_hash_inequality():
    """pending 与否等价于「库里指纹 != 新算哈希」，这里把六种变更逐个走一遍。"""
    base = _profile()
    stored_table = _table_content_hash(base, SIG)
    stored_column = _column_content_hash(base, SIG)

    def pending(profile):
        return (
            stored_table != _table_content_hash(profile, SIG),
            stored_column != _column_content_hash(profile, SIG),
        )

    # 只改表注释：两级都 pending
    commented = _profile()
    commented.comment = "采购订单主表（含退货）"
    assert pending(commented) == (True, True)

    # 只改 technical 字段的注释：进不了 _summary_fields，只有字段级 pending
    minor = _profile()
    minor.columns[3].comment = "记录创建时刻"
    assert pending(minor) == (False, True)

    # 只改样例 / 枚举计数：两级都不 pending
    noisy = _profile()
    noisy.columns[1].enum_values = {"0": 1, "1": 2}
    noisy.samples = [SampleRow(values={"order_no": "PO-9"})]
    assert pending(noisy) == (False, False)


# ---------------------------------------------------------------- §6.9-4/5/6 失败顺序、幂等、删除

class _FakeClient:
    def __init__(self):
        self.calls: list[str] = []
        self.upserted: list[dict] = []

    async def upsert(self, collection_name, data):
        self.calls.append("upsert")
        self.upserted.extend(data)

    async def flush(self, collection_name):
        self.calls.append("flush")

    async def load_collection(self, collection_name):
        self.calls.append("load")


def _patch_common(monkeypatch, client, *, embed=None, delete=None):
    async def _get_client():
        return client

    async def _ensure(*args, **kwargs):
        return None

    async def _embed(texts):
        if embed is not None:
            return embed(texts)
        return [[0.0] * DIM for _ in texts]

    async def _delete(client_, collection, database, tables):
        if delete is not None:
            return delete(client_, collection, database, tables)
        return 0

    monkeypatch.setattr(index_common, "get_client", _get_client)
    monkeypatch.setattr(index_common, "ensure_collection", _ensure)
    monkeypatch.setattr(index_common, "embed_texts", _embed)
    monkeypatch.setattr(index_common, "delete_tables", _delete)
    for module in (table_index, column_index):
        monkeypatch.setattr(
            module,
            "get_milvus_config",
            lambda: {
                "url": "", "token": "", "db_name": "default",
                "table_collection": "t_v2", "column_collection": "c_v1",
            },
        )
        monkeypatch.setattr(
            module,
            "get_embedding_config",
            lambda: {"model": "m", "dim": DIM, "api_key": "", "base_url": ""},
        )


def _items():
    profile = _profile()
    return {
        "table": [
            {
                "table_name": profile.table,
                "table_comment": profile.comment,
                "summary_text": render_table_summary(profile),
                "related_tables": ["supplier"],
            }
        ],
        "column": [
            {
                "table_name": profile.table,
                "table_comment": profile.comment,
                "column_name": column.name,
                "comment": column.comment,
                "data_type": column.data_type,
                "column_kind": "business",
                "is_primary": column.is_primary,
                "is_foreign": column.is_foreign,
                "field_text": render_column_doc(profile, column),
            }
            for column in profile.columns
        ],
    }


def test_embed_failure_leaves_index_untouched(monkeypatch):
    """I2：embedding 失败时不执行 delete，旧索引原样保留。"""
    client = _FakeClient()
    deleted = []

    def _boom(texts):
        raise RuntimeError("embedding 服务不可用")

    def _record(client_, collection, database, tables):
        deleted.append(tables)
        return 1

    _patch_common(monkeypatch, client, embed=_boom, delete=_record)
    items = _items()

    try:
        asyncio.run(table_index.sync_tables("wms", items["table"]))
    except RuntimeError as exc:
        assert "embedding" in str(exc)
    else:
        raise AssertionError("embed 失败必须整级抛出")

    assert deleted == []
    assert client.calls == []


def test_delete_failure_blocks_upsert(monkeypatch):
    """§6.5：删除失败不吞，整级失败，不允许继续 upsert 写出新旧并存的幽灵行。"""
    client = _FakeClient()

    def _boom(*args, **kwargs):
        raise RuntimeError("删除失败")

    _patch_common(monkeypatch, client, delete=_boom)
    items = _items()

    try:
        asyncio.run(table_index.sync_tables("wms", items["table"]))
    except RuntimeError:
        pass
    else:
        raise AssertionError("delete 失败必须整级抛出")

    assert "upsert" not in client.calls


def test_sync_is_idempotent_and_delete_covers_removed_tables(monkeypatch):
    """I6 + §6.9-6：同一批输入重复执行，id 集合与统计一致；removed_tables 进删除列表。"""
    client = _FakeClient()
    deleted = []

    def _record(client_, collection, database, tables):
        deleted.append((collection, database, list(tables)))
        return 1

    _patch_common(monkeypatch, client, delete=_record)
    items = _items()

    first = asyncio.run(
        table_index.sync_tables("wms", items["table"], removed_tables=["old_table"])
    )
    first_ids = sorted(row["id"] for row in client.upserted)
    client.upserted.clear()
    second = asyncio.run(
        table_index.sync_tables("wms", items["table"], removed_tables=["old_table"])
    )
    second_ids = sorted(row["id"] for row in client.upserted)

    assert first_ids == second_ids
    assert first["documents"] == second["documents"] == 1
    assert deleted == [
        ("t_v2", "wms", ["po_order", "old_table"]),
        ("t_v2", "wms", ["po_order", "old_table"]),
    ]


def test_column_sync_dedups_table_count_and_deletes_whole_table(monkeypatch):
    """items 是字段行：tables 必须按表去重，删除列表必须覆盖整表（删列后不留残留行）。"""
    client = _FakeClient()
    deleted = []

    def _record(client_, collection, database, tables):
        deleted.append((collection, list(tables)))
        return 1

    _patch_common(monkeypatch, client, delete=_record)
    items = _items()

    result = asyncio.run(
        column_index.sync_columns("wms", items["column"], removed_tables=["dropped"])
    )

    assert result["tables"] == 1          # 4 条字段行不是 4 张表
    assert result["documents"] == 4
    # sync_columns 传的是未去重的原始列表，去重由 index_common.delete_tables 里的
    # dict.fromkeys 负责；这里断言原始入参，确认整表都在删除范围内
    assert deleted == [("c_v1", ["po_order"] * 4 + ["dropped"])]
```

### 10.2 集成测试（可选，环境变量开关）

设置 `TEXTTOSQL_TEST_MILVUS=1` 时执行：

1. 建两级 collection；
2. 写入 2 张表、6 个字段；
3. 断言一级命中正确表；
4. 断言二级只在候选表内命中预期字段；
5. 清理 collection。

### 10.3 验收指标

用 50 条真实问题做离线评测（每条标注 gold table + gold column）：

| 指标 | 目标 | 测量方式 |
| --- | --- | --- |
| 表级 Recall@3 | ≥ 0.90 | gold table 是否在前 3 张 |
| 字段级 Recall@5 | ≥ 0.80 | gold column 是否在该表的 5 个字段内 |
| 空结果率 | ≤ 5% | 返回 0 张表的比例 |
| P95 检索耗时 | ≤ 1.5 s | 不含模型调用，仅两级 Milvus + embedding |
| 降级率 | ≤ 1% | 日志中非 hybrid 策略占比 |

上线前先跑一遍旧链路作为基线，重点看「字段级问题」和「口语化表定位」两类样本的提升。

---

## 11. 上线步骤

1. **合入渲染与索引模块**：新增 `render_table_summary` / `render_column_doc`、`index_common.py`、`table_index.py`、`column_index.py`、`recall.py`，旧 `vector_index.py` 暂时保留但不再被工具调用。
2. **加数据库列**：执行 Alembic migration，新增 `column_vector_fingerprint`，默认空串。
3. **建新 collection**：部署后首次调用 `POST /texttosql/vector-index`，同时建 `texttosql_table_docs_v2` 与 `texttosql_column_docs_v1` 并全量写入。
4. **切换工具**：`texttosql_search_docs` 改调 `recall.search()`，**必须保留 try/except 与 limit 钳制**（见 §9.7）；同时把 `tools.py:39` 的 `from . import vector_index` 换成 `from . import recall`。观察日志中的降级、命中数、耗时。
5. **影子比对**：旧 `search_table_docs()` 保留一周，由离线脚本**直接调用**它（工具已经改调 `recall.search()`，不会再走到旧函数），对同一批 query 记录新旧结果，人工抽查 50 条，确认表级 Top3 没有倒退。
6. **清理**：稳定两周后删除旧 `vector_index.py`、旧 collection、旧测试；`MILVUS_COLLECTION` 兼容变量保留一个版本号周期。**删文件前先按 §8.1 末尾的清理清单逐项摘掉导入点**（`tools.py:39`、`tools.py:5`、`service.py:242/390/529`、`config.py` 的 `collection` 键、两处测试导入），漏一处就是 `ModuleNotFoundError`，而且是启动即崩。

回滚：

- **回滚代码即可**：旧代码读 `MILVUS_COLLECTION`，默认就指向旧 collection，旧索引完好，不需要改任何环境变量；
- 不要把新代码指到旧 collection：旧 collection 没有 `summary_text`，`sync_tables` 会在 upsert 时报字段不存在；
- 旧 collection 在新链路验证期间不删除；
- 新 collection 可随时 drop，不影响画像库。

---

## 12. 风险与取舍

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 字段级噪声 | 通用字段（`remark`、`create_time`）在每张表都命中，导致排序失真 | technical 乘 0.7 且排序时沉底；覆盖度只数非技术字段；字段得分按全局排名归一化（不是表内）；只取每表前 5 个字段；用评测集调权重 |
| 二级过度提权 | 一级排名靠后的表因字段命中被抬到第一 | 二级只覆盖前 6 张表；必要时把权重改成 `0.65 / 0.25 / 0.1`（合计仍为 1.0） |
| 两套 collection 运维成本 | 多一次建表、加载、备份 | collection 名走环境变量；提供 `/vector-index` 一键重建 |
| 字段文档数量大 | 34 张表约 800 条，embedding 请求变多 | `EMBED_BATCH=64`；只对指纹变化的表重灌 |
| 表级摘要信息不足 | 精简后可能丢掉长尾字段线索引 | 保留最多 10 个关键字段；`describe_table` 仍可看全表 |
| 中文 BM25 效果 | Milvus 默认 analyzer 对中文分词有限 | 先保持现状；若 Milvus 2.5 的 chinese analyzer 可用，再单独评估切换并重建 |
| 内容哈希变化 | 首次上线所有表重灌一次 | 34 张表成本可控；在发布说明中注明 |
| 字段改名/删除 | 旧字段文档残留 | 每次同步先按 `table_name` 删除整表旧字段，再 upsert |

关键取舍：

- **不切块**：表摘要与字段描述都控制在 1KB 内，一表一条、一列一条，换来 ID 稳定和排序简单；如果未来单表字段超过 300 个，再考虑按字段组分块。
- **索引文本去样例**：牺牲少量「按具体值找字段」的召回，换取内容稳定与数据不外发；确有需要时，用 `texttosql_query` 直接查数据。
- **二级不越级**：正常链路只在一级候选表内找字段，避免两级退化成「一次全局字段检索」；只有一级为空时才全局兜底。

---

## 13. 待确认

1. 生产 Milvus 版本是否 ≥ 2.5，并已启用 BM25 函数与 `VARIABLE` 长度字段？当前代码假设 2.5+。
2. 字段级召回是否允许「越级」引入一级之外的表？本设计默认不允许，只在一级为空时兜底。
3. 是否有可用的中文 analyzer？若有，建议两级 collection 都显式配置，避免 BM25 对中文按单字切分。
4. embedding 服务单次批量上限是多少？当前按 64 条一批，必要时调小。
5. 离线评测集的 50 条问题由谁提供、gold column 如何标注？这决定权重 `0.6/0.3/0.1` 是否需要调整。
