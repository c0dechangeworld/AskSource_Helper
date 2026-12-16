/** SQL 展示工具：轻量格式化与语法着色（不引入额外依赖，也不改原始 SQL 语义）。 */

export type SqlTokenType = 'kw' | 'fn' | 'str' | 'num' | 'comment' | 'op' | 'ident' | 'ws' | 'other'

export interface SqlToken {
  type: SqlTokenType
  text: string
}

const KEYWORDS = new Set(
  (
    'SELECT DISTINCT FROM WHERE JOIN INNER LEFT RIGHT OUTER FULL CROSS STRAIGHT_JOIN ON AND OR NOT IN IS NULL AS ' +
    'GROUP BY ORDER HAVING LIMIT OFFSET UNION ALL WITH RECURSIVE CASE WHEN THEN ELSE END ASC DESC LIKE BETWEEN ' +
    'EXISTS INSERT UPDATE DELETE SET VALUES INTO CREATE TABLE ALTER DROP TRUNCATE REPLACE OVER PARTITION ROWS ' +
    'RANGE PRECEDING FOLLOWING CURRENT ROW NULLS FIRST LAST TRUE FALSE'
  ).split(' '),
)

const JOIN_MODIFIERS = new Set(['LEFT', 'RIGHT', 'INNER', 'OUTER', 'FULL', 'CROSS'])
const JOIN_WORDS = new Set(['JOIN', 'STRAIGHT_JOIN'])
const BREAK_CLAUSES = new Set(['SELECT', 'FROM', 'WHERE', 'HAVING', 'LIMIT', 'UNION'])

// 顺序：注释、字符串、数字、英文词、中文词、行内空白、运算符/标点、兜底单字符
const TOKEN_RE =
  /(--[^\n]*|\/\*[\s\S]*?\*\/)|('(?:''|\\.|[^'])*'|"(?:""|\\.|[^"])*"|`(?:``|[^`])*`)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_$]*)|([\u4e00-\u9fff]+)|([ \t]+)|([(),.;=<>!+\-*/%|]+)|([\s\S])/g

function scanRaw(text: string): SqlToken[] {
  const tokens: SqlToken[] = []
  TOKEN_RE.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = TOKEN_RE.exec(text)) !== null) {
    const textPart = match[0]
    if (match[1]) tokens.push({ type: 'comment', text: textPart })
    else if (match[2]) tokens.push({ type: 'str', text: textPart })
    else if (match[3]) tokens.push({ type: 'num', text: textPart })
    else if (match[4]) tokens.push({ type: 'ident', text: textPart })
    else if (match[5]) tokens.push({ type: 'ident', text: textPart })
    else if (match[6]) tokens.push({ type: 'ws', text: textPart })
    else if (match[7]) tokens.push({ type: 'op', text: textPart })
    else tokens.push({ type: 'other', text: textPart })
  }
  return tokens
}

function nextNonWs(tokens: SqlToken[], index: number): SqlToken | null {
  for (let i = index + 1; i < tokens.length; i++) {
    if (tokens[i].type !== 'ws') return tokens[i]
  }
  return null
}

/** 把一行 SQL 切成带类型的 token（保留空白，便于原样渲染缩进）。 */
export function tokenizeSqlLine(line: string): SqlToken[] {
  const raw = scanRaw(line)
  return raw.map((token, index) => {
    if (token.type !== 'ident') return token
    const upper = token.text.toUpperCase()
    if (KEYWORDS.has(upper)) return { ...token, type: 'kw' }
    const next = nextNonWs(raw, index)
    if (next && next.text === '(') return { ...token, type: 'fn' }
    return token
  })
}

function formatSingleLine(sql: string): string {
  const raw = scanRaw(sql)
  const tokens = raw.filter((token) => token.type !== 'ws')
  const lines: string[] = []
  let current = ''
  let prev: SqlToken | null = null
  let depth = 0

  const flush = (indent = '') => {
    const text = current.replace(/\s+$/, '')
    if (text.trim()) lines.push(text)
    current = indent
    prev = null
  }

  const upperAt = (index: number): string =>
    tokens[index]?.type === 'kw' || tokens[index]?.type === 'ident'
      ? tokens[index].text.toUpperCase()
      : ''

  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i]
    const upper = upperAt(i)
    const nextUpper = upperAt(i + 1)
    const prevUpper = prev && prev.type !== 'ws' ? prev.text.toUpperCase() : ''

    if (token.text === '(') depth += 1
    if (token.text === ')') depth = Math.max(0, depth - 1)

    let indent = ''
    let shouldBreak = false
    if (i > 0 && depth === 0) {
      if (BREAK_CLAUSES.has(upper)) shouldBreak = true
      else if ((upper === 'GROUP' || upper === 'ORDER') && nextUpper === 'BY') shouldBreak = true
      else if (JOIN_MODIFIERS.has(upper) && (nextUpper === 'JOIN' || nextUpper === 'OUTER')) shouldBreak = true
      else if (JOIN_WORDS.has(upper) && !JOIN_MODIFIERS.has(prevUpper) && prevUpper !== 'OUTER') shouldBreak = true
      else if (upper === 'ON') {
        shouldBreak = true
        indent = '  '
      } else if (upper === 'AND' || upper === 'OR') {
        shouldBreak = true
        indent = '  '
      }
    }
    if (shouldBreak && current.trim()) flush(indent)

    const text = token.text
    let space = false
    if (prev) {
      const p = prev.text
      const c = text
      if (c === ',' || c === ')' || c === ';' || c === '.') space = false
      else if (p === '(' || p === '.') space = false
      else if (c === '(') space = prev.type === 'kw'
      else if (prev.type === 'op' || token.type === 'op') {
        if (p === '(' || p === '.') space = false
        else if (c === '-' && (prev.type === 'kw' || prev.type === 'op')) space = false
        else space = true
      } else space = true
    }
    current += (space ? ' ' : '') + text
    prev = token
  }
  if (current.trim()) lines.push(current.replace(/\s+$/, ''))
  return lines.join('\n')
}

/** 格式化 SQL：已有多行 SQL 保留原有换行与缩进，单行 SQL 按主要子句换行。 */
export function formatSql(sql: string): string {
  const normalized = (sql || '').replace(/\r\n/g, '\n').trim()
  if (!normalized) return ''
  const lines = normalized.split('\n').map((line) => line.replace(/\s+$/, ''))
  const meaningful = lines.filter((line) => line.trim())
  if (meaningful.length > 1) {
    while (lines.length && !lines[0].trim()) lines.shift()
    while (lines.length && !lines[lines.length - 1].trim()) lines.pop()
    const out: string[] = []
    for (const line of lines) {
      if (!line.trim() && out.length && !out[out.length - 1].trim()) continue
      out.push(line)
    }
    return out.join('\n')
  }
  return formatSingleLine(meaningful[0] || normalized)
}

/** 把格式化后的 SQL 切成按行的 token，供模板逐行渲染（不拼 HTML，天然防注入）。 */
export function sqlLines(sql: string): SqlToken[][] {
  const formatted = formatSql(sql)
  if (!formatted) return []
  return formatted.split('\n').map((line) => tokenizeSqlLine(line))
}
