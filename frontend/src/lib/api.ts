// Every call to the backend goes through here. Shapes follow docs/API.md.
// There is no mock: every call goes to the real server.
// Locally the server is the same origin (http://localhost:8000, or the Vite proxy in dev).
// For a deployment where the API lives elsewhere, build with VITE_API_BASE=https://api.example.com.

import type {
  AdminCacheEntry,
  AdminUserRow,
  ApiKeyRow,
  ApprovalStatus,
  Contract,
  ContractBody,
  ContractStatus,
  DataPolicy,
  Evaluation,
  Member,
  OrgInfo,
  OrgRole,
  PolicyResponse,
  Receipt,
  ArenaRunResponse,
  ArenaScore,
  AskEvent,
  AskResponse,
  AskStageEvent,
  AskSummary,
  AuthResponse,
  CheckDueResult,
  DatabaseInfo,
  DatabaseProfile,
  DatabaseSchema,
  HealthStatus,
  Knowledge,
  LedgerEntry,
  Me,
  Meaning,
  MeaningSuggestion,
  ModelInfo,
  MonitorCadence,
  ResolveBody,
  ReviewDetail,
  ReviewList,
  SavedItem,
  Settings,
  SqlRunResult,
  TestedTrust,
  ThreadSummary,
  UploadResult,
} from './types'

const BASE = String(import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '')

// The login token. The backend reads it from the Authorization header.
const TOKEN_KEY = 'verdict.token'
export const getToken = () => localStorage.getItem(TOKEN_KEY)
export function setToken(t: string | null) {
  if (t) localStorage.setItem(TOKEN_KEY, t)
  else localStorage.removeItem(TOKEN_KEY)
}

// Carries the HTTP status, so screens can tell 401, 402, 403, 429, 503 and 504 apart.
// The message is the server's own "detail" text, shown to the user as it is.
export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init: RequestInit = {}, json = true): Promise<T> {
  const token = getToken()
  const res = await fetch(`${BASE}/api${path}`, {
    ...init,
    headers: {
      ...(json ? { 'Content-Type': 'application/json' } : {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(init.headers ?? {}),
    },
  })
  if (!res.ok) {
    let msg = ''
    try {
      const body = await res.json()
      const d = body?.detail
      msg = typeof d === 'string' ? d : typeof d?.message === 'string' ? d.message : d ? JSON.stringify(d) : ''
    } catch {
      msg = res.statusText
    }
    const err = new ApiError(res.status, msg || `Request failed (${res.status})`)
    // 401: the token is gone or expired. Drop it; the app then shows the login page.
    if (res.status === 401 && getToken()) {
      setToken(null)
      window.dispatchEvent(new Event('verdict:logout'))
    }
    throw err
  }
  return res.json() as Promise<T>
}

const get = <T>(path: string) => request<T>(path)
const post = <T>(path: string, body?: unknown, signal?: AbortSignal) =>
  request<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body), signal })
const put = <T>(path: string, body: unknown, signal?: AbortSignal) => request<T>(path, { method: 'PUT', body: JSON.stringify(body), signal })

// True when a request was stopped on purpose (Cancel, logout), not because it failed.
export function isAbort(e: unknown): boolean {
  return e instanceof DOMException ? e.name === 'AbortError' : e instanceof Error && e.name === 'AbortError'
}
const del = <T>(path: string) => request<T>(path, { method: 'DELETE' })
const q = (v: string) => encodeURIComponent(v)

export const api = {
  // accounts and credits
  login: (email: string, password: string) => post<AuthResponse>('/auth/login', { email, password }),
  signup: (name: string, email: string, password: string) => post<AuthResponse>('/auth/signup', { name, email, password }),
  async logout(): Promise<void> {
    await post('/auth/logout').catch(() => undefined)
    setToken(null)
  },
  me: () => get<Me>('/me'),
  myUsage: () => get<LedgerEntry[]>('/me/usage'),

  // provider (admin only)
  adminUsers: () => get<AdminUserRow[]>('/admin/users'),
  adminUsage: (userId: string) => get<LedgerEntry[]>(`/admin/users/${q(userId)}/usage`),
  adminCredits: (userId: string, amount: number, note: string) => post<AdminUserRow>(`/admin/users/${q(userId)}/credits`, { amount, note }),
  adminSetActive: (userId: string, active: boolean) => post<AdminUserRow>(`/admin/users/${q(userId)}/active`, { active }),
  adminCache: () => get<AdminCacheEntry[]>('/admin/cache'),
  clearAdminCache: (databaseId?: string) =>
    del<{ ok: true; removed: number }>(`/admin/cache${databaseId ? `?database_id=${q(databaseId)}` : ''}`),

  // asks; ask costs prices.ask credits (402 when there are not enough)
  ask: (
    question: string,
    databaseId: string,
    opts?: { threadId?: string; parentAskId?: string; mode?: 'auto' | 'direct' | 'investigation'; signal?: AbortSignal },
  ) =>
    post<AskResponse>(
      '/ask',
      {
        question,
        database_id: databaseId,
        thread_id: opts?.threadId,
        parent_ask_id: opts?.parentAskId,
        mode: opts?.mode ?? 'auto',
      },
      opts?.signal,
    ),
  async askStream(
    question: string,
    databaseId: string,
    opts?: {
      threadId?: string
      parentAskId?: string
      mode?: 'auto' | 'direct' | 'investigation'
      onStage?: (event: AskStageEvent) => void
      // aborting it also stops the work on the server (the stream is closed)
      signal?: AbortSignal
    },
  ): Promise<AskResponse> {
    const token = getToken()
    const payload = JSON.stringify({
      question,
      database_id: databaseId,
      thread_id: opts?.threadId,
      parent_ask_id: opts?.parentAskId,
      mode: opts?.mode ?? 'auto',
    })
    let res: Response
    try {
      res = await fetch(`${BASE}/api/ask/stream`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: payload,
        signal: opts?.signal,
      })
    } catch (e) {
      // A stopped request must not turn into a second, plain ask.
      if (isAbort(e) || opts?.signal?.aborted) throw e
      return api.ask(question, databaseId, opts)
    }
    if (res.status === 404 || res.status === 405 || !res.body) {
      return api.ask(question, databaseId, opts)
    }
    if (!res.ok) {
      let msg = ''
      try {
        const body = await res.json()
        const d = body?.detail
        msg = typeof d === 'string' ? d : typeof d?.message === 'string' ? d.message : d ? JSON.stringify(d) : ''
      } catch {
        msg = res.statusText
      }
      if (res.status === 401 && getToken()) {
        setToken(null)
        window.dispatchEvent(new Event('verdict:logout'))
      }
      throw new ApiError(res.status, msg || `Request failed (${res.status})`)
    }
    const ctype = res.headers.get('content-type') || ''
    if (!ctype.includes('text/event-stream')) {
      return res.json() as Promise<AskResponse>
    }
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let doneAnswer: AskResponse | null = null
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const frames = buffer.split('\n\n')
      buffer = frames.pop() ?? ''
      for (const frame of frames) {
        let eventName = 'message'
        const dataLines: string[] = []
        for (const rawLine of frame.split('\n')) {
          const line = rawLine.replace(/\r$/, '')
          if (line.startsWith('event:')) eventName = line.slice(6).trim()
          else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
        }
        if (dataLines.length === 0) continue
        let parsed: unknown
        try {
          parsed = JSON.parse(dataLines.join('\n'))
        } catch {
          continue
        }
        if (eventName === 'stage' && parsed && typeof parsed === 'object') {
          const p = parsed as AskStageEvent
          opts?.onStage?.({ stage: String(p.stage ?? ''), detail: String(p.detail ?? '') })
        } else if (eventName === 'error' && parsed && typeof parsed === 'object') {
          const p = parsed as { status?: number; detail?: string }
          throw new ApiError(Number(p.status ?? 500), String(p.detail ?? 'Request failed'))
        } else if (eventName === 'done') {
          doneAnswer = parsed as AskResponse
        }
      }
    }
    if (doneAnswer) return doneAnswer
    throw new ApiError(500, 'Stream ended before returning an answer')
  },
  threads: (limit = 50, databaseId?: string) =>
    get<ThreadSummary[]>(`/threads?limit=${limit}${databaseId ? `&database_id=${q(databaseId)}` : ''}`),
  thread: (threadId: string) => get<AskResponse[]>(`/threads/${q(threadId)}`),
  recentAsks: (limit = 20, databaseId?: string) =>
    get<AskSummary[]>(`/asks?limit=${limit}${databaseId ? `&database_id=${q(databaseId)}` : ''}`),
  getAsk: (id: string) => get<AskResponse>(`/asks/${q(id)}`),
  askEvents: (id: string) => get<AskEvent[]>(`/asks/${q(id)}/events`),
  flagAsk: (id: string, note: string) => post<{ ok: true; review_id: string }>(`/asks/${q(id)}/flag`, { note }),
  chooseOption: (id: string, option: number, saveMeaning?: { term: string; definition: string }) =>
    post<ReviewDetail>(`/asks/${q(id)}/choose`, { option, save_meaning: saveMeaning }),

  // review queue
  reviewList: (status: 'open' | '' = 'open') => get<ReviewList>(`/review?status=${status}`),
  reviewGet: (id: string) => get<ReviewDetail>(`/review/${q(id)}`),
  resolve: (id: string, body: ResolveBody) => post<ReviewDetail>(`/review/${q(id)}/resolve`, body),

  // SQL
  runSql: (sql: string, databaseId: string, signal?: AbortSignal) =>
    post<SqlRunResult>('/sql/run', { database_id: databaseId, sql }, signal),

  // databases, models, settings
  databases: () => get<DatabaseInfo[]>('/databases'),
  deleteDatabase: (id: string) => del<{ ok: true; id: string }>(`/databases/${q(id)}`),
  health: () => get<HealthStatus>('/health'),
  schema: (id: string) => get<DatabaseSchema>(`/databases/${q(id)}/schema`),
  profile: (id: string) => get<DatabaseProfile>(`/databases/${q(id)}/profile`),
  upload(file: File, signal?: AbortSignal): Promise<UploadResult> {
    const form = new FormData()
    form.append('file', file)
    return request<UploadResult>('/databases/upload', { method: 'POST', body: form, signal }, false)
  },
  models: () => get<ModelInfo[]>('/models'),
  settings: () => get<Settings>('/settings'),
  saveSettings: (s: Partial<Settings>) => put<Settings>('/settings', s), // admin only

  // knowledge; delete is admin only
  knowledge: (databaseId: string) => get<Knowledge>(`/knowledge?database_id=${q(databaseId)}`),
  knowledgeSuggestions: (databaseId: string) =>
    get<MeaningSuggestion[]>(`/knowledge/suggestions?database_id=${q(databaseId)}`),
  addMeaning: (m: { term: string; definition: string; sql_hint?: string }, databaseId: string) =>
    post<Meaning>('/knowledge/meanings', { database_id: databaseId, ...m }),
  deleteKnowledge: (kind: 'meanings' | 'examples' | 'known', id: string) => del<{ ok: true }>(`/knowledge/${kind}/${q(id)}`),
  recheckKnown: (id: string, signal?: AbortSignal) =>
    post<{ ok: boolean; changed: boolean; saved_value: unknown; value_now: unknown; result: SqlRunResult }>(
      `/knowledge/known/${q(id)}/recheck`,
      undefined,
      signal,
    ),

  // saved answers and scheduled monitors; rerun costs prices.ask
  saved: () => get<SavedItem[]>('/saved'),
  save: (askId: string, name: string) => post<SavedItem>('/saved', { ask_id: askId, name }),
  deleteSaved: (id: string) => del<{ ok: true }>(`/saved/${q(id)}`),
  rerunSaved: (id: string, signal?: AbortSignal) => post<SavedItem>(`/saved/${q(id)}/rerun`, undefined, signal),
  scheduleSaved: (id: string, cadence: MonitorCadence, signal?: AbortSignal) =>
    put<SavedItem>(`/saved/${q(id)}/schedule`, { cadence }, signal),
  checkDueMonitors: (signal?: AbortSignal) => post<CheckDueResult>('/saved/check-due', undefined, signal),

  // proof pages and the Model Arena
  results: () => get<Record<string, unknown>>('/results'), // 404 until the evaluation writes results.json
  testedTrust: () => get<{ tested_trust: TestedTrust | null }>('/tested-trust'), // open, no login
  arenaScores: () => get<ArenaScore[]>('/arena/models'),
  arenaKeys: () => get<string[]>('/arena'),
  arenaCached: (key: string) => get<unknown>(`/arena/${q(key)}`), // shape not fixed in docs/API.md yet
  // own model free, each outside model costs prices.arena_outside_model; 402 before anything runs
  arenaRun: (question: string, models: string[], databaseId: string, signal?: AbortSignal) =>
    post<ArenaRunResponse>('/arena/run', { question, database_id: databaseId, models }, signal),

  // semantic contracts (Company Intelligence)
  contracts: (databaseId: string, status?: ContractStatus) =>
    get<Contract[]>(`/contracts?database_id=${q(databaseId)}${status ? `&status=${status}` : ''}`),
  createContract: (databaseId: string, contract: ContractBody) => post<Contract>('/contracts', { database_id: databaseId, contract }),
  approveContract: (id: string) => post<Contract>(`/contracts/${q(id)}/approve`),
  async exportContracts(databaseId: string, format: 'yaml' | 'json' = 'yaml'): Promise<string> {
    const token = getToken()
    const res = await fetch(`${BASE}/api/contracts/export?database_id=${q(databaseId)}&format=${format}&status=all`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
    if (!res.ok) throw new ApiError(res.status, `Export failed (${res.status})`)
    return res.text()
  },

  // receipts and human review of REVIEW decisions (Trust Center)
  receipts: (approvalStatus?: ApprovalStatus) => get<Receipt[]>(`/receipts${approvalStatus ? `?approval_status=${approvalStatus}` : ''}`),
  receipt: (id: string) => get<Receipt>(`/receipts/${q(id)}`),
  resolveReceipt: (id: string, approve: boolean, note?: string) => post<Receipt>(`/receipts/${q(id)}/resolve`, { approve, note }),

  // organization: members, roles, API keys, data policies
  org: () => get<OrgInfo>('/org'),
  members: () => get<Member[]>('/org/members'),
  addMember: (m: { name: string; email: string; password: string; role: OrgRole }) => post<Member>('/org/members', m),
  changeMember: (id: string, change: { role?: OrgRole; active?: boolean }) => put<Member>(`/org/members/${q(id)}`, change),
  apiKeys: () => get<ApiKeyRow[]>('/org/api-keys'),
  createApiKey: (name: string, role: OrgRole) => post<ApiKeyRow>('/org/api-keys', { name, role }),
  revokeApiKey: (id: string) => del<ApiKeyRow>(`/org/api-keys/${q(id)}`),
  policy: (databaseId: string) => get<PolicyResponse>(`/databases/${q(databaseId)}/policy`),
  putPolicy: (databaseId: string, policy: DataPolicy) => put<PolicyResponse>(`/databases/${q(databaseId)}/policy`, policy),

  // evaluations (Model Performance)
  evaluations: () => get<Evaluation[]>('/evaluations'),
  evaluation: (id: string) => get<Evaluation>(`/evaluations/${q(id)}`),
  runEvaluation: (agents: 'scripted' | 'live' = 'scripted') => post<Evaluation>('/evaluations/run', { agents }),
}

// Tell other parts of the page (review count, credits) that something changed.
export function notifyChanged() {
  window.dispatchEvent(new Event('verdict:changed'))
}
