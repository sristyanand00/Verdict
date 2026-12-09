// Test utilities: DOM globals shim, shared Vite SSR loader, mock fetch, and React context wrappers.

import path from 'node:path'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { createServer } from 'vite'

const FRONTEND_ROOT = path.resolve(fileURLToPath(new URL('..', import.meta.url)))

export function installBrowserGlobals() {
  const storageMap = new Map()
  const localStorageShim = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => {
      storageMap.set(k, String(v))
    },
    removeItem: (k) => {
      storageMap.delete(k)
    },
    clear: () => {
      storageMap.clear()
    },
  }
  const listeners = new Map()
  const dispatched = []
  const windowShim = {
    localStorage: localStorageShim,
    location: { pathname: '/', search: '' },
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    addEventListener: (type, fn) => {
      const set = listeners.get(type) ?? new Set()
      set.add(fn)
      listeners.set(type, set)
    },
    removeEventListener: (type, fn) => {
      listeners.get(type)?.delete(fn)
    },
    dispatchEvent: (ev) => {
      dispatched.push(ev)
      const set = listeners.get(ev.type)
      if (set) {
        for (const fn of set) fn(ev)
      }
      return true
    },
  }
  Object.defineProperty(globalThis, 'window', { value: windowShim, configurable: true, writable: true })
  Object.defineProperty(globalThis, 'localStorage', { value: localStorageShim, configurable: true, writable: true })
  if (!globalThis.CustomEvent) {
    globalThis.CustomEvent = class CustomEvent extends Event {
      constructor(type, init = {}) {
        super(type)
        this.detail = init.detail
      }
    }
  }
  return { localStorage: localStorageShim, window: windowShim, dispatched }
}

export async function startViteSsr() {
  const server = await createServer({
    root: FRONTEND_ROOT,
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: 'custom',
    logLevel: 'silent',
    optimizeDeps: { noDiscovery: true },
  })
  return {
    load: (specifier) => server.ssrLoadModule(path.resolve(FRONTEND_ROOT, specifier.replace(/^\//, ''))),
    close: () => server.close(),
  }
}

export function createFetchMock(handler) {
  const calls = []
  const prevFetch = globalThis.fetch
  globalThis.fetch = async (url, init = {}) => {
    const rawBody = init.body
    let jsonBody = null
    if (typeof rawBody === 'string') {
      try {
        jsonBody = JSON.parse(rawBody)
      } catch {
        jsonBody = null
      }
    }
    calls.push({ url: String(url), method: init.method ?? 'GET', headers: init.headers ?? {}, body: rawBody, json: jsonBody, signal: init.signal })
    return handler(String(url), init, calls)
  }
  return {
    calls,
    restore: () => {
      globalThis.fetch = prevFetch
    },
  }
}

export function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

export function sseResponse(events) {
  const encoder = new TextEncoder()
  const payload = events
    .map(({ event, data }) => `event: ${event}\ndata: ${typeof data === 'string' ? data : JSON.stringify(data)}\n\n`)
    .join('')
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(payload))
      controller.close()
    },
  })
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  })
}

export function buildMe({ role = 'analyst', orgRole = 'analyst', service = false } = {}) {
  return {
    user: {
      id: 'usr_1',
      name: 'Test User',
      email: 'test@verdict.local',
      role,
      active: true,
      created_at: '2026-01-01T00:00:00Z',
      org_id: 'org_1',
      org_role: orgRole,
      service,
    },
    credits: { balance: 100, used_total: 10, used_this_month: 10 },
    prices: { ask: 1, arena_outside_model: 2 },
  }
}

const ROLE_PERMS = {
  owner: [
    'read',
    'ask',
    'upload',
    'draft_contract',
    'approve_contract',
    'resolve_review',
    'manage_members',
    'manage_keys',
    'manage_policies',
    'manage_connections',
    'manage_profiles',
    'approve_profile',
    'read_audit',
    'verify',
  ],
  approver: ['read', 'ask', 'upload', 'draft_contract', 'approve_contract', 'resolve_review', 'read_audit', 'verify'],
  analyst: ['read', 'ask', 'upload', 'draft_contract', 'verify'],
  viewer: ['read'],
}

export function buildOrg(role = 'analyst', service = false) {
  let perms = [...(ROLE_PERMS[role] ?? ROLE_PERMS.viewer)]
  if (service) {
    perms = perms.filter((p) => !['approve_contract', 'resolve_review', 'approve_profile'].includes(p))
  }
  return {
    org: { id: 'org_1', name: 'Acme Analytics' },
    role,
    permissions: perms,
    roles: ['owner', 'approver', 'analyst', 'viewer'],
  }
}

export function buildEmptyWorkspace() {
  const noop = () => {}
  return {
    ws: {
      ask: { draft: '', followUp: '', mode: 'auto', thread: [], task: null, replay: null },
      arena: { question: '', picked: null, task: null },
      reviewDrafts: {},
      reviewRuns: {},
      saved: { items: [], loadError: null, busy: {}, checkDue: null, error: null },
      knownChecks: {},
      upload: null,
      unread: [],
    },
    running: () => false,
    markSeen: noop,
    setAskDraft: noop,
    setAskFollowUp: noop,
    setAskMode: noop,
    ask: noop,
    newThread: noop,
    openThread: noop,
    openAsk: noop,
    finishReplay: noop,
    updateTurn: noop,
    cancelAsk: noop,
    setArenaQuestion: noop,
    setArenaPicked: noop,
    runArena: noop,
    clearArenaResult: noop,
    cancelArena: noop,
    setReviewDraft: noop,
    clearReview: noop,
    runReviewSql: noop,
    clearReviewRun: noop,
    cancelReviewSql: noop,
    loadSaved: noop,
    rerunSaved: noop,
    scheduleSaved: noop,
    deleteSaved: noop,
    checkDue: noop,
    cancelSaved: noop,
    cancelCheckDue: noop,
    recheckKnown: noop,
    cancelRecheck: noop,
    uploadFile: noop,
    cancelUpload: noop,
  }
}

export async function renderWithProviders(vite, element, {
  route = '/',
  me = buildMe(),
  org = buildOrg('analyst'),
  databases = [
    {
      id: 'olist',
      name: 'Olist Commerce',
      description: 'Sample ecommerce orders',
      source: 'preloaded',
      available: true,
      tables_count: 8,
      knowledge_editable: true,
      engine: 'sqlite',
    },
  ],
  currentDb = undefined,
} = {}) {
  const [{ SessionCtx }, { DatabaseCtx }, { WorkspaceCtx }] = await Promise.all([
    vite.load('/src/lib/useSession.ts'),
    vite.load('/src/lib/useDatabase.ts'),
    vite.load('/src/lib/useWorkspace.ts'),
  ])

  const session = {
    me,
    org,
    loading: false,
    can: (perm) => {
      if (me?.user?.role === 'admin' && !me?.user?.service) return true
      return org?.permissions?.includes(perm) ?? false
    },
    login: async () => {},
    signup: async () => {},
    logout: async () => {},
    refresh: async () => {},
  }
  const dbState = {
    databases,
    current: currentDb === undefined ? databases[0] ?? null : currentDb,
    error: null,
    choose: () => {},
    reload: async () => {},
  }
  const ws = buildEmptyWorkspace()

  const tree = React.createElement(
    MemoryRouter,
    { initialEntries: [route] },
    React.createElement(
      SessionCtx.Provider,
      { value: session },
      React.createElement(
        DatabaseCtx.Provider,
        { value: dbState },
        React.createElement(WorkspaceCtx.Provider, { value: ws }, element),
      ),
    ),
  )
  return renderToStaticMarkup(tree)
}
