// Organization Settings: org role & permissions overview, effective data access viewer,
// member/role management, API key lifecycle, and visual + JSON data access policies.

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { SsoSettings } from '../components/SsoSettings'
import { api, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import { ORG_ROLE_LABELS, PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import type {
  ApiKeyRow,
  DatabaseAccessResponse,
  DatabaseSchema,
  DataPolicy,
  Member,
  OrgRole,
} from '../lib/types'

export type OrgSection = 'overview' | 'members' | 'keys' | 'policies'

const ROLES: OrgRole[] = ['owner', 'approver', 'analyst', 'viewer']
const inputCls =
  'rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'

export default function OrgSettings({ section = 'overview' }: { section?: OrgSection }) {
  const { me, org, can } = useSession()
  const [error, setError] = useState<string | null>(null)

  const canMembers = can(PERMS.MANAGE_MEMBERS)
  const canKeys = can(PERMS.MANAGE_KEYS)
  const canPolicies = can(PERMS.MANAGE_POLICIES)

  const tabs: { id: OrgSection; to: string; label: string; show: boolean }[] = [
    { id: 'overview', to: '/organization', label: 'Overview & access', show: true },
    { id: 'members', to: '/organization/members', label: 'Members & roles', show: canMembers },
    { id: 'keys', to: '/organization/api-keys', label: 'API keys', show: canKeys },
    { id: 'policies', to: '/organization/policies', label: 'Data policies', show: canPolicies },
  ]

  return (
    <div className="mx-auto max-w-[76rem] space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Organization</h1>
          <p className="mt-1 text-sm text-muted">
            {org ? (
              <>
                <b className="text-ink">{org.org.name}</b> (<span className="font-mono">{org.org.id}</span>) · Your role:{' '}
                <b className="text-ink">{ORG_ROLE_LABELS[org.role]?.label ?? org.role}</b>
              </>
            ) : (
              'Loading organization...'
            )}
          </p>
        </div>

        <nav className="flex flex-wrap gap-2 text-xs">
          {tabs
            .filter((t) => t.show)
            .map((t) => (
              <Link
                key={t.id}
                to={t.to}
                className={`rounded-full px-3.5 py-1.5 font-medium ${
                  section === t.id ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'
                }`}
              >
                {t.label}
              </Link>
            ))}
        </nav>
      </div>

      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{error}</p>}

      {section === 'overview' && <OverviewSection onError={setError} />}
      {section === 'members' &&
        (canMembers ? (
          <>
            <Members myId={me?.user.id ?? ''} />
            <SsoSettings />
          </>
        ) : (
          <PermissionGateMessage title="Members and roles" message="Only organization owners can manage members and roles." />
        ))}
      {section === 'keys' &&
        (canKeys ? (
          <ApiKeys />
        ) : (
          <PermissionGateMessage title="API keys" message="Only organization owners can create or revoke API keys." />
        ))}
      {section === 'policies' &&
        (canPolicies ? (
          <PolicyEditor />
        ) : (
          <PermissionGateMessage title="Data policies" message="Only organization owners can edit database access policies." />
        ))}
    </div>
  )
}

function PermissionGateMessage({ title, message }: { title: string; message: string }) {
  return (
    <div className="rounded-2xl border border-line bg-surface p-6">
      <h2 className="text-lg font-semibold">{title}</h2>
      <p className="mt-1 text-sm text-muted">{message}</p>
    </div>
  )
}

function OverviewSection({ onError }: { onError: (msg: string | null) => void }) {
  const { org, can } = useSession()
  const { databases, current } = useDatabase()
  const [selectedDb, setSelectedDb] = useState('')
  const [access, setAccess] = useState<DatabaseAccessResponse | null>(null)
  const [loadedDb, setLoadedDb] = useState('')

  const targetDb =
    selectedDb && (databases ?? []).some((d) => d.id === selectedDb)
      ? selectedDb
      : current?.id ?? databases?.[0]?.id ?? ''
  const accessLoading = Boolean(targetDb) && loadedDb !== targetDb

  useEffect(() => {
    if (!targetDb) return
    let cancelled = false
    api
      .databaseAccess(targetDb)
      .then((res) => {
        if (!cancelled) {
          setAccess(res)
          onError(null)
        }
      })
      .catch((e) => {
        if (!cancelled) onError(describeError(e, 'Could not load effective data access').text)
      })
      .finally(() => {
        if (!cancelled) setLoadedDb(targetDb)
      })
    return () => {
      cancelled = true
    }
  }, [targetDb, onError])

  return (
    <div className="space-y-6">
      {org && (
        <section className="rounded-2xl border border-line bg-surface p-6">
          <h2 className="text-lg font-semibold">Role &amp; permissions</h2>
          <p className="mt-1 text-sm text-muted">{ORG_ROLE_LABELS[org.role]?.summary}</p>
          <div className="mt-4 flex flex-wrap gap-1.5">
            {org.permissions.map((perm) => (
              <span key={perm} className="rounded-md border border-line bg-surface-2 px-2.5 py-1 font-mono text-xs text-ink">
                {perm}
              </span>
            ))}
          </div>

          <div className="mt-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            {can(PERMS.MANAGE_CONNECTIONS) && (
              <QuickLink to="/connections" title="Data Connections" desc="Connect PostgreSQL, Snowflake, BigQuery, Databricks" />
            )}
            <QuickLink to="/profiles" title="Intelligence Profiles" desc="Inspect or govern agent roster and model policy" />
            {can(PERMS.READ_AUDIT) && (
              <QuickLink to="/audit" title="Audit Log" desc="Inspect append-only trust and governance trail" />
            )}
            {can(PERMS.MANAGE_POLICIES) && (
              <QuickLink to="/organization/policies" title="Data Policies" desc="Configure table/column RBAC and approved joins" />
            )}
          </div>
        </section>
      )}

      {/* Effective Database Access Viewer (available to every member) */}
      <section className="rounded-2xl border border-line bg-surface p-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold">Your effective database access</h2>
            <p className="mt-0.5 text-xs text-muted">
              Tables and columns your role can read under the organization&apos;s active data policy (GET /api/databases/&#123;id&#125;/access).
            </p>
          </div>
          <select
            aria-label="Database access selector"
            value={targetDb}
            onChange={(e) => setSelectedDb(e.target.value)}
            className={inputCls}
          >
            {(databases ?? []).map((d) => (
              <option key={d.id} value={d.id} disabled={!d.available}>
                {d.name} ({d.engine ?? 'sqlite'})
              </option>
            ))}
          </select>
        </div>

        {accessLoading && <p className="mt-4 text-sm text-muted">Loading access matrix...</p>}
        {!accessLoading && access && (
          <div className="mt-4 space-y-3">
            <div className="flex flex-wrap gap-4 text-xs text-muted">
              <span>Role: <b className="text-ink">{access.role}</b></span>
              <span>Row cap: <b className="font-mono text-ink">{access.max_rows.toLocaleString('en-US')}</b></span>
              <span>Visible tables: <b className="font-mono text-ink">{Object.keys(access.tables).length}</b></span>
            </div>
            <div className="grid gap-3 md:grid-cols-2">
              {Object.entries(access.tables).map(([table, cols]) => (
                <div key={table} className="rounded-xl border border-line bg-surface-2 p-3">
                  <div className="font-mono text-xs font-bold text-ink">{table}</div>
                  <div className="mt-1.5 flex flex-wrap gap-1">
                    {cols.map((c) => (
                      <span key={c} className="rounded border border-line bg-surface px-1.5 py-0.5 font-mono text-[0.6875rem] text-muted">
                        {c}
                      </span>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </section>
    </div>
  )
}

function QuickLink({ to, title, desc }: { to: string; title: string; desc: string }) {
  return (
    <Link to={to} className="rounded-xl border border-line bg-surface-2 p-3.5 hover:border-brand">
      <div className="text-sm font-semibold text-ink">{title}</div>
      <div className="mt-1 text-xs text-muted">{desc}</div>
    </Link>
  )
}

function Members({ myId }: { myId: string }) {
  const [rows, setRows] = useState<Member[]>([])
  const [form, setForm] = useState({ name: '', email: '', password: '', role: 'analyst' as OrgRole })
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [toggleTarget, setToggleTarget] = useState<Member | null>(null)

  const load = useCallback(() => {
    api
      .members()
      .then((list) => {
        setRows(list)
        setErr(null)
      })
      .catch((e) => setErr(describeError(e, 'Could not load members').text))
  }, [])
  useEffect(load, [load])

  async function runChange(p: Promise<unknown>) {
    setErr(null)
    setBusy(true)
    try {
      await p
      load()
      notifyChanged()
    } catch (e) {
      setErr(describeError(e, 'Could not update member').text)
    } finally {
      setBusy(false)
    }
  }

  async function onAdd(e: FormEvent) {
    e.preventDefault()
    if (form.password.length < 8) {
      setErr('Password must be at least 8 characters.')
      return
    }
    await runChange(
      api.addMember(form).then(() => setForm({ name: '', email: '', password: '', role: 'analyst' })),
    )
  }

  return (
    <section className="rounded-2xl border border-line bg-surface p-6">
      <h2 className="text-lg font-semibold">Members &amp; roles</h2>
      <p className="mt-1 text-xs text-muted">
        You cannot change your own role or deactivate your own account; another owner must do so. The last active owner cannot be demoted or turned off.
      </p>

      <div className="mt-4 overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-line text-left text-xs text-muted">
              <th className="py-2 pr-4 font-medium">Member</th>
              <th className="py-2 pr-4 font-medium">Role</th>
              <th className="py-2 pr-4 font-medium">Status</th>
              <th className="py-2 pr-4 font-medium">Joined</th>
              <th className="py-2 text-right font-medium">Actions</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((m) => {
              const isSelf = m.id === myId
              return (
                <tr key={m.id} className="border-b border-line/60 last:border-b-0">
                  <td className="py-3 pr-4">
                    <div className={m.active ? 'font-medium text-ink' : 'text-muted line-through'}>
                      {m.name} {isSelf && <span className="ml-1 text-xs text-brand-text">(you)</span>}
                    </div>
                    <div className="text-xs text-muted">{m.email}</div>
                  </td>
                  <td className="py-3 pr-4">
                    <select
                      value={m.org_role}
                      disabled={isSelf || busy}
                      onChange={(e) => void runChange(api.changeMember(m.id, { role: e.target.value as OrgRole }))}
                      className={`${inputCls} disabled:opacity-50`}
                    >
                      {ROLES.map((r) => (
                        <option key={r} value={r}>
                          {r}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="py-3 pr-4 text-xs">
                    <span className={m.active ? 'text-lv-green' : 'text-lv-red'}>{m.active ? 'Active' : 'Inactive'}</span>
                  </td>
                  <td className="py-3 pr-4 text-xs text-muted">{formatDate(m.created_at)}</td>
                  <td className="py-3 text-right">
                    {isSelf ? (
                      <span className="text-xs text-muted">Self-protected</span>
                    ) : (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => {
                          if (m.active) setToggleTarget(m)
                          else void runChange(api.changeMember(m.id, { active: true }))
                        }}
                        className="rounded-lg border border-line px-3 py-1 text-xs text-ink hover:border-brand disabled:opacity-50"
                      >
                        {m.active ? 'Deactivate' : 'Reactivate'}
                      </button>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      <form onSubmit={(e) => void onAdd(e)} className="mt-6 border-t border-line pt-5">
        <div className="mb-3 text-sm font-semibold">Add organization member</div>
        <div className="flex flex-wrap gap-2">
          <input
            placeholder="Full name"
            required
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
            className={inputCls}
          />
          <input
            type="email"
            placeholder="Email"
            required
            value={form.email}
            onChange={(e) => setForm({ ...form, email: e.target.value })}
            className={inputCls}
          />
          <input
            type="password"
            placeholder="Initial password (min 8 chars)"
            required
            minLength={8}
            value={form.password}
            onChange={(e) => setForm({ ...form, password: e.target.value })}
            className={inputCls}
          />
          <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value as OrgRole })} className={inputCls}>
            {ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
          <button
            type="submit"
            disabled={busy}
            className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
          >
            Add member
          </button>
        </div>
      </form>
      {err && <p className="mt-3 text-sm text-lv-red">{err}</p>}

      <ConfirmDialog
        open={toggleTarget !== null}
        title="Deactivate member?"
        message={
          toggleTarget
            ? `Turn off ${toggleTarget.name} (${toggleTarget.email})? All active sessions for this user are ended immediately.`
            : ''
        }
        confirmLabel="Deactivate"
        destructive
        busy={busy}
        onConfirm={() => {
          const t = toggleTarget
          setToggleTarget(null)
          if (t) void runChange(api.changeMember(t.id, { active: false }))
        }}
        onCancel={() => setToggleTarget(null)}
      />
    </section>
  )
}

function ApiKeys() {
  const [rows, setRows] = useState<ApiKeyRow[]>([])
  const [name, setName] = useState('')
  const [role, setRole] = useState<'analyst' | 'viewer'>('analyst')
  const [fresh, setFresh] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const [revokeTarget, setRevokeTarget] = useState<ApiKeyRow | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(() => {
    api
      .apiKeys()
      .then((list) => {
        setRows(list)
        setErr(null)
      })
      .catch((e) => setErr(describeError(e, 'Could not load API keys').text))
  }, [])
  useEffect(load, [load])

  async function create(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setErr(null)
    setBusy(true)
    try {
      const made = await api.createApiKey(name.trim() || 'API key', role)
      setFresh(made.key ?? null)
      setCopied(false)
      setName('')
      load()
    } catch (error) {
      setErr(describeError(error, 'Could not create API key').text)
    } finally {
      setBusy(false)
    }
  }

  async function confirmRevoke() {
    if (!revokeTarget) return
    setBusy(true)
    setErr(null)
    try {
      await api.revokeApiKey(revokeTarget.id)
      setRevokeTarget(null)
      load()
    } catch (error) {
      setErr(describeError(error, 'Could not revoke API key').text)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="space-y-5 rounded-2xl border border-line bg-surface p-6">
      <div>
        <h2 className="text-lg font-semibold">API Keys</h2>
        <p className="mt-1 text-xs text-muted">
          Service credentials for calling <code className="font-mono">POST /v1/verify</code> and API endpoints. API keys are limited to{' '}
          <code className="font-mono">analyst</code> or <code className="font-mono">viewer</code> and can never approve contracts, resolve reviews, or manage organization settings.
        </p>
      </div>

      {fresh && (
        <div className="rounded-xl border border-lv-yellow/60 bg-lv-yellow-tint p-4 text-xs">
          <div className="font-bold text-lv-yellow">Copy this API key now — it will never be shown again:</div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="flex-1 break-all rounded bg-bg px-3 py-2 font-mono text-ink">{fresh}</code>
            <button
              type="button"
              onClick={() => {
                void navigator.clipboard.writeText(fresh).then(() => setCopied(true)).catch(() => undefined)
              }}
              className="rounded-lg bg-accent px-3 py-2 font-bold text-on-accent"
            >
              {copied ? 'Copied' : 'Copy key'}
            </button>
            <button type="button" onClick={() => setFresh(null)} className="rounded-lg border border-line px-3 py-2 text-muted hover:text-ink">
              Dismiss
            </button>
          </div>
        </div>
      )}

      <ul className="divide-y divide-line rounded-xl border border-line bg-surface-2 text-sm">
        {rows.length === 0 && <li className="p-4 text-xs text-muted">No API keys created yet.</li>}
        {rows.map((k) => (
          <li key={k.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
            <span className="font-medium text-ink">{k.name}</span>
            <span className="font-mono text-xs text-muted">{k.prefix}...</span>
            <span className="text-xs text-muted">Created {formatDate(k.created_at)}</span>
            <span className={`text-xs ${k.revoked_at ? 'text-lv-red' : 'text-muted'}`}>
              {k.revoked_at ? `Revoked ${formatDate(k.revoked_at)}` : k.last_used_at ? `Last used ${formatDate(k.last_used_at)}` : 'Never used'}
            </span>
            {!k.revoked_at && (
              <button
                type="button"
                onClick={() => setRevokeTarget(k)}
                className="ml-auto rounded-lg border border-lv-red/60 px-3 py-1 text-xs text-lv-red hover:bg-lv-red-tint"
              >
                Revoke
              </button>
            )}
          </li>
        ))}
      </ul>

      <form onSubmit={(e) => void create(e)} className="flex flex-wrap gap-2">
        <input placeholder="Key name (e.g. CI Verification Agent)" value={name} onChange={(e) => setName(e.target.value)} className={inputCls} />
        <select value={role} onChange={(e) => setRole(e.target.value as 'analyst' | 'viewer')} className={inputCls}>
          <option value="analyst">analyst</option>
          <option value="viewer">viewer</option>
        </select>
        <button type="submit" disabled={busy} className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-50">
          Create API key
        </button>
      </form>

      {err && <p className="text-sm text-lv-red">{err}</p>}

      <ConfirmDialog
        open={revokeTarget !== null}
        title="Revoke API key?"
        message={
          revokeTarget
            ? `Revoke "${revokeTarget.name}" (${revokeTarget.prefix}...)? Any integration using this key will immediately receive 401 Unauthorized.`
            : ''
        }
        confirmLabel="Revoke key"
        destructive
        busy={busy}
        onConfirm={() => void confirmRevoke()}
        onCancel={() => setRevokeTarget(null)}
      />
    </section>
  )
}

function PolicyEditor() {
  const { databases, current } = useDatabase()
  const [selectedDb, setSelectedDb] = useState('')
  const targetDb =
    selectedDb && (databases ?? []).some((d) => d.id === selectedDb)
      ? selectedDb
      : current?.id ?? databases?.[0]?.id ?? ''

  const [policy, setPolicy] = useState<DataPolicy | null>(null)
  const [schema, setSchema] = useState<DatabaseSchema | null>(null)
  const [custom, setCustom] = useState(false)
  const [rawMode, setRawMode] = useState(false)
  const [rawText, setRawText] = useState('')
  const [newJoin, setNewJoin] = useState('')

  const [loadedDb, setLoadedDb] = useState('')
  const [saving, setSaving] = useState(false)
  const [problems, setProblems] = useState<string[]>([])
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const loading = Boolean(targetDb) && loadedDb !== targetDb

  useEffect(() => {
    if (!targetDb) return
    let cancelled = false
    Promise.all([api.policy(targetDb), api.schema(targetDb).catch(() => null)])
      .then(([pRes, sRes]) => {
        if (cancelled) return
        setPolicy(pRes.policy)
        setRawText(JSON.stringify(pRes.policy, null, 2))
        setCustom(pRes.custom)
        setSchema(sRes)
        setProblems([])
        setMsg(null)
      })
      .catch((e) => {
        if (!cancelled) setMsg({ ok: false, text: describeError(e, 'Could not load policy').text })
      })
      .finally(() => {
        if (!cancelled) setLoadedDb(targetDb)
      })
    return () => {
      cancelled = true
    }
  }, [targetDb])

  function syncPolicy(next: DataPolicy) {
    setPolicy(next)
    setRawText(JSON.stringify(next, null, 2))
  }

  function toggleTableRole(table: string, role: OrgRole) {
    if (!policy) return
    const rule = policy.tables[table] ?? { roles: [], restricted_columns: {} }
    const has = rule.roles.includes(role)
    const nextRoles = has ? rule.roles.filter((r) => r !== role) : [...rule.roles, role]
    const nextTables = { ...policy.tables, [table]: { ...rule, roles: nextRoles } }
    syncPolicy({ ...policy, tables: nextTables })
  }

  function toggleRestrictedCol(table: string, col: string, role: OrgRole) {
    if (!policy) return
    const rule = policy.tables[table] ?? { roles: [], restricted_columns: {} }
    const currentRoles = rule.restricted_columns[col]
    if (!currentRoles) {
      // Newly restrict column to this role
      syncPolicy({
        ...policy,
        tables: {
          ...policy.tables,
          [table]: { ...rule, restricted_columns: { ...rule.restricted_columns, [col]: [role] } },
        },
      })
      return
    }
    const nextColRoles = currentRoles.includes(role) ? currentRoles.filter((r) => r !== role) : [...currentRoles, role]
    syncPolicy({
      ...policy,
      tables: {
        ...policy.tables,
        [table]: { ...rule, restricted_columns: { ...rule.restricted_columns, [col]: nextColRoles } },
      },
    })
  }

  function unrestrictColumn(table: string, col: string) {
    if (!policy) return
    const rule = policy.tables[table]
    if (!rule) return
    const nextCols = { ...rule.restricted_columns }
    delete nextCols[col]
    syncPolicy({
      ...policy,
      tables: { ...policy.tables, [table]: { ...rule, restricted_columns: nextCols } },
    })
  }

  async function save() {
    if (!targetDb || !policy) return
    setSaving(true)
    setProblems([])
    setMsg(null)
    try {
      const payload: DataPolicy = rawMode ? (JSON.parse(rawText) as DataPolicy) : policy
      const saved = await api.putPolicy(targetDb, payload)
      syncPolicy(saved.policy)
      setCustom(saved.custom)
      setMsg({ ok: true, text: 'Policy saved. Cached answers for this database were invalidated.' })
    } catch (e) {
      if (e instanceof SyntaxError) {
        setMsg({ ok: false, text: 'Raw JSON is invalid.' })
      } else {
        const d = describeError(e, 'Could not save policy')
        setProblems(d.problems)
        setMsg({ ok: false, text: d.text })
      }
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="space-y-5 rounded-2xl border border-line bg-surface p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">Database Data Access Policy</h2>
          <p className="mt-0.5 text-xs text-muted">
            {custom ? 'Custom organization policy active.' : 'Using default policy (all tables/columns readable up to 1,000 rows).'}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Policy database selector"
            value={targetDb}
            onChange={(e) => setSelectedDb(e.target.value)}
            className={inputCls}
          >
            {(databases ?? []).map((d) => (
              <option key={d.id} value={d.id} disabled={!d.available}>
                {d.name} ({d.engine ?? 'sqlite'})
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => setRawMode((v) => !v)}
            className="rounded-lg border border-line px-3 py-2 text-xs text-ink hover:border-brand"
          >
            {rawMode ? 'Visual editor' : 'Raw JSON'}
          </button>
        </div>
      </div>

      {loading && <p className="text-sm text-muted">Loading policy &amp; schema...</p>}

      {!loading && policy && (
        <>
          {rawMode ? (
            <textarea
              rows={14}
              value={rawText}
              onChange={(e) => setRawText(e.target.value)}
              spellCheck={false}
              className="w-full rounded-xl border border-line bg-bg p-4 font-mono text-xs text-ink focus:border-brand focus:outline-none"
            />
          ) : (
            <div className="space-y-5">
              {/* Global Policy Controls */}
              <div className="grid gap-4 sm:grid-cols-3">
                <label className="flex items-start gap-2.5 rounded-xl border border-line bg-surface-2 p-3 text-sm">
                  <input
                    type="checkbox"
                    checked={policy.default_allow}
                    onChange={(e) => syncPolicy({ ...policy, default_allow: e.target.checked })}
                    className="mt-0.5 h-4 w-4 accent-[var(--color-accent)]"
                  />
                  <span>
                    <span className="font-medium text-ink">Allow unlisted tables</span>
                    <span className="mt-0.5 block text-xs text-muted">default_allow</span>
                  </span>
                </label>

                <label className="flex items-start gap-2.5 rounded-xl border border-line bg-surface-2 p-3 text-sm">
                  <input
                    type="checkbox"
                    checked={policy.allow_cross_join}
                    onChange={(e) => syncPolicy({ ...policy, allow_cross_join: e.target.checked })}
                    className="mt-0.5 h-4 w-4 accent-[var(--color-accent)]"
                  />
                  <span>
                    <span className="font-medium text-ink">Allow cross joins</span>
                    <span className="mt-0.5 block text-xs text-muted">Not recommended</span>
                  </span>
                </label>

                <label className="block rounded-xl border border-line bg-surface-2 p-3 text-sm">
                  <span className="text-xs text-muted">Max rows per query (1-10,000)</span>
                  <input
                    type="number"
                    min={1}
                    max={10000}
                    value={policy.max_rows}
                    onChange={(e) => syncPolicy({ ...policy, max_rows: Math.max(1, Math.min(10000, Number(e.target.value) || 1)) })}
                    className={`${inputCls} mt-1 w-full font-mono`}
                  />
                </label>
              </div>

              {/* Approved joins */}
              <div className="rounded-xl border border-line bg-surface-2 p-4">
                <div className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Approved joins</div>
                <div className="flex flex-wrap gap-2">
                  {policy.approved_joins.length === 0 && (
                    <span className="text-xs text-muted">None specified (inferred/foreign-key joins used).</span>
                  )}
                  {policy.approved_joins.map((j) => (
                    <span key={j} className="inline-flex items-center gap-2 rounded-lg border border-line bg-surface px-2.5 py-1 font-mono text-xs text-ink">
                      {j}
                      <button
                        type="button"
                        onClick={() => syncPolicy({ ...policy, approved_joins: policy.approved_joins.filter((x) => x !== j) })}
                        className="text-muted hover:text-lv-red"
                        aria-label={`Remove join ${j}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
                <div className="mt-3 flex gap-2">
                  <input
                    value={newJoin}
                    onChange={(e) => setNewJoin(e.target.value)}
                    placeholder="orders.customer_id = customers.customer_id"
                    className={`${inputCls} flex-1 font-mono text-xs`}
                  />
                  <button
                    type="button"
                    onClick={() => {
                      if (!newJoin.trim()) return
                      syncPolicy({ ...policy, approved_joins: [...policy.approved_joins, newJoin.trim()] })
                      setNewJoin('')
                    }}
                    className="rounded-lg border border-line px-3 py-1.5 text-xs text-ink hover:border-brand"
                  >
                    Add join
                  </button>
                </div>
              </div>

              {/* Per-Table Access Rules */}
              {schema && schema.tables.length > 0 && (
                <div className="space-y-3">
                  <div className="text-xs font-bold uppercase tracking-wider text-muted">Table &amp; column restrictions</div>
                  {schema.tables.map((t) => {
                    const rule = policy.tables[t.name] ?? { roles: [], restricted_columns: {} }
                    return (
                      <div key={t.name} className="rounded-xl border border-line bg-surface-2 p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-mono text-sm font-bold text-ink">{t.name}</span>
                          <div className="flex flex-wrap items-center gap-2 text-xs">
                            <span className="text-muted">Table roles (empty = all):</span>
                            {ROLES.map((r) => (
                              <label key={r} className="flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  checked={rule.roles.includes(r)}
                                  onChange={() => toggleTableRole(t.name, r)}
                                  className="accent-[var(--color-accent)]"
                                />
                                <span>{r}</span>
                              </label>
                            ))}
                          </div>
                        </div>

                        <div className="mt-3 flex flex-wrap gap-2">
                          {t.columns.map((c) => {
                            const restrictedTo = rule.restricted_columns[c.name]
                            return (
                              <div
                                key={c.name}
                                className={`rounded-lg border px-2.5 py-1.5 text-xs ${
                                  restrictedTo ? 'border-lv-yellow/50 bg-lv-yellow-tint/30' : 'border-line bg-surface'
                                }`}
                              >
                                <div className="flex items-center gap-2">
                                  <span className="font-mono text-ink">{c.name}</span>
                                  {restrictedTo ? (
                                    <button
                                      type="button"
                                      onClick={() => unrestrictColumn(t.name, c.name)}
                                      className="text-[0.65rem] text-lv-yellow hover:underline"
                                    >
                                      Unrestrict
                                    </button>
                                  ) : (
                                    <button
                                      type="button"
                                      onClick={() => toggleRestrictedCol(t.name, c.name, 'owner')}
                                      className="text-[0.65rem] text-muted hover:text-ink"
                                    >
                                      Restrict
                                    </button>
                                  )}
                                </div>
                                {restrictedTo && (
                                  <div className="mt-1 flex flex-wrap gap-1.5 text-[0.6875rem]">
                                    {ROLES.map((r) => (
                                      <label key={r} className="flex items-center gap-1">
                                        <input
                                          type="checkbox"
                                          checked={restrictedTo.includes(r)}
                                          onChange={() => toggleRestrictedCol(t.name, c.name, r)}
                                          className="accent-[var(--color-accent)]"
                                        />
                                        <span>{r}</span>
                                      </label>
                                    ))}
                                  </div>
                                )}
                              </div>
                            )
                          })}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )}

          {problems.length > 0 && (
            <div className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-3 text-xs text-lv-red">
              <div className="font-semibold">Policy validation failed:</div>
              <ul className="mt-1 list-disc pl-5">
                {problems.map((p) => (
                  <li key={p}>{p}</li>
                ))}
              </ul>
            </div>
          )}

          {msg && (
            <p className={`text-sm ${msg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{msg.text}</p>
          )}

          <button
            type="button"
            disabled={saving}
            onClick={() => void save()}
            className="rounded-lg bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
          >
            {saving ? 'Saving policy...' : 'Save policy'}
          </button>
        </>
      )}
    </section>
  )
}
