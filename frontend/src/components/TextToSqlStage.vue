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
  listJudgeAlerts,
  listTables,
  refreshProfile,
  type JudgeAlertRecord,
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

/** 判官失败告警：字段类别没判成时必须让管理员看见，不能静默降级 */
const judgeAlerts = ref<JudgeAlertRecord[]>([])
const judgeAlertsError = ref('')

const selectedBrief = computed(() => tables.value.find((t) => t.table === selected.value) || null)

/** 拉取判官告警（仅管理员）；失败不阻塞主流程 */
async function loadJudgeAlerts(): Promise<void> {
  if (!isAdmin.value) return
  judgeAlertsError.value = ''
  try {
    judgeAlerts.value = await listJudgeAlerts(20)
  } catch (e) {
    judgeAlertsError.value = e instanceof Error ? e.message : '加载判官告警失败'
  }
}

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

/** 整库重建：扫库 → 判字段类别 → 按结构指纹判断变动 → 落库 → 增量同步两级 Milvus */
async function doRefresh(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  refreshNotice.value = ''
  try {
    const result = await refreshProfile()
    const summary = `共 ${result.table_count} 张表：新增 ${result.created} / 变动 ${result.updated} / 未变 ${result.unchanged}`
    const alerts = result.judge_alerts ?? []
    const judgeNote = result.judge
      ? `；字段判定：判定 ${result.judge.tables_judged ?? 0} 张 / 缓存命中 ${result.judge.tables_cached ?? 0} 张 / 未判成 ${result.judge.tables_failed ?? 0} 张，unknown 字段 ${result.judge.columns_unknown ?? 0} 个`
      : ''

    if (alerts.length) {
      // 判官失败优先报：字段保持 unknown，管理员必须去修配置或提示词
      noticeOk.value = false
      const first = alerts[0]
      const formatCount = alerts.filter((a) => a.error_type === 'format').length
      refreshNotice.value =
        `${summary}${judgeNote}；字段判定有 ${alerts.length} 条告警` +
        `（格式错误 ${formatCount} 条${formatCount ? '，需检查提示词或解析代码' : ''}），` +
        `首条：${first.table} / ${first.role} / ${first.error_type}：${first.message}`
    } else if (result.vector_error) {
      // 画像已更新，但向量库这一步失败：必须让人看见，否则检索会缺表
      noticeOk.value = false
      refreshNotice.value = `${summary}${judgeNote}；但向量同步失败：${result.vector_error}`
    } else if (
      result.vector.documents ||
      result.vector.column?.documents ||
      result.vector.removed_tables
    ) {
      // removed_tables 不能省：只删表不写文档时 documents 为 0，不加会误报「结构无变化」
      noticeOk.value = true
      refreshNotice.value = `${summary}${judgeNote}；已同步 ${result.vector.tables} 张表 / ${result.vector.documents} 条表文档 + ${result.vector.column?.documents ?? 0} 条字段文档到 ${result.vector.collection}`
    } else {
      noticeOk.value = true
      refreshNotice.value = `${summary}${judgeNote}；结构无变化，向量库无需更新`
    }

    selected.value = ''
    markdown.value = ''
    await loadTables()
    await loadJudgeAlerts()
  } catch (e) {
    noticeOk.value = false
    refreshNotice.value = e instanceof Error ? `重建失败：${e.message}` : '重建失败'
  } finally {
    refreshing.value = false
  }
}

onMounted(() => {
  void loadTables()
  void loadJudgeAlerts()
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
      <!-- 判官告警：字段类别没判成时必须留痕，管理员据此改配置 / 提示词 / 解析代码 -->
      <div
        v-if="isAdmin && (judgeAlerts.length || judgeAlertsError)"
        class="mx-auto mt-2 max-w-[1120px] rounded-lg border border-red-200 bg-red-50/60 px-3 py-2"
      >
        <p class="text-[11.5px] font-medium text-red-600">
          字段类别判官告警（{{ judgeAlerts.length }} 条）
        </p>
        <p v-if="judgeAlertsError" class="mt-1 text-[11px] text-red-500">{{ judgeAlertsError }}</p>
        <ul v-else class="mt-1 max-h-[132px] space-y-1 overflow-y-auto scroll-thin">
          <li v-for="alert in judgeAlerts" :key="alert.id" class="text-[11px] leading-relaxed text-[#7a3b3b]">
            <span class="font-medium">{{ alert.table }}</span>
            · {{ alert.role }} / {{ alert.model || '未配置' }} ·
            <span :class="alert.error_type === 'format' ? 'font-semibold text-red-600' : ''">
              {{ alert.error_type === 'format' ? '格式错误（需改提示词或解析代码）' : '模型不可用' }}
            </span>
            · {{ alert.message }}
            <span v-if="alert.raw_response" class="block truncate text-[10.5px] text-[#9a6b6b]">
              原始回复：{{ alert.raw_response }}
            </span>
          </li>
        </ul>
      </div>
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
