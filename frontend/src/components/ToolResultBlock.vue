<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import ChatMarkdown from './ChatMarkdown.vue'
import CodeBlock from './CodeBlock.vue'
import {
  isNullishCell,
  isNumericCell,
  parseSqlResult,
  sqlResultToTsv,
} from '../utils/sqlResult'

const props = defineProps<{
  text: string
  failed?: boolean
}>()

const copied = ref(false)
let timer: number | null = null

const parsedRows = computed(() => parseSqlResult(props.text))
const isEmptyQuery = computed(() => (props.text || '').trim() === '（查询成功，没有返回任何行）')
const jsonText = computed(() => {
  const raw = (props.text || '').trim()
  if (!/^[\[{]/.test(raw)) return ''
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return ''
  }
})
const isMarkdown = computed(() => {
  const text = props.text || ''
  return (
    /^#{1,4}\s/m.test(text) ||
    /\n#{1,4}\s/.test(text) ||
    /\n\|.+\|\s*\n\|[\s:|-]+\|/.test(text)
  )
})
const copyPayload = computed(() =>
  parsedRows.value ? sqlResultToTsv(parsedRows.value) : (props.text || '').trim(),
)

async function copyText() {
  try {
    await navigator.clipboard.writeText(copyPayload.value)
    copied.value = true
    if (timer !== null) window.clearTimeout(timer)
    timer = window.setTimeout(() => {
      copied.value = false
      timer = null
    }, 1500)
  } catch {
    copied.value = false
  }
}

onBeforeUnmount(() => {
  if (timer !== null) window.clearTimeout(timer)
})
</script>

<template>
  <div v-if="failed" class="tool-error-card overflow-hidden rounded-lg border">
    <div class="tool-error-head flex items-center justify-between border-b px-2.5 py-1">
      <span class="flex items-center gap-1.5 text-[10.5px] font-medium">
        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="9" />
          <path d="M12 8v5M12 16h.01" />
        </svg>
        执行失败
      </span>
      <button type="button" class="rounded px-1.5 py-0.5 text-[10.5px] opacity-70 transition hover:opacity-100" @click="copyText">
        {{ copied ? '已复制' : '复制' }}
      </button>
    </div>
    <pre class="tool-error-body scroll-thin max-h-[260px] overflow-auto whitespace-pre-wrap break-words px-3 py-2 font-mono text-[11.5px] leading-[1.65]">{{ text }}</pre>
  </div>

  <div v-else-if="parsedRows" class="overflow-hidden rounded-lg border border-stone-200 bg-stone-50">
    <div class="flex items-center justify-between gap-2 border-b border-stone-200 bg-stone-100 px-2.5 py-1">
      <span class="flex items-center gap-1.5 text-[10.5px] font-medium uppercase tracking-wide text-stone-500">
        结果
        <span class="rounded-full bg-stone-200/70 px-1.5 py-0.5 text-[10px] font-normal normal-case text-stone-600">{{ parsedRows.rows.length }} 行</span>
        <span class="rounded-full bg-stone-200/70 px-1.5 py-0.5 text-[10px] font-normal normal-case text-stone-600">{{ parsedRows.columns.length }} 列</span>
      </span>
      <button type="button" class="rounded px-1.5 py-0.5 text-[10.5px] text-stone-500 transition hover:bg-stone-200/70 hover:text-stone-800" title="复制为 TSV" @click="copyText">
        {{ copied ? '已复制' : '复制' }}
      </button>
    </div>
    <div class="scroll-thin max-h-[320px] overflow-auto">
      <table class="min-w-full border-collapse text-left font-mono text-[11.5px] leading-[1.6]">
        <thead class="sticky top-0 z-10 bg-stone-100">
          <tr>
            <th class="w-9 border-b border-stone-200 px-2 py-1.5 text-right text-[10.5px] font-normal text-stone-400">#</th>
            <th
              v-for="col in parsedRows.columns"
              :key="col"
              class="whitespace-nowrap border-b border-stone-200 px-2.5 py-1.5 font-medium text-stone-600"
            >{{ col }}</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(row, ri) in parsedRows.rows"
            :key="ri"
            class="odd:bg-white/50 hover:bg-stone-100/60"
          >
            <td class="w-9 px-2 py-1.5 text-right text-[10.5px] text-stone-400">{{ ri + 1 }}</td>
            <td
              v-for="(cell, ci) in row"
              :key="ci"
              class="max-w-[320px] truncate whitespace-nowrap border-t border-stone-100 px-2.5 py-1.5"
              :class="[
                isNumericCell(cell) ? 'text-right tabular-nums text-stone-700' : 'text-stone-600',
                isNullishCell(cell) ? 'italic text-stone-400' : '',
              ]"
              :title="cell"
            >{{ isNullishCell(cell) ? '—' : cell }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div
      v-if="parsedRows.notes.length"
      class="space-y-1 border-t border-stone-200 bg-amber-50/60 px-2.5 py-1.5 text-[11px] leading-[1.5] text-amber-700"
    >
      <div v-for="(note, ni) in parsedRows.notes" :key="ni">{{ note }}</div>
    </div>
  </div>

  <div v-else-if="isEmptyQuery" class="flex items-center gap-2 rounded-lg border border-stone-200 bg-stone-50 px-3 py-2 text-[11.5px] text-stone-500">
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" class="shrink-0 text-emerald-600">
      <circle cx="12" cy="12" r="9" />
      <path d="m8.4 12.3 2.4 2.4 4.8-5" />
    </svg>
    查询成功，没有返回任何行
  </div>

  <div v-else-if="jsonText">
    <CodeBlock :text="jsonText" language="json" title="结果" max-height="260px" />
  </div>

  <div v-else-if="isMarkdown" class="overflow-hidden rounded-lg border border-stone-200 bg-stone-50">
    <div class="flex items-center justify-between border-b border-stone-200 bg-stone-100 px-2.5 py-1">
      <span class="text-[10.5px] font-medium uppercase tracking-wide text-stone-500">结果</span>
      <button type="button" class="rounded px-1.5 py-0.5 text-[10.5px] text-stone-500 transition hover:bg-stone-200/70 hover:text-stone-800" @click="copyText">
        {{ copied ? '已复制' : '复制' }}
      </button>
    </div>
    <div class="scroll-thin max-h-[320px] overflow-auto px-3 py-2">
      <ChatMarkdown :content="text" :compact="true" :decorate-citations="false" />
    </div>
  </div>

  <CodeBlock v-else :text="text" language="text" title="结果" max-height="260px" />
</template>
