/** JSON 行内语法着色（逐行 token 化，供模板安全渲染，不拼 HTML）。 */

export type JsonTokenType = 'key' | 'str' | 'num' | 'bool' | 'op' | 'ws' | 'other'

export interface JsonToken {
  type: JsonTokenType
  text: string
}

const JSON_TOKEN_RE =
  /("(?:\\.|[^"\\])*")(\s*:)?|(-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|\b(true|false|null)\b|([{}\[\],])|(\s+)|([\s\S])/g

export function tokenizeJsonLine(line: string): JsonToken[] {
  const tokens: JsonToken[] = []
  JSON_TOKEN_RE.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = JSON_TOKEN_RE.exec(line)) !== null) {
    if (match[1]) {
      tokens.push({ type: match[2] ? 'key' : 'str', text: match[1] })
      if (match[2]) tokens.push({ type: 'op', text: match[2] })
    } else if (match[3]) tokens.push({ type: 'num', text: match[0] })
    else if (match[4]) tokens.push({ type: 'bool', text: match[0] })
    else if (match[5]) tokens.push({ type: 'op', text: match[0] })
    else if (match[6]) tokens.push({ type: 'ws', text: match[0] })
    else tokens.push({ type: 'other', text: match[0] })
  }
  return tokens
}

/** 能解析成 JSON 就按 2 空格缩进美化，否则原样返回。 */
export function formatJson(text: string): string {
  const raw = (text || '').trim()
  if (!raw) return ''
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw.replace(/\r\n/g, '\n')
  }
}

export function jsonLines(text: string): JsonToken[][] {
  const formatted = formatJson(text)
  if (!formatted) return []
  return formatted.split('\n').map((line) => tokenizeJsonLine(line))
}
