/**
 * texttosql 接口封装：对接后端 /texttosql/*（Table Profile 画像）
 *
 * 读接口登录即可访问；POST /texttosql/refresh 与 POST /texttosql/vector-index 需要管理员。
 * 注意 markdown 两个接口返回 text/plain，不能走 JSON 解析通道。
 * 读接口一律只读库，不提供 refresh 参数；要重扫目标库只能调 /refresh。
 */

import { ApiError, ensureFreshToken, forceRefreshToken, getToken, request } from './auth'
import { NETWORK_ERROR_MESSAGE } from '../constants/messages'

/** 单表画像里的一个字段（与后端 schemas.ColumnProfile 对齐） */
export interface ColumnProfile {
  name: string
  data_type: string
  comment: string
  nullable: boolean
  default: string | null
  key: string
  extra: string
  is_primary: boolean
  is_foreign: boolean
  enum_values: Record<string, number>
  enum_hint: string
  sample_values: string[]
}

/** 关联线索：真实外键或推断出的隐式关联 */
export interface RelationProfile {
  column: string
  target_table: string
  target_column: string
  kind: 'foreign_key' | 'inferred'
  confidence: number
  evidence: string
}

export interface SampleRow {
  values: Record<string, string>
}

export interface TableProfile {
  table: string
  comment: string
  summary: string
  row_count: number
  time_range: string
  primary_key: string[]
  columns: ColumnProfile[]
  relations: RelationProfile[]
  samples: SampleRow[]
}

export interface DatabaseProfile {
  database: string
  generated_at: string
  table_count: number
  tables: TableProfile[]
}

/** GET /texttosql/tables 的轻量列表项（后端直接拼的 dict） */
export interface TableBrief {
  table: string
  comment: string
  row_count: number
  column_count: number
  relation_count: number
  time_range: string
}

/**
 * 带 Bearer 的 fetch：发送前按需续期，遇 401 刷新一次并重试。
 * 不用 auth.request 是因为这里要分别消费 JSON / 纯文本两种响应体。
 */
async function authedFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const doFetch = async (): Promise<Response> => {
    const token = getToken()
    try {
      return await fetch(path, {
        ...init,
        headers: {
          ...(init.headers || {}),
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
      })
    } catch {
      throw new ApiError(0, NETWORK_ERROR_MESSAGE)
    }
  }

  await ensureFreshToken()
  let res = await doFetch()
  if (res.status === 401 && getToken()) {
    if (await forceRefreshToken()) res = await doFetch()
  }
  return res
}

/** 携带 JWT 的 JSON 请求；与 settings.ts 的 llmRequest 同一套路 */
async function textToSqlRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  let res: Response
  try {
    res = await authedFetch(path, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...(options.headers || {}),
      },
    })
  } catch (e) {
    throw e instanceof ApiError ? e : new ApiError(0, NETWORK_ERROR_MESSAGE)
  }
  const text = await res.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = null
  }
  if (!res.ok) {
    const detail =
      data && typeof (data as { detail?: unknown }).detail === 'string'
        ? ((data as { detail: string }).detail)
        : `请求失败 (${res.status})`
    throw new ApiError(res.status, detail)
  }
  return data as T
}

/** 纯文本接口（Markdown）：同样带 Bearer，但不做 JSON 解析 */
async function textToSqlText(path: string): Promise<string> {
  const res = await authedFetch(path)
  const text = await res.text()
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`
    try {
      const data = JSON.parse(text) as { detail?: unknown }
      if (typeof data.detail === 'string') detail = data.detail
    } catch {
      // 后端非 JSON 错误体，保留默认文案
    }
    throw new ApiError(res.status, detail)
  }
  return text
}

/** 目标库表清单（轻量导航）；只读库，要重扫请用 refreshProfile */
export function listTables(): Promise<TableBrief[]> {
  return textToSqlRequest<TableBrief[]>('/texttosql/tables')
}

/** 单表完整画像 */
export function getTable(table: string): Promise<TableProfile> {
  return textToSqlRequest<TableProfile>(`/texttosql/tables/${encodeURIComponent(table)}`)
}

/** 单表 Markdown 文档原文 */
export function getTableMarkdown(table: string): Promise<string> {
  return textToSqlText(`/texttosql/tables/${encodeURIComponent(table)}/markdown`)
}

/** 整库画像（数据量大，页面只在导出/概览时拉） */
export function getProfile(): Promise<DatabaseProfile> {
  return textToSqlRequest<DatabaseProfile>('/texttosql/profile')
}

/** 整库 Markdown 文档原文 */
export function getMarkdown(): Promise<string> {
  return textToSqlText('/texttosql/markdown')
}

/** 单表字段级变化：重建时后端按结构指纹算出来的增删改 */
export interface ColumnDiff {
  added: string[]
  removed: string[]
  type_changed: string[]
  comment_changed: string[]
}

/** 变动表明细 */
export interface ChangedTable {
  table: string
  kind: 'created' | 'updated'
  /** 新建表没有列级明细，统一为空对象，便于前端无条件下标访问 */
  columns: ColumnDiff
}

/** Milvus 同步摘要；失败时为空对象，错误在 vector_error 里 */
export interface VectorSyncResult {
  collection?: string
  tables?: number
  documents?: number
  removed_tables?: number
  embedding?: string
  /** 字段级索引（texttosql_column_docs_v1）的同步摘要；表级失败不影响字段级 */
  column?: { collection?: string; tables?: number; documents?: number; removed_tables?: number }
}

/** 判官单次失败的告警：error_type=format 说明提示词/解析代码有问题，unavailable 说明模型不可用 */
export interface JudgeAlert {
  table: string
  role: 'primary' | 'backup' | string
  model: string
  error_type: 'format' | 'unavailable' | string
  message: string
  /** 模型原始回复片段：format 错误时管理员靠它定位提示词问题 */
  raw?: string
}

/** POST /texttosql/refresh：重建描述 + 按变动增量同步向量库（仅管理员） */
export interface RefreshResult {
  database: string
  generated_at: string
  table_count: number
  /** 本次新建 / 结构变动 / 结构未变（跳过重写）的条数 */
  created: number
  updated: number
  unchanged: number
  /** 有变动的表及其列级明细 */
  changed: ChangedTable[]
  /** 目标库里已不存在、本次清掉的表名 */
  removed: string[]
  vector: VectorSyncResult
  /** 向量同步失败时的错误摘要；空串表示成功 */
  vector_error: string
  /** 字段类别判官统计；configured=false 说明判官没配，字段全部保持 unknown */
  judge?: {
    configured?: boolean
    backup_configured?: boolean
    tables_judged?: number
    tables_cached?: number
    tables_failed?: number
    columns_judged?: number
    columns_unknown?: number
  }
  /** 判官失败告警：非空说明有字段没判成，需要管理员处理 */
  judge_alerts?: JudgeAlert[]
}

/** 增量重建描述并把变动表同步进 Milvus（仅管理员，普通用户 403） */
export function refreshProfile(): Promise<RefreshResult> {
  return request<RefreshResult>('/texttosql/refresh', { method: 'POST', withAuth: true })
}

/** POST /texttosql/vector-index：不扫库，把已有画像全量重灌向量库（仅管理员） */
export function rebuildVectorIndex(): Promise<{
  database: string
  table_count: number
  vector: VectorSyncResult
  /** 两级各自失败时的错误摘要；空串表示都成功 */
  vector_error?: string
}> {
  return request('/texttosql/vector-index', { method: 'POST', withAuth: true })
}

/** 判官失败告警（仅管理员）：字段类别没判成时在这里留痕 */
export interface JudgeAlertRecord extends JudgeAlert {
  id: number
  raw_response: string
  created_at: string
}

/** GET /texttosql/judge-alerts：最近的判官失败告警（仅管理员） */
export function listJudgeAlerts(limit = 50): Promise<JudgeAlertRecord[]> {
  return request<JudgeAlertRecord[]>(`/texttosql/judge-alerts?limit=${limit}`, {
    method: 'GET',
    withAuth: true,
  })
}

