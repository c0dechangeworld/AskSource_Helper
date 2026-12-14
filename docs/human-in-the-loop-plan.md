# LangGraph Human-in-the-Loop 改造方案

> 日期：2026-12-14
> 状态：待评审
> 范围：主对话 ReAct 图的工具级审批（L1）。编排器的计划级审批（L2）只给结论与改造点，不在本期实现。

## 0. 结论先行

不改现有流式架构，只在图上加三样东西：

1. `create_agent(..., checkpointer=<进程级 saver>)`：中断/续跑需要 checkpoint，这是 `interrupt()` 的硬前提。
2. `HumanInTheLoopMiddleware(interrupt_on=..., interrupt_mode="batched")`：langchain 1.5 自带，按工具名暂停，支持 approve / edit / reject / respond，无需手写图节点。
3. 新增 SSE 事件 `interrupt` + 新端点 `POST /chat/resume` + 表 `chat_interrupts`：把「暂停」变成一个可持久化、可刷新恢复、可审计的状态，而不是一次性的会话内变量。

一句话判断标准：**工具要执行前，人可以批/改/拒；一旦批了，图从断点继续跑，而不是重跑本轮。**

不做的事：不自研审批图节点、不在编排器内部塞 interrupt（见 §9.2，那条路走不通）、不改 `astream_events` 的事件消费方式（中断在事件流里表现为流自然结束，续跑靠状态快照）。

---

## 1. 目标与非目标

### 1.1 目标

| 编号 | 目标 | 判据 |
|---|---|---|
| G1 | 指定工具执行前暂停，前端可批准 / 修改参数 / 拒绝 | 三种决定都能让下一段文本继续产出 |
| G2 | 暂停状态落库，刷新页面或换标签页后仍可处理 | `GET /chat/interrupts?session_id=` 返回 pending 卡 |
| G3 | 与现有 SSE 协议兼容：老客户端不认识 `interrupt` 时只是少一张卡，不崩 | 前端 `switch` 有 default 忽略分支 |
| G4 | 审批结果进入 `chat_tool_calls`，历史会话能看出「被拒了」「参数被改过」 | 消息接口返回 `status` / `decision` |
| G5 | 可关闭：`HITL_ENABLED=0` 时行为与今天完全一致 | 不挂中间件、不建 checkpointer、不产 `interrupt` 事件 |

### 1.2 非目标

- 不做多级审批（一个人批完再给另一个人批）。
- 不做跨进程共享 checkpoint（单进程部署假设，见 §10）。
- 不把编排器内部 `plan` 节点的审批做进本期（L2，见 §9.2）。

---

## 2. 现状锚点（改造落点）

| 能力 | 位置 | 与 HITL 的关系 |
|---|---|---|
| 图编译 | `backend/app/chat/chat_manager.py:392` `ModelAgent._build_agent()` | 加 checkpointer 与审批中间件 |
| `create_agent` 调用 | `backend/app/chat/chat_manager.py:457` | 多传 `checkpointer=` |
| 流式消费 | `backend/app/chat/chat_manager.py:600` `async for ev in self.agent.astream_events(...)` | 中断发生时事件流自然结束，不抛错 |
| 事件协议 | `backend/app/graph/stream_protocol.py` | 新增 `ev_interrupt` / `ev_interrupt_resolved` |
| 一轮编排与落库 | `backend/app/chat/service.py:44` `astream_chat()` | 暂停时写「半轮」；新增 `astream_resume()` |
| SSE 端点 | `backend/app/chat/router.py:110` | 新增 `/chat/resume`、`/chat/interrupts` |
| 工具声明 | `backend/app/graph/tools.py:62` `ToolSpec` | 加 `requires_approval` |
| 工具调用记录 | `backend/app/session/models.py:117` `ChatToolCall` | 加 `status` / `decision` |
| agent 配置 | `backend/app/agents/models.py:25` `tool_names_json` | 加 `hitl_json` |
| 生命周期 | `backend/app/main.py:27` `lifespan` | 打开/关闭 checkpointer、启动过期清扫 |

关键前提已在当前依赖里满足（实测）：`langgraph 1.2.24`、`langchain 1.5.2` 提供
`langchain.agents.middleware.HumanInTheLoopMiddleware`、`langgraph.types.interrupt/Command`、
`langgraph.checkpoint.memory.InMemorySaver`。`create_agent` 签名已含 `checkpointer`。

### 2.1 中断在事件流里的样子（实测，非推测）

```python
# 一张带 interrupt() 的图，astream_events(v2)
on_chain_stream LangGraph {'chunk': {'__interrupt__': (
    Interrupt(value={'kind': 'plan_approval', ...}, id='9d43...'),)}}
on_chain_end    LangGraph {'output': {...}}      # 流正常结束，不抛异常
# 之后
snap = await graph.aget_state(cfg)
snap.next == ('gate',)          # 停在哪个节点
snap.interrupts                 # (Interrupt(...),)  ← 权威来源
```

两条结论直接决定设计：

- 中断不会以异常形式冒出来，`service.py` 现有的 `except Exception` 分支不会被触发；
- `on_chain_stream` 里能看到 `__interrupt__`，但**不要以它为准**：子图、并行分支都会发同名 chunk。
  权威判断用 `aget_state(config).interrupts`（文档 §6.3 的 `agent.pending_interrupts()`）。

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
| `analyze_data` | 是 | 同上（代码执行面） |
| `web_search` / `read_url` / `current_datetime` / 记忆类 | 否 | 只读、低副作用，逐次审批只会打断对话节奏 |

默认名单来自工具注册表的声明（`requires_approval=True`），管理员可在 agent 级覆盖（§7）。

---

## 4. 端到端时序

```text
POST /chat
  ├─ 建 chat_turn → thread_id = "{session_id}:{turn_id}"
  ├─ agent.astream(messages)  ── 模型输出 tool_calls
  │     ├─ tool_start 事件（前端亮徽标）
  │     └─ HumanInTheLoopMiddleware → interrupt()  → 图暂停
  ├─ 流结束（无 done）
  ├─ aget_state(thread).interrupts → 非空
  ├─ 写 chat_interrupts(status=pending) + 落库 assistant（正文与待审批工具行）
  └─ SSE: interrupt 事件 → 连接关闭

前端：审批卡（工具名 / 参数 / 三种按钮）

POST /chat/resume {interrupt_id, decisions}
  ├─ 校验归属 + status=pending + 未过期（UPDATE ... WHERE status='pending'，抢不到行返回 409）
  ├─ agent.astream(Command(resume={"decisions": [...]}), thread_id)
  │     ├─ approve → 执行工具 → tool_end → 模型继续 → token*
  │     ├─ edit    → 用 edited_action.args 执行 → 同上
  │     └─ reject  → 不执行，中间件合成「被拒」ToolMessage → 模型解释后收尾
  ├─ 更新 chat_interrupts(status=resumed/rejected) + 追加 assistant 行（同 turn_id）
  ├─ adelete_thread(thread_id)
  └─ SSE: meta → …（续跑事件）→ done
```

前端把续跑事件按 `turn_id` 合并回原气泡，用户看到的是「同一轮回答被暂停后又接上」，不是新的一轮。

---

## 5. 数据模型

### 5.1 新表 `chat_interrupts`

```sql
CREATE TABLE chat_interrupts (
  id            BIGINT       NOT NULL AUTO_INCREMENT,
  session_id    BIGINT       NOT NULL,
  turn_id       BIGINT       NULL,
  thread_id     VARCHAR(128) NOT NULL,
  interrupt_id  VARCHAR(128) NOT NULL,
  mode          VARCHAR(16)  NOT NULL DEFAULT 'batched',
  payload_json  JSON         NOT NULL,
  decisions_json JSON        NULL,
  status        VARCHAR(16)  NOT NULL DEFAULT 'pending',
  created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at   DATETIME     NULL,
  expires_at    DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_chat_interrupts_interrupt_id (interrupt_id),
  KEY ix_chat_interrupts_session_status (session_id, status),
  KEY ix_chat_interrupts_turn (turn_id),
  CONSTRAINT fk_chat_interrupts_session FOREIGN KEY (session_id)
    REFERENCES chat_sessions (id) ON DELETE CASCADE,
  CONSTRAINT fk_chat_interrupts_turn FOREIGN KEY (turn_id)
    REFERENCES chat_turns (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

`status`：`pending` → `resumed`（批了/改了）/ `rejected`（拒了）/ `expired`（超时）/ `cancelled`（会话删除或用户放弃）。
`payload_json` 原样存中间件的 `Interrupt.value`（`HITLRequest`），resume 时按 `review_configs` 校验决定合法。

### 5.2 `chat_tool_calls` 扩两列

```sql
ALTER TABLE chat_tool_calls
  ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'done',   -- done / pending_approval / rejected / error
  ADD COLUMN decision VARCHAR(16) NOT NULL DEFAULT '';     -- '' / approve / edit / reject / respond
```

历史会话据此渲染：被拒的调用展示「已拒绝」而不是「完成」，改过的参数展示编辑后那份。

### 5.3 `agents` 扩一列

```sql
ALTER TABLE agents ADD COLUMN hitl_json JSON NULL;
```

`NULL` = 用注册表默认策略；`{}` = 该 agent 关闭审批；非空对象 = 覆盖（§7）。

### 5.4 Alembic

新增 `backend/app/alembic/versions/<rev>_add_chat_interrupts.py`：`upgrade()` 建表 + 两次 `op.add_column`；`downgrade()` 逆序。ORM 侧同步：

- `backend/app/session/models.py` 新增 `ChatInterrupt`，`ChatToolCall` 加两个字段；
- `backend/app/agents/models.py` 的 `Agent` 加 `hitl_json: Mapped[dict | None]`。

---

## 6. 后端改造

### 6.1 工具声明：`requires_approval`

`backend/app/graph/tools.py`

```python
class ToolSpec(BaseModel):
    ...
    # 执行前是否需要人工审批：只是默认策略，实际是否暂停由 agent 配置与请求上下文决定
    requires_approval: bool = False


def register_tool(..., requires_approval: bool = False, ...) -> Any:
    ...
    _TOOL_REGISTRY[resolved] = ToolSpec(..., requires_approval=requires_approval)
```

给两个工具加 `requires_approval=True`：

- `backend/app/tools/data_orchestrator.py:55` 的 `@register_tool(...)`
- `backend/app/tools/analyze_data.py` 的 `@register_tool(...)`

注意**不要**改成 `dangerous=True`：`dangerous` 会把工具从 `get_tools()` 的自动挂载里摘掉（`ToolSpec.auto_mount`），
模型直接看不到它；审批的语义是「照常给模型看到，执行前拦一下」。

### 6.2 新模块 `backend/app/graph/hitl.py`

```python
"""HITL 策略与中间件工厂：一张图服务所有 agent，暂停策略按请求上下文动态判定。

为什么策略不能烘进中间件：ModelAgent 的图按模型建一次、被所有 agent 复用，
而「哪些工具要审批」是 agent 级配置（agents.hitl_json）。把策略烧进 interrupt_on
就得每个 agent 一张图；改成 middleware 的 when 回调 + 请求上下文，图仍然只有一张。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain.agents.middleware import HumanInTheLoopMiddleware, InterruptOnConfig

from app.graph.runtime_context import ChatRuntimeContext

# 未显式配置时的默认审批面（来自注册表 requires_approval，这里是兜底）
DEFAULT_GATED_TOOLS: tuple[str, ...] = ("data_orchestrator", "analyze_data")

# 单个工具允许的决定；tools 侧默认不开放 respond（respond 是 ask-user 语义，见 §9.3）
DEFAULT_ALLOWED = ["approve", "edit", "reject"]


def gated_tool_names(context: Mapping[str, Any]) -> tuple[str, ...]:
    """本请求生效的审批名单：上下文点名优先，否则用默认名单。

    上下文里 hitl_tools=[] 表示「本轮不暂停任何工具」（显式关闭），
    None/缺省表示「按默认策略」——与 tool_names 的三态语义保持一致。
    """
    raw = context.get("hitl_tools")
    if raw is None:
        return DEFAULT_GATED_TOOLS
    return tuple(str(name) for name in raw if str(name))


def _when(request: Any) -> bool:
    """middleware 的 when 回调：同一张图里按本次请求的上下文决定拦不拦。

    ToolCallRequest.runtime.context 就是 ModelAgent.astream 传下去的 ChatRuntimeContext
    （实测可读），所以这里能拿到本轮名单，不需要重编译图。
    """
    context = getattr(request.runtime, "context", None)
    if not isinstance(context, Mapping):
        return False
    name = str((request.tool_call or {}).get("name") or "")
    return name in gated_tool_names(context)


def build_middleware(allowed_decisions: list[str] | None = None) -> HumanInTheLoopMiddleware:
    """整池共用一份：interrupt_on 的键是候选工具全集，具体拦谁由 when 决定。"""
    allowed = list(allowed_decisions or DEFAULT_ALLOWED)
    interrupt_on: dict[str, bool | InterruptOnConfig] = {
        name: {"allowed_decisions": allowed, "when": _when}
        for name in DEFAULT_GATED_TOOLS
    }
    return HumanInTheLoopMiddleware(interrupt_on=interrupt_on, interrupt_mode="batched")


def thread_id_of(session_id: int, turn_id: int) -> str:
    """一轮一个 thread：跨轮复用会把上一轮 messages 叠进来，历史已经在 DB 里。"""
    return f"{session_id}:{turn_id}"
```

三点设计说明：

- `interrupt_mode="batched"`：一次模型调用里所有待审工具合成一张卡（前端一次决定多个）。
  选它是因为本项目 `data_orchestrator` 一轮里可能被规划成多次调用；`per_call` 会产生多张卡、
  多次 HTTP 往返。官方下一大版本才把 `per_call` 设为默认，届时按版本升级单独评估。
- `when` 走 `request.runtime.context`，与现有 `select_thinking` 中间件读 `runtime.context`
  的做法一致（`chat_manager.py:426`），不引入第二套策略注入方式。
- `interrupt_on` 的键必须是**候选工具全集**：中间件只对出现在字典里的工具调用 `when`，
  名单外的工具根本不会进入审批判定。新增审批工具时同步 `DEFAULT_GATED_TOOLS`。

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

`astream()` 增加两个参数（默认值保证旧调用不变）：

```python
async def astream(
    self,
    history: Sequence[Any],
    *,
    resume: Mapping[str, Any] | None = None,
    thread_id: str = "",
    ...
) -> AsyncIterator[dict[str, Any]]:
```

- `resume` 非空时**不再传 `{"messages": ...}`**，改为
  `Command(resume=resume)`（`from langgraph.types import Command`）：
  续跑用的是 checkpoint 里的状态，重传 messages 会把这轮提问又插一遍。
- `thread_id` 非空时写进 `config["configurable"]["thread_id"]`；为空表示无状态单跑（测试、脚本）。
- 系统提示、history 裁剪只在 `resume is None` 分支执行。

新增两个只读方法：

```python
async def pending_interrupts(self, thread_id: str) -> list[dict[str, Any]]:
    """取本 thread 上未处理的中断（权威来源：状态快照，不是事件流）。

    astream_events 里 __interrupt__ 会随子图/并行分支重复出现，不可作为判据；
    aget_state().interrupts 才准确反映「图停在哪、要人决定什么」。
    """
    if self.checkpointer is None or not thread_id:
        return []
    snap = await self.agent.aget_state({"configurable": {"thread_id": thread_id}})
    return [{"id": item.id, "value": item.value} for item in (snap.interrupts or ())]

async def forget_thread(self, thread_id: str) -> None:
    """一轮结束后清理 checkpoint：thread 按轮建，留着只会长胖。"""
    if self.checkpointer is None or not thread_id:
        return
    with contextlib.suppress(Exception):
        await self.checkpointer.adelete_thread(thread_id)
```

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
    async def forget_thread(cls, thread_id: str) -> None: ...
```

`build()` 里把 `checkpointer=cls._checkpointer, hitl=cls._hitl` 传进每个 `ModelAgent`。

### 6.4 事件协议

`backend/app/graph/stream_protocol.py` 追加（表格式注释同步更新）：

```python
def ev_interrupt(
    *, interrupt_id: str, thread_id: str, session_id: int, turn_id: int | None,
    mode: str, action_requests: list[dict[str, Any]], expires_at: str,
) -> dict[str, Any]:
    """构造 interrupt 事件：图停在一个需要人决定的工具调用上。

    action_requests 沿用中间件的 HITLRequest.action_requests 形状
    （name / args / description）+ 该工具允许的决定，前端据此渲染按钮。
    """
    return {
        "type": "interrupt",
        "interrupt_id": interrupt_id,
        "thread_id": thread_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "mode": mode,
        "action_requests": action_requests,
        "expires_at": expires_at,
    }


def ev_interrupt_resolved(*, interrupt_id: str, decision: str) -> dict[str, Any]:
    """构造 interrupt_resolved 事件：卡片翻成「已批准 / 已拒绝」，前端不再显示按钮。"""
    return {"type": "interrupt_resolved", "interrupt_id": interrupt_id, "decision": decision}
```

`action_requests` 每一项加 `allowed_decisions`（取 `HITLRequest.review_configs[i].allowed_decisions`），
前端不需要自己再拼策略。

### 6.5 `service.astream_chat()`：暂停分支

在 `backend/app/chat/service.py:254` 的事件循环之后、`persist()` 之前插入：

```python
interrupts = await agent.pending_interrupts(thread_id)
if interrupts:
    payload = interrupts[0]
    record = await interrupt_service.create(
        sid, turn_id, thread_id=thread_id, interrupt=payload,
        ttl_seconds=settings.hitl_ttl_seconds,
    )
    await persist(status="paused")          # 正文 + 待审批工具行（status=pending_approval）
    yield ev_interrupt(
        interrupt_id=record.interrupt_id, thread_id=thread_id, session_id=sid,
        turn_id=turn_id, mode=record.mode,
        action_requests=shape_actions(payload["value"]), expires_at=record.expires_at_iso,
    )
    return                                  # 不产 done：这一轮还没结束
```

`persist()` 增加 `status: str = "done"` 参数：暂停时把 `tool_calls` 行的 `status` 写成
`pending_approval`，正常结束写 `done`。`persisted` 标记语义改为「本段已落库」，续跑那段是新的 `persist`。

「不产 `done`」是协议约定：`done` 表示本轮回答已完成，前端据此收口计时与 busy 状态；
中断只是这一段的终点（§8.2）。

### 6.6 新增 `service.astream_resume()`

签名与 `astream_chat` 平行，只换入口：

```python
async def astream_resume(
    *, user_id: int, interrupt_id: str, decisions: list[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    """处理一次审批并续跑同一 thread；事件流与 /chat 完全一致（前端复用同一套消费逻辑）。"""
```

步骤：

1. 读 `chat_interrupts`（按 `interrupt_id`，`status='pending'`），并 `session.user_id == user_id` 校验；
   过期 → 置 `expired` + `adelete_thread` + 产出 `error` 事件（HTTP 层已开流，不改状态码）。
2. 校验 `decisions` 长度等于 `action_requests`、每项 `type` 在该工具的 `allowed_decisions` 内；
   `edit` 必须带 `edited_action.args`。
3. **原子抢占**：`UPDATE chat_interrupts SET status='resumed', decisions_json=..., resolved_at=now()
   WHERE interrupt_id=... AND status='pending'`，`rowcount == 0` → 产出 `error("该审批已被处理")` 并返回（防双击/双标签）。
4. 挑实例：读 `chat_turns` 里该 `turn_id` 的 `platform/model`（这一轮实际用的模型），
   **不要**用会话当前设置——用户可能在暂停期间切了模型，续跑必须回到原来那张图。
   `yield meta`（`session_id` 同前）。
5. `agent.astream([], resume={"decisions": decisions}, thread_id=row.thread_id, ...)`，
   事件收集与落库复用 §6.5 的同一段逻辑（抽成 `_stream_and_persist()`，两处调用）。
   续跑必须带上与首跑**同一份** `context`（`thinking` / `tool_names`）：中间件在真正调模型前
   据此换深度模型、摘工具，两份上下文不一致会让「暂停前是深度、续跑变快速」这类错位。
6. 落库时：`approve` → `chat_tool_calls.status='done'`；`edit` → 覆盖 `input_json` 为编辑后参数、`decision='edit'`；
   `reject` → `status='rejected'`、`decision='reject'`、`result_text` 写拒绝理由。
7. 续跑若再次中断（模型还有下一个待审工具）→ 再写一条 `chat_interrupts`、再发 `interrupt` 事件；
   这样多步计划可以逐步确认，不需要一次性批完整轮。
8. 正常收尾：`yield done`（合并本段正文，前端按 `turn_id` 追加到原气泡）+ `adelete_thread`。

### 6.7 路由与请求模型

`backend/app/chat/router.py` 追加：

```python
@router.post("/chat/resume", summary="处理审批并续跑")
async def resume(payload: ChatResumeRequest, current_user: CurrentUser = Depends(get_current_user)):
    return StreamingResponse(
        _with_keepalive(_resume_stream(payload, current_user.id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/chat/interrupts", summary="会话内未处理的审批")
async def list_interrupts(session_id: int, current_user=Depends(get_current_user)):
    """刷新页面/换标签页后恢复审批卡；只返回 pending 且未过期的行。"""
```

`backend/app/chat/schemas.py`：

```python
class HitlDecision(BaseModel):
    type: Literal["approve", "edit", "reject", "respond"]
    edited_action: dict[str, Any] | None = None   # type=edit 时必填：{"name": ..., "args": {...}}
    message: str = ""                             # reject 的理由 / respond 的答复

class ChatResumeRequest(BaseModel):
    interrupt_id: str = Field(min_length=1, max_length=128)
    decisions: list[HitlDecision] = Field(min_length=1, max_length=16)
```

### 6.8 配置

`backend/app/config.py`（pydantic Settings，读 app/.env）：

```python
# ---- Human-in-the-Loop ----
hitl_enabled: bool = True
# 审批卡有效期：超过即 expired，前端只提示「已过期，请重新提问」
hitl_ttl_seconds: int = 900
# checkpoint 落盘后端：sqlite（默认，跨重启可用）/ memory（测试用）
langgraph_checkpoint_backend: str = "sqlite"
langgraph_checkpoint_path: str = ""   # 空 = backend/var/langgraph/checkpoints.sqlite3
```

`app/.env.example` 同步加这四项，注释说明 `HITL_ENABLED=0` 即完全关闭。

### 6.9 生命周期

`backend/app/main.py` 的 `lifespan`：

```python
from app.graph.hitl import build_middleware, hitl_enabled
from app.chat.checkpoint import open_checkpointer   # 新模块，见下

saver = None
if hitl_enabled():
    saver = await open_checkpointer(get_app_settings())
    ChatManager.set_runtime(saver, build_middleware())
try:
    async with AsyncSessionLocal() as db:
        pool = await ChatManager.get(db)
    ...
finally:
    ChatManager.set_runtime(None, None)
    if saver is not None:
        await saver.__aexit__(None, None, None)   # 或由 open_checkpointer 返回的句柄负责关闭
```

新增 `backend/app/chat/checkpoint.py`：

```python
"""checkpoint saver 的开关与生命周期：只有 lifespan 建，别处只读。"""

@asynccontextmanager
async def checkpointer() -> AsyncIterator[Any]:
    settings = get_app_settings()
    if settings.langgraph_checkpoint_backend == "memory":
        yield InMemorySaver()                     # 测试 / 单进程演示
        return
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    path = Path(settings.langgraph_checkpoint_path or DEFAULT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        yield saver
```

依赖：`pyproject.toml` 加 `langgraph-checkpoint-sqlite>=3`、`aiosqlite>=0.20`（`AsyncSqliteSaver` 需要）。
安全项：进程环境设 `LANGGRAPH_STRICT_MSGPACK=true`，限制 checkpoint 反序列化类型（官方 README 的要求）。

为什么默认 sqlite 而不是 InMemorySaver：开发脚本是 `uvicorn --reload`，改代码就重启进程；
`InMemorySaver` 会让「暂停中的审批」在重启后凭空消失。sqlite 文件在 `backend/var/` 下，
重启/热重载都能续跑，且不需要新服务。多进程的边界见 §10。

---

## 7. 策略：谁需要批，批到什么程度

优先级从高到低：

1. **agent 级 `hitl_json`**（`agents.hitl_json`）：

```json
{
  "mode": "batched",
  "allowed_decisions": ["approve", "edit", "reject"],
  "tools": ["data_orchestrator", "analyze_data"],
  "ttl_seconds": 900
}
```

2. **请求上下文**：`service.astream_chat` 把解析出的策略塞进 `ChatRuntimeContext`
   （`hitl_tools` 三态：`None` 用默认、`[]` 关闭、列表点名）；`when` 据此判定。
3. **注册表默认**：`ToolSpec.requires_approval` → `DEFAULT_GATED_TOOLS`。

`AgentContext`（`backend/app/agents/service.py:29`）加字段 `hitl: dict | None`，
`resolve_agent` 读 `agent.hitl_json`。管理员改策略无需重建模型池（策略不进图）。

---

## 8. 前端改造

### 8.1 `frontend/src/api/chat.ts`

```ts
export interface ChatInterruptAction {
  name: string
  args: Record<string, unknown>
  description?: string
  allowed_decisions: Array<'approve' | 'edit' | 'reject' | 'respond'>
}
export interface ChatInterruptEvent {
  type: 'interrupt'
  interrupt_id: string
  thread_id: string
  session_id: number
  turn_id: number | null
  mode: 'batched' | 'per_call'
  action_requests: ChatInterruptAction[]
  expires_at: string
}
export interface ChatInterruptResolvedEvent {
  type: 'interrupt_resolved'
  interrupt_id: string
  decision: 'approve' | 'edit' | 'reject' | 'respond'
}
```

`ChatEvent` 联合类型追加这两项；新增 `resumeChat(payload, onEvent, signal)`：
把 `api/chat.ts:135` 的 `parseFrame()` 与 `:211` 起的 `ReadableStream` 分帧循环抽成公共函数，
`streamChat`（`:165`）与 `resumeChat` 共用，避免两份 SSE 解析各自演进。

### 8.2 `frontend/src/stores/chat.ts`

`ChatMessage` 加：

```ts
/** 本轮待处理的审批；null 表示没有暂停 */
interrupt: PendingInterrupt | null
/** 审批结果（气泡头部展示「已批准 / 已拒绝」） */
interruptDecision: '' | 'approve' | 'edit' | 'reject'
```

`applyEvent` 新增分支：

- `interrupt`：`bubble.interrupt = {...}`，`bubble.streaming = false`，**不动 `busy`**
  （允许继续提问；审批卡绑在本轮 `turn_id` 上，不会串轮）。
- `interrupt_resolved`：清 `bubble.interrupt`、写 `bubble.interruptDecision`。

`done` 分支要按 `turn_id` 合并：续跑返回的 `done` 属于同一轮，
`content` 追加而不是覆盖（`bubble.content += event.content`，当 `event.turn_id === bubble.turnId`）。

新增 `resume(interruptId, decisions)`：与 `send()` 同构，但不 push 新气泡，
把事件流应用到 `messages` 里 `turnId` 匹配的那条；`controller` 沿用同一个以支持「停止」。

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

`loadSession()` 拉完消息后调 `GET /chat/interrupts?session_id=`：有 pending 就把卡挂到
`turnId` 匹配的气泡上。刷新页面后仍能继续审批，这是 G2 的验收点。

---

## 9. 已知边界与后续

### 9.1 同一轮的工具调用计数

`count_tool_calls_this_turn`（`chat_manager.py:196`）按消息里的 `tool_calls` 计数，
暂停不会重置计数；续跑时 `max_calls` 仍按本轮累计，这是期望行为（避免靠「先拒绝再批准」绕过上限）。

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

### 9.4 和现有「【待确认】」提示词的关系

`DEFAULT_SYSTEM_PROMPT`（`chat_manager.py:96`）要求模型把编排器返回的【待确认】先问用户。
这是**模型自觉**，不是机制。L1 上线后它仍保留，作为 L2 未落地前的兜底；两者不冲突：
一个拦的是「工具执行前」，一个处理「工具执行后仍缺口径」。

---

## 10. 部署与并发约束

| 约束 | 现状 | 要求 |
|---|---|---|
| 进程数 | 单进程 + `--reload` | 保持单进程。`--workers N` 下 sqlite/内存 saver 各自为政，resume 可能打到没有 checkpoint 的进程 |
| 多机 | 无 | 要么粘性路由（同一 session 固定进程），要么换共享 saver（Postgres/Redis/自研 MySQL） |
| sqlite 写并发 | 单写者 | 每个中断只在 resume 时写一次；冲突已由 `UPDATE ... WHERE status='pending'` 兜住 |
| 过期清理 | 无 | 每次 `GET /chat/interrupts` 与 resume 前做惰性判定；另加 lifespan 后台任务，每 60s 把 `expires_at < now` 的置 `expired` 并 `adelete_thread` |
| checkpoint 体积 | 每轮一个 thread | 完成后 `adelete_thread`；中断过期同样删；保留窗口 = TTL |

---

## 11. 测试与验收

### 11.1 自动化测试（新增）

`backend/tests/test_hitl_gate.py`

- `gated_tool_names` 三态：缺省 → 默认名单；`[]` → 空；点名 → 点名。
- `_when`：上下文命中返回 True、未命中 False、runtime 无 context 时 False（不误拦）。

`backend/tests/test_hitl_flow.py`（图级，用 `InMemorySaver` + 假模型）

- 触发中断：`astream` 结束后 `pending_interrupts` 非空，且没有 `done` 事件；
- approve：工具被执行一次（计数器 = 1），产出后续正文与 `done`；
- reject：工具执行 0 次，模型收到拒绝 ToolMessage 后仍能产出正文；
- edit：执行时拿到的是编辑后的 args；
- 同一 `interrupt_id` 第二次 resume → `error("该审批已被处理")`，工具不再执行。

`backend/tests/test_chat_hitl_service.py`

- 暂停时落库：assistant 行（`turn_id` 正确）+ `chat_tool_calls.status='pending_approval'`；
- resume 后同 `turn_id` 追加一条 assistant，`chat_interrupts.status='resumed'`；
- 过期 resume → `status='expired'` + `error` 事件。

### 11.2 手工验收清单

1. 问一个需要取数的问题（触发 `data_orchestrator`）→ 出现审批卡，SSE 有 `interrupt`、无 `done`。
2. 批准 → 工具执行、编排器返回、正文继续；`chat_tool_calls` 里该行 `status=done`。
3. 拒绝 → 没有工具执行记录（`status=rejected`），模型给出「已按你的要求不执行」的说明。
4. 修改参数（把时间范围改掉）→ 库里 `input_json` 是改后的值，`decision=edit`。
5. 刷新页面 → 卡片还在；换标签页同样能看到。
6. 停 15 分钟再处理 → `error` 提示已过期，且该 thread 的 checkpoint 已删。
7. `HITL_ENABLED=0` 重启 → 全程无审批卡，行为与改造前一致（回归基线）。

---

## 12. 落地顺序（按可独立提交的粒度）

| 步骤 | 内容 | 可验证产物 |
|---|---|---|
| S1 | 迁移：`chat_interrupts`、`chat_tool_calls.status/decision`、`agents.hitl_json` + ORM | `alembic upgrade head` 通过，`pytest tests/test_session*.py` 绿 |
| S2 | `ToolSpec.requires_approval` + 两个工具标记 + `app/graph/hitl.py` | `pytest tests/test_hitl_gate.py` 绿 |
| S3 | checkpointer 模块 + lifespan 注入 + `ModelAgent` 接 checkpointer/middleware | 无中断时回归：现有 `tests/test_chat_model_pool.py` 全绿 |
| S4 | `pending_interrupts` / `forget_thread` + `service` 暂停分支 + `ev_interrupt` | 图级测试：中断不产 `done` |
| S5 | `/chat/resume` + `/chat/interrupts` + `astream_resume` + 原子抢占 | 服务层测试：三种决定 + 双击 409 |
| S6 | 前端事件、store、审批卡、历史恢复 | 手工清单 1–6 |
| S7 | `HITL_ENABLED=0` 回归 + 文档更新（`stream_protocol` 表、`app/.env.example`） | 手工清单 7 |

回滚：`HITL_ENABLED=0` 即恢复到「无审批」路径；表与列保留不影响旧逻辑（`status` 默认 `done`、
`hitl_json` 默认 NULL）。`alembic downgrade` 只在确认没有 pending 行时执行。

---

## 13. 风险表

| 风险 | 影响 | 处置 |
|---|---|---|
| `__interrupt__` 在子图/并行分支重复出现 | 前端收到重复卡 | 只信 `aget_state().interrupts`；事件仅作提示 |
| 模型在中断前已输出半段正文 | 用户看到断句 | 暂停落库保留正文；续跑追加到同一 `turn_id`，前端按轮合并 |
| 双标签同时点批准 | 工具被执行两次 | `UPDATE ... WHERE status='pending'` 原子抢占，`rowcount=0` 直接报错 |
| checkpoint 里含工具入参与业务数据 | 落盘敏感信息 | 文件权限 0600；只存 round 级 thread 并在完成后删除；`LANGGRAPH_STRICT_MSGPACK=true` |
| 热重载/重启丢审批 | 卡片点了报错 | 默认 sqlite saver；过期与丢失统一返回「已过期，请重新提问」，不静默失败 |
| 中间件版本行为变化（`per_call` 将成默认） | 审批粒度变化 | 固定 `interrupt_mode="batched"` 显式声明，升级 langchain 时按本文件的验收清单回归 |
