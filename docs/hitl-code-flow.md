# HITL（工具级审批）代码流程与函数说明

> 代码基准：`e30a083`。所有链接可直接点击跳转到对应文件行号。

**一句话**：HITL 基于 `HumanInTheLoopMiddleware` + LangGraph checkpointer，审批状态单独落 `chat_interrupts` 表，通过 `/chat/resume` 用 `Command(resume=...)` 从原 checkpoint 续跑；前端始终复用同一条 assistant 气泡。

---

## 1. 模块地图

| 层 | 文件 | 职责 |
|---|---|---|
| 启动装配 | [backend/app/main.py:53](../backend/app/main.py#L53) | lifespan 打开 checkpointer、注入中间件、启动清扫任务 |
| 审批策略 | [backend/app/graph/hitl.py:47](../backend/app/graph/hitl.py#L47) | 构造中间件、`when` 判定、thread_id |
| 图构建 | [backend/app/chat/chat_manager.py:412](../backend/app/chat/chat_manager.py#L412) | `create_agent` 挂中间件与 checkpointer |
| 图事件翻译 | [backend/app/chat/chat_manager.py:512](../backend/app/chat/chat_manager.py#L512) | `astream_events` → 协议事件；`pending_interrupts` 读快照 |
| 审批表服务 | [backend/app/chat/interrupt_service.py:1](../backend/app/chat/interrupt_service.py#L1) | 建/抢/校验/心跳/清扫 |
| 对话编排 | [backend/app/chat/service.py:165](../backend/app/chat/service.py#L165) | 首次问答暂停落库、续跑编排 |
| HTTP/SSE | [backend/app/chat/router.py:141](../backend/app/chat/router.py#L141) | `/chat/resume`、`/chat/interrupts` |
| 请求/响应模型 | [backend/app/chat/schemas.py:43](../backend/app/chat/schemas.py#L43) | `HitlDecision`、`ChatResumeRequest`、`InterruptOut` |
| 协议事件 | [backend/app/graph/stream_protocol.py:149](../backend/app/graph/stream_protocol.py#L149) | `ev_interrupt`、`ev_interrupt_resolved` |
| 数据模型 | [backend/app/session/models.py:160](../backend/app/session/models.py#L160) | `chat_interrupts` 表 |
| 前端 API | [frontend/src/api/chat.ts:307](../frontend/src/api/chat.ts#L307) | `resumeChat`、`listInterrupts` |
| 前端状态 | [frontend/src/stores/chat.ts:153](../frontend/src/stores/chat.ts#L153) | 事件合并、审批卡挂载、续跑 |
| 前端卡片 | [frontend/src/components/HitlApprovalCard.vue:1](../frontend/src/components/HitlApprovalCard.vue#L1) | 审批卡交互与倒计时 |

---

## 2. 启动装配（backend/app/main.py / checkpoint.py）

### `open_checkpointer(settings)` — [backend/app/chat/checkpoint.py:14](../backend/app/chat/checkpoint.py#L14)
- 异步上下文管理器，按 `settings.langgraph_checkpoint_backend` 选后端：
  - `memory` → `InMemorySaver`（测试/单进程演示）
  - `sqlite`（默认）→ `AsyncSqliteSaver`，路径 `langgraph_checkpoint_path` 或默认 `backend/var/langgraph/checkpoints.sqlite3`；先 `touch(mode=0o600)` 再 `chmod(0o600)` 避免文件不存在报错。
- 产出 saver 实例供 `ChatManager.set_runtime` 注入；退出时由 `AsyncExitStack` 关闭连接。

### `hitl_enabled()` — [backend/app/graph/hitl.py:62](../backend/app/graph/hitl.py#L62)
- 读取 `settings.hitl_enabled`（默认 `True`），控制是否挂 checkpointer/中间件/清扫任务。

### `interrupt_sweeper()` — [backend/app/main.py:36](../backend/app/main.py#L36)
- 后台死循环，每 60s 执行一次：
  1. 开独立 DB 会话调 `interrupt_service.expire(db)` 拿到待删 `thread_id` 列表；
  2. 逐个 `ChatManager.forget_thread(tid)` 删除 checkpoint；
  3. 只把删除成功的 thread 写进 `mark_thread_deleted`；失败的下轮 `expire` 第 3 段会再次返回重试；
  4. 整体 `try/except` 吞异常记日志，下一轮继续。

### `lifespan(app)` — [backend/app/main.py:53](../backend/app/main.py#L53)
- 启动时若 `hitl_enabled()`：打开 checkpointer 并 `ChatManager.set_runtime(saver, build_middleware())`（[main.py:67](../backend/app/main.py#L67)）；
- 预热 `ChatManager.get(db)` 模型池；HITL 开启时额外创建 `interrupt_sweeper` 任务（[main.py:78](../backend/app/main.py#L78)）；
- 关闭时取消 sweeper、`ChatManager.reset()`（清掉 `_checkpointer`/`_hitl`）、关闭 saver 栈。

### `ChatManager.set_runtime(checkpointer, hitl)` — [backend/app/chat/chat_manager.py:875](../backend/app/chat/chat_manager.py#L875)
- 把进程级 saver 与中间件写到类属性 `_checkpointer/_hitl`，之后每次 `ChatManager.build()` 构造 `ModelAgent` 时透传（[chat_manager.py:966](../backend/app/chat/chat_manager.py#L966)、[chat_manager.py:975](../backend/app/chat/chat_manager.py#L975)）。

### `ChatManager.reset()` — [backend/app/chat/chat_manager.py:1038](../backend/app/chat/chat_manager.py#L1038)
- 丢弃常驻池并清空 `_checkpointer/_hitl`，测试隔离/进程关闭时用。

### 配置项 — [backend/app/config.py:81](../backend/app/config.py#L81)
- `hitl_enabled=True`、`hitl_ttl_seconds=900`、`hitl_resume_grace_seconds=120`、`hitl_resume_heartbeat_seconds=15`、`langgraph_checkpoint_backend="sqlite"`。

---

## 3. 审批策略（backend/app/graph/hitl.py / agents/service.py / graph/tools.py）

### `default_gated_tools()` — [backend/app/graph/hitl.py:17](../backend/app/graph/hitl.py#L17)
- 遍历 `iter_tool_specs()`，返回所有 `spec.requires_approval=True` 的工具名元组；目前默认名单只有 `analyze_data`（[backend/app/tools/analyze_data.py:64](../backend/app/tools/analyze_data.py#L64)）。

### `gated_tool_names(context)` — [backend/app/graph/hitl.py:22](../backend/app/graph/hitl.py#L22)
- 读取图上下文 `context["hitl_tools"]`，实现三态语义：
  - `None`/缺省 → `default_gated_tools()`；
  - `[]` → 空元组，本轮不拦任何工具（显式关闭）；
  - 非空列表 → 按名单覆盖，可包含默认名单外的工具。

### `_when(request)` — [backend/app/graph/hitl.py:34](../backend/app/graph/hitl.py#L34)
- `HumanInTheLoopMiddleware` 的 `when` 回调，每次工具调用前触发：
  - 从 `request.runtime.context` 取上下文，非 Mapping 时按 `{}` 处理（fail-closed，走默认名单）；
  - 取 `request.tool_call["name"]`，返回是否在 `gated_tool_names(context)` 中；
  - 返回 `False` 表示该工具本轮不暂停，直接执行。

### `build_middleware()` — [backend/app/graph/hitl.py:47](../backend/app/graph/hitl.py#L47)
- 构造**整池共用**的 `HumanInTheLoopMiddleware`：
  - 先 `import app.tools` 确保注册表已填充；
  - `interrupt_on` 的键覆盖 `all_tool_names()` 全量工具（而不是只写默认名单），值为 `{"allowed_decisions": ["approve","edit","reject"], "when": _when}`；
  - `interrupt_mode="batched"`：同一轮多个 gated 工具合并成一次中断，一次提交多条 decision。
- 只在 lifespan 调一次，之后所有图共享同一中间件实例。

### `thread_id_of(session_id, turn_id)` — [backend/app/graph/hitl.py:66](../backend/app/graph/hitl.py#L66)
- 返回 `f"{session_id}:{turn_id}"`；`turn_id` 为空直接抛 `ValueError`（不能用 `"None"` 当 thread）。
- 设计为**一轮一个 thread**，避免跨轮复用把历史 messages 叠进 checkpoint。

### `AgentContext` — [backend/app/agents/service.py:31](../backend/app/agents/service.py#L31)
- 一次请求实际生效的 agent 配置数据类，其中 HITL 字段：
  - `hitl_tools: list[str] | None`：三态同上；
  - `hitl_ttl_seconds: int | None`：审批卡有效期覆盖，`None` 回落全局 `hitl_ttl_seconds`。

### `resolve_agent(db, agent_key)` — [backend/app/agents/service.py:225](../backend/app/agents/service.py#L225)
- 按 `agent_key` 查 `is_active=True` 的 `Agent`，查不到抛 `AgentNotFound`；
- 取 `active_prompt_version` 对应 `AgentPrompt`；
- 调 `_parse_hitl(agent.hitl_json)` 得到 `(hitl_tools, hitl_ttl)`，组装并返回 `AgentContext`。

### `_parse_hitl(raw)` — [backend/app/agents/service.py:259](../backend/app/agents/service.py#L259)
- 把 `agents.hitl_json` 映射成 `(hitl_tools, ttl_seconds)`：
  - `raw is None` → `(None, None)`：注册表默认；
  - `raw == {}` → `([], None)`：显式关闭（必须显式映射，否则 `None` 会被当成缺省）；
  - 含 `"tools"` → 列表覆盖（过滤空串）；含 `"ttl_seconds"` → `int` 覆盖，否则 `None`。

### `iter_tool_specs()` / `all_tool_names()` — [backend/app/graph/tools.py:261](../backend/app/graph/tools.py#L261)、[backend/app/graph/tools.py:266](../backend/app/graph/tools.py#L266)
- `iter_tool_specs` 遍历注册表所有 `ToolSpec`（含 `requires_approval`、`max_calls` 等）；
- `all_tool_names` 返回全部已注册工具名，供 `build_middleware` 生成 `interrupt_on` 键。

### `create_agent` / `update_agent` — [backend/app/agents/service.py:97](../backend/app/agents/service.py#L97)、[backend/app/agents/service.py:132](../backend/app/agents/service.py#L132)
- 管理端写 agent 时把请求体 `hitl` 字段落到 `hitl_json`（`update_agent` 里做 `fields["hitl_json"] = fields.pop("hitl")`）；schema 说明见 [backend/app/agents/schemas.py:24](../backend/app/agents/schemas.py#L24)。

---

## 4. 图构建与事件翻译（backend/app/chat/chat_manager.py）

### `ModelAgent.__init__` — [backend/app/chat/chat_manager.py:343](../backend/app/chat/chat_manager.py#L343)
- 保存 `platform/model/tools/langfuse_handler`，以及 HITL 相关的 `checkpointer`、`hitl`（[chat_manager.py:365](../backend/app/chat/chat_manager.py#L365)）；
- 末尾调用 `initialize()` 同步建模型与编译图。

### `ModelAgent.initialize()` — [backend/app/chat/chat_manager.py:384](../backend/app/chat/chat_manager.py#L384)
- 构造快速态模型 `chat_model`、按 `supports_thinking` 可选构造深度态 `thinking_model`；
- 调 `_build_agent()` 生成 `self.agent`（编译后的 ReAct 图）。

### `ModelAgent._build_agent()` — [backend/app/chat/chat_manager.py:412](../backend/app/chat/chat_manager.py#L412)
- 内部定义两个 `@wrap_model_call` 中间件：
  - `select_thinking`：按 `request.runtime.context["thinking"]` 用 `request.override(model=thinking_model)` 临时换模型；按 `tool_names` 过滤工具；按 `tool_limits`（`ToolSpec.max_calls`）摘掉本轮已用尽的工具。
  - `dump_llm_messages`：空实现，仅留 debug 断点挂点。
- middleware 列表先放这两个，再在 `self.hitl is not None` 时 `append(self.hitl)`（[chat_manager.py:478](../backend/app/chat/chat_manager.py#L478)）；
- 调 `create_agent(model=..., tools=..., middleware=..., context_schema=ChatRuntimeContext, checkpointer=self.checkpointer)`（[chat_manager.py:480](../backend/app/chat/chat_manager.py#L480)）：`context_schema` 保证 `request.runtime.context` 有类型，checkpointer 决定是否持久化 checkpoint。

### `ModelAgent.astream(...)` — [backend/app/chat/chat_manager.py:512](../backend/app/chat/chat_manager.py#L512)
- 只发起一次 `astream_events(v2)`，把图事件翻译成协议事件；不碰数据库、不管落库，异常原样抛给调用方。与 HITL 相关的关键逻辑：
  - **前置校验**：`checkpointer` 非空时必须传 `thread_id`，否则抛 `ValueError`（[chat_manager.py:582](../backend/app/chat/chat_manager.py#L582)）。
  - **续跑预置 `initial_tool_calls`**（[chat_manager.py:589](../backend/app/chat/chat_manager.py#L589)）：对每个调用取 `key = call_id or name`，加入 `announced`，写 `pending[key] = {started_at, name, call_id}`，并把 `{call_id, key, input=args}` 压入 `staged[name]` 队列。原因：`Command(resume=...)` 从 `after_model` 恢复，不会重发中断前那次模型的 `on_chat_model_end`，事件流直接从 `on_tool_start` 开始；没有预置就取不到真实 `call_id`、编辑后的入参和起始时间。
  - **构造图输入**（[chat_manager.py:603](../backend/app/chat/chat_manager.py#L603)）：`resume is None` 时拼 system + 历史摘要 + `_trim_history` 后的消息，`graph_input={"messages": ...}`；否则 `graph_input = Command(resume=resume)`（[chat_manager.py:623](../backend/app/chat/chat_manager.py#L623)），**不重传 messages**。
  - **构造 context**（[chat_manager.py:645](../backend/app/chat/chat_manager.py#L645)）：带 `thinking`、`tool_names`、`hitl_tools`（三态原样给中间件）、代码/编排器模型、`code_session_id`。
  - **构造 config**（[chat_manager.py:657](../backend/app/chat/chat_manager.py#L657)）：`recursion_limit`；有 `thread_id` 时写 `configurable.thread_id`；可选 Langfuse callback/metadata。
  - **事件循环**（[chat_manager.py:673](../backend/app/chat/chat_manager.py#L673)）：
    - `on_tool_start`：从 `staged[name]` 弹出对应 `call_id/input`，记录 `tool_runs`/`active_tools`，沿 `parent_ids` 反查父调用得到 `parent_call_id`，yield `ev_tool_start`（[chat_manager.py:676](../backend/app/chat/chat_manager.py#L676)）。
    - `on_chat_model_start`：`segment_id += 1`，yield `ev_segment_start`（[chat_manager.py:695](../backend/app/chat/chat_manager.py#L695)）。
    - `on_chat_model_stream`：跳过 `INTERNAL_RUN_TAG` 与工具内部模型调用（`parent_ids` 命中 `tool_runs`），从 `AIMessageChunk` 取 `reasoning_content` → `ev_reasoning`、正文 → `ev_token`（[chat_manager.py:700](../backend/app/chat/chat_manager.py#L700)）。
    - `on_chat_model_end`：yield `ev_usage`；遍历 `output.tool_calls`，对未 `announced` 的调用登记 `pending` 与 `staged`（[chat_manager.py:718](../backend/app/chat/chat_manager.py#L718)）。
    - `on_tool_end`：清理 `tool_runs/active_tools`，按 `tool_call_id`/工具名从 `pending` 取 `started_at` 算耗时；`ToolMessage` 上取 citations 先 yield `ev_citations`，再 yield `ev_tool_end`（[chat_manager.py:743](../backend/app/chat/chat_manager.py#L743)）。

### `ModelAgent.pending_interrupts(thread_id)` — [backend/app/chat/chat_manager.py:787](../backend/app/chat/chat_manager.py#L787)
- 中断信息的**权威来源**（不是事件流）：无 checkpointer 或空 thread 直接返回 `[]`；
- `await self.agent.aget_state({"configurable": {"thread_id": thread_id}})` 取状态快照，`snap.interrupts` 为空返回 `[]`；
- 从 `snap.values["messages"]` 反向找最后一条带 `tool_calls` 的 `AIMessage`，整理出 `calls=[{name, call_id, args}]`（全部调用，含未 gated 的并行调用）；
- 对每个 interrupt：
  - `value = item.value`（`HITLRequest`），`actions = value.get("action_requests", [])`；
  - 按顺序把每个 action 与 `calls` 中首个未使用且同名调用配对，补 `call_id` 得到 `gated_calls`；配不到则回退 `{name, call_id:"", args: action.args}`；
  - 返回 `{id, value, next, gated_calls, all_calls}` 列表。
- 调用方用它落库（gated_calls 补 call_id）、恢复（all_calls 生成续跑预置）。

### `ModelAgent.forget_thread(thread_id)` — [backend/app/chat/chat_manager.py:847](../backend/app/chat/chat_manager.py#L847)
- 删除某 thread 的 checkpoint：无 saver/空 thread 返回 `True`（no-op 视为成功）；
- 调 `checkpointer.adelete_thread(thread_id)`，成功返回 `True`，异常记日志返回 `False`（调用方据此决定是否写 `thread_deleted_at`，失败留给清扫重试）。

### `ChatManager.forget_thread(thread_id)` — [backend/app/chat/chat_manager.py:880](../backend/app/chat/chat_manager.py#L880)
- 类方法版本，直接用 `cls._checkpointer` 删除，语义同上；供 service、sweeper、会话删除等无 `ModelAgent` 实例处调用。

---

## 5. 数据模型与请求/响应（backend/app/session/models.py / chat/schemas.py）

### `ChatInterrupt` — [backend/app/session/models.py:160](../backend/app/session/models.py#L160)
表 `chat_interrupts`，一行代表一次审批：
- `session_id` / `turn_id` / `assistant_message_id`：关联会话、轮次、同一条 assistant 消息；
- `thread_id`：`"{session_id}:{turn_id}"`，对应 LangGraph checkpoint；
- `interrupt_id`：唯一键，来自 `interrupt["id"]` 或 `uuid4().hex`，前端提交 resume 用；
- `mode`：固定 `"batched"`；
- `payload_json`：`{"value": HITLRequest 原值, "actions": 前端展示结构}`；
- `context_json`：续跑还原上下文（`thinking/tool_names/hitl_tools/agent_key/agent_id/prompt_version/segment_id/ttl_seconds`）；
- `decisions_json`：归一后的审批决定；
- `status`：`pending / resuming / resumed / rejected / expired`；
- `created_at / resolved_at / heartbeat_at / expires_at / thread_deleted_at`：全部 naive UTC，由 Python 写入；
- `expires_at_iso` 属性（[models.py:195](../backend/app/session/models.py#L195)）：把 naive UTC 补时区转成带 `Z` 的 ISO 字符串，前端倒计时用。

### `HitlDecision` — [backend/app/chat/schemas.py:43](../backend/app/chat/schemas.py#L43)
- `type: Literal["approve","edit","reject","respond"]`；
- `edited_action: dict | None`（`edit` 必填，含 `name` + `args`）；
- `message: str = ""`（`reject/respond` 的说明）。

### `ChatResumeRequest` — [backend/app/chat/schemas.py:51](../backend/app/chat/schemas.py#L51)
- `interrupt_id: str`；`decisions: list[HitlDecision]`，长度 1~16。

### `InterruptOut` — [backend/app/chat/schemas.py:58](../backend/app/chat/schemas.py#L58)
- `GET /chat/interrupts` 响应模型，字段与 SSE `interrupt` 事件对齐：`type="interrupt"`、`interrupt_id/thread_id/session_id/message_id/turn_id/mode/action_requests/expires_at/status`。

### `ev_interrupt(...)` — [backend/app/graph/stream_protocol.py:149](../backend/app/graph/stream_protocol.py#L149)
- 构造 SSE `interrupt` 事件；`action_requests` 每项 `name/args/description/call_id/allowed_decisions`，`status` 固定 `"pending"`。

### `ev_interrupt_resolved(...)` — [backend/app/graph/stream_protocol.py:180](../backend/app/graph/stream_protocol.py#L180)
- 构造 `interrupt_resolved` 事件：`{"type":"interrupt_resolved","interrupt_id":..., "decisions":[{"index":0,"type":"approve"},...]}`。

---

## 6. 审批表服务（backend/app/chat/interrupt_service.py）

### `_utcnow()` — [backend/app/chat/interrupt_service.py:32](../backend/app/chat/interrupt_service.py#L32)
- 返回 `datetime.now(timezone.utc).replace(tzinfo=None)`（naive UTC），全表时间比较统一用它，避免与 MySQL `NOW()` 的 +08:00 混用。

### `shape_actions(value, gated_calls)` — [backend/app/chat/interrupt_service.py:37](../backend/app/chat/interrupt_service.py#L37)
- 把中间件原始 `HITLRequest.value` 与补好 `call_id` 的 `gated_calls` 合并成前端结构：
  - 读 `value["action_requests"]` 与 `value["review_configs"]`；
  - 每项输出 `{name, args, description, call_id, allowed_decisions}`；
  - `allowed_decisions` 优先取 `review_configs[i]["allowed_decisions"]`，缺省 `["approve","edit","reject"]`；
  - `call_id` 按位置从 `gated_calls[i]` 取。

### `create(db, *, session_id, turn_id, thread_id, interrupt, actions, assistant_message_id, context_json, ttl_seconds=None)` — [backend/app/chat/interrupt_service.py:61](../backend/app/chat/interrupt_service.py#L61)
- 新建 `pending` 审批行（不 commit，与调用方的 assistant 行/usage 共事务）：
  - `interrupt_id` 取 `interrupt["id"]` 或生成 `uuid4().hex`；
  - `payload={"value": interrupt.value, "actions": actions}`；
  - `expires_at = _utcnow() + ttl_seconds`（默认全局 `hitl_ttl_seconds`）；
  - **幂等**：同 `interrupt_id` 已存在时更新 `assistant_message_id/payload_json/context_json/expires_at` 后返回，不新建；
  - 否则 insert `ChatInterrupt(status="pending", mode="batched", ...)` 并 `flush()`。

### `get_owned(db, interrupt_id, user_id)` — [backend/app/chat/interrupt_service.py:112](../backend/app/chat/interrupt_service.py#L112)
- 按 `interrupt_id` 取行，再查所属 `ChatSession` 校验 `session.user_id == user_id`；不存在或不属于该用户返回 `None`。

### `claim(db, *, interrupt_id, user_id, decisions)` — [backend/app/chat/interrupt_service.py:127](../backend/app/chat/interrupt_service.py#L127)
- 原子抢占：`UPDATE chat_interrupts SET status='resuming', decisions_json=..., resolved_at=now, heartbeat_at=now WHERE interrupt_id=? AND status='pending'`；
- **立即 `commit()`**（独立短事务，流式期间不持有行锁），`rowcount==0` 说明已被别的请求抢走返回 `None`；
- 刻意不在 UPDATE 里过滤 `expires_at > now`：过期行也要先抢到 `resuming`，再由 `astream_resume` 统一置 `expired`、删 thread、报错。

### `finish(db, row, *, status)` — [backend/app/chat/interrupt_service.py:163](../backend/app/chat/interrupt_service.py#L163)
- 置终态（`resumed/rejected/expired`）、更新 `resolved_at=_utcnow()` 并 commit。

### `rollback(db, row)` — [backend/app/chat/interrupt_service.py:170](../backend/app/chat/interrupt_service.py#L170)
- 开始流式前失败时回退：`status="pending"`，清空 `decisions_json/resolved_at/heartbeat_at`，commit；卡片恢复可点。

### `heartbeat(db, interrupt_id)` — [backend/app/chat/interrupt_service.py:179](../backend/app/chat/interrupt_service.py#L179)
- 续跑期间对 `status='resuming'` 的行刷新 `heartbeat_at=_utcnow()` 并 commit；长耗时工具/编排器靠它避免被清扫误判停滞。

### `mark_thread_deleted(db, thread_ids)` — [backend/app/chat/interrupt_service.py:192](../backend/app/chat/interrupt_service.py#L192)
- 确认 checkpoint thread 删除成功后，把该 thread 下所有行写 `thread_deleted_at=_utcnow()` 并 commit，避免清扫反复删。

### `list_pending(db, session_id)` — [backend/app/chat/interrupt_service.py:205](../backend/app/chat/interrupt_service.py#L205)
- 供 `GET /chat/interrupts` 恢复审批卡：
  1. 把该会话 `status='pending'` 且 `expires_at < now` 的行置 `expired`、写 `resolved_at`，并 commit（thread 留给清扫删）；
  2. 查 `pending`、`assistant_message_id IS NOT NULL`、`expires_at > now` 的行按 `id` 正序；
  3. 用 `payload_json["actions"]` 组装 `InterruptOut` 列表返回。

### `expire(db)` — [backend/app/chat/interrupt_service.py:261](../backend/app/chat/interrupt_service.py#L261)
- 清扫核心，返回需要删 checkpoint 的 `thread_id`（去重）：
  1. `pending` 且 `expires_at < now` → 置 `expired`，收集 thread；
  2. `resuming` 且 `heartbeat_at` 为空或早于 `now - hitl_resume_grace_seconds` → 置 `expired`，收集 thread；
  3. 终态行且 `thread_deleted_at IS NULL` → 收集 thread（终态即可删，不等 TTL，便于失败重试）；
  4. commit 后过滤：同 `thread_id` 下若还有 `pending/resuming` 行则跳过，不删 checkpoint。

### `drop_session_threads(db, session_id)` — [backend/app/chat/interrupt_service.py:341](../backend/app/chat/interrupt_service.py#L341)
- 删会话前调用：返回该会话下 `thread_deleted_at IS NULL` 的去重 `thread_id` 列表（含终态行），供调用方逐个 `forget_thread`。

### `drop_turn_threads(db, session_id, turn_id)` — [backend/app/chat/interrupt_service.py:356](../backend/app/chat/interrupt_service.py#L356)
- 重新生成/截断轮次前调用：返回该会话该轮下 `thread_deleted_at IS NULL` 的去重 `thread_id` 列表。

### `resolve_decisions(row, decisions)` — [backend/app/chat/interrupt_service.py:376](../backend/app/chat/interrupt_service.py#L376)
- 校验并归一审批决定，不合法抛 `ValueError`（service 转 `error` 事件并 rollback）：
  - `decisions` 与 `payload_json["value"]["action_requests"]` 按位置对齐，数量不等报错；
  - `type` 必须在对应 `review_configs[i]["allowed_decisions"]` 内（缺省 `approve/edit/reject`）；
  - `edit` 必须带 `edited_action`，`edited_action.name` 必须等于原 `action.name`（不能改工具名），`edited_action.args` 必须是 Mapping；
  - 可选 `message` 非空才保留；
  - 返回归一列表 `[{type, edited_action?, message?}]`。

---

## 7. 对话编排（backend/app/chat/service.py）

### `_Collector` — [backend/app/chat/service.py:61](../backend/app/chat/service.py#L61)
把协议事件收集成落库数据，同时跟踪当前 segment：
- `feed(event)`（[service.py:118](../backend/app/chat/service.py#L118)）：
  - `usage` → 追加 `usage_events`；`segment_start` → 更新 `segment_id`；
  - `token/reasoning` → 追加 `answer_parts/reasoning_parts`；
  - `tool_start` → `_new_tool_call` 建一条工具行（`seq/segment_id/tool_name/call_id/parent_call_id/input/.../decision=""`），存入 `pending_tools` 按 `call_id or tool` 索引；
  - `citations` → 找到对应工具行累加 `citations`；
  - `tool_end` → 配对工具行写 `result/preview/duration_ms`；`status=="error"` 或结果文本判定失败时置 `status="error"`；乱序没收到 start 也会补一条。
- `_new_tool_call`（[service.py:86](../backend/app/chat/service.py#L86)）、`_find_tool_call`（[service.py:105](../backend/app/chat/service.py#L105)）、`_tool_key`（[service.py:81](../backend/app/chat/service.py#L81)）、`answer` 属性（[service.py:160](../backend/app/chat/service.py#L160)）。

### `astream_chat(...)` — [backend/app/chat/service.py:165](../backend/app/chat/service.py#L165)
首次问答主流程（HITL 相关部分）：
1. `resolve_agent` 解析 agent 配置（含 `hitl_tools/hitl_ttl_seconds`），`pool.pick` 挑模型；若 `regenerate`，先 `drop_turn_threads` + `forget_thread` 清理本轮 checkpoint（[service.py:241](../backend/app/chat/service.py#L241)）。
2. 写 user 消息并拿到 `turn_id`，`thread_id_of(sid, turn_id)` 算 thread（[service.py:283](../backend/app/chat/service.py#L283)），失败直接 yield error。
3. yield `meta` 后，构造 `astream_kwargs`：`thread_id`、`hitl_tools=ctx.hitl_tools`、`thinking`、`tool_names`、`session_id/user_id`，调 `agent.astream(history, **kwargs)` 转发事件并喂给 `collector`（[service.py:410](../backend/app/chat/service.py#L410)）。
4. 正常结束分支（`else`，[service.py:433](../backend/app/chat/service.py#L433)）：
   - `await agent.pending_interrupts(thread_id)`；若有中断：
     - `persisted=True` 先置位，防止后续 commit 后取消触发 finally 重复写；
     - 调 `_write_pause(info)`，失败则 `forget_thread` 并 yield error；
     - 成功则 yield `ev_interrupt(...)` 后 **`return`，不产 `done`**（这一轮未结束）（[service.py:444](../backend/app/chat/service.py#L444)）。
   - 无中断：`_persist_normal()` 写 assistant/usage/记忆，`forget_thread` 删 checkpoint，yield `done`。
5. 异常分支（`except`，[service.py:425](../backend/app/chat/service.py#L425)）：`_persist_normal()` 兜底，若已无 pending 中断则 `forget_thread`，yield `error`。
6. `finally`（[service.py:465](../backend/app/chat/service.py#L465)）：客户端断开导致生成器被取消时，`asyncio.shield` 跑 `_fallback`：
   - 查 `pending_interrupts`，有则调 `_write_pause(pending[0])`（不发 SSE，刷新后 `GET /chat/interrupts` 仍能恢复卡片）；
   - 没有则 `_persist_normal()` + `forget_thread`。

### `_write_pause(info)` — [backend/app/chat/service.py:354](../backend/app/chat/service.py#L354)
`astream_chat` 内部闭包，**同一事务**完成暂停落库：
1. `shape_actions(info["value"], info["gated_calls"])` 生成前端 actions；
2. `session_service.append_message(..., role="assistant", content=collector.answer, tool_calls=collector.tool_calls, reasoning_text=..., commit=False)` 建/取 assistant 行（允许空正文），拿到 `msg.id`；
3. `interrupt_service.create(...)` 建 `pending` 行：`assistant_message_id=msg.id`、`thread_id`、`context_json`（[service.py:381](../backend/app/chat/service.py#L381) 含 `thinking/tool_names/hitl_tools/agent_key/agent_id/prompt_version/segment_id/ttl_seconds`）、`ttl_seconds=ctx.hitl_ttl_seconds`；
4. `session_service.record_turn_usage(..., accumulate=False, commit=False)` 写本轮 usage；
5. `db.commit()`，返回 `(msg.id, record, actions)`。

### `astream_resume(*, user_id, interrupt_id, decisions)` — [backend/app/chat/service.py:490](../backend/app/chat/service.py#L490)
审批续跑完整编排，逐段说明：

- **步骤 1 归属/抢占**（[service.py:500](../backend/app/chat/service.py#L500)）：`get_owned` 校验归属；`claim` 原子 `pending → resuming` 并立即提交；失败 yield error 返回。
- **步骤 2 选原模型**（[service.py:513](../backend/app/chat/service.py#L513)）：从 `ChatTurn` 取本轮 `platform/model`（turn 不在则回退 session），`pool.pick` 取原 `ModelAgent`；异常则 `rollback` 并报错。
- **步骤 3 校验 decisions**（[service.py:529](../backend/app/chat/service.py#L529)）：`resolve_decisions` 归一，`ValueError` → `rollback` + error；结果写回 `row.decisions_json`。
- **步骤 4 过期与 checkpoint 检查**（[service.py:549](../backend/app/chat/service.py#L549)）：
  - `expires_at < now` → `finish(expired)`，尝试 `forget_thread` 并 `mark_thread_deleted`，yield error；
  - `pending_interrupts(thread_id)` 为空 → 同样 `expired` + 删 thread + error（checkpoint 丢失或已被处理）。
- **步骤 5 还原上下文**（[service.py:569](../backend/app/chat/service.py#L569)）：从 `context_json` 取 `thinking/tool_names/hitl_tools/agent_key/agent_id/prompt_version/segment_id`，恢复记忆上下文。
- **步骤 3 续：组装 `executed_calls`**（[service.py:584](../backend/app/chat/service.py#L584)）：
  - `gated_plan` 把 `gated_calls[i]` 与 `decisions[i]` 配对；
  - `decision_by_key` 记录每个 key 的决定类型序列，供最后给工具行补 `decision`；
  - 遍历 `all_calls`：匹配到 gated 的按决定处理——`approve` 原样加入，`edit` 用 `edited_action.args` 替换参数加入，`reject/respond` 跳过；未匹配的并行调用原样加入（续跑时同样会被 ToolNode 执行）。
- **步骤 6 先发事件**（[service.py:643](../backend/app/chat/service.py#L643)）：yield `meta`，再 yield `ev_interrupt_resolved(interrupt_id, decisions=[{index, type}])`，前端卡片立即翻只读态。
- **步骤 7 续跑**（[service.py:657](../backend/app/chat/service.py#L657)）：
  - 起 `heartbeat_task` 每 `hitl_resume_heartbeat_seconds` 调 `interrupt_service.heartbeat`；
  - 调 `agent.astream([], resume={"decisions": validated}, thread_id=..., thinking=..., session_id=..., user_id=..., hitl_tools=..., initial_tool_calls=executed_calls, initial_segment_id=segment_id)`；
  - `ModelAgent.astream` 内部用 `Command(resume=...)` 恢复 checkpoint，预置 `initial_tool_calls` 让 `on_tool_start` 能取回 `call_id`/入参/耗时；事件经 `collector.feed` 收集并原样 yield 给 SSE；
  - `finally` 取消并等待心跳任务。
- **流开始前失败**（[service.py:701](../backend/app/chat/service.py#L701)）：`stream_exc` 且尚未产出任何事件时，重查 `ChatInterrupt` 行 → `rollback` 回 `pending` → 取出原 `payload_json["actions"]`/`expires_at_iso`/`mode` → 重新 yield 原 `ev_interrupt`（让卡片恢复可点）+ `error`，返回。
- **步骤 8-10 收尾**（[service.py:770](../backend/app/chat/service.py#L770)）：
  - 合并旧内容 + 本次新增正文/思考，得到 `full_answer/full_reasoning`；
  - 给 `collector.tool_calls` 按 `decision_by_key` 补 `decision` 字段；为被拒/respond 的 gated 调用合成 `status="rejected"/"done"` 的工具行（不执行但留痕）；
  - 单事务：`update_message_content` 在原 assistant 行追加正文、`append_tool_calls` 追加工具行、`record_turn_usage(accumulate=True)` 累加 usage；
  - 更新旧审批行：`decisions_json=validated`、`resolved_at=now`；
  - 若 `new_interrupts` 非空（二次审批）：`shape_actions` + `interrupt_service.create` 在同事务建新 `pending` 行（`assistant_message_id` 仍是同一行，`context_json` 更新 `segment_id`，沿用 `ttl_seconds`），旧行置 `final_status`（任一决定为 approve/edit 则 `resumed`，否则 `rejected`）；
  - 若流中途异常（`stream_exc` 且已开始流）：状态保持 `resuming` 不自动回滚，心跳已停，由清扫按 grace 置 `expired`，yield error 返回；
  - 若有新审批：yield 新的 `ev_interrupt` 后返回（不产 done）；
  - 正常完成：入队记忆抽取 → `forget_thread(thread_id)` 成功则 `mark_thread_deleted` → yield `done`。

### 用到的 session 服务 — [backend/app/session/service.py:126](../backend/app/session/service.py#L126)、[service.py:271](../backend/app/session/service.py#L271)、[service.py:297](../backend/app/session/service.py#L297)、[service.py:387](../backend/app/session/service.py#L387)
- `append_message(..., commit=False)`：写一条消息（含工具行），`flush` 拿到 id，由调用方统一提交（暂停分支保证 assistant 行与 `chat_interrupts` 同事务）。
- `update_message_content(..., commit=False)`：续跑收尾时在原 assistant 行覆盖追加后的正文与思考摘要。
- `append_tool_calls(..., commit=False)`：把本次续跑产生的工具行追加到同一 assistant 消息。
- `record_turn_usage(..., accumulate=True)`：HITL 续跑是同一轮的后一段，token/调用次数在既有值上累加，`last_*` 取本次最后一段。
- `load_turn_user_message(db, session_id, turn_id)`：正常收尾入队记忆时取本轮用户提问文本。

---

## 8. 路由与 SSE（backend/app/chat/router.py）

### `_sse(event)` — [backend/app/chat/router.py:50](../backend/app/chat/router.py#L50)
- 把事件 dict 编码成 SSE 帧：`event: <type>\ndata: <json>\n\n`。

### `_with_keepalive(frames, idle=15.0)` — [backend/app/chat/router.py:58](../backend/app/chat/router.py#L58)
- 给帧流加 15s 心跳（`: keepalive\n\n`），防止反向代理按空闲超时掐断长流；
- 内部起 task 消费上游 `frames` 放进队列；消费侧关闭/断开时取消上游 task，触发 service 的 `finally` 兜底落库。

### `_resume_stream(payload, user_id)` — [backend/app/chat/router.py:114](../backend/app/chat/router.py#L114)
- 把 `payload.decisions` 转成 dict（`exclude_none=True`），调 `astream_resume(...)`，逐事件 `_sse` 编码。

### `POST /chat/resume` — [backend/app/chat/router.py:141](../backend/app/chat/router.py#L141)
- 入参 `ChatResumeRequest`，返回 `text/event-stream` 的 `StreamingResponse`，套 `_with_keepalive`；事件顺序：`meta → interrupt_resolved → 续跑事件（segment_start/token/tool_start/tool_end/...）→ 新 interrupt 或 done 或 error`。

### `GET /chat/interrupts` — [backend/app/chat/router.py:157](../backend/app/chat/router.py#L157)
- 入参 `session_id`；校验会话归属（404）后调 `interrupt_service.list_pending`，返回 `list[InterruptOut]`，供刷新/换标签页恢复审批卡。

### `_event_stream` / `POST /chat` — [backend/app/chat/router.py:93](../backend/app/chat/router.py#L93)、[backend/app/chat/router.py:125](../backend/app/chat/router.py#L125)
- 普通对话 SSE 入口；同样经 `_with_keepalive`，暂停时事件流以 `interrupt` 结尾而不是 `done`。

---

## 9. 前端（frontend/src）

### API 层 — [frontend/src/api/chat.ts:98](../frontend/src/api/chat.ts#L98)
- `ChatInterruptAction`（[chat.ts:98](../frontend/src/api/chat.ts#L98)）：`name/args/description/call_id/allowed_decisions`；
- `ChatInterruptEvent`（[chat.ts:106](../frontend/src/api/chat.ts#L106)）：与后端 `InterruptOut` 同构，含 `interrupt_id/message_id/thread_id/session_id/turn_id/action_requests/expires_at/status`；
- `ChatInterruptResolvedEvent`（[chat.ts:120](../frontend/src/api/chat.ts#L120)）：`interrupt_id/decisions`；
- `HitlDecision`（[chat.ts:125](../frontend/src/api/chat.ts#L125)）：`type/edited_action/message`；
- `resumeChat(payload, onEvent, signal)`（[chat.ts:307](../frontend/src/api/chat.ts#L307)）：`streamSSE('/chat/resume', payload, ...)`，与 `streamChat` 共用 SSE 解析；
- `listInterrupts(sessionId)`（[chat.ts:316](../frontend/src/api/chat.ts#L316)）：`GET /chat/interrupts?session_id=...`。

### `applyEvent(event, bubble)` — [frontend/src/stores/chat.ts:153](../frontend/src/stores/chat.ts#L153)
把后端事件合并到目标气泡（普通对话与续跑共用）：
- `interrupt`（[chat.ts:272](../frontend/src/stores/chat.ts#L272)）：写 `bubble.serverId=event.message_id`、`bubble.interrupt={...event}`，清空 `interruptDecision`，删除旧 `approval` 步骤并 push 新的 `{kind:'approval'}`，`streaming=false`；
- `interrupt_resolved`（[chat.ts:281](../frontend/src/stores/chat.ts#L281)）：保留 `interrupt` 让卡片原地翻只读态；`decisions` 里有 `reject` → `'reject'`，否则有 `edit` → `'edit'`，否则 `'approve'`；
- 其余 `tool_start/tool_end/citations/token/done/error` 继续把续跑增量合并进同一气泡（`done` 时注意不重复追加正文，[chat.ts:265](../frontend/src/stores/chat.ts#L265)）。

### `resume(target, decisions)` — [frontend/src/stores/chat.ts:334](../frontend/src/stores/chat.ts#L334)
- 守卫：`busy` 时忽略、`target.message_id` 为空忽略；
- 按 `serverId === target.message_id` 找到原气泡，**不 push 新气泡**；
- 置 `busy/streaming`、清 `error/interruptDecision`，新建 `AbortController`；
- `await resumeChat({interrupt_id, decisions}, (event) => applyEvent(event, bubble), signal)`；
- `finally` 收口 `streaming/busy`、算耗时；异常写入 `bubble.error`。

### `send(text, options)` — [frontend/src/stores/chat.ts:300](../frontend/src/stores/chat.ts#L300)
- 普通提问：push user + assistant 占位气泡，调 `streamChat`，事件走 `applyEvent`；收到 `interrupt` 后同样挂卡片。

### `loadSession(id, meta)` — [frontend/src/stores/chat.ts:366](../frontend/src/stores/chat.ts#L366)
- 打开历史会话：先 `stop()` 断掉旧流；拉消息列表与 `listInterrupts(id)`（失败降级 `[]`）；
- 映射消息与工具行（含 `decision`）；
- 遍历 pending 审批：`status==='pending'` 且找到 `serverId===it.message_id` 的气泡时挂 `bubble.interrupt=it` 并 push `approval` 步骤（[chat.ts:435](../frontend/src/stores/chat.ts#L435)）。

### `HitlApprovalCard.vue` — [frontend/src/components/HitlApprovalCard.vue:1](../frontend/src/components/HitlApprovalCard.vue#L1)
- Props：`interrupt`、`decision`（已处理结果，非空即只读）、`busy`、`embedded`；Emits：`decide(decisions)`。
- 倒计时：`now` 每秒刷新 → `remainingSec`（解析 `expires_at` 的 UTC ISO）→ `expired`/`countdownText`（[HitlApprovalCard.vue:45](../frontend/src/components/HitlApprovalCard.vue#L45)）。
- 状态：`actions` 来自 `interrupt.action_requests`；`decisions` 数组与 actions 等长；`readOnly = decision || busy || expired || status!=='pending'`（[HitlApprovalCard.vue:78](../frontend/src/components/HitlApprovalCard.vue#L78)）；`allDecided` 全部选完。
- 展示辅助：`formatArgValue/argEntries/showArgsToggle/rawArgs/toggleExpand`（[HitlApprovalCard.vue:102](../frontend/src/components/HitlApprovalCard.vue#L102) 起）把参数按业务字段（question/context/deliverable/goal/background）友好展示，可展开原始 JSON。
- 交互：
  - `choose(index, decision)`（[HitlApprovalCard.vue:145](../frontend/src/components/HitlApprovalCard.vue#L145)）：写入单条决定并 `maybeSubmit()`；
  - `startEdit/confirmEdit`（[HitlApprovalCard.vue:155](../frontend/src/components/HitlApprovalCard.vue#L155)、[HitlApprovalCard.vue:162](../frontend/src/components/HitlApprovalCard.vue#L162)）：编辑 JSON 参数，校验是对象后生成 `{type:'edit', edited_action:{name,args}}`；
  - `approveAll()`（[HitlApprovalCard.vue:183](../frontend/src/components/HitlApprovalCard.vue#L183)）：一键全部批准；
  - `maybeSubmit/submitAll`（[HitlApprovalCard.vue:134](../frontend/src/components/HitlApprovalCard.vue#L134)、[HitlApprovalCard.vue:139](../frontend/src/components/HitlApprovalCard.vue#L139)）：所有 action 都有决定后 emit `decide`；
  - `decisionLabel`（[HitlApprovalCard.vue:187](../frontend/src/components/HitlApprovalCard.vue#L187)）：只读态显示「已批准 / 已修改参数并批准 / 已拒绝」。

### `HomeStage.vue` — [frontend/src/components/HomeStage.vue:375](../frontend/src/components/HomeStage.vue#L375)、[HomeStage.vue:421](../frontend/src/components/HomeStage.vue#L421)、[HomeStage.vue:1013](../frontend/src/components/HomeStage.vue#L1013)
- `hasPendingApproval(m)`：有 `interrupt` 且 `interruptDecision` 为空 → 气泡显示「等待确认」状态；
- `onApprovalDecide(m, decisions)`：取 `m.interrupt` 调 `resume(...)`；
- 模板把 `HitlApprovalCard` 嵌在消息时间线的 `approval` 步骤里，绑定 `:interrupt`、`:decision`、`:busy`，监听 `@decide`。

---

## 10. 端到端时序

```
用户提问
  │
  ▼
POST /chat ──► astream_chat
  │   ├─ resolve_agent → hitl_tools 三态
  │   ├─ thread_id_of(session_id, turn_id)
  │   ├─ agent.astream(thread_id, hitl_tools, ...)
  │   │      └─ astream_events → HumanInTheLoopMiddleware._when 命中
  │   │             └─ interrupt() 暂停，事件流结束（无 done）
  │   ├─ pending_interrupts(thread_id) 读 aget_state 快照
  │   ├─ _write_pause：assistant 行 + chat_interrupts(pending) + usage（同事务）
  │   └─ SSE: interrupt
  ▼
前端 applyEvent('interrupt') → 挂 HitlApprovalCard
  │
  ▼
用户选择 approve / edit / reject（全部选完自动提交）
  │
  ▼
POST /chat/resume ──► astream_resume
  │   ├─ get_owned + claim(pending → resuming, 立即 commit)
  │   ├─ 还原原模型 + context_json
  │   ├─ resolve_decisions 校验归一
  │   ├─ 过期 / pending_interrupts 为空 → expired + 删 thread + error
  │   ├─ 组装 executed_calls（approve/edit + 未 gated；reject 跳过）
  │   ├─ SSE: meta → interrupt_resolved
  │   ├─ heartbeat 循环 + agent.astream(resume=Command(resume=...), initial_tool_calls=...)
  │   │      └─ checkpoint 恢复：已完成 task writes 回填、被中断 task 重跑、interrupt() 取回 decisions
  │   │             └─ 中间件执行/跳过工具 → 后续模型轮次事件
  │   ├─ 流开始前失败：rollback → 重发原 interrupt + error
  │   ├─ 收尾：原 assistant 行追加正文/工具行/usage(accumulate)
  │   │      ├─ 二次中断 → 新建 pending 行 → SSE: interrupt（再次审批）
  │   │      └─ 完成 → forget_thread + mark_thread_deleted → SSE: done
  │   └─ 流中途异常：保持 resuming → 清扫按 grace 置 expired
  ▼
前端：同一气泡合并续跑事件；interrupt_resolved 翻只读；二次中断换新卡；done 收口
```

---

## 11. 关键不变量与边界

- **一轮一条 assistant 行**：暂停时建行（允许空正文），续跑在原行追加，前端按 `message_id` 定位气泡（[backend/app/chat/service.py:17](../backend/app/chat/service.py#L17)）。
- **时间基准**：所有 HITL 时间用 Python 写 naive UTC，比较统一走 `_utcnow()`，不与 MySQL `NOW()` 混比（[backend/app/chat/interrupt_service.py:32](../backend/app/chat/interrupt_service.py#L32)）。
- **resume 不重传 messages**：状态在 checkpoint，传了会把本轮提问再插一遍（[backend/app/chat/chat_manager.py:602](../backend/app/chat/chat_manager.py#L602)）。
- **续跑事件从 `on_tool_start` 开始**：中断前的 `on_chat_model_end` 不重发，所以必须用 `initial_tool_calls` 预置 call_id/入参/耗时起点（[backend/app/chat/chat_manager.py:585](../backend/app/chat/chat_manager.py#L585)）。
- **审批名单三态**：`None`=默认、`[]`=关闭、列表=覆盖；`when` 缺失 context 时 fail-closed 走默认名单（[backend/app/graph/hitl.py:22](../backend/app/graph/hitl.py#L22)、[backend/app/graph/hitl.py:34](../backend/app/graph/hitl.py#L34)）。
- **`batched` 一次只恢复一个 interrupt**：当前实现取 `interrupts[0]`，多 gate 同时暂停的场景只处理第一个（[backend/app/chat/service.py:563](../backend/app/chat/service.py#L563)）。
- **并发防重**：`claim` 的 `WHERE status='pending'` + 立即 commit 是唯一抢占点；同一 `interrupt_id` 第二次请求会得到「已被处理或已过期」。
- **checkpoint 清理**：正常结束/终态由 `forget_thread` 删除；删除失败保留 `thread_deleted_at IS NULL` 由清扫重试；删会话/重新生成分别用 `drop_session_threads`/`drop_turn_threads` 先清 thread。
