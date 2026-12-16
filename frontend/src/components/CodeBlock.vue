<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { formatSql, sqlLines, type SqlTokenType } from '../utils/sqlFormat'
import { jsonLines, type JsonTokenType } from '../utils/jsonFormat'

const props = withDefaults(
  defineProps<{
    text: string
    language?: 'sql' | 'json' | 'text'
    title?: string
    maxHeight?: string
  }>(),
  { language: 'text', title: '', maxHeight: '320px' },
)

const copied = ref(false)
let timer: number | null = null

const sqlRows = computed(() => (props.language === 'sql' ? sqlLines(props.text) : []))
const jsonRows = computed(() => (props.language === 'json' ? jsonLines(props.text) : []))
const rows = computed(() => (props.language === 'sql' ? sqlRows.value : jsonRows.value))
const plainText = computed(() => {
  if (props.language === 'text') return (props.text || '').replace(/\r\n/g, '\n')
  if (props.language === 'sql') return formatSql(props.text)
  return props.text
})
const heading = computed(
  () => props.title || (props.language === 'sql' ? 'SQL' : props.language === 'json' ? 'JSON' : '内容'),
)

const SQL_CLASS: Record<SqlTokenType, string> = {
  kw: 'sql-kw',
  fn: 'sql-fn',
  str: 'sql-str',
  num: 'sql-num',
  comment: 'sql-comment',
  op: 'sql-op',
  ident: '',
  ws: '',
  other: '',
}
const JSON_CLASS: Record<JsonTokenType, string> = {
  key: 'json-key',
  str: 'json-str',
  num: 'json-num',
  bool: 'json-bool',
  op: 'json-op',
  ws: '',
  other: '',
}

function classOf(type: SqlTokenType | JsonTokenType): string {
  return (props.language === 'sql' ? SQL_CLASS : JSON_CLASS)[type as never] || ''
}

async function copyText() {
  try {
    await navigator.clipboard.writeText(plainText.value)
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
  <div class="overflow-hidden rounded-lg border border-stone-200 bg-stone-50">
    <div class="flex items-center justify-between border-b border-stone-200 bg-stone-100 px-2.5 py-1">
      <span class="text-[10.5px] font-medium uppercase tracking-wide text-stone-500">{{ heading }}</span>
      <button
        type="button"
        class="rounded px-1.5 py-0.5 text-[10.5px] text-stone-500 transition hover:bg-stone-200/70 hover:text-stone-800"
        @click="copyText"
      >
        {{ copied ? '已复制' : '复制' }}
      </button>
    </div>
    <div class="scroll-thin overflow-auto" :style="{ maxHeight }">
      <pre
        v-if="language === 'text'"
        class="whitespace-pre-wrap break-words px-3 py-2 font-mono text-[11.5px] leading-[1.65] text-stone-700"
      >{{ plainText }}</pre>
      <pre v-else class="w-max min-w-full py-1 font-mono text-[11.5px] leading-[1.6] text-stone-700"><div v-for="(line, index) in rows" :key="index" class="flex"><span class="sticky left-0 w-8 shrink-0 select-none bg-stone-100 pr-2 text-right text-[10.5px] leading-[1.6] text-stone-400">{{ index + 1 }}</span><span class="whitespace-pre pl-2 pr-3"><span v-for="(token, ti) in line" :key="ti" :class="classOf(token.type)">{{ token.text }}</span></span></div></pre>
    </div>
  </div>
</template>
