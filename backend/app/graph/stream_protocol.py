"""Chat 端点的流式事件协议（后端 ↔ 前端唯一契约）。

本模块**只放事件构造函数**：把一次流式回答要下发的每种事件定型成 ev_* 工厂，
返回的字典字段名即前端 StreamEvent 的契约。这里不掺杂任何消费 astream_events 的
逻辑 —— 那部分（从哪个事件、取哪个字段）在 app.chat.chat_manager.ModelAgent.stream。

新增事件必须三处同步更新：本文件的 ev_*、ModelAgent.stream、
frontend/src/api/chat.ts（及 stores/chat.ts 的消费分支）。

事件类型
--------
| type        | 载荷                          | 前端行为                          | astream_events 来源 |
|-------------|-------------------------------|-----------------------------------|---------------------|
| `segment_start` | segment_id                | 分段边界；前端忽略，后端据此分段落库 | on_chat_model_start |
| `token`     | text                          | 拼进回答正文（也进后端落库 buffer） | on_chat_model_stream 的 content 增量 |
| `reasoning` | text                          | 折叠「思考过程」块，不进正文不落库  | chunk.additional_kwargs.reasoning_content |
| `tool_start`| tool, call_id, input, parent_call_id | 按 call_id 建工具徽标置「执行中」；parent_call_id 非空则缩进为子级 | on_tool_start 的父链 + on_chat_model_end 的 tool_calls |
| `tool_end`  | tool, call_id, preview, result, status, duration_ms | 徽标按 call_id 翻「完成/失败」，preview 供展开查看，result 是完整调用结果（落库用），status=done/error，duration_ms 为工具耗时 | on_tool_end |
| `citations` | tool, call_id, items          | 来源卡片按 index 去重累加           | on_tool_end 的 ToolMessage.artifact |
| `usage`     | segment_id, input_tokens, output_tokens, total_tokens, input_token_details, output_token_details | 本段模型调用的 token 用量，后端汇总落 chat_turn | on_chat_model_end 的 AIMessage.usage_metadata |
| `interrupt` | interrupt_id, message_id, thread_id, session_id, turn_id, mode, action_requests, expires_at, status | 显示审批卡，挂在 message_id 对应的气泡上 | 由 service 从 aget_state().interrupts 落库后构造 |
| `interrupt_resolved` | interrupt_id, decisions | 卡片翻成已处理，不再显示按钮 | 由 service 在续跑开始时构造 |

（meta / done / error 由 app.chat.service 编排，不经本模块。）

tool_start 为什么等 on_tool_start 才发：
- call_id 与完整入参只在 on_chat_model_end 装配好的 AIMessage.tool_calls 里同时齐备
  （模型流里的 tool_call_chunks 把 args 切成 JSON 碎片、上游 index 还可能为 None），
  所以那一刻先登记（staged），start 时按工具名先进先出领回；
- 层级只有 on_tool_start 能算：此刻 parent_ids 才带全父链，能认出外层 data_orchestrator
  那枚工具 run（on_chat_model_end 时子图显式传 config 会断开父链）；
- tool_end/citations 的 call_id 回指同一次调用，前端据它把「开始/结束」配到同一枚徽标
  （并行同名不再被按名字合并）。

为什么用 astream_events 而非 astream(stream_mode="messages")：
- messages 模式只给 (消息块, metadata) 二元组，工具「开始执行 / 结束 / 入参」全看不到，
  旧协议只能从 tool_call_chunks 播报一个名字，前端甚至接不到（后端事件名是 tools 复数、
  前端 case 'tool' 单数），工具状态一直是坏的；astream_events 有完整的 on_tool_start /
  on_tool_end 生命周期。
- context kwarg 实测原样到达图中间件（request.runtime.context），
  「一份图服务两种思考态」的 select_thinking 切换不受影响。
"""

from __future__ import annotations

from typing import Any

# 子图/子代理（如 sqlcodeorchestrator）整棵树打这个 tag：它们的模型输出不是正文，
# ModelAgent.stream 按 tag 丢掉对应的 on_chat_model_stream。不能只靠 parent_ids 判断
# —— 子图用 graph.ainvoke(config={...}) 显式起跑时父 run 链会断，事件只挂在自己的
# 图和节点上，parent_ids 里没有外层工具 run，中间产物就会漏进回答。
INTERNAL_RUN_TAG = "internal-subgraph"

# 工具失败统一以说明文本返回（不抛异常），据此把 tool_end.status 标成 error；
# 后端落库与前端实时时间线共用这一份前缀，避免两处漂移。
TOOL_ERROR_PREFIXES = (
    "查询执行失败",
    "查询超时",
    "查询被拒绝",
    "读取表清单失败",
    "读取表画像失败",
    "表文档检索失败",
    "数据分析失败",
    "数据编排失败",
    "导出失败",
    "读取数据失败",
    "写入文件失败",
    "读取网页失败",
    "联网搜索失败",
    "工具 ",
)


def tool_result_failed(result: str) -> bool:
    """工具返回文本是否以失败说明开头。"""
    text = (result or "").lstrip()
    return any(text.startswith(prefix) for prefix in TOOL_ERROR_PREFIXES)


def ev_segment_start(segment_id: int) -> dict[str, Any]:
    """构造 segment_start 事件：一次新的模型调用开始，后续 token/tool 事件属于该段。"""
    return {"type": "segment_start", "segment_id": segment_id}


def ev_token(text: str) -> dict[str, Any]:
    """构造 token 事件：推送模型回答正文的一个增量片段（后端也据此累加落库）。"""
    return {"type": "token", "text": text}


def ev_reasoning(text: str) -> dict[str, Any]:
    """构造 reasoning 事件：推送深度档的思考增量，前端收进折叠块，不进正文也不落库。"""
    return {"type": "reasoning", "text": text}


def ev_tool_start(
    tool: str,
    call_id: str = "",
    tool_input: Any = None,
    parent_call_id: str = "",
) -> dict[str, Any]:
    """构造 tool_start 事件：工具开始执行。

    call_id 是模型侧的 tool_call_id（前端据此把 tool_end 配到同一枚徽标）；
    tool_input 是装配好的完整入参 dict。个别上游不返回 id 时 call_id 为空串，
    前端退化到按工具名匹配。
    parent_call_id 是外层工具调用的配对键（子图里的 texttosql_* 属于 data_orchestrator），
    空串表示主代理直接调用；前端据此把时间线缩进一层。
    """
    return {
        "type": "tool_start",
        "tool": tool,
        "call_id": call_id,
        "input": tool_input or {},
        "parent_call_id": parent_call_id,
    }


def ev_tool_end(
    tool: str,
    preview: str,
    call_id: str = "",
    duration_ms: int | None = None,
    result: str = "",
) -> dict[str, Any]:
    """构造 tool_end 事件：工具执行结束，preview 是截断后的展示摘要，result 是完整调用结果。

    call_id 回指本次调用；duration_ms 是工具调用耗时（毫秒），拿不到开始时刻时为 None。
    result 供 service 按 segment 落库，前端展示仍用 preview，不把整段搜索原文推过网络。
    status 是 done/error，由完整结果判断（前端不再自行匹配失败前缀）。
    """
    return {
        "type": "tool_end",
        "tool": tool,
        "call_id": call_id,
        "preview": preview,
        "result": result,
        "status": "error" if tool_result_failed(result or preview) else "done",
        "duration_ms": duration_ms,
    }


def ev_citations(
    tool: str, items: list[dict[str, Any]], call_id: str = ""
) -> dict[str, Any]:
    """构造 citations 事件：工具返回的结构化引用，items[].index 与正文里的 [n] 同号。"""
    return {"type": "citations", "tool": tool, "call_id": call_id, "items": items}


def ev_interrupt(
    *,
    interrupt_id: str,
    message_id: int,
    thread_id: str,
    session_id: int,
    turn_id: int | None,
    mode: str,
    action_requests: list[dict[str, Any]],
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


def ev_usage(usage: dict[str, Any], *, segment_id: int) -> dict[str, Any]:
    """构造 usage 事件：一次模型调用的 token 用量，原样带上细分字段。

    usage 来自 AIMessage.usage_metadata，可能含 input_token_details /
    output_token_details（cache_read、reasoning 等）；上游没返回细分时缺省为空 dict。
    """
    return {
        "type": "usage",
        "segment_id": segment_id,
        "input_tokens": usage.get("input_tokens") or 0,
        "output_tokens": usage.get("output_tokens") or 0,
        "total_tokens": usage.get("total_tokens") or 0,
        "input_token_details": usage.get("input_token_details") or {},
        "output_token_details": usage.get("output_token_details") or {},
    }
