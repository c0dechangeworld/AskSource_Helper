/**
 * 数据分析产物下载。
 *
 * 信封里给的是相对 /artifacts/download 链接：markdown 渲染出的普通 <a> 不会带
 * Authorization 头，所以由 ChatMarkdown 拦截点击，改成带 Bearer 取 Blob 再触发下载。
 */
import { ensureFreshToken, forceRefreshToken, getToken } from './auth'

function authedFetch(href: string): Promise<Response> {
  const token = getToken()
  return fetch(href, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
}

function filenameOf(res: Response): string {
  const disposition = res.headers.get('Content-Disposition') || ''
  const match = /filename\*=UTF-8''([^;]+)|filename="?([^";]+)"?/i.exec(disposition)
  try {
    return decodeURIComponent((match?.[1] || match?.[2] || 'artifact').trim())
  } catch {
    return 'artifact'
  }
}

export async function downloadArtifact(href: string): Promise<void> {
  await ensureFreshToken()
  let res = await authedFetch(href)
  if (res.status === 401 && getToken() && (await forceRefreshToken())) {
    res = await authedFetch(href)
  }
  if (!res.ok) throw new Error(`下载失败（${res.status}）`)

  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filenameOf(res)
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
