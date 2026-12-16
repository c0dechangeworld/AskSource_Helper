/** 解析 texttosql_query 的文本结果（「共 N 行，列：a、b」+「[i] a=..; b=..」）为表格。 */

export interface ParsedSqlResult {
  columns: string[]
  rows: string[][]
  notes: string[]
}

const HEADER_RE = /^共\s*(\d+)\s*行，列：(.*)$/
const ROW_RE = /^\[(\d+)\]\s?(.*)$/

function parseCells(body: string, columns: string[]): string[] | null {
  const cells: string[] = []
  let rest = body
  for (let i = 0; i < columns.length; i++) {
    const prefix = `${columns[i]}=`
    if (!rest.startsWith(prefix)) return null
    rest = rest.slice(prefix.length)
    if (i < columns.length - 1) {
      const nextPrefix = `; ${columns[i + 1]}=`
      const at = rest.indexOf(nextPrefix)
      if (at < 0) return null
      cells.push(rest.slice(0, at))
      rest = rest.slice(at + 2)
    } else {
      cells.push(rest)
    }
  }
  return cells
}

export function parseSqlResult(text: string): ParsedSqlResult | null {
  const lines = (text || '').replace(/\r\n/g, '\n').split('\n')
  if (!lines.length) return null
  const head = lines[0].trim().match(HEADER_RE)
  if (!head) return null
  const columns = head[2]
    .split('、')
    .map((name) => name.trim())
    .filter(Boolean)
  if (!columns.length) return null
  const rows: string[][] = []
  const notes: string[] = []
  for (const rawLine of lines.slice(1)) {
    const line = rawLine.trimEnd()
    if (!line.trim()) continue
    const rowMatch = line.match(ROW_RE)
    if (!rowMatch) {
      notes.push(line.trim())
      continue
    }
    const cells = parseCells(rowMatch[2], columns)
    if (!cells) return null
    rows.push(cells)
  }
  return { columns, rows, notes }
}

export function isNumericCell(value: string): boolean {
  return /^-?\d+(\.\d+)?$/.test(value.trim())
}

export function isNullishCell(value: string): boolean {
  const v = value.trim().toLowerCase()
  return v === '' || v === 'null' || v === 'none'
}

export function sqlResultToTsv(result: ParsedSqlResult): string {
  const escape = (cell: string) => cell.replace(/\t/g, ' ').replace(/\r?\n/g, ' ')
  return [result.columns, ...result.rows]
    .map((row) => row.map(escape).join('\t'))
    .join('\n')
}
