// Single authenticated API client for Verdict.
// Preserves VITE_API_BASE and Vite dev proxy (/api and /v1). Never uses mock replacements.

import type {
  AdminCacheEntry,
  AdminStats,
  AdminUserRow,
  AgentRunResult,
  ApiKeyRow,
  ApprovalStatus,
  ArenaRunResponse,
  ArenaScore,
  AskEvent,
  AskResponse,
  AskStageEvent,
  AskSummary,
  AuditResponse,
  AuthResponse,
  CheckDueResult,
  ConnectionDeleteResult,
  ConnectionInfo,
  ConnectionTestResult,
  Contract,
  ContractBody,
  ContractStatus,
  CreateConnectionRequest,
  DatabaseAccessResponse,
  DatabaseInfo,
  DatabaseProfile,
  DatabaseSchema,
  DataPolicy,
  Evaluation,
  EvaluationSuite,
  HealthStatus,
  Knowledge,
  KnowledgeDocument,
  DocumentAcl,
  DocumentList,
  LedgerEntry,
  Me,
  Meaning,
  MeaningSuggestion,
  Member,
  ModelInfo,
  MonitorCadence,
  OrgDomain,
  OrgInfo,
  OrgInvite,
  OrgSsoInfo,
  OrgSsoSettings,
  OrgRole,
  PolicyResponse,
  ProfileConfig,
  ProfilesResponse,
  Receipt,
  ResolveBody,
  ReviewDetail,
  ReviewList,
  SavedItem,
  Settings,
  SqlRunResult,
  SsoProvider,
  TenantProfile,
  TestedTrust,
  ThreadSummary,
  UploadResult,
  VerifyRequest,
  VerifyResponse,
} from './types'

const BASE = String(import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '')

// Login bearer token. Never store warehouse credentials or API keys here.
const TOKEN_KEY = 'verdict.token'
export const getToken = () => localStorage.getItem(TOKEN_KEY)
export function setToken(t: string | null) {
  if (t) localStorage.setItem(TOKEN_KEY, t)
  else localStorage.removeItem(TOKEN_KEY)
}

export class ApiError extends Error {
  status: number
  problems: string[]
  retryAfter?: string
  constructor(status: number, message: string, opts?: { problems?: string[]; retryAfter?: string }) {
    super(message)
    this.status = status
    this.problems = opts?.problems ?? []
    this.retryAfter = opts?.retryAfter
  }
}

export function isAbort(e: unknown): boolean {
  return e instanceof DOMException ? e.name === 'AbortError' : e instanceof Error && e.name === 'AbortError'
}

export async function parseApiError(res: Response): Promise<ApiError> {
  let msg = ''
  let problems: string[] = []
  try {
    const body = (await res.json()) as { detail?: unknown }
    const d = body?.detail
    if (typeof d === 'string') {
      msg = d
    } else if (Array.isArray(d)) {
      problems = d
        .map((item) => {
          if (!item || typeof item !== 'object') return String(item)
          const rec = item as { loc?: unknown[]; msg?: unknown }
          const loc = Array.isArray(rec.loc)
            ? rec.loc
                .filter((p) => p !== 'body')
                .map(String)
                .join('.')
            : ''
          const text = typeof rec.msg === 'string' ? rec.msg : 'Invalid field'
          return loc ? `${loc}: ${text}` : text
        })
        .filter(Boolean)
      msg = problems[0] || 'Validation failed'
    } else if (d && typeof d === 'object') {
      const rec = d as { message?: unknown; problems?: unknown }
      if (typeof rec.message === 'string') msg = rec.message
      if (Array.isArray(rec.problems)) problems = rec.problems.map(String)
      if (!msg && problems.length > 0) msg = problems[0]
      if (!msg) msg = JSON.stringify(d)
    }
  } catch {
    msg = res.statusText
  }

  const retryAfter = res.headers.get('Retry-After') ?? undefined
  if (res.status === 401 && getToken()) {
    setToken(null)
    window.dispatchEvent(new Event('verdict:logout'))
  }
  return new ApiError(res.status, msg || `Request failed (${res.status})`, { problems, retryAfter })
}

async function fetchWithBase(fullPath: string, init: RequestInit = {}, json = true): Promise<Response> {
  const token = getToken()
  const res = await fetch(`${BASE}${fullPath}`, {
    ...init,
    headers: {
      ...(json ? { 'Content-Type': 'application/json' } : {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(init.headers ?? {}),
    },
  })
  if (!res.ok) {
    throw await parseApiError(res)
  }
  return res
}

async function request<T>(path: string, init: RequestInit = {}, json = true): Promise<T> {
  const res = await fetchWithBase(`/api${path}`, init, json)
  return res.json() as Promise<T>
}

const get = <T>(path: string, signal?: AbortSignal) => request<T>(path, { signal })
const post = <T>(path: string, body?: unknown, signal?: AbortSignal) =>
  request<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body), signal })
const put = <T>(path: string, body: unknown, signal?: AbortSignal) =>
  request<T>(path, { method: 'PUT', body: JSON.stringify(body), signal })
const del = <T>(path: string, signal?: AbortSignal) => request<T>(path, { method: 'DELETE', signal })
const q = (v: string) => encodeURIComponent(v)

export const api = {
  // accounts and credits
  login: (email: string, password: string) => post<AuthResponse>('/auth/login', { email, password }),
  signup: (name: string, email: string, password: string) => post<AuthResponse>('/auth/signup', { name, email, password }),
  async logout(): Promise<void> {
    await post('/auth/logout').catch(() => undefined)
    setToken(null)
  },
  me: (signal?: AbortSignal) => get<Me>('/me', signal),

  // single sign-on: the browser goes to ssoStartUrl (a full page load, not fetch); the
  // callback comes back to /login/sso#code=..., and that one-time code becomes a session
  ssoProviders: (signal?: AbortSignal) => get<{ providers: SsoProvider[] }>('/auth/sso/providers', signal),
  ssoStartUrl: (providerId: string) => `${BASE}/api/auth/sso/${q(providerId)}/start`,
  ssoExchange: (code: string) => post<AuthResponse>('/auth/sso/exchange', { code }),
  myUsage: (signal?: AbortSignal) => get<LedgerEntry[]>('/me/usage', signal),

  // provider (admin only)
  adminUsers: (signal?: AbortSignal) => get<AdminUserRow[]>('/admin/users', signal),
  adminUsage: (userId: string, signal?: AbortSignal) => get<LedgerEntry[]>(`/admin/users/${q(userId)}/usage`, signal),
  adminCredits: (userId: string, amount: number, note: string) =>
    post<AdminUserRow>(`/admin/users/${q(userId)}/credits`, { amount, note }),
  adminSetActive: (userId: string, active: boolean) =>
    post<AdminUserRow>(`/admin/users/${q(userId)}/active`, { active }),
  adminCache: (signal?: AbortSignal) => get<AdminCacheEntry[]>('/admin/cache', signal),
  clearAdminCache: (databaseId?: string) =>
    del<{ ok: true; removed: number }>(`/admin/cache${databaseId ? `?database_id=${q(databaseId)}` : ''}`),
  adminStats: (signal?: AbortSignal) => get<AdminStats>('/admin/stats', signal),
  runAgents: (body: { question: string; database_id?: string; model?: string }, signal?: AbortSignal) =>
    post<AgentRunResult>('/agents/run', body, signal),

  // external verification (/v1/verify)
  async verifyCandidate(body: VerifyRequest, signal?: AbortSignal): Promise<VerifyResponse> {
    const res = await fetchWithBase('/v1/verify', { method: 'POST', body: JSON.stringify(body), signal })
    return res.json() as Promise<VerifyResponse>
  },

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
      if (isAbort(e) || opts?.signal?.aborted) throw e
      return api.ask(question, databaseId, opts)
    }
    if (res.status === 404 || res.status === 405 || !res.body) {
      return api.ask(question, databaseId, opts)
    }
    if (!res.ok) {
      throw await parseApiError(res)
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
  threads: (limit = 50, databaseId?: string, signal?: AbortSignal) =>
    get<ThreadSummary[]>(`/threads?limit=${limit}${databaseId ? `&database_id=${q(databaseId)}` : ''}`, signal),
  thread: (threadId: string, signal?: AbortSignal) => get<AskResponse[]>(`/threads/${q(threadId)}`, signal),
  recentAsks: (limit = 20, databaseId?: string, signal?: AbortSignal) =>
    get<AskSummary[]>(`/asks?limit=${limit}${databaseId ? `&database_id=${q(databaseId)}` : ''}`, signal),
  getAsk: (id: string, signal?: AbortSignal) => get<AskResponse>(`/asks/${q(id)}`, signal),
  askEvents: (id: string, signal?: AbortSignal) => get<AskEvent[]>(`/asks/${q(id)}/events`, signal),
  flagAsk: (id: string, note: string) => post<{ ok: true; review_id: string }>(`/asks/${q(id)}/flag`, { note }),
  chooseOption: (id: string, option: number, saveMeaning?: { term: string; definition: string }) =>
    post<ReviewDetail>(`/asks/${q(id)}/choose`, { option, save_meaning: saveMeaning }),

  // review queue
  reviewList: (status: 'open' | '' = 'open', opts?: { level?: string; databaseId?: string; signal?: AbortSignal }) => {
    const params = new URLSearchParams({ status })
    if (opts?.level) params.set('level', opts.level)
    if (opts?.databaseId) params.set('database_id', opts.databaseId)
    return get<ReviewList>(`/review?${params.toString()}`, opts?.signal)
  },
  reviewGet: (id: string, signal?: AbortSignal) => get<ReviewDetail>(`/review/${q(id)}`, signal),
  resolve: (id: string, body: ResolveBody) => post<ReviewDetail>(`/review/${q(id)}/resolve`, body),

  // SQL
  runSql: (sql: string, databaseId: string, signal?: AbortSignal) =>
    post<SqlRunResult>('/sql/run', { database_id: databaseId, sql }, signal),

  // databases, models, settings
  databases: (signal?: AbortSignal) => get<DatabaseInfo[]>('/databases', signal),
  deleteDatabase: (id: string) => del<{ ok: true; id: string }>(`/databases/${q(id)}`),
  health: (signal?: AbortSignal) => get<HealthStatus>('/health', signal),
  schema: (id: string, signal?: AbortSignal) => get<DatabaseSchema>(`/databases/${q(id)}/schema`, signal),
  profile: (id: string, signal?: AbortSignal) => get<DatabaseProfile>(`/databases/${q(id)}/profile`, signal),
  upload(file: File, signal?: AbortSignal): Promise<UploadResult> {
    const form = new FormData()
    form.append('file', file)
    return request<UploadResult>('/databases/upload', { method: 'POST', body: form, signal }, false)
  },
  models: (signal?: AbortSignal) => get<ModelInfo[]>('/models', signal),
  settings: (signal?: AbortSignal) => get<Settings>('/settings', signal),
  saveSettings: (s: Partial<Settings>) => put<Settings>('/settings', s),

  // knowledge
  knowledge: (databaseId: string, signal?: AbortSignal) =>
    get<Knowledge>(`/knowledge?database_id=${q(databaseId)}`, signal),
  knowledgeSuggestions: (databaseId: string, signal?: AbortSignal) =>
    get<MeaningSuggestion[]>(`/knowledge/suggestions?database_id=${q(databaseId)}`, signal),
  addMeaning: (m: { term: string; definition: string; sql_hint?: string }, databaseId: string) =>
    post<Meaning>('/knowledge/meanings', { database_id: databaseId, ...m }),
  deleteKnowledge: (kind: 'meanings' | 'examples' | 'known', id: string) =>
    del<{ ok: true }>(`/knowledge/${kind}/${q(id)}`),
  // company documents (org-wide): upload is processed in the background; poll the list for status
  documents: (signal?: AbortSignal) => get<DocumentList>('/knowledge/documents', signal),
  uploadDocument(file: File, opts: { title?: string } & Partial<DocumentAcl> = {}, signal?: AbortSignal): Promise<KnowledgeDocument> {
    const form = new FormData()
    form.append('file', file)
    if (opts.title) form.append('title', opts.title)
    if (opts.allowed_roles?.length) form.append('allowed_roles', opts.allowed_roles.join(','))
    if (opts.allowed_user_ids?.length) form.append('allowed_user_ids', opts.allowed_user_ids.join(','))
    return request<KnowledgeDocument>('/knowledge/documents', { method: 'POST', body: form, signal }, false)
  },
  setDocumentAcl: (id: string, acl: DocumentAcl) =>
    request<KnowledgeDocument>(`/knowledge/documents/${q(id)}`, { method: 'PATCH', body: JSON.stringify(acl) }),
  deleteDocument: (id: string) => del<{ ok: true; id: string; chunks_removed: number }>(`/knowledge/documents/${q(id)}`),
  recheckKnown: (id: string, signal?: AbortSignal) =>
    post<{ ok: boolean; changed: boolean; saved_value: unknown; value_now: unknown; result: SqlRunResult }>(
      `/knowledge/known/${q(id)}/recheck`,
      undefined,
      signal,
    ),

  // saved answers and scheduled monitors
  saved: (signal?: AbortSignal) => get<SavedItem[]>('/saved', signal),
  save: (askId: string, name: string) => post<SavedItem>('/saved', { ask_id: askId, name }),
  deleteSaved: (id: string) => del<{ ok: true }>(`/saved/${q(id)}`),
  rerunSaved: (id: string, signal?: AbortSignal) => post<SavedItem>(`/saved/${q(id)}/rerun`, undefined, signal),
  scheduleSaved: (id: string, cadence: MonitorCadence, signal?: AbortSignal) =>
    put<SavedItem>(`/saved/${q(id)}/schedule`, { cadence }, signal),
  checkDueMonitors: (signal?: AbortSignal) => post<CheckDueResult>('/saved/check-due', undefined, signal),

  // proof pages and the Model Arena
  results: (signal?: AbortSignal) => get<Record<string, unknown>>('/results', signal),
  testedTrust: (signal?: AbortSignal) => get<{ tested_trust: TestedTrust | null }>('/tested-trust', signal),
  arenaScores: (signal?: AbortSignal) => get<ArenaScore[]>('/arena/models', signal),
  arenaKeys: (signal?: AbortSignal) => get<string[]>('/arena', signal),
  arenaCached: (key: string, signal?: AbortSignal) => get<unknown>(`/arena/${q(key)}`, signal),
  arenaRun: (question: string, models: string[], databaseId: string, signal?: AbortSignal) =>
    post<ArenaRunResponse>('/arena/run', { question, database_id: databaseId, models }, signal),

  // semantic contracts
  contracts: (
    databaseId: string,
    opts?: ContractStatus | { status?: ContractStatus; metricId?: string; signal?: AbortSignal },
  ) => {
    const params = new URLSearchParams({ database_id: databaseId })
    const o = typeof opts === 'string' ? { status: opts } : opts
    if (o?.status) params.set('status', o.status)
    if (o?.metricId) params.set('metric_id', o.metricId)
    return get<Contract[]>(`/contracts?${params.toString()}`, o?.signal)
  },
  contract: (id: string, signal?: AbortSignal) => get<Contract>(`/contracts/${q(id)}`, signal),
  createContract: (databaseId: string, contract: ContractBody) =>
    post<Contract>('/contracts', { database_id: databaseId, contract }),
  approveContract: (id: string) => post<Contract>(`/contracts/${q(id)}/approve`),
  importContracts: (databaseId: string, format: 'yaml' | 'json', text: string, signal?: AbortSignal) =>
    post<Contract[]>('/contracts/import', { database_id: databaseId, format, text }, signal),
  async exportContracts(
    databaseId: string,
    format: 'yaml' | 'json' = 'yaml',
    status: 'approved' | 'all' = 'approved',
    signal?: AbortSignal,
  ): Promise<string> {
    const res = await fetchWithBase(
      `/api/contracts/export?database_id=${q(databaseId)}&format=${format}&status=${status}`,
      { signal },
      false,
    )
    return res.text()
  },

  // receipts and Trust Center
  receipts: (approvalStatus?: ApprovalStatus, limit = 100, signal?: AbortSignal) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (approvalStatus) params.set('approval_status', approvalStatus)
    return get<Receipt[]>(`/receipts?${params.toString()}`, signal)
  },
  receipt: (id: string, signal?: AbortSignal) => get<Receipt>(`/receipts/${q(id)}`, signal),
  resolveReceipt: (id: string, approve: boolean, note?: string) =>
    post<Receipt>(`/receipts/${q(id)}/resolve`, { approve, note }),

  // organization: members, roles, API keys, data policies, access
  org: (signal?: AbortSignal) => get<OrgInfo>('/org', signal),
  members: (signal?: AbortSignal) => get<Member[]>('/org/members', signal),
  addMember: (m: { name: string; email: string; password: string; role: OrgRole }) => post<Member>('/org/members', m),
  changeMember: (id: string, change: { role?: OrgRole; active?: boolean }) =>
    put<Member>(`/org/members/${q(id)}`, change),
  apiKeys: (signal?: AbortSignal) => get<ApiKeyRow[]>('/org/api-keys', signal),
  orgSso: (signal?: AbortSignal) => get<OrgSsoInfo>('/org/sso', signal),
  putOrgSso: (settings: OrgSsoSettings) => put<OrgSsoSettings>('/org/sso', settings),
  addSsoDomain: (domain: string) => post<OrgDomain>('/org/sso/domains', { domain }),
  verifySsoDomain: (id: string) => post<OrgDomain>(`/org/sso/domains/${q(id)}/verify`),
  deleteSsoDomain: (id: string) => del<{ ok: true }>(`/org/sso/domains/${q(id)}`),
  invites: (signal?: AbortSignal) => get<OrgInvite[]>('/org/invites', signal),
  createInvite: (email: string, role: OrgRole) => post<OrgInvite>('/org/invites', { email, role }),
  revokeInvite: (id: string) => del<{ ok: true }>(`/org/invites/${q(id)}`),
  createApiKey: (name: string, role: 'analyst' | 'viewer' | OrgRole) =>
    post<ApiKeyRow>('/org/api-keys', { name, role }),
  revokeApiKey: (id: string) => del<ApiKeyRow>(`/org/api-keys/${q(id)}`),
  policy: (databaseId: string, signal?: AbortSignal) => get<PolicyResponse>(`/databases/${q(databaseId)}/policy`, signal),
  putPolicy: (databaseId: string, policy: DataPolicy) =>
    put<PolicyResponse>(`/databases/${q(databaseId)}/policy`, policy),
  databaseAccess: (databaseId: string, signal?: AbortSignal) =>
    get<DatabaseAccessResponse>(`/databases/${q(databaseId)}/access`, signal),

  // evaluations (Model Performance)
  evaluationSuites: (signal?: AbortSignal) => get<EvaluationSuite[]>('/evaluations/suites', signal),
  evaluations: (signal?: AbortSignal) => get<Evaluation[]>('/evaluations', signal),
  evaluation: (id: string, signal?: AbortSignal) => get<Evaluation>(`/evaluations/${q(id)}`, signal),
  runEvaluation: (
    opts:
      | 'scripted'
      | 'live'
      | { suite?: string; agents?: 'scripted' | 'live'; split?: 'test' | 'dev' | 'all'; signal?: AbortSignal } = 'scripted',
  ) => {
    const o = typeof opts === 'string' ? { agents: opts } : opts
    const body: Record<string, string> = { suite: o.suite ?? 'shop-v1', agents: o.agents ?? 'scripted' }
    if ('split' in o && o.split) body.split = o.split
    return post<Evaluation>('/evaluations/run', body, o.signal)
  },

  // tenant intelligence profiles
  profiles: (signal?: AbortSignal) => get<ProfilesResponse>('/profiles', signal),
  createProfile: (config: ProfileConfig, notes = '', signal?: AbortSignal) =>
    post<TenantProfile>('/profiles', { config, notes }, signal),
  evaluateProfile: (id: string, signal?: AbortSignal) =>
    post<TenantProfile>(`/profiles/${q(id)}/evaluate`, undefined, signal),
  approveProfile: (id: string, signal?: AbortSignal) =>
    post<TenantProfile>(`/profiles/${q(id)}/approve`, undefined, signal),
  activateProfile: (id: string, signal?: AbortSignal) =>
    post<TenantProfile>(`/profiles/${q(id)}/activate`, undefined, signal),
  rollbackProfile: (signal?: AbortSignal) => post<TenantProfile>('/profiles/rollback', undefined, signal),

  // enterprise data connections
  connections: (signal?: AbortSignal) => get<ConnectionInfo[]>('/connections', signal),
  createConnection: (body: CreateConnectionRequest, signal?: AbortSignal) =>
    post<ConnectionInfo>('/connections', body, signal),
  testConnection: (id: string, signal?: AbortSignal) =>
    post<ConnectionTestResult>(`/connections/${q(id)}/test`, undefined, signal),
  deleteConnection: (id: string, signal?: AbortSignal) =>
    del<ConnectionDeleteResult>(`/connections/${q(id)}`, signal),

  // audit log
  audit: (opts?: { limit?: number; action?: string; signal?: AbortSignal }) => {
    const params = new URLSearchParams()
    if (opts?.limit !== undefined) params.set('limit', String(opts.limit))
    if (opts?.action) params.set('action', opts.action)
    const qs = params.toString()
    return get<AuditResponse>(`/audit${qs ? `?${qs}` : ''}`, opts?.signal)
  },
}

export function notifyChanged() {
  window.dispatchEvent(new Event('verdict:changed'))
}
