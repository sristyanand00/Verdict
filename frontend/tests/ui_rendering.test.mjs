import assert from 'node:assert/strict'
import React from 'react'
import { after, before, describe, it } from 'node:test'
import {
  buildMe,
  buildOrg,
  installBrowserGlobals,
  renderWithProviders,
  startViteSsr,
} from './helpers.mjs'

let vite

before(async () => {
  installBrowserGlobals()
  vite = await startViteSsr()
})

after(async () => {
  await vite?.close()
})

describe('Role-based navigation, Ask/Receipt BLOCK protection, and enterprise screens', () => {
  it('renders role-scoped sidebar navigation across viewer, analyst, approver, owner, and admin', async () => {
    const { AppShell } = await vite.load('/src/components/AppShell.tsx')

    const viewerHtml = await renderWithProviders(vite, React.createElement(AppShell), {
      route: '/trust',
      me: buildMe({ role: 'analyst', orgRole: 'viewer' }),
      org: buildOrg('viewer'),
    })
    assert.equal(viewerHtml.includes('/audit'), false)
    assert.equal(viewerHtml.includes('/connections'), false)
    assert.equal(viewerHtml.includes('/organization/members'), false)
    assert.equal(viewerHtml.includes('/admin'), false)
    assert.match(viewerHtml, /Trust Center/)

    const approverHtml = await renderWithProviders(vite, React.createElement(AppShell), {
      route: '/audit',
      me: buildMe({ role: 'analyst', orgRole: 'approver' }),
      org: buildOrg('approver'),
    })
    assert.equal(approverHtml.includes('/audit'), true)
    assert.equal(approverHtml.includes('/connections'), false)

    const ownerHtml = await renderWithProviders(vite, React.createElement(AppShell), {
      route: '/connections',
      me: buildMe({ role: 'analyst', orgRole: 'owner' }),
      org: buildOrg('owner'),
    })
    assert.equal(ownerHtml.includes('/connections'), true)
    assert.equal(ownerHtml.includes('/organization/members'), true)
    assert.equal(ownerHtml.includes('/organization/api-keys'), true)
    assert.equal(ownerHtml.includes('/organization/policies'), true)
    assert.equal(ownerHtml.includes('/audit'), true)
    assert.equal(ownerHtml.includes('/admin'), false)

    const adminHtml = await renderWithProviders(vite, React.createElement(AppShell), {
      route: '/admin',
      me: buildMe({ role: 'admin', orgRole: 'owner' }),
      org: buildOrg('owner'),
    })
    assert.equal(adminHtml.includes('/admin'), true)
    assert.equal(adminHtml.includes('/arena'), true)
  })

  it('disables Ask when role lacks permission or DB is unavailable or missing', async () => {
    const { default: Ask } = await vite.load('/src/screens/Ask.tsx')

    const viewerHtml = await renderWithProviders(vite, React.createElement(Ask), {
      route: '/ask',
      me: buildMe({ role: 'analyst', orgRole: 'viewer' }),
      org: buildOrg('viewer'),
    })
    assert.match(viewerHtml, /Your role cannot submit new questions/)

    const unavailableHtml = await renderWithProviders(vite, React.createElement(Ask), {
      route: '/ask',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
      databases: [
        {
          id: 'pg_down',
          name: 'Down Postgres',
          description: 'Offline warehouse',
          source: 'connection',
          available: false,
          tables_count: null,
          knowledge_editable: true,
          engine: 'postgres',
        },
      ],
    })
    assert.match(unavailableHtml, /Database unavailable/)

    const emptyDbHtml = await renderWithProviders(vite, React.createElement(Ask), {
      route: '/ask',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
      databases: [],
    })
    assert.match(emptyDbHtml, /No databases available for your organization/)
  })

  it('never exposes protected rows in Receipt or ReviewDetail on BLOCK and marks off checks as NOT RUN', async () => {
    const { Receipt } = await vite.load('/src/components/Receipt.tsx')
    const { TrustCheckList } = await vite.load('/src/components/TrustCheckList.tsx')
    const { normalizeAskChecks } = await vite.load('/src/lib/trustChecks.ts')

    const blockedAsk = {
      ask_id: 'ask_blk_1',
      question: 'Dump customer SSNs',
      database_id: 'olist',
      level: 'reject',
      decision: 'BLOCK',
      receipt_id: 'rcpt_blk_1',
      approval_status: 'not_required',
      reasons: [{ code: 'policy_violation', text: 'Restricted column customers.ssn' }],
      answer_text: '999-00-SECRET',
      columns: ['ssn'],
      rows: [['999-00-SECRET']],
      row_count: 1,
      sql: 'SELECT ssn FROM customers',
      groups: [],
      attempts: [],
      n_attempts: 1,
      n_cannot_answer: 0,
      n_failed: 0,
      checks: [
        { key: 'authorized_columns', name: 'Permitted columns', category: 'permission', status: 'fail', severity: 'block', detail: 'customers.ssn blocked' },
        { key: 'contract_filters', name: 'Required filters', category: 'semantic', status: 'off', severity: null, detail: 'Not applicable' },
      ],
      options: null,
      missing: null,
      tables_available: null,
      knowledge_used: [],
      tested_trust: null,
      model: 'qwen',
      model_label: 'Qwen',
      latency_ms: 95,
      created_at: '2026-01-01T00:00:00Z',
      review_id: null,
      flagged: false,
      flag_note: null,
      trust: {
        decision: 'BLOCK',
        rules_version: 'rules_v2',
        missing: [],
        challenger_view: null,
        challenger_review: null,
        verifier: { supported: false, answer_summary: 'Withheld', issues: [{ kind: 'policy', detail: 'Blocked column' }], needs_human_review: false },
      },
    }

    const receiptHtml = await renderWithProviders(
      vite,
      React.createElement(Receipt, { ask: blockedAsk, onClose: () => {} }),
      { route: '/ask', me: buildMe(), org: buildOrg('analyst') },
    )
    assert.match(receiptHtml, /Blocked by trust engine/)
    assert.equal(receiptHtml.includes('999-00-SECRET'), false)
    assert.equal(receiptHtml.includes('SELECT ssn FROM customers'), false)
    assert.match(receiptHtml, /NOT RUN/)

    const checksHtml = await renderWithProviders(
      vite,
      React.createElement(TrustCheckList, {
        checks: normalizeAskChecks([{ key: 'c1', name: 'Filter', category: 'semantic', status: 'off', detail: 'Not run' }]),
      }),
    )
    assert.match(checksHtml, /NOT RUN/)
    assert.equal(checksHtml.includes('>PASS<'), false)
  })

  it('gates privileged screens (AuditLog, Connections, Profiles, Contracts) and preserves Landing hero accessibility label', async () => {
    const [
      { default: AuditLog },
      { default: Connections },
      { default: Profiles },
      { default: Landing },
    ] = await Promise.all([
      vite.load('/src/screens/AuditLog.tsx'),
      vite.load('/src/screens/Connections.tsx'),
      vite.load('/src/screens/Profiles.tsx'),
      vite.load('/src/screens/Landing.tsx'),
    ])

    const auditDeniedHtml = await renderWithProviders(vite, React.createElement(AuditLog), {
      route: '/audit',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
    })
    assert.match(auditDeniedHtml, /Only organization approvers and owners can view the audit log/)

    const auditAllowedHtml = await renderWithProviders(vite, React.createElement(AuditLog), {
      route: '/audit',
      me: buildMe({ role: 'analyst', orgRole: 'approver' }),
      org: buildOrg('approver'),
    })
    assert.match(auditAllowedHtml, /Audit Log/)
    assert.match(auditAllowedHtml, /Trust runs/)

    const connDeniedHtml = await renderWithProviders(vite, React.createElement(Connections), {
      route: '/connections',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
    })
    assert.match(connDeniedHtml, /Only organization owners/)

    const connOwnerHtml = await renderWithProviders(vite, React.createElement(Connections), {
      route: '/connections',
      me: buildMe({ role: 'analyst', orgRole: 'owner' }),
      org: buildOrg('owner'),
    })
    assert.match(connOwnerHtml, /PostgreSQL/)
    assert.match(connOwnerHtml, /Snowflake/)
    assert.match(connOwnerHtml, /BigQuery/)
    assert.match(connOwnerHtml, /Databricks/)

    const profilesAnalystHtml = await renderWithProviders(vite, React.createElement(Profiles), {
      route: '/profiles',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
    })
    assert.equal(profilesAnalystHtml.includes('New draft profile'), false)

    const profilesOwnerHtml = await renderWithProviders(vite, React.createElement(Profiles), {
      route: '/profiles',
      me: buildMe({ role: 'analyst', orgRole: 'owner' }),
      org: buildOrg('owner'),
    })
    assert.match(profilesOwnerHtml, /New draft profile/)

    const landingHtml = await renderWithProviders(vite, React.createElement(Landing), { route: '/' })
    assert.match(landingHtml, /aria-label="The trust layer for AI-generated analytics\."/)
    assert.equal(landingHtml.includes('writes the SQL eight times'), false)
  })

  it('respects draft/import permissions on Contracts and renders connected warehouse engines in DatabasePicker', async () => {
    const [{ default: Contracts }, { DatabasePicker }] = await Promise.all([
      vite.load('/src/screens/Contracts.tsx'),
      vite.load('/src/components/DatabasePicker.tsx'),
    ])

    const contractsViewerHtml = await renderWithProviders(vite, React.createElement(Contracts), {
      route: '/contracts',
      me: buildMe({ role: 'analyst', orgRole: 'viewer' }),
      org: buildOrg('viewer'),
    })
    assert.equal(contractsViewerHtml.includes('Draft a semantic contract'), false)
    assert.equal(contractsViewerHtml.includes('Import contracts'), false)

    const contractsAnalystHtml = await renderWithProviders(vite, React.createElement(Contracts), {
      route: '/contracts',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
    })
    assert.match(contractsAnalystHtml, /Draft a semantic contract/)
    assert.match(contractsAnalystHtml, /Import contracts/)

    const pickerHtml = await renderWithProviders(vite, React.createElement(DatabasePicker, { disabled: false }), {
      route: '/ask',
      me: buildMe({ role: 'analyst', orgRole: 'analyst' }),
      org: buildOrg('analyst'),
      databases: [
        {
          id: 'wh_sf',
          name: 'Finance Snowflake',
          description: 'Production Snowflake warehouse',
          source: 'connection',
          available: true,
          tables_count: 19,
          knowledge_editable: true,
          engine: 'snowflake',
        },
      ],
    })
    assert.match(pickerHtml, /Finance Snowflake \(Snowflake connection\)/)
    assert.match(pickerHtml, /\.parquet/)
  })
})
