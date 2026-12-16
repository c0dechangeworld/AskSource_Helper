<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { MarkdownItVueStreaming } from 'markdown-it-vue3'
import 'markdown-it-vue3/dist/markdown-it-vue3.css'
import { downloadArtifact } from '../api/artifacts'
import { useTheme } from '../stores/theme'

const props = withDefaults(
  defineProps<{
    content: string
    final?: boolean
    /** 嵌在工具结果卡片里时用更紧凑的字号与间距 */
    compact?: boolean
    /** 工具结果里的 [n] 不需要变成可点击来源 chip */
    decorateCitations?: boolean
  }>(),
  { final: true, compact: false, decorateCitations: true },
)

/** 通知父组件打开右侧来源列表；参数 [n] 暂只用于未来按编号定位 */
const emit = defineEmits<{ (e: 'cite', index: number): void }>()

/** markdown-it-vue3 的 theme 默认 'auto' 会退回自带深色皮肤，必须显式跟随当前主题 */
const { effective: theme } = useTheme()

const root = ref<HTMLElement | null>(null)
let observer: MutationObserver | null = null
let decorating = false
let scheduled = false

function scheduleDecorate() {
  if (scheduled) return
  scheduled = true
  requestAnimationFrame(() => {
    scheduled = false
    decorate()
  })
}

function decorate() {
  const el = root.value
  if (!el || decorating) return
  decorating = true
  try {
    decorateTables(el)
    if (props.decorateCitations) decorateCitations(el)
  } finally {
    decorating = false
  }
}

function decorateTables(el: HTMLElement) {
  el.querySelectorAll('table').forEach((table) => {
    if (table.parentElement?.classList.contains('md-table-wrap')) return
    const wrap = document.createElement('div')
    wrap.className = 'md-table-wrap'
    table.parentNode?.insertBefore(wrap, table)
    wrap.appendChild(table)
  })
}

function decorateCitations(el: HTMLElement) {
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement
      if (!parent) return NodeFilter.FILTER_REJECT
      // 代码块、链接、已处理的徽标里不要再替换 [n]
      if (parent.closest('pre, code, a, .cite-chip')) return NodeFilter.FILTER_REJECT
      if (!/\[\d{1,3}\]/.test(node.nodeValue || '')) return NodeFilter.FILTER_REJECT
      return NodeFilter.FILTER_ACCEPT
    },
  })

  const targets: Text[] = []
  while (walker.nextNode()) targets.push(walker.currentNode as Text)

  for (const node of targets) {
    const text = node.nodeValue || ''
    const frag = document.createDocumentFragment()
    let last = 0
    for (const match of text.matchAll(/\[(\d{1,3})\]/g)) {
      const at = match.index ?? 0
      if (at > last) frag.appendChild(document.createTextNode(text.slice(last, at)))
      const btn = document.createElement('button')
      btn.type = 'button'
      btn.className = 'cite-chip'
      btn.dataset.cite = match[1]
      btn.textContent = match[1]
      btn.title = `查看来源 [${match[1]}]`
      frag.appendChild(btn)
      last = at + match[0].length
    }
    if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)))
    node.parentNode?.replaceChild(frag, node)
  }
}

function onClick(e: MouseEvent) {
  const target = e.target as HTMLElement

  // 产物链接走带 Bearer 的 Blob 下载；直接放行 <a> 会因为缺少鉴权头拿到 401
  const link = target.closest<HTMLAnchorElement>('a[href^="/artifacts/download"]')
  if (link) {
    e.preventDefault()
    const href = link.getAttribute('href')
    if (href) void downloadArtifact(href).catch((err) => console.error('[artifact] 下载失败', err))
    return
  }

  const chip = target.closest<HTMLElement>('[data-cite]')
  if (chip) {
    emit('cite', Number(chip.dataset.cite))
  }
}

onMounted(() => {
  observer = new MutationObserver(scheduleDecorate)
  if (root.value) {
    observer.observe(root.value, { childList: true, subtree: true, characterData: true })
  }
  scheduleDecorate()
})

watch(
  () => props.content,
  () => {
    void nextTick(scheduleDecorate)
  },
)

onBeforeUnmount(() => observer?.disconnect())
</script>

<template>
  <div ref="root" class="chat-markdown" :class="{ 'chat-markdown-compact': compact }" @click="onClick">
    <MarkdownItVueStreaming :content="content" :streaming="!final" :theme="theme" />
  </div>
</template>

<style scoped>
/* 颜色统一走 stone 色阶变量：深色主题在 style.css 里把色阶整体反转，
   这里不再写死浅色值，否则深色下标题/加粗/表格会糊在背景里 */
.chat-markdown {
  --md-fg: var(--c-stone-700);
  --md-strong: var(--c-stone-800);
  --md-muted: var(--c-stone-500);
  --md-line: var(--c-stone-200);
  --md-line-soft: var(--c-stone-100);
  --md-surface: var(--c-stone-100);

  font-size: 14px;
  line-height: 1.75;
  color: var(--md-fg);
  word-break: break-word;
}

/* markdown-it-vue3 自带 .markdown-body 底色（深色皮肤是纯黑），
   交还给外层容器，避免聊天气泡里出现一块色差 */
.chat-markdown :deep(.markdown-body) {
  background-color: transparent;
  color: inherit;
}

.chat-markdown :deep(p) {
  margin: 0.7em 0;
}
.chat-markdown :deep(h1),
.chat-markdown :deep(h2),
.chat-markdown :deep(h3),
.chat-markdown :deep(h4) {
  margin: 0.9em 0 0.4em;
  font-weight: 650;
  line-height: 1.35;
  color: var(--md-strong);
}
.chat-markdown :deep(h1) {
  font-size: 1.28em;
}
.chat-markdown :deep(h2) {
  font-size: 1.16em;
}
.chat-markdown :deep(h3) {
  font-size: 1.08em;
}
.chat-markdown :deep(ul),
.chat-markdown :deep(ol) {
  margin: 0.6em 0;
  padding-left: 1.5em;
}
.chat-markdown :deep(ul) {
  list-style: disc;
}
.chat-markdown :deep(ol) {
  list-style: decimal;
}
.chat-markdown :deep(li) {
  margin: 0.25em 0;
  padding-left: 0.15em;
}
.chat-markdown :deep(li::marker) {
  color: var(--md-muted);
}
.chat-markdown :deep(blockquote) {
  margin: 0.8em 0;
  padding: 0.1em 0 0.1em 0.9em;
  border-left: 3px solid var(--md-line);
  color: var(--md-muted);
}
.chat-markdown :deep(a) {
  color: var(--c-stone-600);
  text-decoration: underline;
  text-decoration-color: var(--c-stone-300);
  text-underline-offset: 3px;
}
.chat-markdown :deep(a:hover) {
  color: var(--md-strong);
  text-decoration-color: var(--c-stone-400);
}
.chat-markdown :deep(strong) {
  font-weight: 650;
  color: var(--md-strong);
}
.chat-markdown :deep(:first-child) {
  margin-top: 0;
}
.chat-markdown :deep(:last-child) {
  margin-bottom: 0;
}

/* 代码块高亮与复制按钮交给 markdown-it-vue3 自带样式，这里不再覆盖 */
.chat-markdown :deep(.cite-chip) {
  font-family: inherit;
}

.chat-markdown :deep(.cite-chip) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 17px;
  height: 17px;
  margin: 0 1px;
  padding: 0 4px;
  border: 1px solid var(--md-line);
  border-radius: 999px;
  background: var(--md-surface);
  color: var(--md-muted);
  font-size: 10.5px;
  line-height: 1;
  vertical-align: 1px;
  cursor: pointer;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
}
.chat-markdown :deep(.cite-chip:hover) {
  border-color: var(--c-stone-300);
  background: var(--md-line);
  color: var(--md-fg);
}

.chat-markdown :deep(.md-table-wrap) {
  margin: 0.8em 0;
  border: 1px solid var(--md-line);
  border-radius: 10px;
  overflow-x: auto;
}
.chat-markdown :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.chat-markdown :deep(th),
.chat-markdown :deep(td) {
  padding: 0.5em 0.7em;
  border-bottom: 1px solid var(--md-line-soft);
  text-align: left;
}
.chat-markdown :deep(th) {
  background: var(--md-surface);
  font-weight: 600;
  color: var(--c-stone-600);
}
.chat-markdown :deep(tr:nth-child(even) td) {
  background: var(--md-surface);
}

/* 工具结果卡片里的紧凑排版 */
.chat-markdown-compact {
  font-size: 12.5px;
  line-height: 1.65;
}
.chat-markdown-compact :deep(h1) { font-size: 1.18em; margin: 0.6em 0 0.3em; }
.chat-markdown-compact :deep(h2) { font-size: 1.1em; margin: 0.6em 0 0.3em; }
.chat-markdown-compact :deep(h3),
.chat-markdown-compact :deep(h4) { font-size: 1.02em; margin: 0.5em 0 0.25em; }
.chat-markdown-compact :deep(p) { margin: 0.45em 0; }
.chat-markdown-compact :deep(.md-table-wrap) { margin: 0.5em 0; }
.chat-markdown-compact :deep(th),
.chat-markdown-compact :deep(td) { padding: 0.35em 0.55em; }
</style>
