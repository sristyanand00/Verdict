import assert from 'node:assert/strict'
import { after, before, describe, it } from 'node:test'
import {
  createFetchMock,
  installBrowserGlobals,
  jsonResponse,
  sseResponse,
  startViteSsr,
} from './helpers.mjs'

let vite
let browser
let apiMod
let errorsMod

before(async () => {
  browser = installBrowserGlobals()
  vite = await startViteSsr()
  apiMod = await vite.load('/src/lib/api.ts')
  errorsMod = await vite.load('/src/lib/errors.ts')
})

after(async () => {
  await vite?.close()
})

describe('API client integration, SSE streaming, cancellation, and error handling', () => {
  it('attaches Bearer token and sends exact payloads for intelligence profiles', async () => {
    apiMod.setToken('tok_owner_123')
    const mock = createFetchMock((url, init) => {
      if (url.endsWith('/api/profiles') && init.method === 'POST') {
        return jsonResponse({ profile: { id: 'prof_1', status: 'draft', version: 1 } }, 201)
      }
      if (url.endsWith('/api/profiles/prof_1/evaluate')) {
        return jsonResponse({ profile: { id: 'prof_1', status: 'draft' }, evaluation: { id: 'ev_1' }, gate: { passed: true, reasons: [] } })
      }
      if (url.endsWith('/api/profiles/prof_1/approve')) {
        return jsonResponse({ profile: { id: 'prof_1', status: 'approved' } })
      }
      if (url.endsWith('/api/profiles/prof_1/activate')) {
        return jsonResponse({ profile: { id: 'prof_1', status: 'active' } })
      }
      if (url.endsWith('/api/profiles/rollback')) {
        return jsonResponse({ profile: { id: 'prof_0', status: 'active' } })
      }
      return jsonResponse({ profiles: [], prompt_versions: {} })
    })

    try {
      const cfg = {
        agents: {
          analyst: 'qwen',
          challenger: 'gpt',
          verifier: 'qwen',
        },
        independence: 'challenger',
        allowed_vendors: ['anthropic'],
        rows_to_private_models_only: true,
        retrieval: { enabled: true, max_passages: 4 },
        adapter: null,
      }
      await apiMod.api.profiles()
      await apiMod.api.createProfile(cfg, 'Initial draft')
      await apiMod.api.evaluateProfile('prof_1')
      await apiMod.api.approveProfile('prof_1')
      await apiMod.api.activateProfile('prof_1')
      await apiMod.api.rollbackProfile()

      assert.equal(mock.calls.length, 6)
      assert.equal(mock.calls[0].headers.Authorization, 'Bearer tok_owner_123')
      assert.equal(mock.calls[1].method, 'POST')
      assert.deepEqual(mock.calls[1].json, { config: cfg, notes: 'Initial draft' })
      assert.equal(mock.calls[2].url, '/api/profiles/prof_1/evaluate')
      assert.equal(mock.calls[2].method, 'POST')
      assert.equal(mock.calls[3].url, '/api/profiles/prof_1/approve')
      assert.equal(mock.calls[4].url, '/api/profiles/prof_1/activate')
      assert.equal(mock.calls[5].url, '/api/profiles/rollback')
      assert.equal(mock.calls[5].method, 'POST')
    } finally {
      mock.restore()
      apiMod.setToken(null)
    }
  })

  it('calls connections, audit, contracts import/export, evaluations, agents, and /v1/verify accurately', async () => {
    apiMod.setToken('tok_verify')
    const mock = createFetchMock((url, init) => {
      if (url.includes('/api/contracts/export')) {
        return new Response('version: 1\ncontracts: []\n', { status: 200, headers: { 'Content-Type': 'text/yaml' } })
      }
      if (url === '/api/audit?limit=50&action=profile.') {
        return jsonResponse({ events: [], count: 0 })
      }
      if (url === '/api/connections/conn_1/test') {
        return jsonResponse({ ok: true, tables_count: 14, message: 'Connected' })
      }
      if (url === '/v1/verify' && init.method === 'POST') {
        return jsonResponse({ decision: 'ALLOW', approval_status: 'not_required', verification_id: 'ver_1', receipt_id: 'rcpt_1', summary: 'ok', checks: [] })
      }
      return jsonResponse({ ok: true })
    })

    try {
      await apiMod.api.connections()
      await apiMod.api.createConnection({
        name: 'Warehouse PG',
        engine: 'postgres',
        settings: { dsn: 'postgresql://readonly:secret@db.internal:5432/analytics' },
      })
      const testRes = await apiMod.api.testConnection('conn_1')
      assert.equal(testRes.tables_count, 14)
      await apiMod.api.deleteConnection('conn_1')
      await apiMod.api.audit({ limit: 50, action: 'profile.' })
      await apiMod.api.importContracts('olist', 'yaml', 'contracts: []')
      const exported = await apiMod.api.exportContracts('olist', 'yaml', 'approved')
      assert.match(exported, /version: 1/)
      await apiMod.api.databaseAccess('olist')
      await apiMod.api.evaluationSuites()
      await apiMod.api.runEvaluation({ suite: 'enterprise_v1', agents: 'live' })
      await apiMod.api.runAgents('Count orders', 'olist')
      await apiMod.api.verifyCandidate({ question: 'Count orders', database_id: 'olist', sql: 'SELECT COUNT(*) FROM orders' })
      await apiMod.api.adminStats()
      await apiMod.api.runEvaluation({ suite: 'demo_shop_v1', agents: 'scripted', split: 'dev' })

      assert.equal(mock.calls[1].url, '/api/connections')
      assert.equal(mock.calls[1].method, 'POST')
      assert.equal(mock.calls[3].method, 'DELETE')
      assert.equal(mock.calls[4].url, '/api/audit?limit=50&action=profile.')
      assert.deepEqual(mock.calls[5].json, { database_id: 'olist', format: 'yaml', text: 'contracts: []' })
      assert.equal(mock.calls[6].url, '/api/contracts/export?database_id=olist&format=yaml&status=approved')
      assert.equal(mock.calls[7].url, '/api/databases/olist/access')
      assert.equal(mock.calls[9].url, '/api/evaluations/run')
      assert.deepEqual(mock.calls[9].json, { suite: 'enterprise_v1', agents: 'live' })
      assert.equal(mock.calls[10].url, '/api/agents/run')
      assert.equal(mock.calls[11].url, '/v1/verify')
      assert.equal(mock.calls[12].url, '/api/admin/stats')
      assert.deepEqual(mock.calls[13].json, { suite: 'demo_shop_v1', agents: 'scripted', split: 'dev' })
    } finally {
      mock.restore()
      apiMod.setToken(null)
    }
  })

  it('parses SSE stage and done events in askStream and supports AbortController cancellation', async () => {
    const stages = []
    const expectedAsk = {
      ask_id: 'ask_sse_1',
      question: 'How many orders?',
      database_id: 'olist',
      level: 'trusted',
      decision: 'ALLOW',
      receipt_id: 'rcpt_sse_1',
      reasons: [],
      answer_text: '1,234',
      columns: ['total'],
      rows: [[1234]],
      row_count: 1,
      sql: 'SELECT COUNT(*) AS total FROM orders',
      groups: [],
      attempts: [],
      n_attempts: 1,
      n_cannot_answer: 0,
      n_failed: 0,
      checks: [{ key: 'read_only_sql', name: 'Read-only', status: 'pass', detail: 'SELECT only' }],
      options: null,
      missing: null,
      tables_available: null,
      knowledge_used: [],
      tested_trust: null,
      model: 'qwen',
      model_label: 'Qwen',
      latency_ms: 420,
      created_at: '2026-01-01T00:00:00Z',
      review_id: null,
      flagged: false,
      flag_note: null,
    }
    const mock = createFetchMock((url, init) => {
      if (url === '/api/ask/stream' && init.signal?.aborted) {
        return Promise.reject(new DOMException('The operation was aborted.', 'AbortError'))
      }
      return Promise.resolve(
        sseResponse([
          { event: 'stage', data: { stage: 'generating', detail: 'Analyst & Challenger planning' } },
          { event: 'stage', data: { stage: 'verifying', detail: 'Checking policy and evidence' } },
          { event: 'done', data: expectedAsk },
        ]),
      )
    })

    try {
      const res = await apiMod.api.askStream('How many orders?', 'olist', {
        onStage: (ev) => stages.push(ev),
      })
      assert.equal(res.ask_id, 'ask_sse_1')
      assert.equal(res.decision, 'ALLOW')
      assert.deepEqual(stages, [
        { stage: 'generating', detail: 'Analyst & Challenger planning' },
        { stage: 'verifying', detail: 'Checking policy and evidence' },
      ])

      const ac = new AbortController()
      ac.abort()
      await assert.rejects(
        () => apiMod.api.askStream('Cancel me', 'olist', { signal: ac.signal }),
        (err) => apiMod.isAbort(err),
      )
    } finally {
      mock.restore()
    }
  })

  it('handles 401 session expiry, 422 validation problems, 402/403/404/409/429/500/503/504, and credential sanitization', async () => {
    apiMod.setToken('tok_expire_me')
    let logoutEvents = 0
    const onLogout = () => {
      logoutEvents += 1
    }
    browser.window.addEventListener('verdict:logout', onLogout)

    const statuses = [
      [401, { detail: 'Session expired' }, 'Please log in again'],
      [402, { detail: { message: 'Not enough credits remaining' } }, 'No credits left'],
      [403, { detail: 'Permission denied' }, 'Permission denied'],
      [404, { detail: 'Unknown receipt' }, 'Not found'],
      [409, { detail: 'Four-eyes approval required' }, 'Action refused or conflict'],
      [422, { detail: { message: 'Invalid data policy', problems: ['Unknown table foo', 'Unknown col bar'] } }, 'Invalid input'],
      [429, { detail: 'Rate limit exceeded' }, 'Too many requests'],
      [500, { detail: 'Internal database failure postgresql://admin:SuperSecretPass@db.internal/prod' }, 'Server error'],
      [503, { detail: 'Model offline' }, 'Service unavailable'],
      [504, { detail: 'Warehouse query timed out' }, 'Request timed out'],
    ]

    let idx = 0
    const mock = createFetchMock(() => {
      const [st, body] = statuses[idx++]
      return jsonResponse(body, st)
    })

    try {
      for (const [expectedStatus, , expectedTitle] of statuses) {
        let caught
        try {
          await apiMod.api.me()
        } catch (err) {
          caught = err
        }
        assert.ok(caught instanceof apiMod.ApiError)
        assert.equal(caught.status, expectedStatus)
        const described = errorsMod.describeError(caught)
        assert.equal(described.title, expectedTitle)
        if (expectedStatus === 422) {
          assert.deepEqual(described.problems, ['Unknown table foo', 'Unknown col bar'])
        }
        if (expectedStatus === 500) {
          assert.equal(described.text.includes('SuperSecretPass'), false)
          assert.match(described.text, /\[redacted\]/)
        }
      }
      assert.equal(apiMod.getToken(), null)
      assert.equal(logoutEvents, 1)

      const netErr = errorsMod.describeError(new TypeError('Failed to fetch'))
      assert.equal(netErr.title, 'Could not reach the server')
    } finally {
      mock.restore()
      browser.window.removeEventListener('verdict:logout', onLogout)
    }
  })
})
