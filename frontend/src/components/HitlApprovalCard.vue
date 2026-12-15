<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ChatInterruptAction, ChatInterruptEvent, HitlDecision } from '../api/chat'
import { listTools, type ToolDto } from '../api/settings'

const props = defineProps<{
  interrupt: ChatInterruptEvent
  /** 已处理的审批结果（由气泡头部回填）；非空时卡片只读 */
  decision?: '' | 'approve' | 'edit' | 'reject'
  busy?: boolean
  /** 嵌在分析时间线里时去掉外边距与投影，避免卡片像独立浮层 */
  embedded?: boolean
}>()

const emit = defineEmits<{
  (e: 'decide', decisions: HitlDecision[]): void
}>()

const tools = ref<ToolDto[]>([])
onMounted(async () => {
  try {
    tools.value = await listTools()
  } catch {
    tools.value = []
  }
})

const toolLabel = (name: string): string => {
  const hit = tools.value.find((t) => t.name === name)
  return hit?.label?.trim() || name
}

/* 倒计时：expires_at 是后端带 Z 的 UTC ISO 字符串 */
const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null
onMounted(() => {
  timer = setInterval(() => {
    now.value = Date.now()
  }, 1000)
})
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})

const remainingSec = computed(() => {
  const t = Date.parse(props.interrupt.expires_at)
  if (Number.isNaN(t)) return null
  return Math.max(0, Math.floor((t - now.value) / 1000))
})
const expired = computed(() => remainingSec.value === 0)
const countdownText = computed(() => {
  if (remainingSec.value === null) return ''
  const s = remainingSec.value
  const mm = Math.floor(s / 60)
  const ss = s % 60
  return `${mm}:${String(ss).padStart(2, '0')}`
})

const actions = computed<ChatInterruptAction[]>(() => props.interrupt.action_requests ?? [])
const decisions = ref<Array<HitlDecision | null>>([])
const editingIdx = ref<number | null>(null)
const editText = ref('')
const editError = ref('')
const expanded = ref<Record<number, boolean>>({})

watch(
  () => props.interrupt.interrupt_id,
  () => {
    decisions.value = actions.value.map(() => null)
    editingIdx.value = null
    editText.value = ''
    editError.value = ''
    expanded.value = {}
  },
  { immediate: true },
)

const readOnly = computed(
  () => Boolean(props.decision) || props.busy === true || expired.value || props.interrupt.status !== 'pending',
)
const allDecided = computed(
  () => actions.value.length > 0 && decisions.value.every((d) => d !== null),
)
const anyChosen = computed(() => decisions.value.some((d) => d !== null))

const KEY_ORDER = ['question', 'context', 'deliverable', 'goal', 'background']
const ARG_LABELS: Record<string, string> = {
  question: '问题',
  context: '上下文',
  deliverable: '交付物',
  goal: '目标',
  background: '背景',
}

interface ArgEntry {
  key: string
  label: string
  value: string
  raw: boolean
}

function formatArgValue(v: unknown): { value: string; raw: boolean } {
  if (typeof v === 'string') return { value: v, raw: false }
  if (v === null || v === undefined) return { value: '—', raw: false }
  if (typeof v === 'object') return { value: JSON.stringify(v, null, 2), raw: true }
  return { value: String(v), raw: false }
}

function argEntries(action: ChatInterruptAction): ArgEntry[] {
  const args = action.args ?? {}
  const allKeys = Object.keys(args)
  if (!allKeys.length) return []
  const preferred = KEY_ORDER.filter((k) => k in args)
  const keys = preferred.length ? preferred : allKeys
  return keys.map((key) => ({
    key,
    label: ARG_LABELS[key] ?? key,
    ...formatArgValue(args[key]),
  }))
}

function showArgsToggle(action: ChatInterruptAction): boolean {
  return Object.keys(action.args ?? {}).length > 0
}

function rawArgs(action: ChatInterruptAction): string {
  return JSON.stringify(action.args ?? {}, null, 2)
}

function toggleExpand(index: number) {
  expanded.value[index] = !expanded.value[index]
}

function submitAll(list: HitlDecision[]) {
  if (readOnly.value) return
  emit('decide', list)
}

function maybeSubmit() {
  if (allDecided.value) {
    submitAll(decisions.value as HitlDecision[])
  }
}

function choose(index: number, decision: HitlDecision) {
  if (readOnly.value) return
  const next = [...decisions.value]
  next[index] = decision
  decisions.value = next
  editingIdx.value = null
  editError.value = ''
  maybeSubmit()
}

function startEdit(index: number) {
  if (readOnly.value) return
  editingIdx.value = index
  editText.value = JSON.stringify(actions.value[index].args ?? {}, null, 2)
  editError.value = ''
}

function confirmEdit(index: number) {
  let parsed: unknown
  try {
    parsed = JSON.parse(editText.value)
  } catch {
    editError.value = '参数必须是合法 JSON'
    return
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    editError.value = '参数必须是 JSON 对象'
    return
  }
  choose(index, {
    type: 'edit',
    edited_action: {
      name: actions.value[index].name,
      args: parsed as Record<string, unknown>,
    },
  })
}

function approveAll() {
  submitAll(actions.value.map(() => ({ type: 'approve' })))
}

const decisionLabel = computed(() => {
  if (props.decision === 'approve') return '已批准'
  if (props.decision === 'edit') return '已修改参数并批准'
  if (props.decision === 'reject') return '已拒绝'
  return ''
})
</script>

<template>
  <div
    class="overflow-hidden bg-white text-[13px]"
    :class="
      embedded
        ? 'rounded-xl border border-amber-200/80'
        : 'my-2.5 rounded-2xl border border-stone-200/90 shadow-[0_1px_2px_rgba(28,25,23,0.04),0_8px_24px_-16px_rgba(28,25,23,0.18)]'
    "
  >
    <!-- 头部 -->
    <div class="flex items-center justify-between gap-3 border-b border-stone-100 px-4 py-3">
      <div class="flex min-w-0 items-center gap-2.5">
        <span class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-amber-500/10 text-amber-600">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 9v4" />
            <path d="M12 17h.01" />
            <path d="M10.3 3.9 2.4 17.5A1.8 1.8 0 0 0 4 20h16a1.8 1.8 0 0 0 1.6-2.5L13.7 3.9a2 2 0 0 0-3.4 0Z" />
          </svg>
        </span>
        <div class="min-w-0">
          <div class="flex items-center gap-2">
            <span class="font-semibold leading-none text-stone-900">需要确认</span>
            <span class="rounded-full bg-stone-100 px-2 py-0.5 text-[11px] leading-none text-stone-600">
              {{ actions.length }} 个操作
            </span>
          </div>
          <p class="mt-1 text-[11.5px] leading-none text-stone-400">执行前请核对下方工具与参数</p>
        </div>
      </div>

      <div class="flex shrink-0 items-center gap-1.5 text-[11.5px]">
        <span
          v-if="readOnly && decisionLabel"
          class="inline-flex items-center gap-1 rounded-full px-2.5 py-1 font-medium leading-none"
          :class="
            decision === 'reject'
              ? 'bg-red-500/10 text-red-600'
              : 'bg-emerald-500/10 text-emerald-700'
          "
        >
          <svg v-if="decision === 'reject'" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round">
            <path d="M18 6 6 18M6 6l12 12" />
          </svg>
          <svg v-else width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="m5 12 4.5 4.5L19 7" />
          </svg>
          {{ decisionLabel }}
        </span>
        <span
          v-else-if="expired"
          class="inline-flex items-center gap-1 rounded-full bg-red-500/10 px-2.5 py-1 font-medium leading-none text-red-600"
        >
          已过期
        </span>
        <span
          v-else-if="countdownText"
          class="inline-flex items-center gap-1 rounded-full bg-stone-100 px-2.5 py-1 leading-none text-stone-600 tabular-nums"
        >
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 7v5l3 2" />
          </svg>
          剩余 {{ countdownText }}
        </span>
      </div>
    </div>

    <!-- 操作列表 -->
    <div class="space-y-2.5 px-4 py-3">
      <div
        v-for="(action, idx) in actions"
        :key="`${action.call_id}-${idx}`"
        class="rounded-xl border bg-stone-50/70 px-3 py-3 transition-colors"
        :class="decisions[idx] ? 'border-stone-300 bg-stone-50' : 'border-stone-200/80'"
      >
        <div class="flex items-start justify-between gap-3">
          <div class="flex min-w-0 items-start gap-2.5">
            <span class="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-md border border-stone-200 bg-white text-stone-500">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76Z" />
              </svg>
            </span>
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
                <span class="font-medium leading-tight text-stone-900">{{ toolLabel(action.name) }}</span>
                <span class="text-[11px] text-stone-400">{{ action.name }}</span>
              </div>
              <p v-if="action.description" class="mt-0.5 line-clamp-2 text-[12px] leading-snug text-stone-500" :title="action.description">
                {{ action.description }}
              </p>
            </div>
          </div>
          <button
            v-if="showArgsToggle(action)"
            type="button"
            class="shrink-0 rounded-md px-1.5 py-0.5 text-[11.5px] text-stone-400 transition hover:bg-stone-100 hover:text-stone-600"
            @click="toggleExpand(idx)"
          >
            {{ expanded[idx] ? '收起参数' : '展开全部参数' }}
          </button>
        </div>

        <!-- 参数键值 -->
        <pre
          v-if="expanded[idx]"
          class="mt-2.5 max-h-48 overflow-auto scroll-thin rounded-lg border border-stone-200/70 bg-white px-3 py-2.5 font-mono text-[11.5px] leading-[1.55] text-stone-600 whitespace-pre-wrap break-all"
        >{{ rawArgs(action) }}</pre>
        <dl
          v-else-if="argEntries(action).length"
          class="mt-2.5 space-y-1.5 rounded-lg border border-stone-200/70 bg-white px-3 py-2.5"
        >
          <div
            v-for="entry in argEntries(action)"
            :key="entry.key"
            class="grid grid-cols-[56px_minmax(0,1fr)] items-start gap-x-2 text-[12.5px] leading-[1.6]"
          >
            <dt class="truncate text-[11.5px] leading-[1.75] text-stone-400" :title="entry.key">{{ entry.label }}</dt>
            <dd
              class="min-w-0 whitespace-pre-wrap break-words text-stone-700"
              :class="entry.raw ? 'max-h-48 overflow-auto scroll-thin rounded-md bg-stone-50 px-2 py-1.5 font-mono text-[11.5px] leading-[1.55] text-stone-600' : ''"
            >{{ entry.value }}</dd>
          </div>
        </dl>

        <!-- 操作按钮 -->
        <div v-if="!readOnly && editingIdx !== idx" class="mt-3 flex flex-wrap items-center gap-1.5">
          <template v-if="action.allowed_decisions.includes('approve')">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg bg-stone-900 px-3 py-1.5 text-[12.5px] font-medium leading-none text-white transition hover:bg-black disabled:opacity-40"
              :disabled="readOnly"
              @click="choose(idx, { type: 'approve' })"
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                <path d="m5 12 4.5 4.5L19 7" />
              </svg>
              批准
            </button>
          </template>
          <template v-if="action.allowed_decisions.includes('edit')">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-stone-200 bg-white px-3 py-1.5 text-[12.5px] leading-none text-stone-700 transition hover:border-stone-300 hover:bg-stone-50 disabled:opacity-40"
              :disabled="readOnly"
              @click="startEdit(idx)"
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 20h9" />
                <path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z" />
              </svg>
              修改
            </button>
          </template>
          <template v-if="action.allowed_decisions.includes('reject')">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-transparent px-3 py-1.5 text-[12.5px] leading-none text-red-600 transition hover:border-red-200 hover:bg-red-500/10 disabled:opacity-40"
              :disabled="readOnly"
              @click="choose(idx, { type: 'reject' })"
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round">
                <path d="M18 6 6 18M6 6l12 12" />
              </svg>
              拒绝
            </button>
          </template>
          <span v-if="decisions[idx]" class="ml-auto text-[11.5px] text-stone-500">
            已选择：{{ decisions[idx]?.type === 'approve' ? '批准' : decisions[idx]?.type === 'reject' ? '拒绝' : '修改' }}
          </span>
        </div>

        <!-- 参数编辑 -->
        <div v-if="!readOnly && editingIdx === idx" class="mt-3">
          <textarea
            v-model="editText"
            rows="6"
            class="w-full rounded-lg border border-stone-200 bg-white px-3 py-2 font-mono text-[11.5px] leading-[1.55] text-stone-700 outline-none transition focus:border-stone-400 focus:ring-2 focus:ring-stone-200/60"
            spellcheck="false"
          ></textarea>
          <p v-if="editError" class="mt-1.5 text-[11.5px] text-red-600">{{ editError }}</p>
          <div class="mt-2 flex items-center gap-1.5">
            <button
              type="button"
              class="rounded-lg bg-stone-900 px-3 py-1.5 text-[12.5px] font-medium leading-none text-white transition hover:bg-black"
              @click="confirmEdit(idx)"
            >
              提交修改
            </button>
            <button
              type="button"
              class="rounded-lg border border-stone-200 bg-white px-3 py-1.5 text-[12.5px] leading-none text-stone-600 transition hover:bg-stone-50"
              @click="editingIdx = null"
            >
              取消
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 底部 -->
    <div v-if="readOnly && decisionLabel" class="border-t border-stone-100 px-4 py-2.5 text-[12px] text-stone-500">
      {{ decisionLabel }}
    </div>
    <div v-else-if="!readOnly" class="flex items-center justify-between gap-2 border-t border-stone-100 bg-stone-50/60 px-4 py-2.5">
      <span class="text-[11.5px] text-stone-400">
        <template v-if="actions.length > 1 && anyChosen">逐个选择全部操作后自动提交</template>
        <template v-else-if="actions.length > 1">逐个确认，或一次性全部批准</template>
        <template v-else>确认后将立即继续执行</template>
      </span>
      <button
        v-if="actions.length > 1"
        type="button"
        class="inline-flex items-center gap-1 rounded-lg border border-stone-300 bg-white px-3 py-1.5 text-[12px] font-medium leading-none text-stone-700 transition hover:border-stone-400 hover:bg-stone-50 disabled:opacity-40"
        :disabled="readOnly"
        @click="approveAll"
      >
        全部批准
      </button>
    </div>
  </div>
</template>
