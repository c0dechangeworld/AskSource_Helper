/**
 * 流式对话接口：POST /chat，用 fetch + ReadableStream 手工解析 SSE
 *
 * 不用 EventSource，因为它是 GET-only 且不支持请求体；
 * 帧之间以空行分隔，所以必须处理「一帧被拆到两个 chunk」和「一个 chunk 含多帧」。
 */

import { ApiError, ensureFreshToken, forceRefreshToken, getToken, request } from './auth'
import { NETWORK_ERROR_MESSAGE } from '../constants/messages'

export interface ChatMetaEvent {
  type: 'meta'
  session_id: number
  platform: string
  model: string
  thinking: boolean
  /** 当前命中的 agent 配置；缺省表示走代码默认值 */
  agent_key?: string
  prompt_version?: number | null
}
/** 分段边界：一次 on_chat_model_start 开一个 segment，后端据此分段落库 */
export interface ChatSegmentStartEvent {
  type: 'segment_start'
  segment_id: number
}
/** 正文增量（协议 v2：原 delta 改名 token）：拼进回答正文，也进后端落库 buffer */
export interface ChatTokenEvent {
  type: 'token'
  text: string
}
/** 思考增量（仅深度档）：与正文分开下发，不进回答也不落库 */
export interface ChatReasoningEvent {
  type: 'reasoning'
  text: string
}
/** 工具开始执行：call_id/入参取自装配好的 tool_calls，父链取自 on_tool_start */
export interface ChatToolStartEvent {
  type: 'tool_start'
  tool: string
  /** 模型侧 tool_call_id：前端据此把 tool_end 配到同一枚徽标（并行同名不合并） */
  call_id: string
  input: Record<string, unknown>
  /** 外层工具调用的配对键（call_id，缺 id 时为工具名）；空串=主代理直接调用 */
  parent_call_id?: string
}
/** 工具执行完成：preview 是结果摘要（后端截断），call_id 回指本次调用 */
export interface ChatToolEndEvent {
  type: 'tool_end'
  tool: string
  call_id: string
  preview: string
  /** 工具的完整调用结果（落库用）；UI 展示 preview，避免把整段原文推过网络 */
  result?: string
  /** 工具结果状态：done / error（后端按失败说明统一判定，前端直接展示） */
  status?: string
  /** 工具调用耗时（毫秒）；拿不到开始时刻时为 null */
  duration_ms: number | null
}
/** 一条引用：来自工具的结构化 artifact，index 就是回答正文里的 [n] */
export interface ChatCitation {
  index: number
  title: string
  url: string
  snippet: string
  published_date: string
  /** search：搜索结果；page：read_url 打开过的页面 */
  kind: string
}
/** 工具返回的引用列表：一次工具调用一帧，与正文分开下发；后端落到 chat_tool_calls.citations_json */
export interface ChatCitationsEvent {
  type: 'citations'
  tool: string
  call_id: string
  items: ChatCitation[]
}
/** 一次模型调用的 token 用量（来自上游 usage_metadata） */
export interface ChatUsageEvent {
  type: 'usage'
  segment_id: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  input_token_details: Record<string, number>
  output_token_details: Record<string, number>
}
export interface ChatDoneEvent {
  type: 'done'
  session_id: number
  /** 本轮 assistant 消息 id：前端记录 serverId，刷新/续跑时据此找回同一条气泡 */
  message_id?: number | null
  content: string
}
export interface ChatErrorEvent {
  type: 'error'
  message: string
}
/** 审批卡上的一项待审工具调用 */
export interface ChatInterruptAction {
  name: string
  args: Record<string, unknown>
  description?: string
  call_id: string
  allowed_decisions: Array<'approve' | 'edit' | 'reject' | 'respond'>
}
/** 图暂停在一个需要人决定的工具调用上（SSE interrupt 事件与 GET /chat/interrupts 同构） */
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

export type ChatEvent =
  | ChatMetaEvent
  | ChatSegmentStartEvent
  | ChatTokenEvent
  | ChatReasoningEvent
  | ChatToolStartEvent
  | ChatToolEndEvent
  | ChatCitationsEvent
  | ChatUsageEvent
  | ChatDoneEvent
  | ChatErrorEvent
  | ChatInterruptEvent
  | ChatInterruptResolvedEvent

export interface ChatResumePayload {
  interrupt_id: string
  decisions: HitlDecision[]
}

export interface ChatPayload {
  message: string
  session_id?: number | null
  platform?: string
  model?: string
  thinking?: boolean | null
  /** 仅新建会话时生效：新会话归入的工作区，留空后端自动归默认区 */
  workspace_id?: number | null
  /** 重新生成：后端先删掉本轮（末条 user 及其后续回答）再追加本次提问 */
  regenerate?: boolean
  /** agents 表里的稳定标识；留空走默认 chat */
  agent_key?: string | null
}

const CR = String.fromCharCode(13)
const LF = String.fromCharCode(10)

/**
 * SSE 帧分隔符（空行）。服务端一般只发 LF LF，但规范要求兼容 CRLF 与裸 CR，
 * 这里用字符码拼出来，避免源码里的转义序列被工具链当成真实换行处理。
 */
const FRAME_SEP = new RegExp(CR + LF + CR + LF + '|' + LF + LF + '|' + CR + CR)

/** 行分隔符：CRLF 或 LF */
const LINE_SEP = new RegExp(CR + LF + '|' + LF)

function isAbort(e: unknown): boolean {
  return (e as { name?: string })?.name === 'AbortError'
}

/** 解析单帧：只关心 data 字段（后端把事件类型放在 JSON 的 type 里），注释行与 id/retry 忽略 */
function parseFrame(frame: string): ChatEvent | null {
  const dataLines: string[] = []
  for (const line of frame.split(LINE_SEP)) {
    if (!line || line.startsWith(':')) continue
    const idx = line.indexOf(':')
    const field = idx === -1 ? line : line.slice(0, idx)
    // 规范规定冒号后的第一个空格不属于值
    let value = idx === -1 ? '' : line.slice(idx + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'data') dataLines.push(value)
  }
  if (!dataLines.length) return null

  const raw = dataLines.join(LF)
  try {
    const obj = JSON.parse(raw) as ChatEvent
    if (obj && typeof obj.type === 'string') return obj
  } catch {
    /* 落到下面当作错误上报，避免静默丢事件 */
  }
  return { type: 'error', message: `无法解析服务端事件：${raw.slice(0, 120)}` }
}

/**
 * 公共 SSE 流消费：POST url，手工解析事件帧。
 * streamChat 与 resumeChat 共用，避免两份 SSE 解析各自演进。
 */
async function streamSSE(
  url: string,
  payload: unknown,
  onEvent: (event: ChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const body = JSON.stringify(payload)

  const send = async (): Promise<Response> => {
    const token = getToken()
    try {
      return await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body,
        signal,
      })
    } catch (e) {
      if (isAbort(e)) throw e
      throw new ApiError(0, NETWORK_ERROR_MESSAGE)
    }
  }

  await ensureFreshToken()
  let res = await send()
  // 兜底：预检到真正发出之间 token 可能被换掉（别的标签页登出、后端轮换密钥），
  // getToken() 为空说明上面的预检已判定会话结束，不再重复刷一次
  if (res.status === 401 && getToken() && (await forceRefreshToken())) res = await send()

  if (!res.ok) {
    let detail = `请求失败 (${res.status})`
    try {
      const body = await res.json()
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* 响应体不是 JSON，保留状态码文案 */
    }
    if (res.status === 401) detail = '未登录或登录已失效，请先登录'
    throw new ApiError(res.status, detail)
  }
  if (!res.body) throw new ApiError(res.status, '当前浏览器不支持流式响应')

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  /** 消费缓冲区里所有完整帧；残留的半个帧留在 buffer 等下一个 chunk */
  const drain = () => {
    for (;;) {
      const m = FRAME_SEP.exec(buffer)
      if (!m) break
      const event = parseFrame(buffer.slice(0, m.index))
      buffer = buffer.slice(m.index + m[0].length)
      if (event) onEvent(event)
    }
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      drain()
    }
    // 收尾：flush 可能残留的多字节尾巴，并处理末尾没有空行的最后一帧
    buffer += decoder.decode()
    drain()
    const tail = parseFrame(buffer)
    if (tail) onEvent(tail)
  } catch (e) {
    if (isAbort(e)) throw e
    throw new ApiError(0, e instanceof Error ? e.message : '流式连接中断')
  } finally {
    try {
      await reader.cancel()
    } catch {
      /* 流已关闭 */
    }
    reader.releaseLock()
  }
}

/**
 * 发起一次流式问答；onEvent 在每收到一个服务端事件时同步调用。
 * 正常结束（收到 done）后 resolve；鉴权失败 / 网络断开时抛 ApiError；主动取消抛 AbortError。
 */
export async function streamChat(
  payload: ChatPayload,
  onEvent: (event: ChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamSSE('/chat', payload, onEvent, signal)
}

/** 处理一次审批并续跑同一 thread；事件流与 /chat 一致，前端复用同一套消费逻辑 */
export async function resumeChat(
  payload: ChatResumePayload,
  onEvent: (event: ChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamSSE('/chat/resume', payload, onEvent, signal)
}

/** 拉取会话内未处理（pending 且未过期）的审批，用于刷新/换标签页恢复审批卡 */
export function listInterrupts(sessionId: number): Promise<ChatInterruptEvent[]> {
  return request<ChatInterruptEvent[]>(`/chat/interrupts?session_id=${sessionId}`, {
    withAuth: true,
  })
}
