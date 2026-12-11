# wms 库适用 CodeReAct 的场景清单

> 数据来源：直连本地 `wms` 库（MySQL `127.0.0.1:3306`）实测，34 张表。
> 记录时间：2026-12-07。文中所有数字均为当次实测值，可作为回归基线。

## 一、为什么现有 TextToSQL 工具不够

现有四个工具（`backend/app/sqlcodeorchestrator/sql/tools.py`）是「问一次—看一段文本—再问一次」的单步模式，受三条硬约束：

| 约束 | 位置 | 影响 |
|---|---|---|
| 单次查询最多 50 行 | `QUERY_ROW_LIMIT = 50` | 无法拉全量做统计 |
| 单轮最多 5 次查询 | `max_calls=5` | 无法迭代探查 |
| 只允许单条只读 SELECT | `_validate_readonly` | 无法表达跨行状态递推 |
| 工具间无中间状态 | 结果只以文本回传 | 上一步的结果无法被下一步精确复用 |
| 导出只能落盘原始 SQL 结果 | `app/tools/excel_export.py` | 做不了多表拼接、衍生列、多 sheet |

CodeReAct 的差别：模型写代码做事，可以在一个沙箱里**分页取全量、保留中间 DataFrame、做递推与匹配算法、生成交付物**，而不是把每一步压进 50 行文本。

## 二、wms 库现状（实测事实）

| 事实 | 数值 |
|---|---|
| 表数 / 主流数据量 | 34 张；`se_order_entry` 23712 行、`sys_log` 19895、`cashier_record` 19762、`po_order_entry` 17893 |
| 时间跨度 | 2024-12 ~ 2026-12 |
| 单据规模 | `se_order` 7957 单，6 个店铺（10001–10006），每店约 1300 单 |
| 头 vs 分录金额 | 头 `SUM(entry_amount)` = 201,232,880.09；分录合计 = 257,811,300.80；**8000/8000 单全不相等（差约 22%）** |
| 出入库跨仓 | `wh_order` 5992 张，其中 **4023 张跨多仓**（同一 `bill_no` 多 `stock_no`） |
| 成本流水顺序 | `data_product_cost` 有 **2983 次「id 递增但 cost_date 回退」**；`cost_qty`/`cost_balance` 是结存快照，非流水累加 |
| 支付流水对账 | `cashier_record.biz_no` 与 `rp_order`/`se_order`/`wh_order.bill_no` **命中 0 条** |
| 支付流水规模 | 20000 行；`pay_status` 三态（支付成功 9913 / 已退款 5129 / 已关闭 4958），`trade_class` 四类（消费/退款/提现/转账） |
| 字典缺失 | `data_product.type` 为 1–20 数字串，`sys_dict` 无对应类型（只有 `seed_type_*`、`cms_*`、`sys_*` 等） |
| 层级数据 | `data_category` 1000 行（50 个顶级）；`sys_menu` 1000 行（35 个顶级） |
| 库约束 | `only_full_group_by` 开启，聚合 SQL 易报 1055 |
| 商品与成本 | `data_product` 2000 行（`no` 190001–192000）；`data_product_cost` 8034 行，覆盖 1966 个商品 |

## 三、场景清单

### 场景 1：单据头与分录金额口径对账

- **典型问法**：「这个月销售单的金额到底以哪个字段为准？为什么报表和明细差这么多？」
- **为什么必须 CodeReAct**：需要逐单算差、按差异率分桶、按店铺/月份切片、抽样反查明细，8000 单远超「5 次 × 50 行」的预算。
- **执行步骤**
  1. 分页拉全量 `se_order` 与 `se_order_entry` 聚合；
  2. 构造 diff 列，按绝对差/差异率分桶；
  3. 分桶后按 `shop_no`、`bill_date` 月份、`bill_type` 切片；
  4. 抽 TOP 差异单，回查其分录明细；
  5. 输出「差异集中在哪类单据/哪个字段口径」的可复现结论。
- **成功判定**：结论必须与 201,232,880.09 / 257,811,300.80 两个总数吻合，并能列出至少 10 张差异单号。

### 场景 2：移动加权平均成本的时序重算与校准

- **典型问法**：「商品 190002 现在的结存成本对不对？哪几个商品成本算错了？」
- **为什么必须 CodeReAct**：成本单价依赖**按时间排序的跨行递推**（上一行结存金额 + 本次入库金额 / 结存数量），且表中 `cost_date` 与 `id` 顺序不一致（2983 处回退）。单条 SQL 无法表达这种状态传递；窗口函数只能取相邻行，做不到分支递推。
- **执行步骤**
  1. 按 `(product_no, cost_date, id)` 重排流水；
  2. Python 递推重算 `cost_qty` / `cost_balance` / `cost_price`，区分 PURCHASE / SALE / ADJUST；
  3. 与库内快照逐行比对；
  4. 输出偏差 TOP20 与错误类型分布。
- **成功判定**：重算行数 = 8034；自检 `cost_amount == cost_price * cost_qty` 偏差为 0（当前实测 0 偏差，作为基线回归）。

### 场景 3：微信 / 支付宝流水与业务单据对账

- **典型问法**：「帮我核对 2026 年 10 月的支付流水，哪些收款没对上单据，有没有重复退款？」
- **为什么必须 CodeReAct**：`biz_no` 与任何单据表都 0 命中，只能靠 `txn_no` + 时间窗 + 金额容差做模糊匹配；还要处理 `pay_amount` 正负混号、`pay_status` 三态、`trade_class` 四类。这是匹配算法问题，不是 SQL 问题。
- **执行步骤**
  1. 两侧各拉目标时间窗数据；
  2. 按金额 ± 容差 + 时间窗做一对一匹配（贪心或匈牙利）；
  3. 输出已匹配 / 多对多 / 单边孤儿三个清单；
  4. 单独扫 `trade_class='退款'` 的重复 `txn_no`。
- **成功判定**：匹配率、未匹配金额合计、重复退款条数三项可独立复算；已退款 5129 笔、已关闭 4958 笔须被明确计入或显式排除。

### 场景 4：一单多仓的库存分摊与成本归属

- **典型问法**：「调拨单跨仓的 4023 张单，成本应该怎么摊到各仓？和成本流水对得上吗？」
- **为什么必须 CodeReAct**：要先按 `bill_no` 取全部分录、按数量或金额权重分摊、再与 `data_product_cost.relate_no` 交叉校验。中间结果必须保留到下一步，而工具之间是无状态的。
- **执行步骤**
  1. 取跨仓单清单（同 `bill_no` 多 `stock_no`）；
  2. 逐单分摊并落地中间 DataFrame；
  3. 与成本流水 join；
  4. 输出「分摊口径 + 差异单清单」。
- **成功判定**：分摊后各仓数量合计 = 单据头 `total_qty`（逐单 100% 通过）；差异单数量可复算。

### 场景 5：经营分析报表与交付物

- **典型问法**：「做一份按店铺 × 品类的月度销售分析，含同比环比、占比、TOP20，导出 Excel。」
- **为什么必须 CodeReAct**：`texttosql_query` 每次至多 50 行、一轮至多 5 次；`excel_export` 只能把单条 SQL 结果原样落盘，做不了多表拼接、衍生列、多 sheet、图表。
- **执行步骤**
  1. 多轮取数（销售、采购、出入库）；
  2. `pandas` 做透视、同比环比、ABC 分级、结构占比；
  3. 单表用 `save_excel(rows, name, title=...)`（与主 agent 导出格式一致），多 sheet / 折线图用 `openpyxl` / `matplotlib` 自己写；
  4. 返回文件名与关键结论。
- **成功判定**：报表各店合计与其 `se_order` 聚合一致；文件可打开且 sheet 数与声明一致。

### 场景 6：数据质量巡检与字典 / 层级补全

- **典型问法**：「跑一遍体检：孤儿分录、重复单号、负数量、未来日期、状态不一致，顺便把品类树和商品类型字典补出来。」
- **为什么必须 CodeReAct**：健康指标是**多指标 × 多表 × 阈值**组合，需按结果动态决定下一个检查项（真 ReAct 分支）；`data_category`、`sys_menu` 要递归构树，`data_product.type` 缺字典还需现场对齐 `sys_dict`。
- **执行步骤**
  1. 一次跑完固定巡检脚本；
  2. 按失败项动态追加探查；
  3. 构建树路径与深度；
  4. 输出现状盘点 + 整改清单。
- **成功判定**：以下基线可直接当断言 —— 孤儿分录 0、重复单号 0、负数量 0、`shop_no` 越界 0；成本流水乱序必须报告 2983 条（证明扰动检测真的跑到了）。

## 四、安全与脱敏边界

CodeReAct 需要读取 `cashier_record.target_account`、`data_consumer.phone`、`cashier_salary.user_name` 等原始字段，而现有 `texttosql_query` 依赖 `profiler.mask_value` 逐列脱敏（`backend/app/sqlcodeorchestrator/sql/tools.py` 的 `_cell` / `_format_rows`）。

建议：

- 代码执行器只向模型暴露**沙箱内的聚合结果**，明细行不进上下文；
- 场景 2 / 3 需要未脱敏数据才能算准，但输出仍走脱敏；
- 明细导出（Excel）继续复用现有脱敏链路，避免绕过边界；
- 执行器侧仍须复用 `_validate_readonly`，保持「只读、单库、语句超时」三条约束。

实现侧的对应保障（与上面对着看）：
- `runner.py` 的 `q()` 走 `codereact/sqlguard.validate_readonly`（与 `app/sqlcodeorchestrator/sql/tools.py` 的实现由 `tests/test_codereact_parity.py` 钉死一致）；
- 回传文本统一过 `masking.redact_text`：列语义脱敏之外，数据库密码这类登记过的密钥一律替换成 `***`；
- 沙箱默认禁止网络与子进程，文件只能写进本次产物目录、读不到 `.env`/私钥；
- 结果走文件协议，用户代码往 stdout 写垃圾不会打坏整次运行。

## 五、接入（MCP）

codereact 以 MCP server 形式提供三个工具（`describe_dataset` / `run_code` / `get_artifact`），
入口脚本 `codereact-mcp`（等价 `python -m codereact.server`）。两种传输：

`describe_dataset(table)` 只按表名看实时字段、行数与脱敏样例，**不做表定位**：表定位由主
agent 的 `texttosql_search_docs`（向量 + BM25 混合检索）完成，命中表名写进任务书；子代理
字段口径拿不准时用它核对，避免拿过期画像写代码。脚本内的 `tables()` / `describe()` 是另一条
路径（走执行预算）。

**1. streamable HTTP（容器部署，产品链路唯一方式）**

`CODEREACT_MCP_TRANSPORT=streamable-http` 启动后监听 `http://<host>:<port><path>`
（默认 `127.0.0.1:8765/mcp`）。所有请求（含 `/health`）都要求 `Authorization: Bearer $CODEREACT_TOKEN`，
未配置 token 直接拒绝启动。app 侧把 `CODEREACT_MCP_URL` 指向该地址即可。

`run_code` 同时返回两份内容：`content` 是给模型看的渲染文本（外部客户端行为不变），
`structuredContent` 是原始 `RunResult` —— app 侧的信封直接取后者，不解析文本。

每个工具都带 `meta.codereact/kind`（`run` / `describe` / `artifact`）：客户端据此决定挂哪些工具、
哪些结果要记进运行事实。**工具名、参数、默认值、描述都由服务端决定**，app 只按
`list_tools` 的发现结果生成工具面，所以服务端加工具/改参数不需要改 app。

会话隔离走请求头 `X-CodeReAct-Session`（stdio 无该头 = 进程级单会话），不占工具参数——
会话标识对模型是噪音，也不该出现在 schema 里。

**2. stdio（外部 MCP 客户端）**

```json
{
  "mcpServers": {
    "codereact": {
      "command": "codereact-mcp",
      "args": [],
      "cwd": "backend/",
      "env": {
        "CODEREACT_DATABASE_URL": "mysql+pymysql://readonly:***@127.0.0.1:3306/wms"
      }
    }
  }
}
```

安装：`pip install -e ".[codereact]"`（主依赖已含 `mcp`；pandas/matplotlib 只给沙箱）。
`cwd` 指向 `backend/`，server 自身与沙箱子进程（`python -m codereact.runner`）都要能 import 到 `codereact` 包。

### 环境变量

沙箱有**自己的配置文件** `backend/codereact/.env`（模板：`codereact/.env.example`），
不读 `backend/app/.env`。优先级：真实进程环境变量 > `codereact/.env`；
配置文件位置可用 `CODEREACT_ENV_FILE` 指向别处（容器挂载时用）。

| 变量 | 侧 | 作用 | 默认 |
|---|---|---|---|
| `CODEREACT_MCP_URL` | app | MCP 端点地址（streamable HTTP） | `http://127.0.0.1:8765/mcp` |
| `CODEREACT_TOKEN` | app / 沙箱 | 两侧共用的 Bearer token；沙箱侧未设置则拒绝启动 | —— |
| `CODEREACT_ARTIFACT_DIR` | app / 沙箱 | 共享产物卷在两侧的挂载点（各自配置） | `<backend>/var/codereact` |
| `CODEREACT_ENV_FILE` | 沙箱 | 配置文件路径（默认 `backend/codereact/.env`） | —— |
| `CODEREACT_MCP_TRANSPORT` | 沙箱 | `stdio` / `streamable-http` | `stdio` |
| `CODEREACT_MCP_HOST` / `CODEREACT_MCP_PORT` / `CODEREACT_MCP_PATH` | 沙箱 | 监听地址 | `127.0.0.1` / `8765` / `/mcp` |
| `CODEREACT_MCP_MAX_CONCURRENCY` | 沙箱 | 同时执行的 run 上限 | `4` |
| `CODEREACT_DATABASE_URL` | 沙箱 | 目标库连接串（优先级最高） | —— |
| `TEXTTOSQL_DATABASE_URL` | 沙箱 | 与 app 的 TextToSQL 共用只读账号 | —— |
| `APP_DATABASE_URL` | 沙箱 | 只有目标库、库名换成 `CODEREACT_DB` 时用 | —— |
| `CODEREACT_DB` | 沙箱 | 库名 | `wms` |
| `CODEREACT_RETENTION_HOURS` | 沙箱 | run 目录保留时长，`<=0` 表示不限时长 | `24` |
| `CODEREACT_MAX_RUNS` | 沙箱 | run 目录数量上限，超出删最老 | `100` |

`load_env()` 只在入口（`codereact-mcp` / `python -m codereact.runner`）显式调用，
不覆盖已有的环境变量；app 进程 import codereact 的部分模块时不会把沙箱凭据灌进环境。

产物默认只列**本次会话**（同一个 `session_id`）内创建的 run；
`get_artifact(name, include_history=True)` 才翻历史 run。超龄/超额的 run 目录会在每次
`run_code` 时顺手删掉，产物要留久请自行拷走或调大上面两个变量。

### 与产品对话链路的关系

产品链路统一走 MCP 客户端（没有 direct 直连分支）。texttosql 与 codereact 已合成为一个
Plan-ReAct 编排器（`backend/app/sqlcodeorchestrator/`，langgraph），主 agent 只看到一个
`data_orchestrator` 工具：

- 主 agent（`app/chat`）只做意图理解、下发「问题 + 已知口径 + 期望产出」、解释结论与追问；
  它不写 SQL、不写代码，也看不到执行报错；
- 编排器（`app/sqlcodeorchestrator`）先 `plan` 拆步骤，再逐步执行：口径明确的取数走 `sql` 节点
  （texttosql 的四个工具成为该节点的工具箱），多步计算/算法/出表走 `code` 节点
  （`app/sqlcodeorchestrator/code` 的 `run_task`：「写代码 → 沙箱执行 → 报错修复」闭环）；
- 只在三种情况触发 `replan`：缺数据、逻辑反转（真实数据与前提相反）、报错超限；
  每步成功只推进游标，不重新规划，避免 N 步 N 次额外模型调用；
- 代码代理的执行面是容器里的 MCP 端点（`app/sqlcodeorchestrator/code/mcp_hooks.py` 当客户端连
  `CODEREACT_MCP_URL`）：`run_code` 取 `structuredContent` 记进信封、`content` 回给模型；
  每次工具调用新建一次 MCP 会话（握手开销远小于一次 SQL），不把半死会话留在进程里；
- app 主进程**完全不 import `codereact` 包**：截断/排版/兜底打码规则是
  `app/sqlcodeorchestrator/code/rendering.py` 与 `masking.py` 里的逐字副本，由
  `tests/test_codereact_parity.py` 与沙箱侧对照钉死（改一边忘另一边会被测试拦下）；
- 语义不确定（口径/用哪张表）时子代理交回【待确认】问题，由编排器带入 `replan`，
  最终由主 agent 向用户追问，不替用户猜。

### 观测（Langfuse）

`run_task` 把主图的 callbacks 原样透传给子代理的**模型调用与工具调用**，所以
`analyze_data` 下面能看到：第几轮模型生成了什么代码、每次 `run_code` / `describe_dataset`
的输入与输出。工具 span 的 output 就是渲染后的运行报告（执行成功/失败、`sql_calls`、
耗时、产物清单、最后一次错误），metadata 带 `langfuse_session_id`、`code_agent_tool`、
`code_agent_attempt`。

沙箱容器内部**不在**这条 trace 里：SQL 明细、子进程、产物内容发生在另一个进程，
MCP 传输不携带 Langfuse 上下文。需要再往下钻时，得在容器里接 OTel 并把
`traceparent` 透传进 MCP 请求头（当前未实现）。

### 运行日志（本地 JSONL）

每次 `data_orchestrator` 调用都会在 `backend/var/logs/sqlcodeorchestrator/` 下写一个
`run-<时间>-<run_id>.jsonl`，逐行记录：

- `run_start`：问题、口径、期望产出、session_id；
- `node_start` / `node_end`：节点名 + 它看到的**完整 state** + 返回的 update + 耗时；
- `node_error`：节点抛出的异常（业务失败仍走 `node_end` 的 update）；
- `run_end`：最终完整 state + `stop_reason` / `replans` / 执行次数。

目录按修改时间只保留最近 200 个文件；`SQLCODE_LOG=0` 关闭，`SQLCODE_LOG_DIR` 改目录
（与 `backend/var/logs/codereact` 同根，部署时挂一个目录即可）。

排查示例：

```bash
tail -f backend/var/logs/sqlcodeorchestrator/run-*.jsonl
jq 'select(.node=="sql") | {seq, event, state: .state.plan}' <run 文件>
```

### 容器部署（沙箱与 app 分进程 / 分容器）

沙箱容器装 `.[codereact]`，以 MCP streamable HTTP 启动。配置二选一：

```bash
# 方式 A：挂/拷 codereact/.env 进容器，再用 CODEREACT_ENV_FILE 指过去
docker run -v /srv/codereact/.env:/etc/codereact/.env:ro \
           -e CODEREACT_ENV_FILE=/etc/codereact/.env \
           ... codereact-mcp

# 方式 B（推荐）：不挂文件，直接注入环境变量（优先级高于文件）
CODEREACT_MCP_TRANSPORT=streamable-http \
CODEREACT_MCP_HOST=0.0.0.0 \
CODEREACT_MCP_PORT=8765 \
CODEREACT_TOKEN=<与 app 侧一致> \
CODEREACT_ARTIFACT_DIR=/var/codereact \
CODEREACT_DATABASE_URL=<只读账号连接串> \
codereact-mcp
```

两种方式都不读 `backend/app/.env`：沙箱的库账号、token、监听地址与 app 服务是两套配置。

app 主进程只配 `CODEREACT_MCP_URL=http://<容器地址>:8765/mcp` 与同一个
`CODEREACT_TOKEN`；主进程不再需要 `pymysql` / `pandas`。`data_orchestrator` 以目标库
连通性决定是否挂载：沙箱端点不可达时 SQL 步骤仍可用，code 步会失败并进入重规划。

| 端点 | 作用 |
|---|---|
| `POST /mcp` | MCP streamable HTTP 传输（三个工具都在这里） |
| `GET /health` | 容器探活，同样要求 Bearer |

- 服务默认 `stateless_http=True`：不依赖上一次请求建立的会话状态，便于放在负载均衡后面；
- 并发 run 由 `CODEREACT_MCP_MAX_CONCURRENCY` 限制（默认 4），超出排队而不是把内存打满；
- 来源限制与容器加固（无网 / 只读根 fs / 独立 uid / cgroup）仍是部署侧的事，
  MCP server 自己是软沙箱。

会话与产物：

- `session_id` 由 `ModelAgent.astream` 写进图上下文，经 `data_orchestrator → code 节点 → run_task → hooks`
  作为 MCP 请求头 `X-CodeReAct-Session` 带到沙箱；每个 run 目录落盘 `.session` 记录归属，
  不依赖进程内会话字典；
- app 侧 `GET /artifacts/download?session_id=&run_id=&name=` 先查 DB 会话归属，再比对
  `.session`，跨用户一律 404；信封里的产物是 markdown 下载链接，前端
  `ChatMarkdown` 拦截点击、带 Bearer 取 Blob 后触发下载；
- 两侧必须挂载同一份共享卷。若没有共享卷，需要把产物层换成对象存储 + 预签名 URL
  （当前实现按共享卷假设）。
