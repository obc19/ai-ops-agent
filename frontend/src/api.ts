const TOKEN_KEY = 'aiops_token'

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function setToken(value: string) {
  if (value) localStorage.setItem(TOKEN_KEY, value)
  else localStorage.removeItem(TOKEN_KEY)
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  const token = getToken()
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch(path, { ...init, headers: { ...headers, ...(init.headers || {}) } })
  if (resp.status === 401) throw new Error('鉴权失败：请在右上角填入 AUTH_TOKEN')
  if (!resp.ok) {
    // 409/403 的 detail 是「为什么不能批」的关键信息（参数已变、申请人不能自批…），
    // 只报状态码会让审批人一脸茫然
    let detail = ''
    try {
      const body = await resp.json()
      detail = typeof body?.detail === 'string' ? body.detail : ''
    } catch {
      detail = ''
    }
    throw new Error(detail ? `${detail}（HTTP ${resp.status}）` : `请求失败 HTTP ${resp.status}`)
  }
  const type = resp.headers.get('content-type') || ''
  if (type.includes('application/json')) return (await resp.json()) as T
  return (await resp.text()) as unknown as T
}

export const api = {
  health: () => request<any>('/healthz'),
  overview: () => request<any>('/api/v1/overview'),
  alerts: (params: Record<string, any> = {}) =>
    request<any>('/api/v1/alerts?' + new URLSearchParams(params as any).toString()),
  alertMarkdown: (id: string) => request<string>(`/api/v1/alerts/${id}/markdown`),
  diagnoses: (params: Record<string, any> = {}) =>
    request<any[]>('/api/v1/diagnostics?' + new URLSearchParams(params as any).toString()),
  diagnosisMarkdown: (id: string) => request<string>(`/api/v1/diagnostics/${id}/markdown`),
  knowledge: (params: Record<string, any> = {}) =>
    request<any[]>('/api/v1/knowledge?' + new URLSearchParams(params as any).toString()),
  knowledgeStats: () => request<any>('/api/v1/knowledge/stats'),
  audit: (params: Record<string, any> = {}) =>
    request<any>('/api/v1/audit?' + new URLSearchParams(params as any).toString()),
  llmStatus: () => request<any>('/api/v1/system/llm'),
  llmTest: () => request<any>('/api/v1/system/llm-test', { method: 'POST' }),
  host: () => request<any>('/api/v1/host'),
  cluster: () => request<any>('/api/v1/cluster'),
  topology: (refresh = false) =>
    request<any>('/api/v1/topology' + (refresh ? '?refresh=true' : '')),

  // ---- 处置与对话 ----
  chatTools: () => request<any>('/api/v1/chat/tools'),
  chatSessions: () => request<any>('/api/v1/chat/sessions'),
  chatCreateSession: (alertId = '', title = '') =>
    request<any>('/api/v1/chat/sessions', {
      method: 'POST',
      body: JSON.stringify({ alert_id: alertId, title })
    }),
  chatMessages: (sessionId: string) =>
    request<any>(`/api/v1/chat/sessions/${sessionId}/messages`),
  remediations: (params: Record<string, any> = {}) =>
    request<any>('/api/v1/remediation?' + new URLSearchParams(params as any).toString()),
  remediation: (id: string) => request<any>(`/api/v1/remediation/${id}`),
  remediationSheet: (id: string) => request<any>(`/api/v1/remediation/${id}/sheet`),
  remediationActions: () => request<any>('/api/v1/remediation/actions'),
  remediationRouting: () => request<any>('/api/v1/remediation/routing'),
  remediationSwitch: () => request<any>('/api/v1/remediation/switch'),
  remediationApprove: (id: string, note = '') =>
    request<any>(`/api/v1/remediation/${id}/approve`, {
      method: 'POST',
      body: JSON.stringify({ note })
    }),
  remediationReject: (id: string, note = '') =>
    request<any>(`/api/v1/remediation/${id}/reject`, {
      method: 'POST',
      body: JSON.stringify({ note })
    }),
  remediationExecute: (id: string) =>
    request<any>(`/api/v1/remediation/${id}/execute`, { method: 'POST' }),
  remediationSetSwitch: (enabled: boolean | null, shadow: boolean | null) =>
    request<any>('/api/v1/remediation/switch', {
      method: 'PUT',
      body: JSON.stringify({ enabled, shadow })
    })
}

export interface StreamHandlers {
  onEvent: (event: string, data: any) => void
}

/**
 * 对话消息走 POST + SSE，不能用 EventSource（它只支持 GET 且无法带 Authorization）。
 * 这里手工拆 `event:`/`data:` 帧，跨 chunk 的半截帧留在 buffer 里等下一次。
 */
export async function chatStream(
  sessionId: string,
  text: string,
  { onEvent }: StreamHandlers,
  signal?: AbortSignal
): Promise<void> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  const token = getToken()
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch(`/api/v1/chat/sessions/${sessionId}/messages`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ text }),
    signal
  })
  if (resp.status === 401) throw new Error('鉴权失败：请在右上角填入 AUTH_TOKEN')
  if (!resp.ok) throw new Error(`对话请求失败 HTTP ${resp.status}`)
  if (!resp.body) throw new Error('当前浏览器不支持流式响应')

  const reader = resp.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let cut = buffer.indexOf('\n\n')
    while (cut >= 0) {
      const block = buffer.slice(0, cut)
      buffer = buffer.slice(cut + 2)
      let event = 'message'
      const data: string[] = []
      for (const line of block.split('\n')) {
        if (line.startsWith('event: ')) event = line.slice(7).trim()
        else if (line.startsWith('data: ')) data.push(line.slice(6))
      }
      if (data.length) {
        let payload: any = null
        try {
          payload = JSON.parse(data.join('\n'))
        } catch {
          payload = null
        }
        onEvent(event, payload)
      }
      cut = buffer.indexOf('\n\n')
    }
  }
}

export function fmtTime(value?: string): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

const STATUS_LABELS: Record<string, string> = {
  triggered: '已触发',
  notified: '已通知',
  confirmed: '处置中',
  resolved: '已关闭'
}

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] || status
}

export function severityClass(severity: string): string {
  return severity === 'P0' ? 'tag p0' : severity === 'P1' ? 'tag p1' : 'tag p2'
}
