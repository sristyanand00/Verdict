// Company documents (Knowledge > Documents): the API client sends the exact requests, and
// the Documents tab renders on /knowledge?tab=documents.
import assert from 'node:assert/strict'
import React from 'react'
import { after, before, describe, it } from 'node:test'
import {
  buildMe,
  buildOrg,
  createFetchMock,
  installBrowserGlobals,
  jsonResponse,
  renderWithProviders,
  startViteSsr,
} from './helpers.mjs'

let vite
let apiMod

before(async () => {
  installBrowserGlobals()
  vite = await startViteSsr()
  apiMod = await vite.load('/src/lib/api.ts')
})

after(async () => {
  await vite?.close()
})

const DOC = {
  id: 'doc_1', title: 'Metric handbook', filename: 'handbook.md', kind: 'markdown', size_bytes: 120, pages: null,
  status: 'processing', error: null, chunk_count: 0, embed_model: null, embed_dim: null,
  created_at: '2026-12-09T10:00:00+00:00', updated_at: '2026-12-09T10:00:00+00:00', needs_reindex: false,
  access: 'restricted', allowed_roles: ['owner', 'approver'], allowed_user_ids: [],
}

describe('Documents', () => {
  it('uploads, lists, changes access and deletes with the exact requests', async () => {
    apiMod.setToken('tok_approver')
    const mock = createFetchMock((url, init) => {
      if (url.endsWith('/api/knowledge/documents') && init.method === 'POST') return jsonResponse(DOC, 202)
      if (url.endsWith('/api/knowledge/documents')) {
        return jsonResponse({ documents: [DOC], can_manage: true, embedding_model: 'hashing-256', vector_store: 'memory',
          limits: { max_mb: 20, max_pages: 500, types: ['.pdf', '.md', '.txt'] } })
      }
      if (url.endsWith('/api/knowledge/documents/doc_1') && init.method === 'PATCH') return jsonResponse({ ...DOC, access: 'org', allowed_roles: [] })
      if (url.endsWith('/api/knowledge/documents/doc_1') && init.method === 'DELETE') return jsonResponse({ ok: true, id: 'doc_1', chunks_removed: 3 })
      return jsonResponse({ detail: 'unexpected' }, 500)
    })
    try {
      const file = new File(['# Handbook\n\nNet revenue counts delivered orders.'], 'handbook.md', { type: 'text/markdown' })
      const up = await apiMod.api.uploadDocument(file, { title: 'Metric handbook', allowed_roles: ['owner', 'approver'] })
      assert.equal(up.status, 'processing')
      const form = mock.calls[0].body
      assert.ok(form instanceof FormData)
      assert.equal(form.get('file').name, 'handbook.md')
      assert.equal(form.get('title'), 'Metric handbook')
      assert.equal(form.get('allowed_roles'), 'owner,approver')
      assert.equal(form.get('allowed_user_ids'), null)
      assert.equal(mock.calls[0].headers['Content-Type'], undefined)   // the browser sets the multipart boundary
      assert.equal(mock.calls[0].headers.Authorization, 'Bearer tok_approver')

      const list = await apiMod.api.documents()
      assert.equal(list.documents[0].title, 'Metric handbook')

      await apiMod.api.setDocumentAcl('doc_1', { allowed_roles: [], allowed_user_ids: [] })
      assert.equal(mock.calls[2].method, 'PATCH')
      assert.equal(mock.calls[2].url, '/api/knowledge/documents/doc_1')
      assert.deepEqual(mock.calls[2].json, { allowed_roles: [], allowed_user_ids: [] })

      const del = await apiMod.api.deleteDocument('doc_1')
      assert.equal(mock.calls[3].method, 'DELETE')
      assert.equal(del.chunks_removed, 3)
    } finally {
      mock.restore()
    }
  })

  it('renders the Documents tab of Knowledge', async () => {
    const { default: Knowledge } = await vite.load('/src/screens/Knowledge.tsx')
    const html = await renderWithProviders(vite, React.createElement(Knowledge, { mode: 'learned' }), {
      route: '/knowledge?tab=documents',
      me: buildMe({ role: 'analyst', orgRole: 'approver' }),
      org: buildOrg('approver'),
    })
    assert.match(html, /role="tab"[^>]*aria-selected="true"[^>]*>Documents</)
    assert.match(html, /Company documents such as metric handbooks/)
    assert.match(html, /aria-selected="false"[^>]*>Learned answers</)
  })
})
