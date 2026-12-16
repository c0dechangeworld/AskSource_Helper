/**
 * 对话状态存储（组合式单例）
 *
 * 持有消息列表、会话 id 与流式状态；把 SSE 事件合并进「当前正在流式的那条助手气泡」。
 * 只负责状态迁移，不关心渲染与滚动（那部分在 HomeStage 里）。
 */

import { computed, ref } from 'vue'
import {
  listInterrupts,
  resumeChat,
  streamChat,
  type ChatCitation,
  type ChatEvent,
  type ChatInterruptEvent,
  type ChatPayload,
  type HitlDecision,
} from '../api/chat'
import { listSessionMessages } from '../api/session'

/** 一次工具调用（协议 v2 按 call_id 跟踪）：并行同名调用各自一条 */
export interface ToolCall {
  /** 模型侧 tool_call_id；个别上游不返回时为空，配对退化到按 name */
  callId: string
  name: string
  input: Record<string, unknown>
  state: 'running' | 'done'
  /** 该次工具调用产生的引用（网页搜索完成后可据此展示站点图标与标题） */
  citations: ChatCitation[]
  /** 工具结果的展示摘要（后端已截断），用于折叠态/提示 */
  preview: string
  /** 工具完整结果（历史取 result_text、实时取 tool_end.result），展开区完整渲染 */
  result: string
  /** done / rejected / error；历史工具行据此显示「已拒绝」而不是「完成」 */
  status: string
  /** '' / approve / edit / reject / respond */
  decision: string
}

/** 分析过程时间线上的一步：思考段、工具调用与待确认审批按到达顺序排列 */
export type AnalysisStep =
  /** 实时流里的思考可折叠展开；历史恢复的思考只有单行摘要，expandable=false 不可展开 */
  | { kind: 'thought'; text: string; expandable?: boolean }
  /** key 与 ToolCall 的配对键一致（call_id，缺 id 时为工具名），渲染时回查最新状态 */
  | { kind: 'tool'; key: string; name: string; parent: string }
  /** 需要人工确认的审批入口：具体条目取气泡上的 interrupt.action_requests */
  | { kind: 'approval' }

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
  /** 服务端消息 id：暂停/续跑按它找到同一条气泡；本地新建时为 null */
  serverId: number | null
  /** 本轮待处理的审批；null 表示没有暂停 */
  interrupt: ChatInterruptEvent | null
  /** 审批结果（气泡头部展示「已批准 / 已拒绝」） */
  interruptDecision: '' | 'approve' | 'edit' | 'reject'
  /** 本轮的工具调用（按出现顺序，以 call_id 去重）：徽标据此逐个渲染 */
  toolCalls: ToolCall[]
  /** 分析过程时间线（思考 + 工具，按到达顺序）；历史会话只重建工具步 */
  steps: AnalysisStep[]
  /** 本轮工具返回的来源列表（按 [n] 编号升序）；历史会话从 tool_calls.citations_json 重建 */
  citations: ChatCitation[]
  /** 助手气泡是否还在接收增量 */
  streaming: boolean
  /** 本轮失败原因（含后端 error 事件与 fetch / 解析异常） */
  error: string
  /** 深度思考过程：实时流式展示完整内容；历史会话只有入库的单行摘要且不可展开 */
  reasoning: string
  /** 本轮实际生效的档位（由 meta 事件回填），等待提示据此措辞 */
  thinking: boolean
  /** 消息产生时刻（ISO）：本地发送取当前时间，历史恢复取后端落库时间 */
  created_at: string
  /** 本轮开始时刻（ms，本地钟）：时间线头部「执行中 · Ns」的计时起点 */
  startedAtMs: number
  /** 本轮结束时刻（ms）：结束后头部显示总耗时，历史会话为 0（不显示） */
  elapsedMs: number
  /** 本轮 LLM 的 token 用量；实时流由 usage 事件回填，历史从消息接口恢复 */
  turnUsage: TurnUsage | null
}

/** token 用量（与后端 TurnUsageOut 对齐） */
export interface TurnUsage {
  input_tokens: number
  output_tokens: number
  total_tokens: number
  /** 最后一次模型调用的 input tokens；与 input_token_details 同口径，用于算缓存命中率 */
  last_input_tokens: number
  input_token_details: Record<string, number>
  output_token_details: Record<string, number>
  model_calls: number
}

type Options = Pick<
  ChatPayload,
  'platform' | 'model' | 'thinking' | 'workspace_id' | 'regenerate' | 'agent_key'
>

const messages = ref<ChatMessage[]>([])
const busy = ref(false)
const sessionId = ref<number | null>(null)
/** meta 事件带回的模型标识，用于在会话顶部展示 */
const modelLabel = ref('')
/** meta 事件带回的 agent 与提示词版本，用于会话详情展示 */
const agentKey = ref('')
const promptVersion = ref<number | null>(null)
/** 本轮请求发起时刻（0 = 空闲），供 UI 计算已等待秒数 */
const startedAt = ref(0)

let controller: AbortController | null = null

const hasConversation = computed(() => messages.value.length > 0)

/** 后端 citations_json 的条目做一次收敛，避免历史/实时两条路径字段处理不一致 */
function normalizeCitation(raw: Partial<ChatCitation>): ChatCitation | null {
  if (typeof raw.index !== 'number') return null
  return {
    index: raw.index,
    title: typeof raw.title === 'string' ? raw.title : '',
    url: typeof raw.url === 'string' ? raw.url : '',
    snippet: typeof raw.snippet === 'string' ? raw.snippet : '',
    published_date: typeof raw.published_date === 'string' ? raw.published_date : '',
    kind: typeof raw.kind === 'string' ? raw.kind : '',
  }
}

/** 新建一条气泡：字段集中在这里，避开新增状态时某处漏填 */
function newMessage(
  role: ChatMessage['role'],
  content: string,
  created_at = new Date().toISOString(),
): ChatMessage {
  return {
    role,
    content,
    serverId: null,
    interrupt: null,
    interruptDecision: '',
    toolCalls: [],
    steps: [],
    citations: [],
    streaming: false,
    error: '',
    reasoning: '',
    thinking: false,
    created_at,
    startedAtMs: 0,
    elapsedMs: 0,
    turnUsage: null,
  }
}

function applyEvent(event: ChatEvent, bubble: ChatMessage) {
  switch (event.type) {
    case 'meta':
      sessionId.value = event.session_id
      // 档位以服务端回写为准：模型不支持时后端会按快速发，本地选择只是意向
      bubble.thinking = event.thinking
      modelLabel.value = `${event.platform} / ${event.model}${event.thinking ? ' · 深度' : ''}`
      agentKey.value = event.agent_key ?? ''
      promptVersion.value = event.prompt_version ?? null
      break
    case 'segment_start':
      // 后端分段落库用的边界；前端仍用一个气泡展示整轮回答，这里无需改状态
      break
    case 'usage':
      // 每段模型调用一帧；累加到本气泡，立即显示用量图标
      {
        const prev = bubble.turnUsage
        bubble.turnUsage = {
          input_tokens: (prev?.input_tokens ?? 0) + event.input_tokens,
          output_tokens: (prev?.output_tokens ?? 0) + event.output_tokens,
          total_tokens: (prev?.total_tokens ?? 0) + event.total_tokens,
          // details 只保留最后一段，分母也用它，命中率口径才一致
          last_input_tokens: event.input_tokens,
          input_token_details: event.input_token_details,
          output_token_details: event.output_token_details,
          model_calls: (prev?.model_calls ?? 0) + 1,
        }
      }
      break
    case 'token':
      bubble.content += event.text
      break
    case 'reasoning': {
      bubble.reasoning += event.text
      // 时间线：思考增量并进紧邻的那一步；已被工具调用打断就另起一段
      const last = bubble.steps[bubble.steps.length - 1]
      if (last && last.kind === 'thought') last.text += event.text
      else bubble.steps.push({ kind: 'thought', text: event.text })
      break
    }
    case 'tool_start': {
      // 以 call_id 为主键（并行同名才能各亮一枚），个别上游无 id 时回退工具名
      const key = event.call_id || event.tool
      if (!bubble.toolCalls.some((c) => (c.callId || c.name) === key)) {
        bubble.toolCalls.push({
          callId: event.call_id,
          name: event.tool,
          input: event.input,
          state: 'running',
          citations: [],
          preview: '',
          result: '',
          status: 'done',
          decision: '',
        })
        bubble.steps.push({
          kind: 'tool',
          key,
          name: event.tool,
          parent: event.parent_call_id || '',
        })
      }
      break
    }
    case 'tool_end': {
      // 首选 call_id 配对；个别链路（子图里手工 ainvoke 的工具）end 没有 id，
      // 退化成关掉同名且仍在执行中的那一枚，避免它一直转圈
      const call =
        bubble.toolCalls.find((c) => (event.call_id ? c.callId === event.call_id : false)) ??
        [...bubble.toolCalls].reverse().find((c) => c.name === event.tool && c.state === 'running')
      const preview = event.preview || ''
      const result = event.result || preview
      const failed = event.status === 'error'
      if (call) {
        call.state = 'done'
        call.preview = preview
        call.result = result
        if (failed) call.status = 'error'
      } else {
        bubble.toolCalls.push({
          callId: event.call_id,
          name: event.tool,
          input: {},
          state: 'done',
          citations: [],
          preview,
          result,
          status: failed ? 'error' : 'done',
          decision: '',
        })
        bubble.steps.push({
          kind: 'tool',
          key: event.call_id || event.tool,
          name: event.tool,
          // tool_end 不带父链；没收到 start 的补记只能按顶层排
          parent: '',
        })
      }
      break
    }
    case 'citations':
      // 一次工具调用一帧，多轮搜索累加；编号由后端从本轮已用号后续，所以按 index 去重而不是 url
      // （同一个地址被搜到一次、又被 read_url 打开一次时，两条正文不同、[n] 也不同）
      const callKey = event.call_id || event.tool
      const call = bubble.toolCalls.find((c) => (c.callId || c.name) === callKey)
      for (const item of event.items) {
        if (!bubble.citations.some((c) => c.index === item.index)) bubble.citations.push(item)
        if (call && !call.citations.some((c) => c.index === item.index)) call.citations.push(item)
      }
      bubble.citations.sort((a, b) => a.index - b.index)
      if (call) call.citations.sort((a, b) => a.index - b.index)
      break
    case 'done':
      if (event.message_id) bubble.serverId = event.message_id
      // 正常情况下增量已拼好；done 兜底（例如增量丢失但整段返回）。
      // 不能 +=：续跑的 token 事件已经把正文追加过，done.content 是同一份，追加会翻倍。
      if (!bubble.content) bubble.content = event.content
      bubble.streaming = false
      break
    case 'interrupt':
      bubble.serverId = event.message_id
      bubble.interrupt = { ...event }
      // 二次中断时清掉上一次审批结果；时间线里旧审批步被新审批步替换
      bubble.interruptDecision = ''
      bubble.steps = bubble.steps.filter((s) => s.kind !== 'approval')
      bubble.steps.push({ kind: 'approval' })
      bubble.streaming = false
      break
    case 'interrupt_resolved': {
      // 保留 interrupt 让审批卡原地翻成只读结果态（「已批准 / 已拒绝」）；
      // 若后端随后二次中断，interrupt 事件会替换它并清空 decision。
      const types = event.decisions.map((d) => d.type)
      bubble.interruptDecision = types.includes('reject')
        ? 'reject'
        : types.includes('edit')
          ? 'edit'
          : 'approve'
      break
    }
    case 'error':
      bubble.error = event.message
      bubble.streaming = false
      break
  }
}

/** 发送一条消息并流式接收；同一时刻只允许一条进行中的流 */
async function send(text: string, options: Options = {}): Promise<void> {
  const content = text.trim()
  if (!content || busy.value) return

  busy.value = true
  startedAt.value = Date.now()
  messages.value.push(newMessage('user', content))

  const placeholder = newMessage('assistant', '')
  placeholder.streaming = true
  placeholder.startedAtMs = Date.now()
  messages.value.push(placeholder)
  // 必须取数组里的响应式代理再改动它：直接改 placeholder（原始对象）不会触发视图更新
  const bubble = messages.value[messages.value.length - 1]

  controller = new AbortController()
  try {
    await streamChat(
      { message: content, session_id: sessionId.value, ...options },
      (event) => applyEvent(event, bubble),
      controller.signal,
    )
  } catch (e) {
    bubble.error = e instanceof Error ? e.message : '对话失败'
  } finally {
    bubble.streaming = false
    // 时间线头部结束后显示总耗时；中断/报错同样收口，不留活着的计时
    if (bubble.startedAtMs) bubble.elapsedMs = Date.now() - bubble.startedAtMs
    busy.value = false
    controller = null
  }
}

/** 处理审批并续跑：不 push 新气泡，按 message_id 找到原气泡合并续跑事件 */
async function resume(target: ChatInterruptEvent, decisions: HitlDecision[]): Promise<void> {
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
    if (bubble.startedAtMs) bubble.elapsedMs = Date.now() - bubble.startedAtMs
    busy.value = false
    controller = null
  }
}

/** 中止当前流式请求（已生成的文本保留） */
function stop() {
  controller?.abort()
}

/** 打开一个已落库的会话：拉取历史消息映射成气泡列表（tools 角色跳过，与后端 load_history 一致） */
async function loadSession(
  id: number,
  meta?: { platform?: string; model?: string; thinking?: boolean },
): Promise<void> {
  stop() // 若上一条流还在跑先断掉，避免旧增量写进恢复后的气泡
  const rows = await listSessionMessages(id)
  let pendingInterrupts: ChatInterruptEvent[] = []
  try {
    pendingInterrupts = await listInterrupts(id)
  } catch {
    pendingInterrupts = []
  }
  messages.value = rows
    .filter((r) => r.role === 'user' || r.role === 'assistant')
    .map((r) => {
      const msg = newMessage(r.role as 'user' | 'assistant', r.content, r.created_at)
      msg.serverId = r.id
      if (r.role === 'assistant') {
        // 历史思考只有单行摘要（后端不落完整推理），放在工具步之前且不可展开
        const reasoning = (r.reasoning_text ?? '').trim()
        if (reasoning) {
          msg.reasoning = reasoning
          msg.steps.push({ kind: 'thought', text: reasoning, expandable: false })
        }
        // 历史会话的工具调用与引用都来自 chat_tool_calls；按 [n] 去重，与实时流一致
        const seen = new Set<number>()
        for (const tc of r.tool_calls ?? []) {
          const callCitations: ChatCitation[] = []
          for (const raw of tc.citations_json ?? []) {
            const item = normalizeCitation(raw as Partial<ChatCitation>)
            if (!item) continue
            callCitations.push(item)
            if (seen.has(item.index)) continue
            seen.add(item.index)
            msg.citations.push(item)
          }
          msg.toolCalls.push({
            callId: tc.call_id,
            name: tc.tool_name,
            input: (tc.input_json as Record<string, unknown>) ?? {},
            state: 'done',
            citations: callCitations.sort((a, b) => a.index - b.index),
            preview: (tc.preview || tc.result_text || '').trim(),
            result: (tc.result_text || tc.preview || '').trim(),
            status: tc.status ?? 'done',
            decision: tc.decision ?? '',
          })
          msg.steps.push({
            kind: 'tool',
            key: tc.call_id || tc.tool_name,
            name: tc.tool_name,
            parent: tc.parent_call_id || '',
          })
        }
        msg.citations.sort((a, b) => a.index - b.index)
        if (r.turn_usage) {
          msg.turnUsage = {
            input_tokens: r.turn_usage.input_tokens,
            output_tokens: r.turn_usage.output_tokens,
            total_tokens: r.turn_usage.total_tokens,
            last_input_tokens: r.turn_usage.last_input_tokens ?? 0,
            input_token_details: r.turn_usage.input_token_details ?? {},
            output_token_details: r.turn_usage.output_token_details ?? {},
            model_calls: r.turn_usage.model_calls,
          }
        }
      }
      return msg
    })
  // 恢复 pending 审批卡：按 message_id 挂回同一条气泡（一轮只有一条 assistant 行）
  for (const it of pendingInterrupts) {
    if (it.status !== 'pending') continue
    const bubble = messages.value.find((m) => m.serverId !== null && m.serverId === it.message_id)
    if (bubble) {
      bubble.interrupt = it
      bubble.steps.push({ kind: 'approval' })
    }
  }
  sessionId.value = id
  modelLabel.value = meta?.platform
    ? `${meta.platform} / ${meta.model}${meta.thinking ? ' · 深度' : ''}`
    : '历史会话'
  startedAt.value = 0
}

/** 开启新对话：断开旧流并清空本地状态（后端会话仍在，可从历史列表恢复） */
function reset() {
  stop()
  messages.value = []
  sessionId.value = null
  modelLabel.value = ''
  agentKey.value = ''
  promptVersion.value = null
  startedAt.value = 0
}

export function useChat() {
  return {
    messages,
    busy,
    sessionId,
    modelLabel,
    agentKey,
    promptVersion,
    startedAt,
    hasConversation,
    send,
    resume,
    stop,
    reset,
    loadSession,
  }
}
