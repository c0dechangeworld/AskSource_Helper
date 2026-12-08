# wms 库适用 CodeReAct 的场景清单

> 数据来源：直连本地 `wms` 库（MySQL `127.0.0.1:3306`）实测，34 张表。
> 记录时间：2026-12-07。文中所有数字均为当次实测值，可作为回归基线。

## 一、为什么现有 TextToSQL 工具不够

现有四个工具（`backend/app/tools/texttosql.py`）是「问一次—看一段文本—再问一次」的单步模式，受三条硬约束：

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

CodeReAct 需要读取 `cashier_record.target_account`、`data_consumer.phone`、`cashier_salary.user_name` 等原始字段，而现有 `texttosql_query` 依赖 `profiler.mask_value` 逐列脱敏（`backend/app/tools/texttosql.py` 的 `_cell` / `_format_rows`）。

建议：

- 代码执行器只向模型暴露**沙箱内的聚合结果**，明细行不进上下文；
- 场景 2 / 3 需要未脱敏数据才能算准，但输出仍走脱敏；
- 明细导出（Excel）继续复用现有脱敏链路，避免绕过边界；
- 执行器侧仍须复用 `_validate_readonly`，保持「只读、单库、语句超时」三条约束。

实现侧的对应保障（与上面对着看）：
- `runner.py` 的 `q()` 走 `codereact/sqlguard.validate_readonly`（与 `app/tools/texttosql.py` 的实现由 `tests/test_codereact_parity.py` 钉死一致）；
- 回传文本统一过 `masking.redact_text`：列语义脱敏之外，数据库密码这类登记过的密钥一律替换成 `***`；
- 沙箱默认禁止网络与子进程，文件只能写进本次产物目录、读不到 `.env`/私钥；
- 结果走文件协议，用户代码往 stdout 写垃圾不会打坏整次运行。

## 五、接入（MCP client 配置）

codereact 以 MCP stdio server 形式提供三个工具（`describe_dataset` / `run_analysis` / `get_artifact`），
入口脚本 `codereact-mcp`（等价 `python -m codereact.server`）。任何支持 MCP 的客户端都可以挂：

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

安装：`pip install -e ".[codereact]"`（后端主依赖不需要 pandas/matplotlib/mcp）。
`cwd` 指向 `backend/`，server 自身与沙箱子进程（`python -m codereact.runner`）都要能 import 到 `codereact` 包。

### 环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `CODEREACT_DATABASE_URL` | 目标库连接串（优先级最高） | —— |
| `TEXTTOSQL_DATABASE_URL` | 与 app 的 TextToSQL 共用只读账号 | —— |
| `APP_DATABASE_URL` | 取 backend/.env 的连接，库名换成 `CODEREACT_DB` | —— |
| `CODEREACT_DB` | 库名 | `wms` |
| `CODEREACT_ARTIFACT_DIR` | 产物根目录 | `<backend>/var/codereact` |
| `CODEREACT_RETENTION_HOURS` | run 目录保留时长，`<=0` 表示不限时长 | `24` |
| `CODEREACT_MAX_RUNS` | run 目录数量上限，超出删最老 | `100` |

产物默认只列**本次会话**（MCP server 进程生命周期）内创建的 run；
`get_artifact(name, include_history=True)` 才翻历史 run。超龄/超额的 run 目录会在每次
`run_analysis` 时顺手删掉，产物要留久请自行拷走或调大上面两个变量。

### 与产品对话链路的关系

产品对话链路已经内置接入（不走 MCP 客户端），分工是「主 agent 下发任务书、代码代理闭环」：

- 主 agent（`app/chat`）只做意图理解、任务下发（`analyze_data` 工具，任务书 = 目标/背景口径/期望产出）、
  结果解释与追问；它不写代码、也看不到报错；
- 代码代理（`app/codeagent`）持有「生成代码 → 沙箱执行 → 报错修复」的完整闭环
  （`runner.run_task`，预算：模型 8 轮 / 执行 5 次 / 240 秒），修错过程不进主对话上下文，
  只回一个信封（结论 / 结构化结果 / 产物 / 【待确认】问题）；
- 代码代理的执行面就是本包的沙箱能力（`describe_dataset` / `run_code`，直连
  `codereact.sandbox`，不经 MCP stdio）；语义不确定（口径/用哪张表）时子代理交回
  【待确认】问题，由主 agent 向用户追问，不替用户猜。

MCP 形态（`codereact-mcp`）保留给外部客户端接入：配置见上方 mcpServers 示例，
六个场景也可以先在外部 MCP 客户端里跑通。

### 独立部署（沙箱与 app 分进程 / 分容器）

`CODEREACT_TRANSPORT=remote` 时，app 主进程不再直连 `codereact.sandbox`，改为调用
`codereact-http`（`codereact/http_server.py`，标准库 HTTP JSON 服务，零额外依赖）：

| 端点 | 作用 |
|---|---|
| `GET /health` | `available()` 探活；不通就不挂载 `analyze_data` |
| `POST /describe` | 表清单 / 表结构，返回 `{text}` |
| `POST /run` | 返回 `{rendered, result}`，`result` 是原始 `RunResult`（JSON-safe、已脱敏） |
| `POST /artifact` | 按会话取产物，返回 `{text}` |

所有端点要求 `Authorization: Bearer $CODEREACT_HTTP_TOKEN`；服务默认只监听
`127.0.0.1:8765`，来源限制由部署侧网络策略负责，容器加固（无网 / 只读根 fs /
独立 uid / cgroup）仍是外层的事。

| 变量 | 侧 | 作用 | 默认 |
|---|---|---|---|
| `CODEREACT_TRANSPORT` | app | `direct` / `remote` | `direct` |
| `CODEREACT_URL` | app | 沙箱 HTTP 地址 | `http://127.0.0.1:8765` |
| `CODEREACT_TOKEN` | app | 与沙箱侧 token 一致 | 空 |
| `CODEREACT_TIMEOUT_SECONDS` | app | HTTP 客户端超时 | `120` |
| `CODEREACT_ARTIFACT_DIR` | app / 沙箱 | 共享产物卷在两侧的挂载点（各自配置） | `<backend>/var/codereact` |
| `CODEREACT_HTTP_TOKEN` | 沙箱 | 服务鉴权 token，未设置则拒绝启动 | —— |
| `CODEREACT_HTTP_HOST` / `CODEREACT_HTTP_PORT` | 沙箱 | 监听地址 | `127.0.0.1` / `8765` |
| `CODEREACT_HTTP_MAX_CONCURRENCY` | 沙箱 | 同时执行的 run 上限 | `4` |

会话与产物：

- `session_id` 由 `ModelAgent.astream` 写进图上下文，经 `analyze_data → run_task → hooks`
  一路带到沙箱；每个 run 目录落盘 `.session` 记录归属，不依赖进程内会话字典；
- app 侧 `GET /artifacts/download?session_id=&run_id=&name=` 先查 DB 会话归属，再比对
  `.session`，跨用户一律 404；信封里的产物是 markdown 下载链接，前端
  `ChatMarkdown` 拦截点击、带 Bearer 取 Blob 后触发下载；
- 两侧必须挂载同一份共享卷。若没有共享卷，需要把产物层换成对象存储 + 预签名 URL
  （当前实现按共享卷假设）。

`direct`（默认）保持本机直连，适合本地开发，此时主进程需要 `pymysql`；
`remote` 时 `.[codereact]` 只装沙箱容器。灰度切换只改 `CODEREACT_TRANSPORT`，
`runner.run_task` / `analyze_data` / 主 agent 链路都不用动。
