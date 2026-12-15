# LangGraph Human-in-the-Loop 改造方案（v2.2）

> 日期：2026-12-15（v2.2）
> 状态：待评审
> 范围：主对话 ReAct 图的工具级审批（L1）。编排器的计划级审批（L2）只给结论与改造点，不在本期实现。
>
> v2 相对 v1 的实质变化（详见文末「v2 修订对照」）：
> 1. 暂停时**不写待审 gated 工具的 `chat_tool_calls` 行**，待审状态只放 `chat_interrupts`；审完才写工具行，避免「没有 tool_start 就没有行」的死结。暂停前已执行的普通工具行仍随 assistant 行落库。
> 2. `chat_interrupts` 增加 `assistant_message_id` 与 `context_json`；一轮只更新同一行 assistant，历史里不会出现两条同轮气泡。
> 3. 续跑上下文（thinking / tool_names / hitl_tools / agent_key）随中断落库，resume 原样回填。
> 4. `adelete_thread` 只在「本次续跑后没有新的 pending」时执行，二次中断不会被误删。
> 5. 迁移类型统一 `Integer`，`checkpointer` 生命周期改为 `async with`，前端改用 `message_id` 而不是不存在的 `turn_id`。
>
> v2.1 评审修正（详见文末「v2.1 评审修正」）：补上续跑工具事件预置、`hitl_tools` 首轮透传、`claim` 短事务提交、清扫幂等与心跳、删除归属校验、UTC 时间基准、记忆入队异常吞噬、`InterruptOut` 字段对齐、`segment_id` 续接与前端状态清理。
>
> v2.2 评审修正（详见文末「v2.2 评审修正」）：暂停前已执行的工具行不丢、正常/异常/无中断路径清理 checkpoint、过期 resume 正确置 `expired`、`_persist_normal` 幂等、续跑恢复记忆上下文、续跑 `segment_id` 逐行取、删除会话/轮次覆盖终态未删 thread、`ttl_seconds` 默认回退、`expires_at_iso` 统一 `Z`、`InterruptOut`/前端字段对齐、`forget_thread` 返回成功标记、`_when` 缺 context fail-closed、`list_pending` 事务与 `record_turn_usage` 累加语义。

## 0. 结论先行

不改现有流式架构，只在图上加四样东西：

1. `create_agent(..., checkpointer=<进程级 saver>)`：中断/续跑需要 checkpoint，这是 `interrupt()` 的硬前提。
2. `HumanInTheLoopMiddleware(interrupt_on=..., interrupt_mode="batched")`：langchain 1.5 自带，按工具名暂停，支持 approve / edit / reject / respond，无需手写图节点。
3. 新增 SSE 事件 `interrupt` / `interrupt_resolved` + 新端点 `POST /chat/resume`、`GET /chat/interrupts` + 表 `chat_interrupts`：把「暂停」变成一个可持久化、可刷新恢复、可审计的状态。
4. **改一次落库方式**：一轮问答只保留一条 assistant 行；暂停时先写这条行（允许空正文），审完再在原行上追加正文和工具行。这是 v2 最关键的一处，否则暂停/续跑会产出两条同轮气泡、`pending_approval` 行也写不出来。

一句话判断标准：**工具要执行前，人可以批/改/拒；一旦批了，图从断点继续跑，而不是重跑本轮。**

不做的事：不自研审批图节点、不在编排器内部塞 interrupt（见 §9.2，那条路走不通）、不改 `astream_events` 的事件消费方式（中断在事件流里表现为流自然结束，续跑靠状态快照）。

---

## 1. 目标与非目标

### 1.1 目标

| 编号 | 目标 | 判据 |
|---|---|---|
| G1 | 指定工具执行前暂停，前端可批准 / 修改参数 / 拒绝 | 三种决定都能让下一段文本继续产出 |
| G2 | 暂停状态落库，刷新页面或换标签页后仍可处理 | `GET /chat/interrupts?session_id=` 返回 pending 卡，`message_id` 能挂回气泡 |
| G3 | 与现有 SSE 协议兼容：老客户端不认识 `interrupt` 时不崩 | 前端 `applyEvent` 对未知 `type` 静默忽略（不抛错、不改状态） |
| G4 | 审批结果进入 `chat_tool_calls`，历史会话能看出「被拒了」「参数被改过」 | 消息接口的 `tool_calls[].status/decision` 返回正确值 |
| G5 | 可关闭：`HITL_ENABLED=0` 时行为与今天完全一致 | 不挂中间件、不建 checkpointer、不产 `interrupt` 事件 |

### 1.2 非目标

- 不做多级审批（一个人批完再给另一个人批）。
- 不做跨进程共享 checkpoint（单进程部署假设，见 §10）。
- 不把编排器内部 `plan` 节点的审批做进本期（L2，见 §9.2）。
- 不做 agent 级 `interrupt_mode` / `allowed_decisions`：中间件的这两项在构图时固定，一张图服务全池；本期它们是全局策略（§7.1）。

---

## 2. 现状锚点（改造落点）

| 能力 | 位置 | 与 HITL 的关系 |
|---|---|---|
| 图编译 | `backend/app/chat/chat_manager.py:393` `ModelAgent._build_agent()` | 加 checkpointer 与审批中间件 |
| `create_agent` 调用 | `backend/app/chat/chat_manager.py:458` | 多传 `checkpointer=` |
| 流式消费 | `backend/app/chat/chat_manager.py:605` `async for ev in self.agent.astream_events(...)` | 中断发生时事件流自然结束，不抛错 |
| 事件协议 | `backend/app/graph/stream_protocol.py` | 新增 `ev_interrupt` / `ev_interrupt_resolved` |
| 一轮编排与落库 | `backend/app/chat/service.py:44` `astream_chat()` | 暂停时写「半轮」；新增 `astream_resume()` |
| SSE 端点 | `backend/app/chat/router.py:110` | 新增 `/chat/resume`、`/chat/interrupts` |
| 工具声明 | `backend/app/graph/tools.py:62` `ToolSpec` | 加 `requires_approval`；补 `iter_tool_specs()` |
| 工具调用记录 | `backend/app/session/models.py:117` `ChatToolCall` | 加 `status` / `decision` |
| agent 配置 | `backend/app/agents/models.py:30` `tool_names_json` | 加 `hitl_json` |
| 生命周期 | `backend/app/main.py:31` `lifespan` | 打开/关闭 checkpointer、启动过期清扫 |

关键前提已在当前依赖里满足（实测）：`langgraph 1.2.24`、`langchain 1.5.2` 提供
`langchain.agents.middleware.HumanInTheLoopMiddleware`、`langgraph.types.interrupt/Command`、
`langgraph.checkpoint.memory.InMemorySaver`。`create_agent` 签名已含 `checkpointer`。
`langgraph-checkpoint-sqlite` / `aiosqlite` **当前未安装**，由 §6.9 的依赖清单补上。

### 2.1 中断在事件流里的样子（实测，非推测）

```python
# 一张带 HumanInTheLoopMiddleware 的图，astream_events(v2)
on_chat_model_start  ToolFake
on_chat_model_end    ToolFake
on_chain_stream      model
on_chain_end         model
on_chain_stream      LangGraph {'chunk': {'__interrupt__': (Interrupt(value=...),)}}
on_chain_end         LangGraph {'output': {...}}      # 流正常结束，不抛异常
# 之后
snap = await graph.aget_state(cfg)
snap.next == ('HumanInTheLoopMiddleware.after_model',)   # 实际停在这里，不是业务节点
snap.interrupts                                          # (Interrupt(...),) ← 权威来源
```

四条结论直接决定设计：

- 中断不会以异常形式冒出来，`service.py` 现有的 `except Exception` 分支不会被触发；
- **暂停时没有 `on_tool_start` / `on_tool_end`（指触发审批的这条 `AIMessage` 里的 gated 工具）**：中间件在 `after_model` 阶段就 `interrupt()` 了，工具还没进 `ToolNode`。因此不能靠事件流生成「待审批工具行」；待审信息只能从 `snap.interrupts` 取。注意同一轮更早的模型段里已经执行过的普通工具（例如先调 `current_datetime` 再调 `data_orchestrator`）**已经产生事件并收进 `tool_calls`**，暂停时要随 assistant 行一起落库，不能丢（见 §6.5）。
- `on_chain_stream` 里能看到 `__interrupt__`，但**不要以它为准**：子图、并行分支都会发同名 chunk。权威判断用 `aget_state(config).interrupts`。
- `Interrupt.value.action_requests` 只有 `name / args / description`，**没有 call_id**；call_id 要从 `snap.values["messages"][-1].tool_calls` 按工具名/顺序配对。
- **续跑时不会重发中断前那次模型的 `on_chat_model_end`**：`Command(resume=...)` 从 `after_model` 节点恢复，事件流直接从 `on_tool_start` 开始，之后才是下一段模型的 `on_chat_model_start/end`。而且同一轮模型调用里**未触发审批的工具**（例如和 gated 工具并行的 `web_search`）也要等 resume 后才由 `ToolNode` 执行，同样没有前置的 `on_chat_model_end`。因此 `ModelAgent.astream` 的 `staged` / `pending` 在续跑开始时必须由调用方预置（见 §6.3 `initial_tool_calls`），且列表要同时包含「批准的 gated 调用（edit 用改后参数）」和「未 gated 的普通调用」；否则 `on_tool_start` 会退化成 `call_id=""`、`input={}`，并导致同一次调用在 `chat_tool_calls` 里落两条行。

其他实测结论（用于校验 v2 设计）：

| 检查项 | 结果 |
|---|---|
| 未挂 checkpointer 时 `astream_events` 可否不带 `thread_id` | 可以 |
| **挂了 checkpointer 后不带 `thread_id`** | `ValueError: Checkpointer requires ... thread_id` |
| `interrupt_on` 的 `when` 能否读 `request.runtime.context` | 可以，能按 `hitl_tools` 逐请求拦/放 |
| `Command(resume={"decisions": [...]})` | 可用；approve 执行工具、reject 不执行、edit 用改后参数 |
| 连续两次中断的 `interrupt_id` | 不同，`UNIQUE(interrupt_id)` 不会误撞 |
| 同一次 resume 是否需要用 interrupt_id 定位 | batched 模式不需要，按位置恢复 |

---

## 3. 三层 HITL 与本期范围

```text
L3  ask-user（工具不执行，人直接给答案）    —— respond 决定，复用 L1 机制，本期只留口子
L2  编排器 plan 审批（先看计划再执行）      —— 需要子图化改造，本期不做
L1  工具调用审批（data_orchestrator 等）    —— 本期落地
```

L1 选谁暂停：

| 工具 | 是否默认审批 | 理由 |
|---|---|---|
| `data_orchestrator` | 是 | 会跑 SQL / 沙箱代码、耗时数十秒、可能拉全量数据 |
| `analyze_data` | 是 | 同上（代码执行面）；注意它 `enabled_by_default=False`，主 agent 默认拿不到，只有显式白名单时才需要审批 |
| `web_search` / `read_url` / `current_datetime` / 记忆类 | 否 | 只读、低副作用，逐次审批只会打断对话节奏 |

默认名单来自工具注册表的声明（`requires_approval=True`），管理员可在 agent 级覆盖（§7）。

---

## 4. 端到端时序（v2）

```text
POST /chat
  ├─ 建 chat_turn → thread_id = "{session_id}:{turn_id}"
  ├─ agent.astream(messages, thread_id=...)  ── 模型输出 tool_calls
  │     └─ HumanInTheLoopMiddleware → interrupt() → 图暂停（没有 tool_start）
  ├─ 流结束（无 done）
  ├─ aget_state(thread).interrupts → 非空
  ├─ 同一事务：
  │     ├─ 落 assistant 行（正文可能为空，写 turn_id；暂停前已执行的工具行一起写入）
  │     └─ 写 chat_interrupts(status=pending, assistant_message_id=刚写的行, context_json=...)
  ├─ SSE: interrupt 事件（含 message_id）→ 连接关闭
  └─ 若 interrupts 为空（正常结束或异常/断开）：done 或 error → adelete_thread 清理本轮 checkpoint

前端：审批卡（工具名 / 参数 / 三种按钮），挂在 assistant_message_id 对应的气泡上

POST /chat/resume {interrupt_id, decisions}
  ├─ 校验归属 + status=pending + 未过期
  ├─ 原子抢占：UPDATE ... SET status='resuming' WHERE status='pending'（抢不到返回 409 风格 error）
  ├─ 用 context_json 还原 thinking / tool_names / hitl_tools，挑本轮原模型
  ├─ aget_state 确认 checkpoint 里仍有 interrupts；没有则置 expired + 报错
  ├─ agent.astream(Command(resume={"decisions": [...]}), thread_id, thinking/tool_names/hitl_tools=...)
  │     ├─ approve → 执行工具 → tool_start/tool_end → 模型继续 → token*
  │     ├─ edit    → 用 edited_action.args 执行 → 同上
  │     └─ reject  → 不执行，中间件合成「被拒」ToolMessage → 模型解释后收尾
  ├─ 把本段正文追加到同一 assistant 行；工具行按 call_id 落到同一 message_id
  ├─ 若再次中断（模型还有下一个待审工具）：
  │     ├─ 写新的 chat_interrupts（同一 assistant_message_id）
  │     ├─ 旧行 status=resumed/rejected
  │     ├─ SSE: interrupt（新的 interrupt_id）→ 关闭
  │     └─ **不删 thread**
  ├─ 正常收尾：旧行 status=resumed/rejected + done + adelete_thread
  └─ SSE: meta → …（续跑事件）→ done
```

前端不 push 新气泡：`resume` 按 `message_id` 找到原气泡，把续跑事件合并进去。用户看到的是「同一轮回答被暂停后又接上」。

---

## 5. 数据模型

### 5.1 新表 `chat_interrupts`

```sql
CREATE TABLE chat_interrupts (
  id                    INT          NOT NULL AUTO_INCREMENT,
  session_id            INT          NOT NULL,
  turn_id               INT          NULL,
  -- 本轮唯一的那条 assistant 消息；暂停时先建、续跑时更新
  assistant_message_id  INT          NULL,
  thread_id             VARCHAR(128) NOT NULL,
  interrupt_id          VARCHAR(128) NOT NULL,
  mode                  VARCHAR(16)  NOT NULL DEFAULT 'batched',
  -- 中间件原始 HITLRequest + 给前端用的 action_requests（含 call_id）
  payload_json          JSON         NOT NULL,
  -- 续跑要还原的上下文：thinking / tool_names / hitl_tools / agent_key / prompt_version
  context_json          JSON         NOT NULL,
  decisions_json        JSON         NULL,
  status                VARCHAR(16)  NOT NULL DEFAULT 'pending',
  -- 以下四个时间统一按 UTC 墙钟存储（由 Python 写入，不用 MySQL NOW()，见下方时区说明）
  created_at            DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at           DATETIME     NULL,   -- claim / finish 时刻
  heartbeat_at          DATETIME     NULL,   -- resuming 期间续跑任务的心跳时刻
  expires_at            DATETIME     NULL,
  -- 终态行对应的 checkpoint thread 已删除的时刻；NULL 表示还没删过，避免清扫反复删除
  thread_deleted_at     DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_chat_interrupts_interrupt_id (interrupt_id),
  KEY ix_chat_interrupts_session_status (session_id, status),
  KEY ix_chat_interrupts_turn (turn_id),
  KEY ix_chat_interrupts_message (assistant_message_id),
  -- 清扫任务按 (status, expires_at) / (status, heartbeat_at) 扫，必须建这两个索引
  KEY ix_chat_interrupts_expires (status, expires_at),
  KEY ix_chat_interrupts_heartbeat (status, heartbeat_at),
  CONSTRAINT fk_chat_interrupts_session FOREIGN KEY (session_id)
    REFERENCES chat_sessions (id) ON DELETE CASCADE,
  CONSTRAINT fk_chat_interrupts_turn FOREIGN KEY (turn_id)
    REFERENCES chat_turns (id) ON DELETE SET NULL,
  CONSTRAINT fk_chat_interrupts_message FOREIGN KEY (assistant_message_id)
    REFERENCES chat_messages (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**时区基准（必须统一）**：`backend/app/database.py` 把 MySQL 会话时区固定为 `+08:00`，所以 `func.now()` / `CURRENT_TIMESTAMP` 写的是北京墙钟；而本表的 `expires_at` / `resolved_at` / `heartbeat_at` / `thread_deleted_at` 一律用 Python 的 UTC 助手写入并比较：

```python
from datetime import datetime, timezone

def _utcnow() -> datetime:
    """naive UTC：存 MySQL DATETIME 时不做时区转换，比较也统一用这个函数。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)
```

- `create` 显式写 `created_at=_utcnow()`、`expires_at=_utcnow() + timedelta(seconds=ttl)`，不依赖 DDL 的 `CURRENT_TIMESTAMP`；`ttl` 必须用 `ttl_seconds if ttl_seconds is not None else get_app_settings().hitl_ttl_seconds`，因为 agent 未配置 `ttl_seconds` 时 `AgentContext.hitl_ttl_seconds` 为 `None`；
- `claim` / 心跳 / `finish` / `rollback` / `expire` 全部用 `_utcnow()`，**禁止**把 Python UTC 与 SQL `NOW()` 混着比较；
- `expires_at_iso` 给读出的 naive UTC 补 `timezone.utc`，再 `isoformat().replace("+00:00", "Z")`，统一输出带 `Z` 的 ISO 字符串给前端倒计时（`isoformat()` 本身只会输出 `+00:00`，不会输出 `Z`）。

**类型必须用 `INT`，不能用 `BIGINT`**：`chat_sessions.id`、`chat_turns.id`、`chat_messages.id` 都是 `Integer`（`backend/app/session/models.py:21/64`，现有迁移 `f2a7c4e9b1d3` 也用 `sa.Integer()`）。MySQL 的外键要求两边类型完全一致，`BIGINT` 会直接报 errno 3780。

`status` 状态机：

```text
pending ──claim──> resuming ──成功──> resumed（有 approve/edit） / rejected（全部 reject）
   │                   │
   └──过期─────────────┴──> expired
```

- `cancelled` 不保留：会话删除时 FK `ON DELETE CASCADE` 直接把行删掉，没有机会写这个状态；会话删除的 checkpoint 清理走 §6.9 的显式钩子。
- `assistant_message_id` 用 `ON DELETE CASCADE`：重新生成/删除轮次时，消息被删，审批行跟着删，不会留下指向已删气泡的卡片。

`payload_json` 结构：

```json
{
  "value": {
    "action_requests": [{"name": "...", "args": {...}, "description": "..."}],
    "review_configs": [{"action_name": "...", "allowed_decisions": ["approve", "edit", "reject"]}]
  },
  "actions": [
    {
      "name": "data_orchestrator",
      "args": {...},
      "description": "...",
      "call_id": "call_abc",
      "allowed_decisions": ["approve", "edit", "reject"]
    }
  ]
}
```

`value` 原样保留，resume 时按它对 `decisions` 长度/合法性做校验；`actions` 是给前端和 `GET /chat/interrupts` 用的增强版（补了 `call_id`）。

`context_json` 结构：

```json
{
  "thinking": true,
  "tool_names": ["data_orchestrator", "web_search"],
  "hitl_tools": ["data_orchestrator"],
  "agent_key": "chat",
  "agent_id": 1,
  "prompt_version": 3,
  "segment_id": 1
}
```

- `agent_id` 供续跑收尾的记忆入队使用（`BufferedTurn(agent_id=...)`），`agent_key` 供 `meta` 回填；没有 `agent_id` 时续跑无法准确归属记忆。
- `segment_id` 是暂停时正在进行的模型段号；续跑流里在第一个 `segment_start` 之前触发的预置工具行属于该段，之后的模型调用按 `segment_start` 递增，其后的工具行写各自当前段号；`ModelAgent.astream` 也用它作为 `initial_segment_id` 继续递增。
- 续跑必须原样回填，否则会出现「暂停前是深度、续跑变快速」或「续跑把 agent 白名单外的工具放开」——后者是安全问题。`hitl_tools` 保持三态：`None` 默认、`[]` 关闭、列表点名。

### 5.2 `chat_tool_calls` 扩两列

```sql
ALTER TABLE chat_tool_calls
  ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'done',  -- done / rejected / error
  ADD COLUMN decision VARCHAR(16) NOT NULL DEFAULT '';    -- '' / approve / edit / reject / respond
```

**不再有 `pending_approval`**。原因：暂停时没有工具执行、没有 `tool_start`，也没有可靠的 call_id；硬造一行既配不上事件，也会在续跑时产生重复行。待审状态由 `chat_interrupts` 单独承载，前端卡片从那里来；历史里的工具行只在「审完并执行/拒绝」之后出现。注意：暂停前**已经执行过的普通工具**（更早的模型段里调用的）有完整事件与 call_id，它们的行要随暂停的 assistant 行一起落库，不要一起清空（见 §6.5）。

- `approve` / `edit`：由 `tool_start` / `tool_end` 事件生成，`status='done'`，`decision` 取对应决定。
- `reject`：没有事件，按 `action_requests` 合成一行，`status='rejected'`、`decision='reject'`、`result_text` 写拒绝理由。
- `respond`：同 reject 的合成方式，`status='done'`、`decision='respond'`（本期不开放）。

### 5.3 `agents` 扩一列

```sql
ALTER TABLE agents ADD COLUMN hitl_json JSON NULL;
```

`NULL` = 用注册表默认策略；`{}` = 该 agent 关闭审批；非空对象 = 覆盖（§7）。

### 5.4 Alembic 与 ORM/接口同步

新增 `backend/app/alembic/versions/<rev>_add_chat_interrupts.py`：`upgrade()` 建表 + 两次 `op.add_column`；`downgrade()` 逆序。

ORM 侧同步：

- `backend/app/session/models.py` 新增 `ChatInterrupt`（含 `heartbeat_at` / `thread_deleted_at`）；`ChatToolCall` 加 `status` / `decision`；
- `backend/app/agents/models.py` 的 `Agent` 加 `hitl_json: Mapped[dict | None]`；
- `backend/app/session/schemas.py` 的 `ToolCallOut` 加 `status` / `decision`（否则 `mapper.to_message_outs` 不会返回，G4 不成立）；
- `backend/app/graph/runtime_context.py` 的 `ChatRuntimeContext` 加 `hitl_tools: list[str] | None`（运行时塞额外键能跑，但类型检查会报）；
- `backend/app/session/service.py`：`append_message` 加 `commit: bool = True`，`commit=False` 时也必须 `await db.flush()` 拿到 `message.id`（供暂停分支写 `assistant_message_id`），工具行写入 `status/decision`；`record_turn_usage` 加 `accumulate: bool = False` 与 `commit: bool = True`（`accumulate=True` 时：`input_tokens/output_tokens/total_tokens` 累加本次有效事件之和，`model_calls += len(valid)`，`last_input_tokens/last_output_tokens` 与 `input_token_details/output_token_details` 取本次最后一段，`platform/model` 有值则更新）；新增 `append_tool_calls`（把续跑工具行挂到同一 `message_id`；`seq` 从本轮已有最大值继续，`segment_id` 逐行取 `call.get("segment_id")`（调用方按事件流写入的当前段号），不要用 `max+1`，也不要统一传暂停段号）、`update_message_content`、`get_message`、`load_turn_user_message`、`last_turn_id`（重新生成前定位要清理的 thread）；
- `backend/app/agents/schemas.py` 的 `AgentCreate/AgentUpdate/AgentOut` 加 `hitl`，`_agent_out` 与 `create_agent` / `update_agent` 做 `hitl` → `hitl_json` 映射（`update_agent` 用 `model_dump(exclude_unset=True)`，`hitl: null` 能显式清空）；
- `backend/app/chat/schemas.py` 加 `InterruptOut` / `ChatResumeRequest` / `HitlDecision`（`InterruptOut` 字段与前端 `ChatInterruptEvent` 对齐，`message_id` 非空、`status` 必返，见 §6.8）。

---

## 6. 后端改造

### 6.1 工具声明：`requires_approval`

`backend/app/graph/tools.py`

```python
class ToolSpec(BaseModel):
    ...
    # 执行前是否需要人工审批：只是默认策略，实际是否暂停由 agent 配置与请求上下文决定
    requires_approval: bool = False


def iter_tool_specs() -> Iterable[tuple[str, ToolSpec]]:
    """遍历注册表；HITL 默认名单由此派生，别再手写常量。"""
    return _TOOL_REGISTRY.items()


def all_tool_names() -> tuple[str, ...]:
    """全部已注册工具名：审批中间件的 interrupt_on 键要覆盖它，agent 才能临时扩名单。"""
    return tuple(_TOOL_REGISTRY)


def register_tool(..., requires_approval: bool = False, ...) -> Any:
    ...
    _TOOL_REGISTRY[resolved] = ToolSpec(..., requires_approval=requires_approval)
```

给两个工具加 `requires_approval=True`：

- `backend/app/tools/data_orchestrator.py:55` 的 `@register_tool(...)`
- `backend/app/tools/analyze_data.py:58` 的 `@register_tool(...)`

注意**不要**改成 `dangerous=True`：`dangerous` 会把工具从 `get_tools()` 的自动挂载里摘掉（`ToolSpec.auto_mount`），模型直接看不到它；审批的语义是「照常给模型看到，执行前拦一下」。

### 6.2 新模块 `backend/app/graph/hitl.py`

```python
"""HITL 策略与中间件工厂：一张图服务所有 agent，暂停策略按请求上下文动态判定。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain.agents.middleware import HumanInTheLoopMiddleware, InterruptOnConfig

from app.config import get_app_settings
from app.graph.tools import all_tool_names, iter_tool_specs

# 全局策略：本期不按 agent 配 mode / allowed_decisions（那需要每个 agent 一张图）
DEFAULT_ALLOWED = ["approve", "edit", "reject"]


def default_gated_tools() -> tuple[str, ...]:
    """默认审批面：注册表里声明了 requires_approval 的工具。"""
    return tuple(name for name, spec in iter_tool_specs() if spec.requires_approval)


def gated_tool_names(context: Mapping[str, Any]) -> tuple[str, ...]:
    """本请求生效的审批名单：上下文点名优先，否则用注册表默认。

    上下文里 hitl_tools=[] 表示「本轮不暂停任何工具」（显式关闭），
    None/缺省表示「按默认策略」——与 tool_names 的三态语义保持一致。
    """
    raw = context.get("hitl_tools")
    if raw is None:
        return default_gated_tools()
    return tuple(str(name) for name in raw if str(name))


def _when(request: Any) -> bool:
    """middleware 的 when 回调：同一张图里按本次请求的上下文决定拦不拦。

    没有 context 时按空字典处理（fail-closed）：走注册表默认名单，
    避免遗漏传 context 的调用路径静默跳过默认 gated 工具。
    """
    context = getattr(request.runtime, "context", None)
    if not isinstance(context, Mapping):
        context = {}
    name = str((request.tool_call or {}).get("name") or "")
    return name in gated_tool_names(context)


def build_middleware() -> HumanInTheLoopMiddleware:
    """整池共用一份：interrupt_on 的键是全量工具，具体拦谁由 when 决定。

    键必须覆盖注册表全部工具，不能只写默认名单：agent 级 hitl_json 可能临时
    指定一个新工具，名单外的工具中间件根本不会看 when。
    """
    import app.tools  # noqa: F401  确保注册表已由工具包导入填充（独立导入/单测也安全）

    interrupt_on: dict[str, bool | InterruptOnConfig] = {
        name: {"allowed_decisions": list(DEFAULT_ALLOWED), "when": _when}
        for name in all_tool_names()
    }
    return HumanInTheLoopMiddleware(interrupt_on=interrupt_on, interrupt_mode="batched")


def hitl_enabled() -> bool:
    return bool(get_app_settings().hitl_enabled)


def thread_id_of(session_id: int, turn_id: int | None) -> str:
    """一轮一个 thread：跨轮复用会把上一轮 messages 叠进来，历史已经在 DB 里。"""
    if turn_id is None:
        raise ValueError("turn_id 不能为空：HITL 的 thread_id 依赖它")
    return f"{session_id}:{turn_id}"
```

三点设计说明：

- `interrupt_mode="batched"`：一次模型调用里所有待审工具合成一张卡（前端一次决定多个）。官方下一大版本才把 `per_call` 设为默认，届时按版本升级单独评估。
- `when` 走 `request.runtime.context`，与现有 `select_thinking` 中间件读 `runtime.context` 的做法一致（`chat_manager.py:427`），不引入第二套策略注入方式；缺 context 时按默认策略拦（fail-closed），不静默放行默认 gated 工具。
- `interrupt_on` 的键必须覆盖 `all_tool_names()`：中间件只对出现在字典里的工具调用 `when`。这样 agent 级 `hitl_json.tools` 既能收窄也能扩，不再依赖手改常量。

### 6.3 `ModelAgent`：接 checkpointer、暴露中断

`backend/app/chat/chat_manager.py`

```python
class ModelAgent:
    def __init__(self, ..., checkpointer: Any = None, hitl: Any = None) -> None:
        self.checkpointer = checkpointer   # 进程级单例，由 ChatManager.build 传入
        self.hitl = hitl                   # 未启用时为 None（不挂中间件）
        ...

    def _build_agent(self) -> Any:
        middleware = [select_thinking, dump_llm_messages]
        if self.hitl is not None:
            middleware.append(self.hitl)
        return create_agent(
            model=self.chat_model,
            tools=self.tools,
            middleware=middleware,
            context_schema=ChatRuntimeContext,
            checkpointer=self.checkpointer,   # None 时 langgraph 用默认（无持久化）
        )
```

`astream()` 增加几个参数（默认值保证旧调用不变）：

```python
async def astream(
    self,
    history: Sequence[Any],
    *,
    resume: Mapping[str, Any] | None = None,
    thread_id: str = "",
    thinking: bool = False,
    tool_names: Sequence[str] | None = None,
    hitl_tools: Sequence[str] | None = None,
    system_prompt: str | None = None,
    session_id: int | None = None,
    user_id: int | None = None,
    initial_tool_calls: Sequence[Mapping[str, Any]] | None = None,
    initial_segment_id: int = 0,
) -> AsyncIterator[dict[str, Any]]:
```

- **挂了 checkpointer 后 `thread_id` 必填**：

  ```python
  if self.checkpointer is not None and not thread_id:
      raise ValueError("挂载 checkpointer 后必须传 thread_id")
  ```

  实测不带会抛 `ValueError: Checkpointer requires ... thread_id`。空串只在「没有 checkpointer」的测试/脚本路径合法。
- `resume` 非空时**不再传 `{"messages": ...}`**，改为 `Command(resume=resume)`（`from langgraph.types import Command`）：续跑用的是 checkpoint 里的状态，重传 messages 会把这轮提问又插一遍。
- `thread_id` 非空时写进 `config["configurable"]["thread_id"]`。
- 系统提示、history 裁剪只在 `resume is None` 分支执行。
- `context` 两个分支都要带齐 `thinking` / `tool_names` / `hitl_tools` / `code_model` / `code_session_id`；resume 时由调用方传回原值。
- **续跑必须预置工具事件状态**：`staged` / `pending` 是生成器局部变量；resume 时图从 `after_model` 恢复，不会重发中断前那次模型的 `on_chat_model_end`，事件流会直接从 `on_tool_start` 开始。调用方必须把「本次要执行的 gated 工具」通过 `initial_tool_calls` 传进来（`{"name", "call_id", "args"}`，其中 `args` 对 edit 是改后参数；reject 的工具不传，因为不会执行）：

  ```python
  segment_id = initial_segment_id
  for call in initial_tool_calls or ():
      name = str(call.get("name") or "")
      call_id = str(call.get("call_id") or "")
      key = call_id or name
      if not key:
          continue
      announced.add(key)
      pending[key] = {"started_at": time.perf_counter(), "name": name, "call_id": call_id}
      staged[name].append({"call_id": call_id, "key": key, "input": call.get("args") or {}})
  ```

  这样 `on_tool_start` 能取回真实 `call_id` 与（编辑后的）入参，`on_tool_end` 也能按 `call_id` 取回 `started_at` 算出 `duration_ms`，不会退化成 `call_id=""`、`input={}` 或产生重复工具行。`initial_segment_id` 用于续跑段号续接（暂停时是第 1 段，续跑后的下一次模型调用是第 2 段）。

新增两个只读方法（`AIMessage` 需加入 `chat_manager.py` 现有 `langchain_core.messages` import；`forget_thread` 返回是否删除成功，需用模块级 `logger` 记录失败）：

```python
async def pending_interrupts(self, thread_id: str) -> list[dict[str, Any]]:
    """取本 thread 上未处理的中断（权威来源：状态快照，不是事件流）。

    返回的 gated_calls 把 action_requests 与最后一条 AIMessage 的 tool_calls 按
    工具名/顺序配对，补上 action 里没有的 call_id，供落库与前端展示；
    all_calls 是最后一条 AIMessage 的全部 tool_calls（含未 gated 的并行调用），
    resume 时用来预置 initial_tool_calls——未 gated 的调用也会在续跑时执行。
    """
    if self.checkpointer is None or not thread_id:
        return []
    cfg = {"configurable": {"thread_id": thread_id}}
    snap = await self.agent.aget_state(cfg)
    if not snap.interrupts:
        return []
    messages = snap.values.get("messages", []) if snap.values else []
    last_ai = next(
        (m for m in reversed(messages)
         if isinstance(m, AIMessage) and getattr(m, "tool_calls", None)),
        None,
    )
    calls = [
        {"name": c["name"], "call_id": c.get("id", ""), "args": c.get("args", {})}
        for c in (last_ai.tool_calls if last_ai else [])
    ]
    out = []
    for item in snap.interrupts:
        actions = (item.value or {}).get("action_requests", [])
        used: set[int] = set()
        gated = []
        for action in actions:
            for i, call in enumerate(calls):
                if i in used:
                    continue
                if call["name"] == action.get("name"):
                    used.add(i)
                    gated.append(call)
                    break
            else:
                gated.append({"name": action.get("name", ""), "call_id": "", "args": action.get("args", {})})
        out.append({"id": item.id, "value": item.value, "next": snap.next,
                    "gated_calls": gated, "all_calls": calls})
    return out


async def forget_thread(self, thread_id: str) -> bool:
    """一轮结束后清理 checkpoint：thread 按轮建，留着只会长胖。

    返回是否已确认删除成功：删除失败返回 False，调用方不能标记 thread_deleted_at，
    留给清扫任务下一轮重试；无 saver/无 thread 时视为成功（没有需要删的东西）。
    """
    if self.checkpointer is None or not thread_id:
        return True
    try:
        await self.checkpointer.adelete_thread(thread_id)
        return True
    except Exception:
        logger.warning("删除 checkpoint thread 失败：%s", thread_id, exc_info=True)
        return False
```

（`chat_manager.py` 需有模块级 `logger = logging.getLogger(__name__)`；`forget_thread` 不再需要 `contextlib`。）

`ChatManager`：

```python
class ChatManager:
    _checkpointer: Any = None      # 进程级，lifespan 建、reset 清
    _hitl: Any = None              # 整池共用一份中间件

    @classmethod
    def set_runtime(cls, checkpointer: Any, hitl: Any) -> None:
        """由 lifespan 注入：saver 是异步资源，只能在事件循环里建。"""
        cls._checkpointer, cls._hitl = checkpointer, hitl

    @classmethod
    async def forget_thread(cls, thread_id: str) -> bool:
        saver = cls._checkpointer
        if saver is None or not thread_id:
            return True
        try:
            await saver.adelete_thread(thread_id)
            return True
        except Exception:
            logger.warning("删除 checkpoint thread 失败：%s", thread_id, exc_info=True)
            return False
```

`build()` 里把 `checkpointer=cls._checkpointer, hitl=cls._hitl` 传进每个 `ModelAgent`；`reset()` 一并清空两个类属性。

### 6.4 事件协议

`backend/app/graph/stream_protocol.py` 追加（表格式注释同步更新）：

```python
def ev_interrupt(
    *, interrupt_id: str, message_id: int, thread_id: str, session_id: int,
    turn_id: int | None, mode: str, action_requests: list[dict[str, Any]],
    expires_at: str,
) -> dict[str, Any]:
    """构造 interrupt 事件：图停在一个需要人决定的工具调用上。

    action_requests 每项：name / args / description / call_id / allowed_decisions。
    message_id 是这条 assistant 消息的 id，前端据此把卡片挂回气泡。
    status 固定 pending，与 GET /chat/interrupts 的 InterruptOut 字段对齐。
    """
    return {
        "type": "interrupt",
        "interrupt_id": interrupt_id,
        "message_id": message_id,
        "thread_id": thread_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "mode": mode,
        "action_requests": action_requests,
        "expires_at": expires_at,
        "status": "pending",
    }


def ev_interrupt_resolved(
    *, interrupt_id: str, decisions: list[dict[str, Any]]
) -> dict[str, Any]:
    """构造 interrupt_resolved 事件：卡片翻成已处理，前端不再显示按钮。

    decisions: [{"index": 0, "type": "approve"}, ...]，batched 模式一次可能多个。
    """
    return {"type": "interrupt_resolved", "interrupt_id": interrupt_id, "decisions": decisions}
```

### 6.5 `service.astream_chat()`：暂停分支

进入流之前先算 `thread_id = thread_id_of(sid, turn_id)`；`turn_id` 为空直接 `error` 返回，不要用 `"None"` 当 thread。`astream_kwargs` 里加 `thread_id=thread_id`，并把本请求的审批策略**按三态**塞进上下文（`ctx is None` 时也传 `None`；`[]` 必须保留，不能因 falsy 省略）：

```python
astream_kwargs["thread_id"] = thread_id
astream_kwargs["hitl_tools"] = ctx.hitl_tools if ctx is not None else None
```

`agent.astream(history, **astream_kwargs)` 的调用形态不变。service 的事件收集里同时维护 `segment_id`（`segment_start` 时递增），`_new_tool_call` 把当前 `segment_id` 写进工具行；这是现有 `service.py` 缺失的字段。续跑时 service 的 `segment_id` 初值取 `context_json["segment_id"]`，预置工具行归暂停段，之后 `segment_start` 递增后的工具行归各自新段。

先改落库方式：正常结束走 `_persist_normal()`，返回 assistant 行；暂停走下面的独立事务块，**强制写**（正文可以为空），保证 `message_id` 存在。两者都只写一条 assistant 行，续跑在原行上更新，不新增第二条。

```python
async def _persist_normal() -> ChatMessage | None:
    """正常结束/异常兜底的落库：assistant 行 + 工具行 + usage + 记忆入队。

    没有正文也没有工具行时不写空行（保持现有行为）。可重入：调用前先判 persisted
    并置位（与旧 persist() 一致），except 分支与 finally 兜底不会写第二条 assistant 行。
    """
    nonlocal persisted
    if persisted:
        return None
    answer = "".join(answer_parts).strip()
    if not (answer or tool_calls):
        persisted = True
        return None
    persisted = True
    async with AsyncSessionLocal() as db:
        msg = await session_service.append_message(
            db, sid, user_id, role="assistant", content=answer,
            tool_calls=tool_calls, turn_id=turn_id, commit=False,
        )
        if msg is None:
            return None
        await session_service.record_turn_usage(
            db, turn_id, usage_events=usage_events,
            platform=agent.platform, model=agent.model_name,
            accumulate=False, commit=False,
        )
        await db.commit()
    # 后台抽取不阻塞响应；失败由 pipeline 自己吞掉，这里仍保留 suppress，
    # 避免 enqueue 异常导致 DB 已提交但 done 事件发不出去（现有 persist() 的行为）
    with contextlib.suppress(Exception):
        await memory_pipeline.enqueue_turn(
            BufferedTurn(
                agent_id=ctx.agent_id if ctx is not None else None,
                user_id=user_id, session_id=sid, turn_id=turn_id,
                text=f"用户：{message}\n助手：{answer}",
                tokens=(len(message) + len(answer)) // 4,
                model=agent.chat_model,
            )
        )
    return msg
```

（`ChatMessage` 只用于类型标注，从 `app.session.models` 引入；不想引入 ORM 就标 `Any`。）

正常结束时 `done` 事件要带上 `message_id=msg.id`，否则前端拿不到 `serverId`，刷新后审批卡挂不回去；正常结束没有中断行，必须主动删本轮 checkpoint，否则每个普通问答都会留下一个 sweeper 找不到的 thread：

```python
msg = await _persist_normal()
answer = "".join(answer_parts).strip()
await ChatManager.forget_thread(thread_id)   # HITL 关闭时是无害 no-op
yield {"type": "done", "session_id": sid, "message_id": msg.id if msg else None, "content": answer}
```

暂停分支（放在 `else:` 里、正常 `persist()` 之前）：

```python
interrupts = await agent.pending_interrupts(thread_id)
if interrupts:
    info = interrupts[0]
    actions = interrupt_service.shape_actions(info["value"], info["gated_calls"])
    persisted = True                      # 进入暂停事务前置位，避免 commit 后被取消触发 finally 再写一条
    async with AsyncSessionLocal() as db:
        msg = await session_service.append_message(
            db, sid, user_id, role="assistant",
            content="".join(answer_parts).strip(),
            tool_calls=tool_calls, turn_id=turn_id, commit=False,
        )
        if msg is None:
            yield {"type": "error", "message": "会话不存在，无法保存审批"}
            return
        record = await interrupt_service.create(
            db, session_id=sid, turn_id=turn_id, thread_id=thread_id,
            interrupt=info, actions=actions,
            assistant_message_id=msg.id,
            context_json={
                "thinking": use_thinking,
                "tool_names": list(tool_names) if tool_names is not None else None,
                "hitl_tools": list(ctx.hitl_tools) if ctx and ctx.hitl_tools is not None else None,
                "agent_key": ctx.agent_key if ctx else (agent_key or "chat"),
                "agent_id": ctx.agent_id if ctx else None,
                "prompt_version": ctx.prompt_version if ctx else None,
                "segment_id": segment_id,   # 暂停时正在进行的模型段号（首段为 1）
            },
            ttl_seconds=ctx.hitl_ttl_seconds if ctx else None,
        )
        await session_service.record_turn_usage(
            db, turn_id, usage_events=usage_events,
            platform=agent.platform, model=agent.model_name, accumulate=False, commit=False,
        )
        await db.commit()
    yield ev_interrupt(
        interrupt_id=record.interrupt_id, message_id=msg.id, thread_id=thread_id,
        session_id=sid, turn_id=turn_id, mode=record.mode,
        action_requests=actions, expires_at=record.expires_at_iso,
    )
    return                                  # 不产 done：这一轮还没结束
```

要点：

- **暂停不写待审 gated 工具的 `chat_tool_calls`**：该调用没有工具执行、没有 call_id 配对，写了只会制造重复行；但 `tool_calls` 里暂停前已执行过的普通工具行必须照常随 assistant 行写入（不能传 `[]`），否则历史永久缺失。
- 暂停时不入记忆管线：等整轮真正结束再入一次，避免同一 user 文本重复抽取。
- `append_message` 需要新增 `commit: bool = True` 参数；`commit=False` 时必须 `flush()` 再返回，保证 `msg.id` 可用（暂停分支立即用它写 `assistant_message_id`），最终由调用方 `commit()`；`record_turn_usage` 同理。默认 `True` 保持现有调用不变。
- 正常结束：`_persist_normal()` 内部判 `persisted` 并置位，`except` / `finally` 兜底调用不会重复写；`_persist_normal()` 之后调用 `ChatManager.forget_thread(thread_id)` 删本轮 checkpoint。暂停分支进入事务前也先置 `persisted = True`，避免 commit 完成到置位之间被取消导致 `finally` 再写一条 assistant 行。
- `finally` 的兜底把原来的 `persist()` 换成 `_persist_normal()`，保留 `asyncio.shield`；查 `pending_interrupts` 与写 assistant + interrupt 行的整段兜底也要包在 `asyncio.shield` 里（取消上下文里直接 await 会被取消）。`except` 分支同样改用它，错误路径也要落已生成的部分；`except` / `finally` 兜底确认 `pending_interrupts` 为空（无中断）时同样调用 `ChatManager.forget_thread(thread_id)`，避免异常或客户端断开留下无主 thread。
- `persisted` 标记语义改为「本段已落库」；`_persist_normal` 与暂停分支各自置位，`finally` 不再重复写。
- 客户端在暂停前断开：`finally` 的兜底分支先查 `pending_interrupts`；非空就写 assistant + interrupt 行（不发 SSE），刷新后 `GET /chat/interrupts` 仍能恢复。写库失败只记日志（该 thread 暂时无人认领，后续可加 saver 级枚举清扫）。
- 「不产 `done`」是协议约定：`done` 表示本轮回答已完成，前端据此收口计时与 busy 状态；中断只是这一段的终点（§8.2）。

### 6.6 新增 `service.astream_resume()`

签名与 `astream_chat` 平行，只换入口：

```python
async def astream_resume(
    *, user_id: int, interrupt_id: str, decisions: list[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    """处理一次审批并续跑同一 thread；事件流与 /chat 完全一致（前端复用同一套消费逻辑）。"""
```

步骤：

1. **先查归属，再原子抢占**：按 `interrupt_id` 读行并校验 `session.user_id == user_id`；不存在/不属于该用户 → `error("该审批不存在")`。随后 `UPDATE chat_interrupts SET status='resuming', decisions_json=..., resolved_at=:utcnow, heartbeat_at=:utcnow WHERE interrupt_id=... AND status='pending'`，`rowcount == 0` → `error("该审批已被处理或已过期")` 并返回（防双击/双标签）。**不要在抢占 SQL 里加 `expires_at > :utcnow`**：过期行也要先抢到 `resuming`，由步骤 4 统一置 `expired`、删 thread 并报错，否则过期行永远停在 `pending`、checkpoint 要等下一轮 sweeper 才清。**`claim` 必须在独立短事务里立即 `commit`**：不能在请求级会话里挂着等流式结束，否则行锁不释放、其他标签页/清扫看不到 `resuming`、进程崩溃还会回滚成 `pending`。时间一律用 §5.1 的 `_utcnow()`。
2. **挑实例**：读 `chat_turns` 里该 `turn_id` 的 `platform/model`（这一轮实际用的模型），**不要**用会话当前设置——用户可能在暂停期间切了模型，续跑必须回到原来那张图。
3. **校验 decisions**：长度等于 `payload_json["value"]["action_requests"]`；每项 `type` 在该 action 的 `allowed_decisions` 内；`edit` 必须带 `edited_action.args`，且 `edited_action.name` 与 action 一致。随后用 `pending_interrupts` 返回的 `all_calls` 生成 `executed_calls`：gated 且 `approve` 用原 `args`，gated 且 `edit` 用 `edited_action.args`，gated 且 `reject`/`respond` 不执行、跳过；**未 gated 的普通调用原样保留**（它们会在续跑时由 `ToolNode` 执行）。每项带 `{"name", "call_id", "args"}`，供步骤 7 预置工具事件状态。
4. **过期与 checkpoint 检查**：`expires_at < _utcnow()` → 置 `expired` + `adelete_thread` + 成功后 `mark_thread_deleted` + 产出 `error`。
   `await agent.pending_interrupts(thread_id)` 为空 → 说明 checkpoint 丢了或已被别的标签页处理 → 置 `expired` + 删 thread + 成功后 `mark_thread_deleted` + `error`，不要硬跑 `Command(resume=...)`。
5. **还原上下文**：从 `context_json` 取 `thinking / tool_names / hitl_tools / agent_key / agent_id / prompt_version / segment_id`。`thinking/tool_names/hitl_tools` 传给 `agent.astream(...)`；`meta` 事件用同一份 `agent_key/prompt_version` 回填；`segment_id` 作为 `initial_segment_id`；`agent_id` 供步骤 10 的记忆入队使用。**同时调用 `set_memory_context(user_id=user_id, agent_id=context_json["agent_id"], session_id=row.session_id, turn_id=row.turn_id)`**：`/chat/resume` 是新请求任务，不设置的话 `save_memory/search_memory/update_memory/delete_memory` 读到默认 `user_id=0/agent_id=None`，续跑后模型调记忆工具会返回「记忆上下文缺失」。这是 v1 漏掉的关键：不传 `thinking/tool_names` 会让深度档退化成快速档，更严重的是 `tool_names=None` 会放开 agent 白名单外的工具。
6. **发出 `interrupt_resolved`**：decisions 统一归一成 `[{"index": i, "type": "approve"|"edit"|"reject"}]`（与前端 `ChatInterruptResolvedEvent` 一致，不要把带 `edited_action` 的原始请求直接透传），前端立刻禁用卡片；若在 `agent.astream` 开始前失败，`rollback` 回 `pending`（同时清空 `decisions_json/resolved_at/heartbeat_at`）并重新发同一 `interrupt`（同 `interrupt_id`、`expires_at`），卡片恢复可点。
7. **续跑**：`agent.astream([], resume={"decisions": decisions}, thread_id=row.thread_id, thinking=..., tool_names=..., hitl_tools=..., session_id=row.session_id, user_id=user_id, initial_tool_calls=executed_calls, initial_segment_id=context_json["segment_id"])`。事件收集（`answer_parts` / `tool_calls` / `usage_events` / `segment_id`）与 §6.5 用同一套逻辑：service 的 `segment_id` 初值为 `context_json["segment_id"]`，遇到 `segment_start` 递增并写入之后工具的 `segment_id`；由于预置了 `initial_tool_calls`，续跑的第一个 `on_tool_start` 就带真实 `call_id` 与编辑后入参，`on_tool_end` 也能算出 `duration_ms`，不会再产生重复工具行。流式期间启动心跳任务，每 `hitl_resume_heartbeat_seconds` 更新 `heartbeat_at=_utcnow()`，在 `finally` 取消（避免长耗时工具/编排器被清扫误杀）。
8. **写回同一 assistant 行**（独立短事务提交）：
   - `full_answer = 旧 content + 本段正文`，调用新增的 `session_service.update_message_content(message_id, full_answer)`；
   - 工具行用 `session_service.append_tool_calls(message_id, ...)` 挂到同一 `message_id`：`seq` 从本轮已有最大值继续（`load_tool_calls` 按 `seq, id` 排序，续跑从头计数会插到旧行前面）；`segment_id` **逐行取事件收集时记录的当前段号**（预置工具行等于 `context_json["segment_id"]`，续跑流进入新模型段后触发的新工具行等于新段号），**不要用 `max+1`**，也不要统一写暂停段号；
   - `approve` → `status='done'`、`decision='approve'`；`edit` → `input_json` 是编辑后参数、`decision='edit'`；
   - `reject` → 没有事件，按 `action.call_id` 合成一行：`input_json=action.args`、`status='rejected'`、`decision='reject'`、`result_text=message or 默认拒绝文案`、`segment_id` 用 `context_json["segment_id"]`（被拒调用属于暂停段）；
   - `record_turn_usage(..., accumulate=True)`：暂停时已经写过第一段，续跑必须累加，不能覆盖；累加口径见 §5.4（`input/output/total` 累加、`model_calls += len(valid)`、`last_*` 与 details 取本次最后一段）。
9. **再次中断**（模型还有下一个待审工具）→ 写一条新的 `chat_interrupts`（同一 `assistant_message_id`、同一 `context_json`，但把 `segment_id` 更新为当前段号），旧行置 `resumed`/`rejected`，发新的 `interrupt` 事件，**保留 thread**。
10. **正常收尾**：旧行置 `resumed`（有 approve/edit）或 `rejected`（全部 reject）；按 `turn_id` 取本轮 user 消息，与本轮完整 answer 拼成 `BufferedTurn`（`agent_id` 用 `context_json["agent_id"]`），`enqueue_turn` 一次并保留 `contextlib.suppress(Exception)`；`ChatManager.forget_thread(row.thread_id)` 返回 `True` 后才 `mark_thread_deleted`（失败时保留 `thread_deleted_at IS NULL` 交给清扫重试）；`yield done`（`message_id` + 合并后的完整正文）。

失败处理：

- 在 `agent.astream` 开始前失败 → `rollback` 回 `pending`（清空 `decisions_json/resolved_at/heartbeat_at`），可重试；已发过 `interrupt_resolved` 的重新发 `interrupt`。
- 在流式过程中客户端断开/进程重启 → 保持 `resuming`，心跳停止后由清扫任务按 `heartbeat_at` 的 grace 置 `expired`，**不自动重试**（避免工具已执行但 checkpoint 未记、重试导致重复执行）。
- 409 语义：HTTP 层已经开流，不改状态码，统一用 `error` 事件表达。

### 6.7 新模块 `backend/app/chat/interrupt_service.py`

把「建/抢/收尾/清理」从 service 里拆出来，避免 `service.py` 继续膨胀：

```python
async def create(db, *, session_id, turn_id, thread_id, interrupt, actions,
                 assistant_message_id, context_json, ttl_seconds: int | None = None) -> ChatInterrupt: ...
async def claim(db, *, interrupt_id, user_id, decisions) -> ChatInterrupt | None: ...
async def finish(db, row: ChatInterrupt, *, status: str) -> None: ...
async def rollback(db, row: ChatInterrupt) -> None: ...
async def mark_thread_deleted(db, thread_ids: Sequence[str]) -> None: ...
async def list_pending(db, session_id: int) -> list[InterruptOut]: ...   # 过滤未过期 + 展开 payload_json["actions"] + expires_at_iso
async def expire(db) -> list[str]: ...                       # 返回要删的 thread_id（只返回 thread_deleted_at IS NULL 的）
async def drop_session_threads(db, session_id: int) -> list[str]: ...
async def drop_turn_threads(db, session_id: int, turn_id: int) -> list[str]: ...
def resolve_decisions(row: ChatInterrupt, decisions: list[dict]) -> list[dict]: ...
def shape_actions(value: Mapping[str, Any], gated_calls: list[dict]) -> list[dict]: ...
```

- 事务边界写死：`create` 与调用方（暂停分支的 `append_message` + `record_turn_usage`）共用同一事务，由调用方 `commit`；`claim` / `finish` / `rollback` / `mark_thread_deleted` / `expire` / `list_pending` 各自在独立短事务内 `commit`（`list_pending` 的惰性过期必须提交，否则请求会话关闭时回滚、过期行下次仍返回）。`claim` 必须 `UPDATE ... WHERE interrupt_id=... AND status='pending'`（不加过期条件，过期交给 `astream_resume` 步骤 4 置 `expired`）后立刻提交，流式期间不持有 DB 事务。所有时间用 §5.1 的 `_utcnow()`。
- `create` 按 `interrupt_id` 幂等：已存在就更新 `assistant_message_id / payload_json / context_json / expires_at`，不重复插行；显式写 `created_at=_utcnow()`；`ttl_seconds is None` 时回退 `get_app_settings().hitl_ttl_seconds` 再算 `expires_at`。
- `claim` 先按 `interrupt_id` 查出 `session.user_id` 校验归属，再 `UPDATE chat_interrupts SET status='resuming', decisions_json=..., resolved_at=:utcnow, heartbeat_at=:utcnow WHERE interrupt_id=... AND status='pending'`，用 `rowcount` 抢占；两步之间只有抢占会改状态，双标签仍只有一个赢；抢占成功后立即 `commit`。
- `expire` 分三段扫，全部用 `_utcnow()`，返回需要删 checkpoint 的 `thread_id` 列表（去重）：
  1. `status='pending' AND expires_at < now` → 置 `expired` 并收集 `thread_id`；
  2. `status='resuming' AND heartbeat_at < now - hitl_resume_grace_seconds` → 置 `expired` 并收集 `thread_id`（流式断开/重启兜底；进行中的续跑靠心跳续命，不会被误杀）；
  3. 终态行（`resumed/rejected/expired`）且 `expires_at < now` 且 `thread_deleted_at IS NULL` → 收集 `thread_id`（覆盖正常收尾删 thread 前崩溃等遗漏）。
  三段收集前都要检查同一 `thread_id` 下**不存在**其他 `pending/resuming` 行（同一轮可能有多条 interrupt 行共享 thread_id，旧行先过期时不能删掉新行还要用的 thread）。**调用方 `forget_thread` 返回 `True` 才调用 `mark_thread_deleted(db, threads)`，把该 `thread_id` 的所有行都标上 `thread_deleted_at`**；删除失败返回 `False` 的行不标记，留给下一轮清扫重试。已标记的行以后不再返回，避免每 60s 反复删除历史 thread；若删除后标记前进程崩溃，下一轮会重试（幂等）。
- `drop_session_threads` / `drop_turn_threads` 查询该会话/轮次下 `thread_deleted_at IS NULL` 的**所有**行的 `thread_id`（包含 `pending/resuming` 与未标记删除的终态行，去重）并返回列表（**不在这里删 checkpoint**）；只查 `pending/resuming` 会漏掉终态行——收尾删 thread 失败/崩溃后行被 FK 级联删掉，thread_id 丢失变永久孤儿。调用方先校验归属、再逐个 `ChatManager.forget_thread(tid)`，最后删会话/截断轮次，行由 FK 级联删除。
- `list_pending` 只返回 `status='pending' AND expires_at > now AND assistant_message_id IS NOT NULL` 的行（并顺带把该会话已过期的 pending 行置 `expired` 后提交，thread 留给清扫任务按 `thread_deleted_at` 处理）；`InterruptOut` 字段与前端 `ChatInterruptEvent` 对齐（`message_id` 非空、`status` 必返）。
- `ChatInterrupt` 加一个只读属性 `expires_at_iso`：`expires_at` 按 UTC 墙钟存储，序列化成带 `Z` 的 ISO 字符串给前端倒计时（`replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")`）；不要直接把 naive datetime 塞给 JS。

### 6.8 路由与请求模型

`backend/app/chat/router.py` 追加：

```python
@router.post("/chat/resume", summary="处理审批并续跑")
async def resume(payload: ChatResumeRequest, current_user: CurrentUser = Depends(get_current_user)):
    return StreamingResponse(
        _with_keepalive(_resume_stream(payload, current_user.id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/chat/interrupts", response_model=list[InterruptOut], summary="会话内未处理的审批")
async def list_interrupts(
    session_id: int,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """刷新页面/换标签页后恢复审批卡；只返回 pending 且未过期的行。"""
    # chat router 没有 session router 的 _owned_session，直接查一次归属
    session = await session_service.get_session(db, session_id, current_user.id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return await interrupt_service.list_pending(db, session_id)
```

`GET /chat/interrupts` **必须校验会话归属**：否则传别人的 `session_id` 就能读到别人的审批内容和工具参数。

`backend/app/chat/schemas.py`：

```python
class HitlDecision(BaseModel):
    type: Literal["approve", "edit", "reject", "respond"]
    edited_action: dict[str, Any] | None = None   # type=edit 时必填：{"name": ..., "args": {...}}
    message: str = ""                             # reject 的理由 / respond 的答复

class ChatResumeRequest(BaseModel):
    interrupt_id: str = Field(min_length=1, max_length=128)
    decisions: list[HitlDecision] = Field(min_length=1, max_length=16)

class InterruptOut(BaseModel):
    """字段与前端 ChatInterruptEvent 对齐：历史恢复可直接挂卡，无需缺省字段。"""
    type: Literal["interrupt"] = "interrupt"
    interrupt_id: str
    thread_id: str
    session_id: int
    message_id: int          # 非空：暂停分支强制先写 assistant 行；list_pending 过滤 assistant_message_id IS NULL 的坏行
    turn_id: int | None
    mode: str
    action_requests: list[dict[str, Any]]
    expires_at: str          # UTC ISO + Z，前端直接倒计时
    status: str
```

`_resume_stream` 与现有 `_event_stream` 同构：

```python
async def _resume_stream(payload: ChatResumeRequest, user_id: int) -> AsyncIterator[str]:
    async for event in astream_resume(
        user_id=user_id, interrupt_id=payload.interrupt_id,
        decisions=[d.model_dump(exclude_none=True) for d in payload.decisions],
    ):
        yield _sse(event)
```

新增 import：`from app.session import service as session_service`、`from app.database import get_db`、`from fastapi import HTTPException`；`astream_resume` 从 `.service` 引入。

### 6.9 配置与生命周期

`backend/app/config.py`（pydantic Settings，读 app/.env）：

```python
# ---- Human-in-the-Loop ----
hitl_enabled: bool = True
# 审批卡有效期：超过即 expired，前端只提示「已过期，请重新提问」
hitl_ttl_seconds: int = 900
# 抢占后多久没有心跳算失败：流式断开/进程重启时，resuming 超过这个时间标 expired
hitl_resume_grace_seconds: int = 120
# resuming 期间心跳间隔（必须明显小于 grace；长耗时工具/编排器靠它续命）
hitl_resume_heartbeat_seconds: int = 15
# checkpoint 落盘后端：sqlite（默认，跨重启可用）/ memory（测试用）
langgraph_checkpoint_backend: str = "sqlite"
langgraph_checkpoint_path: str = ""   # 空 = backend/var/langgraph/checkpoints.sqlite3
```

`app/.env.example` 同步加这几项，注释说明 `HITL_ENABLED=0` 即完全关闭。

新增 `backend/app/chat/checkpoint.py`：

```python
"""checkpoint saver 的开关与生命周期：只有 lifespan 建，别处只读。"""

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from app.config import Settings

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "var" / "langgraph" / "checkpoints.sqlite3"


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[Any]:
    if settings.langgraph_checkpoint_backend == "memory":
        from langgraph.checkpoint.memory import InMemorySaver
        yield InMemorySaver()                     # 测试 / 单进程演示
        return
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    path = Path(settings.langgraph_checkpoint_path or DEFAULT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先 touch 再 chmod：直接 chmod 一个还不存在的文件会 FileNotFoundError
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        yield saver
```

`lifespan` 用 `AsyncExitStack` 管住异步上下文，**不要**手动调 `saver.__aexit__`（`InMemorySaver` 没有这个方法；对 async contextmanager 手动 `__aexit__` 会破坏生成器状态）：

```python
import asyncio
import contextlib
from contextlib import AsyncExitStack

from app.chat import interrupt_service
from app.chat.checkpoint import open_checkpointer
from app.config import get_app_settings
from app.graph.hitl import build_middleware, hitl_enabled


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_app_settings()
    stack = AsyncExitStack()
    saver = None
    sweeper: asyncio.Task | None = None
    try:
        if hitl_enabled():
            saver = await stack.enter_async_context(open_checkpointer(settings))
            ChatManager.set_runtime(saver, build_middleware())
        try:
            async with AsyncSessionLocal() as db:
                pool = await ChatManager.get(db)
            logger.info("模型池预热完成：%s", pool)
        except Exception as exc:
            logger.warning("模型池预热失败，首次对话时会再试一次：%s: %s", exc.__class__.__name__, exc)
        if hitl_enabled():
            # 只有开启 HITL 才启动清扫；HITL_ENABLED=0 时保持与改造前完全一致
            sweeper = asyncio.create_task(interrupt_sweeper())
        yield
    finally:
        if sweeper is not None:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
        ChatManager.set_runtime(None, None)
        await stack.aclose()


async def interrupt_sweeper() -> None:
    """每 60s 扫一次：过期/停滞的审批置 expired，并删掉对应 checkpoint。"""
    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                threads = await interrupt_service.expire(db)
            # 只标记确认删除成功的 thread；删除失败的行保持 thread_deleted_at IS NULL，
            # 下一轮 expire 的第 3 段会再次返回它们重试
            deleted = [tid for tid in threads if await ChatManager.forget_thread(tid)]
            if deleted:
                async with AsyncSessionLocal() as db:
                    await interrupt_service.mark_thread_deleted(db, deleted)
        except Exception:
            logger.exception("审批清扫失败，下一轮继续")
```

注意顺序：先 `cancel()` 清扫 task，再 `stack.aclose()`，避免 saver 关掉后清扫任务还在用。

依赖：`pyproject.toml` 加 `langgraph-checkpoint-sqlite>=3`、`aiosqlite>=0.20`（`AsyncSqliteSaver` 需要）。`langgraph-checkpoint-sqlite 3.2.0`、`aiosqlite` 已确认可安装。

**安全项：`LANGGRAPH_STRICT_MSGPACK=true` 不能写在 `app/.env`。** `langgraph/checkpoint/serde/_msgpack.py:12` 在 import 时读 `os.getenv`，而 pydantic-settings 读 `.env` 不注入 `os.environ`。要写在启动脚本/进程环境里，且早于 `langgraph` import：

```bash
# 启动脚本：根目录 start_all.sh / scripts/run_stack.py 在 Popen 前 export；
# 生产环境写在 systemd 的 Environment= 里
export LANGGRAPH_STRICT_MSGPACK="${LANGGRAPH_STRICT_MSGPACK:-true}"
```

为什么默认 sqlite 而不是 InMemorySaver：开发脚本是 `uvicorn --reload`，改代码就重启进程；`InMemorySaver` 会让「暂停中的审批」在重启后凭空消失。sqlite 文件在 `backend/var/` 下，重启/热重载都能续跑，且不需要新服务。多进程的边界见 §10。

**会话删除/重新生成的清理钩子**：

- `session/router.py` 的删除端点：**先做归属校验**（复用 `_owned_session` / `get_session(db, session_id, current_user.id)`，不属于当前用户直接 404），再 `threads = await interrupt_service.drop_session_threads(db, session_id)`（含终态未标记删除的行），逐个 `await ChatManager.forget_thread(tid)`，最后 `delete_session`。不能在校验归属前按裸 `session_id` 清理，否则传别人的 `session_id` 即使最后返回 404 也已经删了别人的 checkpoint。
- `service.astream_chat` 的 `regenerate` 分支：归属校验已在前置 `get_session` 完成；先取 `last_turn_id`，再 `threads = await interrupt_service.drop_turn_threads(db, sid, last_turn_id)`（含终态未标记删除的行），逐个 `ChatManager.forget_thread(tid)`，最后 `truncate_last_turn`。
- 否则 FK 级联删了行，checkpoint thread 会变成孤儿，只靠 TTL 清扫也找不到 thread_id。

---

## 7. 策略：谁需要批，批到什么程度

优先级从高到低：

1. **agent 级 `hitl_json`**（`agents.hitl_json`）：

```json
{
  "tools": ["data_orchestrator"],
  "ttl_seconds": 900
}
```

2. **请求上下文**：`service.astream_chat` 把解析出的策略塞进 `ChatRuntimeContext`
   （`hitl_tools` 三态：`None` 用默认、`[]` 关闭、列表点名）；`when` 据此判定。
3. **注册表默认**：`ToolSpec.requires_approval` → `default_gated_tools()`。

### 7.1 三态与 `{}` 语义

| `hitl_json` | `hitl_tools` | 含义 |
|---|---|---|
| `NULL` | `None` | 用注册表默认（`requires_approval=True`） |
| `{}` | `[]` | 该 agent 关闭审批 |
| `{"tools": []}` | `[]` | 同上，显式写法 |
| `{"tools": ["x"]}` | `["x"]` | 只审 `x`（可扩到默认名单之外） |
| `{"ttl_seconds": 900}` | `None` | TTL 覆盖，审批面仍用默认 |

`{}` 必须在 `resolve_agent` 里显式映射成 `[]`；不映射的话 `gated_tool_names` 会把它当成「缺省」走默认，语义正好相反。

### 7.2 本期不做 agent 级 mode / allowed_decisions

中间件的 `interrupt_mode` 与每个工具的 `allowed_decisions` 在 `build_middleware()` 时固定，一张图服务全池。要让每个 agent 有自己的 mode/decisions，只能每个 agent 编译一张图，和「模型池一图复用」冲突。本期：

- `interrupt_mode` 全局 `batched`；
- `allowed_decisions` 全局 `["approve", "edit", "reject"]`；
- agent 级只支持 `tools` 与 `ttl_seconds`。

如果后续必须按 agent 配，再评估「按策略分组编译图」，不要把这些字段留在 `hitl_json` 里当死配置。

### 7.3 `AgentContext` 与 API

`AgentContext`（`backend/app/agents/service.py:28`）加：

```python
hitl_tools: list[str] | None
hitl_ttl_seconds: int | None
```

`resolve_agent` 读 `agent.hitl_json`，按 §7.1 映射；`agents/schemas.py` 的 `AgentCreate/Update/Out` 加 `hitl: dict | None`；`create_agent` / `update_agent` 做 `hitl` → `hitl_json` 映射（`update_agent` 的 `exclude_unset=True` 能区分「没传」和「显式 null」）。没有这三处，「管理员可在 agent 级覆盖」没有入口。

### 7.4 与现有「【待确认】」提示词的关系

`DEFAULT_SYSTEM_PROMPT`（`chat_manager.py:88`）要求模型把编排器返回的【待确认】先问用户。
这是**模型自觉**，不是机制。L1 上线后它仍保留，作为 L2 未落地前的兜底；两者不冲突：
一个拦的是「工具执行前」，一个处理「工具执行后仍缺口径」。

---

## 8. 前端改造

### 8.1 `frontend/src/api/chat.ts`

```ts
export interface ChatInterruptAction {
  name: string
  args: Record<string, unknown>
  description?: string
  call_id: string
  allowed_decisions: Array<'approve' | 'edit' | 'reject' | 'respond'>
}
export interface ChatInterruptEvent {
  type: 'interrupt'
  interrupt_id: string
  /** 这条 assistant 消息的 id：卡片挂回气泡、resume 定位气泡都用它；后端保证非空 */
  message_id: number
  thread_id: string
  session_id: number
  turn_id: number | null
  mode: 'batched' | 'per_call'
  action_requests: ChatInterruptAction[]
  expires_at: string
  /** 历史恢复接口返回 pending；流式 interrupt 事件也带同名字段，前端统一按它判断 */
  status: string
}
export interface ChatInterruptResolvedEvent {
  type: 'interrupt_resolved'
  interrupt_id: string
  decisions: Array<{ index: number; type: 'approve' | 'edit' | 'reject' | 'respond' }>
}
export interface HitlDecision {
  type: 'approve' | 'edit' | 'reject' | 'respond'
  edited_action?: { name: string; args: Record<string, unknown> }
  message?: string
}
```

`ChatDoneEvent` 加 `message_id: number | null`；`ChatEvent` 联合类型追加 `interrupt` / `interrupt_resolved`。

新增 `resumeChat(payload, onEvent, signal)`：把 `api/chat.ts:137` 的 `parseFrame()` 与 `:212` 起的 `ReadableStream` 分帧循环抽成公共函数，`streamChat`（`:167`）与 `resumeChat` 共用，避免两份 SSE 解析各自演进。

### 8.2 `frontend/src/stores/chat.ts`

`ChatMessage` 加：

```ts
/** 服务端消息 id：暂停/续跑按它找到同一条气泡；本地新建时为 null */
serverId: number | null
/** 本轮待处理的审批；null 表示没有暂停 */
interrupt: ChatInterruptEvent | null
/** 审批结果（气泡头部展示「已批准 / 已拒绝」） */
interruptDecision: '' | 'approve' | 'edit' | 'reject'
```

`newMessage()` 给所有新字段补默认值（`serverId: null`、`interrupt: null`、`interruptDecision: ''`）。

`applyEvent` 新增分支：

- `meta`：不变。
- `interrupt`：`bubble.serverId = event.message_id`；`bubble.interrupt = {...}`；`bubble.interruptDecision = ''`（二次中断时清掉上一次审批结果）；`bubble.streaming = false`；**不动 `busy`**（`busy` 由 `send` / `resume` 的 `finally` 统一释放，卡片绑在 `message_id` 上不会串轮）。`ev_interrupt` 也返回 `status: 'pending'`，与 `InterruptOut` 字段保持一致。
- `interrupt_resolved`：`bubble.interrupt = null`；`bubble.interruptDecision` 取 decisions 的综合结果（有 reject 记 reject，有 edit 记 edit，否则 approve）；decisions 已由后端归一为 `{index, type}`。
- `done`：`if (event.message_id) bubble.serverId = event.message_id`；`if (!bubble.content) bubble.content = event.content`；`bubble.streaming = false`。
  **不要 `bubble.content += event.content`**：续跑的 token 事件已经把正文追加过了，`done.content` 是同一份，追加会翻倍。

新增 `resume(target: ChatInterruptEvent, decisions: HitlDecision[])`：

```ts
async function resume(target: ChatInterruptEvent, decisions: HitlDecision[]) {
  if (busy.value) return
  if (target.message_id == null) return
  const bubble = messages.value.find((m) => m.serverId !== null && m.serverId === target.message_id)
  if (!bubble) return
  busy.value = true
  bubble.streaming = true
  bubble.error = ''
  bubble.interruptDecision = ''
  controller = new AbortController()
  try {
    await resumeChat(
      { interrupt_id: target.interrupt_id, decisions },
      (event) => applyEvent(event, bubble),
      controller.signal,
    )
  } catch (e) {
    bubble.error = e instanceof Error ? e.message : '审批失败'
  } finally {
    bubble.streaming = false
    busy.value = false
    controller = null
  }
}
```

`resume` 必须置 `busy` 并独占 `controller`：不置 busy 就能和 `send()` 并发，两者共用同一个 `controller`，`stop()` 会打断错的那条。

### 8.3 新组件 `frontend/src/components/HitlApprovalCard.vue`

渲染 `action_requests`：

- 头部：`需要确认 · N 个操作` + 倒计时（`expires_at`） + 工具中文名
  （复用已有的 `GET /settings/tools`，它返回 `name / label / icon`；取不到时回退显示内部名，
  避免卡片上出现裸的 `data_orchestrator`）；
- 每项：工具名、参数折叠 JSON（默认只展示 `question` / `context` / `deliverable` 这类关键键）、
  三个按钮 批准 / 修改 / 拒绝；「修改」打开参数编辑框，提交时带 `edited_action.args`；
- 底部：`全部批准`（一次性 approve 所有项）；
- 已处理态：按钮换成单行状态文案，卡片不可再点。

挂载点在 `HomeStage.vue` 的助手气泡内、时间线之后。

### 8.4 历史恢复

`loadSession()` 拉完消息后：

1. `newMessage` 时把 `msg.serverId = r.id`；
2. 调 `GET /chat/interrupts?session_id=`；返回的 `InterruptOut` 已含 `type / interrupt_id / thread_id / session_id / message_id / turn_id / mode / action_requests / expires_at / status`，与 `ChatInterruptEvent` 字段一致（`message_id` 非空、含 `status`），可直接挂到 `bubble.interrupt`（只挂 `status === 'pending'` 的行）；
3. 有 pending 就按 `m.serverId !== null && m.serverId === message_id` 把卡挂到对应气泡。

暂停时已经强制写了 assistant 行（即使正文为空），所以刷新后一定有一条可挂卡的气泡；不需要 `turnId`，也不需要按 `turn_id` 合并两条 assistant 行——一轮只有一条。

历史工具行要读 `tc.status` / `tc.decision`：`rejected` 显示「已拒绝」而不是「完成」，`decision='edit'` 时参数展示 `input_json`（后端已覆盖成编辑后的值）。前端 `ToolCall` 接口与 `api/session.ts` 的 `ToolCallDto` 同步加这两个字段，否则历史里看不出审批结果。

---

## 9. 已知边界与后续

### 9.1 同一轮的工具调用计数

`count_tool_calls_this_turn`（`chat_manager.py:197`）按消息里的 `tool_calls` 计数，
暂停不会重置计数；续跑时 `max_calls` 仍按本轮累计，这是期望行为（避免靠「先拒绝再批准」绕过上限）。
被拒绝的调用也会计入：模型已经发出过这次调用，预算就该扣。

### 9.2 编排器内计划审批（L2）为什么本期不做

`data_orchestrator` 在工具内部自己 `graph.ainvoke()` 跑编排图（`app/tools/data_orchestrator.py:120`
→ `app/sqlcodeorchestrator/graph.py:183`），与主图是两个独立 run、两套 checkpoint 命名空间。
在编排图里 `interrupt()`，中断只会停在编排图自己的 thread 上；外层工具拿到的仍是一个字符串返回值，
外层 `Command(resume=...)` 到不了它。硬做只有两条路，都不便宜：

- **子图化**：把编排器变成主图的节点（`add_node("data_orchestrator", subgraph)`），共享 checkpoint 与 thread，
  中断自然冒泡。代价是工具失去 `ToolNode` 的自动消息封装，要手写 `ToolMessage`，模型池「一图复用」也要改成按需构图。
- **独立审批端点**：编排器跑自己的 thread（`{session}:{turn}:orch`），工具把 interrupt 包成特殊信封返回，
  前端走第二套审批流。代价是两套暂停语义，用户会看到两种审批卡。

结论：L1 先把「工具级」跑通并沉淀协议，L2 复用同一张 `chat_interrupts` 表与同一套卡片，
等有真实需求再按子图化改造（改造点已在上面列全）。

### 9.3 `respond`（ask-user）

中间件已支持「不执行工具、把人的回答当工具结果」。本期只在协议里留字段，
不开放到这个名单：现有工具都不是 ask-user 语义，硬开会让审批卡变成「替我回答工具」，语义混乱。
后续新增「向用户追问」类工具时，把 `allowed_decisions` 加上 `respond` 即可，前后端协议已就绪。

### 9.4 单中断假设

本期 L1 只有一个中间件、一次 `after_model` 产生一个 batched interrupt，`pending_interrupts` 取第一条即可。
如果后续接入并行子图或多 gate，需要把 `interrupts` 全部落库并逐个 resume；`Command(resume=...)` 在 batched 模式下只恢复一个，
其余会挂住。这是 L2 子图化时要一起解决的问题。

---

## 10. 部署与并发约束

| 约束 | 现状 | 要求 |
|---|---|---|
| 进程数 | 单进程 + `--reload` | 保持单进程。`--workers N` 下 sqlite/内存 saver 各自为政，resume 可能打到没有 checkpoint 的进程 |
| 多机 | 无 | 要么粘性路由（同一 session 固定进程），要么换共享 saver（Postgres/Redis/自研 MySQL） |
| sqlite 写并发 | 单写者 | 每个中断只在 resume 时写一次；冲突已由 `UPDATE ... WHERE status='pending'` 兜住 |
| 过期清理 | 无 | `GET /chat/interrupts` 只返回未过期行并惰性置过期；resume 前判定 `expires_at`；另加 lifespan 后台任务（仅 `HITL_ENABLED=1` 时启动），每 60s 执行：<br>1) `pending AND expires_at < now` → `expired` + 收集 thread；<br>2) `resuming AND heartbeat_at < now - grace` → `expired` + 收集 thread（续跑期间每 15s 写 `heartbeat_at`，长流不会被误杀）；<br>3) 终态行 `expires_at < now AND thread_deleted_at IS NULL` 且同一 `thread_id` 无 `pending/resuming` 行 → 收集 thread；删 thread 成功后把该 thread 的所有行标 `thread_deleted_at`，不重复删 |
| checkpoint 体积 | 每轮一个 thread | 正常完成/异常/无新中断时 `adelete_thread`（`forget_thread` 失败不标记，交给清扫重试）；过期同样删；保留窗口 = TTL |
| 会话删除/重新生成 | 无 | 走 §6.9 的 `drop_session_threads` / `drop_turn_threads`（返回 thread_id 列表），**先校验会话归属**，再删 thread，最后删行，避免越权与孤儿 |

---

## 11. 测试与验收

### 11.1 自动化测试（新增）

`backend/tests/test_hitl_gate.py`

- `default_gated_tools` 来自注册表：给一个测试工具标 `requires_approval=True`，不手改常量也能进默认名单。
- `gated_tool_names` 三态：缺省 → 默认名单；`[]` → 空；点名 → 点名（可扩到默认名单外）。
- `_when`：上下文命中返回 True、未命中 False；**runtime 无 context 时按 `{}` 走默认策略（fail-closed）**：默认 gated 工具返回 True、未 gated 返回 False，不静默放行。

`backend/tests/test_hitl_flow.py`（图级，用 `InMemorySaver` + 假模型）

- 触发中断：`astream` 结束后 `pending_interrupts` 非空；服务层没有 `done` 事件；
- **暂停时没有 `on_tool_start`**：断言事件列表里不存在 gated 工具的 `on_tool_start`；
- `pending_interrupts` 的 `gated_calls` 带有 `call_id`，且与 `action_requests` 按顺序对齐；
- **续跑工具事件带完整上下文**：resume 时 `on_tool_start` 的 `call_id` 非空、`input` 为原/编辑后参数，`on_tool_end` 的 `duration_ms` 非空；同一模型调用里混有 gated 与未 gated 工具时两者都要正确；`initial_tool_calls` 不传时该断言应失败（回归保护）；
- approve：工具被执行一次（计数器 = 1），产出后续正文与 `done`；
- reject：工具执行 0 次，模型收到拒绝 ToolMessage 后仍能产出正文；
- edit：执行时拿到的是编辑后的 args；
- 同一 `interrupt_id` 第二次 resume → `error("该审批已被处理")`，工具不再执行；
- 连续两次中断：第二次 `interrupt_id` 不同，第二次 resume 仍能正常完成；
- `ModelAgent.astream` 的 `initial_segment_id` 续接：暂停在段 1，续跑后的模型调用是段 2。

`backend/tests/test_chat_hitl_service.py`

- 暂停：assistant 行存在（正文可空、`turn_id` 正确、`message_id` 写入 interrupt 行）；`chat_tool_calls` **没有待审 gated 工具的行**；若暂停前已执行过普通工具，则这些行已随 assistant 行落库（不能丢）；`chat_interrupts.status='pending'`、`context_json` 完整（含 `agent_id`、`segment_id`）；
- 正常完成/异常/无中断：`forget_thread` 被调用且本轮无 interrupt 行时 thread 被删除（sweeper 找不到它，只能在这里删）；
- **`astream_chat` 透传 `hitl_tools`**：agent 级 `hitl_json={}` 时首轮不暂停，`{"tools": ["x"]}` 只拦 `x`，`NULL` 走默认；`hitl_tools=[]` 不会被当缺省；
- approve 续跑：同一 assistant 行内容更新（不新增第二条），工具行 `status='done'`、`decision='approve'`、`input_json` 完整且**恰好一行**（不出现 tool_start/tool_end 重复行）、`segment_id` 等于暂停段号；若续跑后模型进入新段再调普通工具，该行 `segment_id` 等于新段号；`chat_interrupts.status='resumed'`；
- 续跑后记忆上下文可用：`/chat/resume` 进入后 `save_memory/search_memory` 能读到正确 `user_id/agent_id`（`set_memory_context` 已恢复）；
- reject 续跑：合成了 `status='rejected'` 的工具行，`input_json` 是原参数、`result_text` 是理由；
- edit：`input_json` 是改后参数、`decision='edit'`；
- 第二次中断：旧行终态、新行 pending（`segment_id` 更新为当前段）、assistant 行仍只有一条；
- usage：首段 + 续跑段累加，不是覆盖；
- 过期 resume → `status='expired'` + `error` 事件；`claim` 后立刻可见 `status='resuming'`（独立事务已提交）；
- `GET /chat/interrupts` 传别人的 `session_id` → 403/404，不返回数据；过期 pending 不返回；`list_pending` 的惰性过期已提交（关闭请求会话后仍是 `expired`）；
- **删除会话越权**：用别人的 `session_id` 调 `DELETE /sessions/{id}` 返回 404，且对方 pending 审批与 checkpoint 均未被删除；
- **删除会话/轮次覆盖终态行**：收尾删 thread 失败（`thread_deleted_at IS NULL`）后删除会话/重新生成，仍能返回该 thread_id 并调用 `forget_thread`，不留孤儿；
- **清扫幂等与心跳**：终态行只被 `expire` 返回一次（`thread_deleted_at` 置位后不再返回）；`forget_thread` 返回 False 时不清 `thread_deleted_at`，下一轮重试；心跳持续更新的 `resuming` 行在超过 grace 后仍不被置过期；心跳停止超过 grace 才过期；
- **时间基准**：`expires_at/resolved_at/heartbeat_at` 与 `_utcnow()` 同基准，`expires_at_iso` 以 `Z` 结尾；
- **记忆入队失败不影响响应**：`enqueue_turn` 抛错时正常路径仍产出 `done`。

### 11.2 手工验收清单

1. 问一个需要取数的问题（触发 `data_orchestrator`）→ 出现审批卡，SSE 有 `interrupt`、无 `done`。
2. 批准 → 工具执行、编排器返回、正文继续；`chat_tool_calls` 里该行 `status=done`、`decision=approve`。
3. 拒绝 → 没有实际执行记录，但有一条 `status=rejected` 的工具行；模型给出「已按你的要求不执行」的说明。
4. 修改参数（把时间范围改掉）→ 库里 `input_json` 是改后的值，`decision=edit`。
5. 刷新页面 → 卡片还在；换标签页同样能看到（按 `message_id` 挂回同一条气泡）。
6. 停 15 分钟再处理 → `error` 提示已过期，且该 thread 的 checkpoint 已删。
7. 连续两次审批 → 第二次卡片正常出现，批准后同一轮回答接上。
8. `HITL_ENABLED=0` 重启 → 全程无审批卡，行为与改造前一致（回归基线）。

---

## 12. 落地顺序（按可独立提交的粒度）

| 步骤 | 内容 | 可验证产物 |
|---|---|---|
| S1 | 迁移：`chat_interrupts`（含 `assistant_message_id/context_json`）、`chat_tool_calls.status/decision`、`agents.hitl_json` + ORM + `ToolCallOut`/mapper + agent schemas | `alembic upgrade head` 通过，`pytest tests/test_session*.py` 绿 |
| S2 | `ToolSpec.requires_approval` + `iter_tool_specs/all_tool_names` + 两个工具标记 + `app/graph/hitl.py` | `pytest tests/test_hitl_gate.py` 绿 |
| S3 | checkpointer 模块 + lifespan 注入（仅启用时启动 sweeper）+ `ModelAgent` 接 checkpointer/middleware/初始 staged/segment | 无中断时回归：现有 `tests/test_chat_model_pool.py` 全绿 |
| S4 | `pending_interrupts`（含 `gated_calls`）/ `forget_thread`（返回 bool）+ service 暂停分支（含 `hitl_tools` 透传、暂停前工具行落库、正常/异常/无中断删 thread）+ `ev_interrupt` | 图级测试：中断不产 `done`、不产待审工具的 `tool_start`、暂停前普通工具行保留 |
| S5 | `/chat/resume` + `/chat/interrupts` + `astream_resume`（`initial_tool_calls`/心跳/记忆上下文恢复/写回/合成 reject）+ `interrupt_service` 原子抢占/收尾/清理/`mark_thread_deleted`/终态 thread 清理 + 删除归属校验 | 服务层测试：三种决定 + 续跑事件完整 + 双击冲突 + 二次中断 + 过期 + 清扫幂等 + 删除覆盖终态行 |
| S6 | 前端事件、store（`serverId`/`interrupt`）、审批卡、历史恢复 | 手工清单 1–7 |
| S7 | `HITL_ENABLED=0` 回归 + `LANGGRAPH_STRICT_MSGPACK` 启动脚本 + 文档更新（`stream_protocol` 表、`app/.env.example`、`.env` 说明） | 手工清单 8 |

回滚：`HITL_ENABLED=0` 即恢复到「无审批」路径；表与列保留不影响旧逻辑（`status` 默认 `done`、`hitl_json` 默认 NULL）。`alembic downgrade` 只在确认没有 pending 行时执行。

---

## 13. 风险表

| 风险 | 影响 | 处置 |
|---|---|---|
| `__interrupt__` 在子图/并行分支重复出现 | 前端收到重复卡 | 只信 `aget_state().interrupts`；事件仅作提示 |
| 模型在中断前已输出半段正文 | 用户看到断句 | 暂停时先写同一 assistant 行；续跑在原行追加，历史不会出现两条同轮气泡 |
| 双标签同时点批准 | 工具被执行两次 | `UPDATE ... WHERE status='pending'` 原子抢占，`rowcount=0` 直接报错 |
| 续跑丢失 thinking / tool_names | 档位漂移、工具白名单失效 | `context_json` 随中断落库，resume 原样回填（§6.6 步骤 5） |
| 续跑时 `seq` 从头计数 | 工具行在历史里插到旧行前面 | `seq` 从本轮已有最大值继续（`load_tool_calls` 按 `seq, id` 排序） |
| checkpoint 里含工具入参与业务数据 | 落盘敏感信息 | 文件权限 0600；只存 round 级 thread 并在完成后删除；`LANGGRAPH_STRICT_MSGPACK=true`（进程环境，不是 app/.env） |
| 热重载/重启丢审批 | 卡片点了报错 | 默认 sqlite saver；resume 前 `aget_state` 检查，丢失统一返回「已过期，请重新提问」 |
| 客户端在 resume 流中断开 | 工具可能已执行、checkpoint 未收尾 | 保持 `resuming`，心跳停止后按 `heartbeat_at` 的 grace 置 `expired`，不自动重试（避免重复执行） |
| 续跑缺少 `on_chat_model_end` 导致 `tool_start` 丢 `call_id/input`、工具行重复 | 前端徽标缺参数、历史工具行重复 | `astream` 增加 `initial_tool_calls` 预置 `staged/pending`；服务测试断言一次调用恰好一行且 `call_id/input_json` 完整 |
| 长耗时续跑被清扫误杀 / 终态行反复删 thread | 审批被提前置过期、每 60s 重复删历史 thread | 心跳续租 `heartbeat_at`；终态行用 `thread_deleted_at` 标记只删一次 |
| 删除会话清理越权 / 孤儿 checkpoint | 可删他人 checkpoint、thread 泄漏 | 先 `get_session` 校验归属；`drop_*` 返回 `thread_id` 列表并逐个 `forget_thread` |
| 时间基准混用（UTC 与 MySQL +08:00） | 审批提前/延后 8 小时过期 | 本表所有 HITL 时间统一 Python `_utcnow()` naive UTC，禁止 SQL `NOW()` 混用 |
| `hitl_tools` 首轮未透传 / `[]` 被当缺省 | agent 级策略不生效或无法关闭审批 | `astream_kwargs` 按三态显式传 `hitl_tools`；补服务测试 |
| 中间件版本行为变化（`per_call` 将成默认） | 审批粒度变化 | 固定 `interrupt_mode="batched"` 显式声明，升级 langchain 时按本文件的验收清单回归 |
| 暂停前已执行的普通工具行被丢 / 正常轮不删 checkpoint | 历史缺工具行、sqlite 无限增长 | 暂停分支传已收集的 `tool_calls`；正常/异常/无中断路径都 `forget_thread` |
| 续跑丢记忆上下文 / `segment_id` 写错段 | 记忆工具报错、历史工具行归错段 | `astream_resume` 调 `set_memory_context`；工具行按事件流当前段号逐行写 |
| 终态未删 thread 被会话删除级联成孤儿 / 删除失败被误标已删 | checkpoint 泄漏 | `drop_*` 查 `thread_deleted_at IS NULL` 全部行；`forget_thread` 返回成功后才标记 |

---

## 14. v2 修订对照

| # | v1 的问题 | v2 的落点 |
|---|---|---|
| 1 | 暂停时没有 `tool_start`，`pending_approval` 行写不出 | §2.1 实测、§5.2 取消该状态、§6.5 暂停不写工具行 |
| 2 | 空正文暂停时整条 assistant 行不落库 | §6.5 暂停分支强制写 assistant 行（允许空正文） |
| 3 | `append_message` / `ToolCallOut` 不接 `status/decision` | §5.4、§6.5 |
| 4 | 续跑 context 无处可取 | §5.1 `context_json`、§6.6 步骤 5、§7.3 |
| 5 | §4 无条件 `adelete_thread` 与二次中断冲突 | §4/§6.6 步骤 9–10：无新 pending 才删 |
| 6 | `thread_id=""` 被当成无状态 | §6.3 挂 checkpointer 后强制非空 |
| 7 | 前端 `turnId` 不存在 | §8.2/§8.4 改用 `message_id` + `serverId` |
| 8 | `done` 追加正文会翻倍 | §8.2 `done` 只在空时兜底 |
| 9 | `interrupt_resolved` 没发出、单值装不下多决定 | §6.4 `decisions` 列表、§6.6 步骤 6 |
| 10 | 抢占先置 `resumed`，失败不可重试 | §6.6 `resuming` 中间态 + 失败策略 |
| 11 | `open_checkpointer`/`checkpointer()` 名字与用法不一致 | §6.9 `async with` + `AsyncExitStack` |
| 12 | `hitl_enabled()` 未定义 | §6.2 显式定义 |
| 13 | agent 级 `mode/allowed_decisions` 是死配置 | §7.2 明确本期全局，字段移出 `hitl_json` |
| 14 | agent 级 `tools` 只能收窄 | §6.2 `interrupt_on` 覆盖 `all_tool_names` |
| 15 | `{}` 语义反转 | §7.1 显式映射 `{}` → `[]` |
| 16 | 默认名单硬编码，未从注册表派生 | §6.1 `iter_tool_specs`、§6.2 `default_gated_tools` |
| 17 | `agents.hitl_json` 没有管理入口 | §5.4/§7.3 schemas + create/update 映射 |
| 18 | `GET /chat/interrupts` 不校验归属 | §6.8 `get_session` 校验归属 |
| 19 | `record_turn_usage` 覆盖而非累加 | §6.6 步骤 8 `accumulate=True` |
| 20 | 记忆管线重复入队 | §6.5 暂停不入队、§6.6 步骤 10 只入一次 |
| 21 | `resume` 不设 busy/controller | §8.2 `resume()` 置 busy + 独占 controller |
| 22 | `turn_id` 为空时 thread 变 `"None"` | §6.2 `thread_id_of` 抛错 |
| 23 | `cancelled` 状态不可达、删除会话留孤儿 thread | §5.1 去掉 `cancelled`、§6.9 清理钩子 |
| 24 | checkpoint 丢失没检测 | §6.6 步骤 4 `pending_interrupts` 检查 |
| 25 | `LANGGRAPH_STRICT_MSGPACK` 放 app/.env 无效 | §6.9 启动脚本 export |
| 26 | 迁移 FK 用 BIGINT 与 INT 不匹配 | §5.1 全部 `INT` |
| 27 | `seq` 续跑从头计数导致历史乱序 | §6.6 步骤 8 从本轮最大值继续 |
| 28 | 行号漂移、`snap.next` 示例、G3 判据、`expires_at` 时区/索引、单中断边界 | §2、§2.1、§1.1 G3、§5.1、§9.4 |

---

## 15. v2.1 评审修正

| # | 问题 | 修法 |
|---|---|---|
| 1 | 续跑不重发 `on_chat_model_end`，`staged/pending` 为空，`tool_start` 丢 `call_id/input`，`tool_end` 多落一条重复工具行、`duration_ms=None`；同轮未 gated 的并行工具同样受影响 | §2.1 实测补充；§6.3 `astream` 新增 `initial_tool_calls` 预置、`pending_interrupts` 返回 `all_calls`；§6.6 步骤 3/7 传含未 gated 调用的 `executed_calls`；§11 补事件与单行断言 |
| 2 | `astream_chat` 漏传 `hitl_tools`，agent 级策略/`{}` 关闭首轮不生效 | §6.5 按三态显式传 `astream_kwargs["hitl_tools"]`；§7 呼应；§11 补测试 |
| 3 | `claim` 未明确短事务提交，长流期间持锁/状态不可见/崩溃回滚 | §6.6 步骤 1、§6.7 明确独立短事务立即 `commit` |
| 4 | `expire` 终态行无限重复删除；`resuming` 无心跳，长流被 grace/TTL 误杀 | §5.1 加 `heartbeat_at` / `thread_deleted_at`；§6.6 步骤 7 心跳；§6.7 `expire` 三段与 `mark_thread_deleted`；§10 同步 |
| 5 | 删除会话清理先于归属校验导致越权；`drop_*` 返回 `None` 无法删 checkpoint | §6.7 返回 `list[str]`；§6.9 先 `get_session` 再清理并逐个 `forget_thread` |
| 6 | `HITL_ENABLED=0` 仍启动 sweeper | §6.9 把 `create_task` 放进 `if hitl_enabled()`；§11 回归 |
| 7 | UTC `expires_at` 与 MySQL +08:00 `NOW()`/`CURRENT_TIMESTAMP` 混用 | §5.1 统一 `_utcnow()` 助手，所有 HITL 时间显式写入、统一比较 |
| 8 | `_persist_normal` 丢了记忆入队的 `contextlib.suppress` | §6.5 恢复 suppress；§11 补异常测试 |
| 9 | `InterruptOut` 缺 `type/thread_id/session_id`，与前端 `ChatInterruptEvent` 不一致；`list_pending` 未过滤过期 | §6.8 补齐字段；§6.7 `list_pending` 过滤/惰性过期；§8.4 直接挂卡 |
| 10 | `segment_id` 无来源且续跑从 1 重数；`append_tool_calls` 用 max+1 语义错误 | §5.1 `context_json.segment_id`；§6.3 `initial_segment_id`；§6.6 步骤 8 逐行取事件段号（预置行用暂停段号，新段工具用递增后段号）；§5.4 修正描述 |
| 11 | `interrupt_resolved` decisions 原始结构 vs `{index,type}` 不一致；二次中断前端残留旧 `interruptDecision` | §6.6 步骤 6 归一；§8.2 `interrupt` 分支清空 `interruptDecision`，`resume` 清空 error/decision |
| 12 | `build_middleware` 依赖 `app.tools` 导入；`forget_thread` 缺 `contextlib`；`context_json` 缺 `agent_id` 致记忆入队缺字段；前端接口名 `ToolCallDto` | §6.2 `build_middleware` 内导入 `app.tools`；§6.3 补 import；§5.1/§6.5 存 `agent_id`；§8.4 修正名称 |

---

## 16. v2.2 评审修正

| # | 问题 | 修法 |
|---|---|---|
| 1 | 暂停分支传 `tool_calls=[]`，暂停前已执行的普通工具行丢失 | §2.1/§5.2 澄清暂停只针对待审 gated 工具；§6.5 暂停分支落 `tool_calls`；§11 补断言 |
| 2 | 正常完成/异常/无中断路径不删 checkpoint，普通轮 thread 永不被 sweeper 找到 | §4/§6.5 明确正常、异常、`finally` 无中断兜底均调 `ChatManager.forget_thread`；§10/§11 同步 |
| 3 | `claim` 的 `expires_at > now` 让过期行走不到步骤 4 的置 `expired` 分支 | §6.6 步骤 1、§6.7 `claim` 去掉过期条件，过期由步骤 4 统一处理；§11 断言成立 |
| 4 | `_persist_normal` 不维护 `persisted`，`except` + `finally` 会重复落 assistant 行/usage/记忆 | §6.5 `_persist_normal` 内部判 `persisted` 并置位；暂停分支进事务前置位；§11 同步 |
| 5 | `astream_resume` 未恢复 `set_memory_context`，续跑后记忆工具上下文缺失 | §6.6 步骤 5 显式恢复 `user_id/agent_id/session_id/turn_id`；§11 补测试 |
| 6 | 续跑工具行统一写暂停段号，后续模型段的工具归错段 | §5.1/§5.4/§6.5/§6.6 步骤 7–8 改为逐行取事件当前段号（预置行用暂停段号）；§11 补断言 |
| 7 | `drop_session_threads` / `drop_turn_threads` 只查 `pending/resuming`，终态未删 thread 被级联成孤儿 | §6.7/§6.9/§10 改为查询 `thread_deleted_at IS NULL` 的全部行；§11 补测试 |
| 8 | `ttl_seconds=None` 时 `create` 无默认回退 | §5.1/§6.7 明确回退 `get_app_settings().hitl_ttl_seconds` |
| 9 | `expires_at_iso` 用 `isoformat()` 不会输出 `Z`，与测试断言矛盾 | §5.1/§6.7 统一 `.replace("+00:00", "Z")` |
| 10 | `InterruptOut.message_id` 可空、前端非空，且 `resume` 的 `serverId === message_id` 可能误配空值；前端接口缺 `status` | §6.8 `message_id` 非空、`list_pending` 过滤坏行；§8.1 补 `status`；§8.2/§8.4 加非空保护 |
| 11 | `forget_thread` 吞异常无返回值，删除失败后仍 `mark_thread_deleted` 导致永久漏删 | §6.3 返回 `bool` 并记日志；§6.6 步骤 10、§6.9 sweeper 仅标记成功项；§6.7/§11 同步 |
| 12 | `_when` 在 runtime 无 context 时 fail-open，与默认审批三态冲突 | §6.2 缺 context 按 `{}` 走默认策略（fail-closed）；§7/§11 同步 |
| 13 | `list_pending` 惰性过期未明确提交事务 | §6.7 事务边界纳入 `list_pending` 并明确提交；§11 补断言 |
| 14 | `record_turn_usage(accumulate=True)` 只写参数名，未定义累加口径 | §5.4/§6.6 步骤 8 写明总量累加、`model_calls += len(valid)`、`last_*` 与 details 取本次最后一段 |
