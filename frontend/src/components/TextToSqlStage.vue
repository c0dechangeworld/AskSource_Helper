<script setup lang="ts">
/**
 * TextToSQL 管理页：展示目标库的 Table Profile 画像
 *
 * 左侧是表清单（GET /texttosql/tables），右侧是选中表的完整画像
 * （GET /texttosql/tables/{table}），并提供 Markdown 文档预览与整库重建（管理员）。
 * 视觉沿用首页：米色卡片 + #2b2a22 文字 + 棕绿色阶。
 */

import { computed, onMounted, ref } from 'vue'
import {
  getTableMarkdown,
  listTables,
  refreshProfile,
  type TableBrief,
} from '../api/texttosql'
import ChatMarkdown from './ChatMarkdown.vue'
import { useAuth } from '../stores/auth'
import { useUi } from '../stores/ui'

const { goHome } = useUi()
const { isAdmin } = useAuth()

const tables = ref<TableBrief[]>([])
const listLoading = ref(false)
const listError = ref('')

const selected = ref<string>('')
/** 选中表的 Markdown 文档：详情区直接渲染它 */
const markdown = ref('')
const markdownLoading = ref(false)
const markdownError = ref('')

const refreshing = ref(false)
const refreshNotice = ref('')
/** 提示是成功还是失败：决定提示文字的深浅色 */
const noticeOk = ref(true)

const selectedBrief = computed(() => tables.value.find((t) => t.table === selected.value) || null)

async function loadTables(): Promise<void> {
  listLoading.value = true
  listError.value = ''
  try {
    tables.value = await listTables()
    if (!selected.value && tables.value.length) {
      void selectTable(tables.value[0].table)
    }
  } catch (e) {
    listError.value = e instanceof Error ? e.message : '加载表清单失败'
  } finally {
    listLoading.value = false
  }
}

/** 选中即拉该表的 Markdown 文档；过期响应不覆盖当前选中 */
async function selectTable(table: string): Promise<void> {
  if (selected.value === table && markdown.value) return
  selected.value = table
  markdown.value = ''
  markdownError.value = ''
  markdownLoading.value = true
  try {
    const text = await getTableMarkdown(table)
    if (selected.value !== table) return
    markdown.value = text
  } catch (e) {
    if (selected.value !== table) return
    markdownError.value = e instanceof Error ? e.message : '加载表文档失败'
  } finally {
    if (selected.value === table) markdownLoading.value = false
  }
}

/** 整库重建：扫库 → 按结构指纹判断变动 → 落库 → 只把变动表增量同步进 Milvus */
async function doRefresh(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  refreshNotice.value = ''
  try {
    const result = await refreshProfile()
    const summary = `共 ${result.table_count} 张表：新增 ${result.created} / 变动 ${result.updated} / 未变 ${result.unchanged}`

    if (result.vector_error) {
      // 画像已更新，但向量库这一步失败：必须让人看见，否则检索会缺表
      noticeOk.value = false
      refreshNotice.value = `${summary}；但向量同步失败：${result.vector_error}`
    } else if (
      result.vector.documents ||
      result.vector.column?.documents ||
      result.vector.removed_tables
    ) {
      // removed_tables 不能省：只删表不写文档时 documents 为 0，不加会误报「结构无变化」
      noticeOk.value = true
      refreshNotice.value = `${summary}；已同步 ${result.vector.tables} 张表 / ${result.vector.documents} 条表文档 + ${result.vector.column?.documents ?? 0} 条字段文档到 ${result.vector.collection}`
    } else {
      noticeOk.value = true
      refreshNotice.value = `${summary}；结构无变化，向量库无需更新`
    }

    selected.value = ''
    markdown.value = ''
    await loadTables()
  } catch (e) {
    noticeOk.value = false
    refreshNotice.value = e instanceof Error ? `重建失败：${e.message}` : '重建失败'
  } finally {
    refreshing.value = false
  }
}

onMounted(() => {
  void loadTables()
})
</script>

<template>
  <section class="relative h-full flex flex-col bg-white overflow-hidden">
    <!-- 顶栏：标题 + 返回 + 管理员操作 -->
    <header class="shrink-0 border-b border-[#EDE7D2] px-6 py-4">
      <div class="mx-auto flex max-w-[1120px] items-center gap-3">
        <button
          type="button"
          class="h-8 w-8 grid place-items-center rounded-lg text-[#7a7561] transition hover:bg-[#F5F1E3] hover:text-[#2b2a22]"
          title="返回首页"
          @click="goHome"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M19 12H5M12 19l-7-7 7-7" />
          </svg>
        </button>
        <div class="min-w-0">
          <h1 class="text-[16px] font-semibold tracking-tight text-[#2b2a22]">TextToSQL 管理</h1>
          <p class="mt-0.5 text-[11.5px] text-[#8a8872]">
            目标库表画像 · 字段 / 枚举 / 关联 / 脱敏样例
          </p>
        </div>
        <div class="ml-auto flex items-center gap-2">
          <button
            v-if="isAdmin"
            type="button"
            class="h-8 rounded-lg bg-[#333228] px-3 text-[12px] font-medium text-[#F7F3E4] transition hover:bg-[#4a4838] disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="refreshing"
            title="扫描目标库：按字段变动增量更新描述，并把变动表同步进向量库"
            @click="doRefresh"
          >
            {{ refreshing ? '重建同步中…' : '重建并同步' }}
          </button>
        </div>
      </div>
      <p
        v-if="refreshNotice"
        class="mx-auto mt-2 max-w-[1120px] text-[11.5px]"
        :class="noticeOk ? 'text-[#4a7c4a]' : 'text-red-500'"
      >
        {{ refreshNotice }}
      </p>
    </header>

    <div class="flex min-h-0 flex-1">
      <!-- 左：表清单 -->
      <aside class="w-[248px] shrink-0 overflow-y-auto scroll-thin border-r border-[#EDE7D2] px-3 py-4">
        <p class="px-1 pb-2 text-[10.5px] font-semibold tracking-wide text-[#a4a190]">
          表清单
          <span v-if="tables.length" class="ml-1 font-normal">({{ tables.length }})</span>
        </p>
        <p v-if="listLoading" class="px-1 py-2 text-[11.5px] text-[#8a8872]">加载中…</p>
        <p v-else-if="listError" class="px-1 py-2 text-[11.5px] leading-relaxed text-red-500">{{ listError }}</p>
        <p v-else-if="!tables.length" class="px-1 py-2 text-[11.5px] leading-relaxed text-[#8a8872]">
          还没有表画像。点右上角「重建并同步」扫描目标库并写入向量库。
        </p>
        <ul v-else class="space-y-1">
          <li v-for="t in tables" :key="t.table">
            <button
              type="button"
              class="w-full rounded-lg px-2.5 py-2 text-left transition"
              :class="t.table === selected ? 'bg-[#F5F1E3] text-[#2b2a22]' : 'text-[#4b4938] hover:bg-[#F7F3E9]'"
              @click="selectTable(t.table)"
            >
              <span class="block truncate text-[12.5px] font-medium">{{ t.table }}</span>
              <span class="mt-0.5 block truncate text-[10.5px] text-[#8a8872]">
                {{ t.comment || '无注释' }} · {{ t.column_count }} 字段
              </span>
            </button>
          </li>
        </ul>
      </aside>

      <!-- 右：详情 -->
      <main class="min-w-0 flex-1 overflow-y-auto scroll-thin px-6 py-5">
        <div class="mx-auto max-w-[860px]">
          <div v-if="!selected" class="grid h-full place-items-center py-24 text-center">
            <p class="text-[12.5px] leading-relaxed text-[#8a8872]">
              {{ tables.length ? '从左侧选择一张表查看画像' : '还没有数据，点右上角「重建并同步」后即可查看' }}
            </p>
          </div>

          <template v-else>
            <!-- 表头 -->
            <div class="rounded-2xl border border-[#EDE7D2] bg-white p-5 shadow-[0_1px_3px_rgba(90,80,60,0.04)]">
              <h2 class="truncate text-[17px] font-semibold text-[#2b2a22]">{{ selected }}</h2>
              <p class="mt-1 text-[12px] leading-relaxed text-[#7a7561]">
                {{ selectedBrief?.comment || '无表注释' }}
              </p>
            </div>

            <p v-if="markdownLoading" class="mt-4 text-[12px] text-[#8a8872]">加载中…</p>
            <p v-else-if="markdownError" class="mt-4 text-[12px] leading-relaxed text-red-500">{{ markdownError }}</p>

            <!-- 详情：直接渲染 Markdown 文档 -->
            <div
              v-else
              class="mt-4 rounded-2xl border border-[#EDE7D2] bg-white px-6 py-5 shadow-[0_1px_3px_rgba(90,80,60,0.04)]"
            >
              <ChatMarkdown :content="markdown" :final="true" />
            </div>
          </template>
        </div>
      </main>
    </div>
  </section>
</template>
