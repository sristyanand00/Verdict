// Enterprise Data Connections: PostgreSQL, Snowflake, BigQuery, Databricks.
// Owners create, test, and delete encrypted tenant connections. Settings are never returned or stored locally.

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { EngineBadge } from '../components/StatusBadge'
import { api, notifyChanged } from '../lib/api'
import {
  ENGINE_META,
  emptyConnectionDraft,
  validateAndBuildConnection,
  type ConnectionDraft,
} from '../lib/connections'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import { PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import type { ConnectionEngine, ConnectionInfo, ConnectionTestResult } from '../lib/types'

const ENGINES: ConnectionEngine[] = ['postgres', 'snowflake', 'bigquery', 'databricks']
const inputCls =
  'mt-1 w-full rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'

export default function Connections() {
  const { can } = useSession()
  const { reload: reloadDatabases } = useDatabase()
  const canManage = can(PERMS.MANAGE_CONNECTIONS)

  const [rows, setRows] = useState<ConnectionInfo[] | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [draft, setDraft] = useState<ConnectionDraft>(() => emptyConnectionDraft('postgres'))
  const [revealSecret, setRevealSecret] = useState(false)
  const [validationErrors, setValidationErrors] = useState<string[]>([])
  const [creating, setCreating] = useState(false)
  const [formMsg, setFormMsg] = useState<{ ok: boolean; title: string; text: string } | null>(null)

  const [testingId, setTestingId] = useState<string | null>(null)
  const [testResults, setTestResults] = useState<Record<string, ConnectionTestResult>>({})
  const [actionError, setActionError] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<ConnectionInfo | null>(null)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    api
      .connections()
      .then((list) => {
        setRows(list)
        setLoadError(null)
      })
      .catch((e) => {
        setLoadError(describeError(e, 'Could not load connections').text)
      })
      .finally(() => setLoading(false))
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function onCreate(e: FormEvent) {
    e.preventDefault()
    if (!canManage || creating) return
    setFormMsg(null)
    const { payload, errors } = validateAndBuildConnection(draft)
    if (errors.length > 0) {
      setValidationErrors(errors)
      return
    }
    setValidationErrors([])
    setCreating(true)
    try {
      const created = await api.createConnection(payload)
      // Wipe sensitive credential inputs immediately upon save
      setDraft(emptyConnectionDraft(draft.engine))
      setRevealSecret(false)
      setFormMsg({
        ok: true,
        title: 'Connection saved',
        text: `${created.name} (${ENGINE_META[created.engine].label}) was encrypted and registered. Run Test connectivity to verify access and discover tables.`,
      })
      load()
      await reloadDatabases()
      notifyChanged()
    } catch (err) {
      const d = describeError(err, 'Could not create connection')
      setFormMsg({ ok: false, title: d.title, text: d.text })
    } finally {
      setCreating(false)
    }
  }

  async function onTest(conn: ConnectionInfo) {
    if (!canManage || testingId) return
    setTestingId(conn.id)
    setActionError(null)
    try {
      const res = await api.testConnection(conn.id)
      setTestResults((prev) => ({ ...prev, [conn.id]: res }))
      load()
      await reloadDatabases()
      notifyChanged()
    } catch (err) {
      setActionError(describeError(err, `Failed testing ${conn.name}`).text)
    } finally {
      setTestingId(null)
    }
  }

  async function onConfirmDelete() {
    if (!deleteTarget || !canManage) return
    setDeleting(true)
    setActionError(null)
    try {
      await api.deleteConnection(deleteTarget.id)
      setTestResults((prev) => {
        const next = { ...prev }
        delete next[deleteTarget.id]
        return next
      })
      setDeleteTarget(null)
      load()
      await reloadDatabases()
      notifyChanged()
    } catch (err) {
      setActionError(describeError(err, 'Could not delete connection').text)
    } finally {
      setDeleting(false)
    }
  }

  const meta = ENGINE_META[draft.engine]

  return (
    <div className="mx-auto max-w-[74rem] space-y-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Data Connections</h1>
          <p className="mt-1 text-sm text-muted">
            Connect read-only enterprise databases and cloud warehouses. Credentials are encrypted with Fernet at rest and never returned by the API.
          </p>
        </div>
        <div className="flex flex-wrap gap-2 text-xs">
          <Link to="/data" className="rounded-lg border border-line px-3 py-1.5 text-ink hover:border-brand">
            Explore schemas & SQL
          </Link>
          {can(PERMS.MANAGE_POLICIES) && (
            <Link to="/organization/policies" className="rounded-lg border border-line px-3 py-1.5 text-ink hover:border-brand">
              Configure data policies
            </Link>
          )}
        </div>
      </div>

      {!canManage && (
        <div className="rounded-xl border border-line bg-surface p-4 text-sm text-muted">
          Only organization owners can add, test, or delete data connections. You can view your organization&apos;s connected sources below and query permitted tables on{' '}
          <Link to="/ask" className="text-brand-text hover:underline">
            Ask
          </Link>
          .
        </div>
      )}

      {loadError && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{loadError}</p>}
      {actionError && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{actionError}</p>}

      {/* Existing connections */}
      <section>
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-semibold">Configured connections {rows ? `(${rows.length})` : ''}</h2>
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="rounded-lg border border-line px-3 py-1 text-xs text-muted hover:border-brand hover:text-ink disabled:opacity-50"
          >
            {loading ? 'Refreshing...' : 'Refresh'}
          </button>
        </div>

        {loading && !rows && (
          <div className="space-y-3">
            {[1, 2].map((i) => (
              <div key={i} className="h-24 animate-pulse rounded-2xl border border-line bg-surface" />
            ))}
          </div>
        )}

        {rows && rows.length === 0 && (
          <div className="rounded-2xl border border-dashed border-line p-8 text-center">
            <div className="font-semibold text-ink">No enterprise connections configured</div>
            <p className="mx-auto mt-1 max-w-md text-sm text-muted">
              {canManage
                ? 'Add a PostgreSQL, Snowflake, BigQuery, or Databricks connection below using a read-only database role.'
                : 'Ask an organization owner to configure a warehouse connection.'}
            </p>
          </div>
        )}

        {rows && rows.length > 0 && (
          <ul className="space-y-3">
            {rows.map((conn) => {
              const latestTest = testResults[conn.id]
              const testing = testingId === conn.id
              return (
                <li key={conn.id} className="rounded-2xl border border-line bg-surface p-5">
                  <div className="flex flex-wrap items-start justify-between gap-4">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2.5">
                        <span className="text-base font-semibold text-ink">{conn.name}</span>
                        <EngineBadge engine={conn.engine} />
                        {conn.last_test_ok === true && (
                          <span className="rounded-full border border-lv-green/50 bg-lv-green-tint px-2.5 py-0.5 text-[0.7rem] font-semibold text-lv-green">
                            Connected
                          </span>
                        )}
                        {conn.last_test_ok === false && (
                          <span className="rounded-full border border-lv-red/50 bg-lv-red-tint px-2.5 py-0.5 text-[0.7rem] font-semibold text-lv-red">
                            Test failed
                          </span>
                        )}
                        {conn.last_test_ok === null && (
                          <span className="rounded-full border border-line bg-surface-2 px-2.5 py-0.5 text-[0.7rem] text-muted">
                            Not tested yet
                          </span>
                        )}
                      </div>
                      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
                        <span className="font-mono">id: {conn.id}</span>
                        <span>Added {formatDate(conn.created_at)}</span>
                        <span>{conn.last_tested_at ? `Last tested ${formatDate(conn.last_tested_at)}` : 'Never tested'}</span>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      <Link
                        to={`/ask?db=${encodeURIComponent(conn.id)}`}
                        className="rounded-lg border border-line px-3 py-1.5 text-xs font-medium text-ink hover:border-brand"
                      >
                        Ask
                      </Link>
                      {can(PERMS.MANAGE_POLICIES) && (
                        <Link
                          to={`/organization/policies?db=${encodeURIComponent(conn.id)}`}
                          className="rounded-lg border border-line px-3 py-1.5 text-xs font-medium text-ink hover:border-brand"
                        >
                          Data policy
                        </Link>
                      )}
                      {canManage && (
                        <>
                          <button
                            type="button"
                            disabled={testing}
                            onClick={() => void onTest(conn)}
                            className="rounded-lg bg-brand px-3.5 py-1.5 text-xs font-semibold text-on-brand disabled:opacity-50"
                          >
                            {testing ? 'Testing...' : 'Test connectivity'}
                          </button>
                          <button
                            type="button"
                            disabled={testing}
                            onClick={() => setDeleteTarget(conn)}
                            className="rounded-lg border border-lv-red/50 px-3 py-1.5 text-xs text-lv-red hover:bg-lv-red-tint disabled:opacity-50"
                          >
                            Delete
                          </button>
                        </>
                      )}
                    </div>
                  </div>

                  {latestTest && (
                    <div
                      className={`mt-4 rounded-xl border p-3 text-xs ${
                        latestTest.ok
                          ? 'border-lv-green/40 bg-lv-green-tint/50 text-ink'
                          : 'border-lv-red/40 bg-lv-red-tint/60 text-ink'
                      }`}
                    >
                      {latestTest.ok ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span>
                            <b className="text-lv-green">Connectivity verified.</b> Discovered{' '}
                            <span className="font-mono font-bold">{latestTest.tables}</span>{' '}
                            {latestTest.tables === 1 ? 'table' : 'tables'} via read-only probe.
                          </span>
                          <Link to="/data" className="text-brand-text hover:underline">
                            Inspect schema in Data
                          </Link>
                        </div>
                      ) : (
                        <div>
                          <b className="text-lv-red">Connection test failed:</b>{' '}
                          <span className="font-mono">{latestTest.error || 'Unknown error'}</span>
                        </div>
                      )}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        )}
      </section>

      {/* Add connection form (owners only) */}
      {canManage && (
        <section className="rounded-2xl border border-line bg-surface p-6">
          <div className="mb-5">
            <h2 className="text-lg font-semibold">Add enterprise connection</h2>
            <p className="mt-1 text-xs text-muted">
              Select an engine and supply a read-only database credential. After creation, run connectivity test and set a{' '}
              <Link to="/organization/policies" className="text-brand-text hover:underline">
                data access policy
              </Link>{' '}
              before analysts query it.
            </p>
          </div>

          <form onSubmit={(e) => void onCreate(e)} className="space-y-5">
            {/* Engine selector */}
            <div>
              <div className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted">Database engine</div>
              <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
                {ENGINES.map((eng) => {
                  const selected = draft.engine === eng
                  return (
                    <button
                      key={eng}
                      type="button"
                      onClick={() => {
                        setDraft((d) => ({ ...d, engine: eng }))
                        setValidationErrors([])
                        setFormMsg(null)
                      }}
                      className={`rounded-xl border px-3.5 py-2.5 text-left transition-colors ${
                        selected ? 'border-brand bg-brand/15 text-ink' : 'border-line bg-surface-2 text-muted hover:border-muted/50 hover:text-ink'
                      }`}
                    >
                      <div className="text-sm font-semibold">{ENGINE_META[eng].label}</div>
                      <div className="mt-0.5 text-[0.7rem] text-muted">{eng}</div>
                    </button>
                  )
                })}
              </div>
              <p className="mt-2 text-xs text-muted">
                {meta.notes} <span className="text-ink/80">{meta.readOnlyTip}</span>
              </p>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <label className="block text-sm sm:col-span-2">
                <span className="text-muted">Connection name</span>
                <input
                  value={draft.name}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                  placeholder={`e.g. Production ${meta.label}`}
                  className={inputCls}
                />
              </label>

              {draft.engine === 'postgres' && (
                <PostgresFields
                  value={draft.postgres}
                  reveal={revealSecret}
                  onToggleReveal={() => setRevealSecret((v) => !v)}
                  onChange={(postgres) => setDraft({ ...draft, postgres })}
                />
              )}

              {draft.engine === 'snowflake' && (
                <SnowflakeFields
                  value={draft.snowflake}
                  reveal={revealSecret}
                  onToggleReveal={() => setRevealSecret((v) => !v)}
                  onChange={(snowflake) => setDraft({ ...draft, snowflake })}
                />
              )}

              {draft.engine === 'bigquery' && (
                <BigQueryFields
                  value={draft.bigquery}
                  reveal={revealSecret}
                  onToggleReveal={() => setRevealSecret((v) => !v)}
                  onChange={(bigquery) => setDraft({ ...draft, bigquery })}
                />
              )}

              {draft.engine === 'databricks' && (
                <DatabricksFields
                  value={draft.databricks}
                  reveal={revealSecret}
                  onToggleReveal={() => setRevealSecret((v) => !v)}
                  onChange={(databricks) => setDraft({ ...draft, databricks })}
                />
              )}
            </div>

            {validationErrors.length > 0 && (
              <div className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">
                <div className="font-semibold">Fix these fields before submitting:</div>
                <ul className="mt-1 list-disc pl-5 text-xs">
                  {validationErrors.map((err) => (
                    <li key={err}>{err}</li>
                  ))}
                </ul>
              </div>
            )}

            {formMsg && (
              <div
                className={`rounded-xl border p-4 text-sm ${
                  formMsg.ok ? 'border-lv-green/50 bg-lv-green-tint text-ink' : 'border-lv-red/50 bg-lv-red-tint text-ink'
                }`}
              >
                <div className={`font-semibold ${formMsg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{formMsg.title}</div>
                <p className="mt-0.5 text-xs">{formMsg.text}</p>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-3">
              <button
                type="submit"
                disabled={creating}
                className="rounded-xl bg-accent px-5 py-2.5 text-sm font-bold text-on-accent disabled:opacity-50"
              >
                {creating ? 'Encrypting & saving...' : `Create ${meta.badge} connection`}
              </button>
              <span className="text-xs text-muted">Settings are encrypted server-side and never displayed again.</span>
            </div>
          </form>
        </section>
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete data connection?"
        message={
          deleteTarget
            ? `Remove "${deleteTarget.name}" (${ENGINE_META[deleteTarget.engine].label})? Encrypted credentials are permanently deleted and analysts will no longer be able to query this source.`
            : ''
        }
        confirmLabel="Delete connection"
        destructive
        busy={deleting}
        onConfirm={() => void onConfirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  )
}

function PostgresFields({
  value,
  reveal,
  onToggleReveal,
  onChange,
}: {
  value: ConnectionDraft['postgres']
  reveal: boolean
  onToggleReveal: () => void
  onChange: (next: ConnectionDraft['postgres']) => void
}) {
  return (
    <>
      <div className="flex items-center justify-between sm:col-span-2">
        <div className="inline-flex rounded-lg border border-line bg-surface-2 p-0.5 text-xs">
          <button
            type="button"
            onClick={() => onChange({ ...value, mode: 'fields' })}
            className={`rounded-md px-3 py-1 ${value.mode === 'fields' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            Host &amp; credentials
          </button>
          <button
            type="button"
            onClick={() => onChange({ ...value, mode: 'dsn' })}
            className={`rounded-md px-3 py-1 ${value.mode === 'dsn' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            Connection string (DSN)
          </button>
        </div>
        <button type="button" onClick={onToggleReveal} className="text-xs text-muted hover:text-ink">
          {reveal ? 'Hide secrets' : 'Show secrets'}
        </button>
      </div>

      {value.mode === 'dsn' ? (
        <label className="block text-sm sm:col-span-2">
          <span className="text-muted">PostgreSQL DSN</span>
          <input
            type={reveal ? 'text' : 'password'}
            autoComplete="off"
            value={value.dsn}
            onChange={(e) => onChange({ ...value, dsn: e.target.value })}
            placeholder="postgresql://verdict_ro:password@db.example.com:5432/analytics?sslmode=require"
            className={`${inputCls} font-mono`}
          />
        </label>
      ) : (
        <>
          <label className="block text-sm">
            <span className="text-muted">Host</span>
            <input
              value={value.host}
              onChange={(e) => onChange({ ...value, host: e.target.value })}
              placeholder="db.company.internal"
              className={inputCls}
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="block text-sm">
              <span className="text-muted">Port</span>
              <input
                value={value.port}
                onChange={(e) => onChange({ ...value, port: e.target.value })}
                placeholder="5432"
                className={`${inputCls} font-mono`}
              />
            </label>
            <label className="block text-sm">
              <span className="text-muted">SSL Mode</span>
              <select
                value={value.sslmode}
                onChange={(e) => onChange({ ...value, sslmode: e.target.value as ConnectionDraft['postgres']['sslmode'] })}
                className={inputCls}
              >
                <option value="require">require (TLS)</option>
                <option value="verify-ca">verify-ca</option>
                <option value="verify-full">verify-full</option>
                <option value="prefer">prefer (local only)</option>
                <option value="disable">disable (local only)</option>
              </select>
            </label>
          </div>
          <label className="block text-sm">
            <span className="text-muted">Database name</span>
            <input
              value={value.database}
              onChange={(e) => onChange({ ...value, database: e.target.value })}
              placeholder="analytics"
              className={inputCls}
            />
          </label>
          <label className="block text-sm">
            <span className="text-muted">Read-only user</span>
            <input
              value={value.user}
              onChange={(e) => onChange({ ...value, user: e.target.value })}
              placeholder="verdict_ro"
              className={inputCls}
            />
          </label>
          <label className="block text-sm sm:col-span-2">
            <span className="text-muted">Password</span>
            <input
              type={reveal ? 'text' : 'password'}
              autoComplete="new-password"
              value={value.password}
              onChange={(e) => onChange({ ...value, password: e.target.value })}
              placeholder="••••••••"
              className={inputCls}
            />
          </label>
        </>
      )}
    </>
  )
}

function SnowflakeFields({
  value,
  reveal,
  onToggleReveal,
  onChange,
}: {
  value: ConnectionDraft['snowflake']
  reveal: boolean
  onToggleReveal: () => void
  onChange: (next: ConnectionDraft['snowflake']) => void
}) {
  return (
    <>
      <label className="block text-sm">
        <span className="text-muted">Account identifier</span>
        <input
          value={value.account}
          onChange={(e) => onChange({ ...value, account: e.target.value })}
          placeholder="orgname-accountname"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">User</span>
        <input
          value={value.user}
          onChange={(e) => onChange({ ...value, user: e.target.value })}
          placeholder="VERDICT_RO"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Warehouse</span>
        <input
          value={value.warehouse}
          onChange={(e) => onChange({ ...value, warehouse: e.target.value })}
          placeholder="ANALYTICS_WH"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Database</span>
        <input
          value={value.database}
          onChange={(e) => onChange({ ...value, database: e.target.value })}
          placeholder="PROD_DW"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Schema</span>
        <input
          value={value.schema}
          onChange={(e) => onChange({ ...value, schema: e.target.value })}
          placeholder="PUBLIC"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Role (optional)</span>
        <input
          value={value.role}
          onChange={(e) => onChange({ ...value, role: e.target.value })}
          placeholder="VERDICT_READONLY"
          className={inputCls}
        />
      </label>

      <div className="flex items-center justify-between sm:col-span-2">
        <div className="inline-flex rounded-lg border border-line bg-surface-2 p-0.5 text-xs">
          <button
            type="button"
            onClick={() => onChange({ ...value, authKind: 'password' })}
            className={`rounded-md px-3 py-1 ${value.authKind === 'password' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            Password
          </button>
          <button
            type="button"
            onClick={() => onChange({ ...value, authKind: 'private_key_pem' })}
            className={`rounded-md px-3 py-1 ${value.authKind === 'private_key_pem' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            Private key (PEM)
          </button>
        </div>
        <button type="button" onClick={onToggleReveal} className="text-xs text-muted hover:text-ink">
          {reveal ? 'Hide secrets' : 'Show secrets'}
        </button>
      </div>

      {value.authKind === 'password' ? (
        <label className="block text-sm sm:col-span-2">
          <span className="text-muted">Password</span>
          <input
            type={reveal ? 'text' : 'password'}
            autoComplete="new-password"
            value={value.password}
            onChange={(e) => onChange({ ...value, password: e.target.value })}
            placeholder="••••••••"
            className={inputCls}
          />
        </label>
      ) : (
        <label className="block text-sm sm:col-span-2">
          <span className="text-muted">PKCS#8 Private Key PEM</span>
          <textarea
            rows={4}
            value={value.private_key_pem}
            onChange={(e) => onChange({ ...value, private_key_pem: e.target.value })}
            placeholder="-----BEGIN PRIVATE KEY-----"
            className={`${inputCls} font-mono text-xs`}
          />
        </label>
      )}
    </>
  )
}

function BigQueryFields({
  value,
  reveal,
  onToggleReveal,
  onChange,
}: {
  value: ConnectionDraft['bigquery']
  reveal: boolean
  onToggleReveal: () => void
  onChange: (next: ConnectionDraft['bigquery']) => void
}) {
  function readJsonFile(file: File | undefined) {
    if (!file) return
    const reader = new FileReader()
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        onChange({ ...value, service_account_json: reader.result })
      }
    }
    reader.readAsText(file)
  }

  return (
    <>
      <label className="block text-sm">
        <span className="text-muted">GCP Project ID</span>
        <input
          value={value.project}
          onChange={(e) => onChange({ ...value, project: e.target.value })}
          placeholder="my-analytics-prod"
          className={`${inputCls} font-mono`}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Dataset</span>
        <input
          value={value.dataset}
          onChange={(e) => onChange({ ...value, dataset: e.target.value })}
          placeholder="finance_mart"
          className={`${inputCls} font-mono`}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Location (optional)</span>
        <input
          value={value.location}
          onChange={(e) => onChange({ ...value, location: e.target.value })}
          placeholder="US or EU"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Max bytes billed per query (GiB)</span>
        <input
          type="number"
          step="0.5"
          min="0.01"
          max="10240"
          value={value.maxGib}
          onChange={(e) => onChange({ ...value, maxGib: e.target.value })}
          className={`${inputCls} font-mono`}
        />
      </label>
      <div className="sm:col-span-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
          <span className="text-muted">Service Account JSON</span>
          <div className="flex items-center gap-3 text-xs">
            <label className="cursor-pointer text-brand-text hover:underline">
              Load .json key file
              <input type="file" accept=".json" className="hidden" onChange={(e) => readJsonFile(e.target.files?.[0])} />
            </label>
            <button type="button" onClick={onToggleReveal} className="text-muted hover:text-ink">
              {reveal ? 'Mask JSON' : 'Preview JSON'}
            </button>
          </div>
        </div>
        {reveal ? (
          <textarea
            rows={4}
            value={value.service_account_json}
            onChange={(e) => onChange({ ...value, service_account_json: e.target.value })}
            placeholder='{"type": "service_account", "project_id": "...", ...}'
            className={`${inputCls} font-mono text-xs`}
          />
        ) : (
          <input
            type="password"
            autoComplete="off"
            value={value.service_account_json}
            onChange={(e) => onChange({ ...value, service_account_json: e.target.value })}
            placeholder='Paste service account JSON or load a .json file'
            className={`${inputCls} font-mono text-xs`}
          />
        )}
      </div>
    </>
  )
}

function DatabricksFields({
  value,
  reveal,
  onToggleReveal,
  onChange,
}: {
  value: ConnectionDraft['databricks']
  reveal: boolean
  onToggleReveal: () => void
  onChange: (next: ConnectionDraft['databricks']) => void
}) {
  return (
    <>
      <label className="block text-sm sm:col-span-2">
        <span className="text-muted">Server hostname</span>
        <input
          value={value.server_hostname}
          onChange={(e) => onChange({ ...value, server_hostname: e.target.value })}
          placeholder="adb-1234567890.12.azuredatabricks.net"
          className={`${inputCls} font-mono`}
        />
      </label>
      <label className="block text-sm sm:col-span-2">
        <span className="text-muted">SQL Warehouse HTTP path</span>
        <input
          value={value.http_path}
          onChange={(e) => onChange({ ...value, http_path: e.target.value })}
          placeholder="/sql/1.0/warehouses/abcdef123456"
          className={`${inputCls} font-mono`}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Catalog</span>
        <input
          value={value.catalog}
          onChange={(e) => onChange({ ...value, catalog: e.target.value })}
          placeholder="main"
          className={inputCls}
        />
      </label>
      <label className="block text-sm">
        <span className="text-muted">Schema</span>
        <input
          value={value.schema}
          onChange={(e) => onChange({ ...value, schema: e.target.value })}
          placeholder="default"
          className={inputCls}
        />
      </label>
      <div className="sm:col-span-2">
        <div className="flex items-center justify-between text-sm">
          <span className="text-muted">Access token</span>
          <button type="button" onClick={onToggleReveal} className="text-xs text-muted hover:text-ink">
            {reveal ? 'Hide token' : 'Show token'}
          </button>
        </div>
        <input
          type={reveal ? 'text' : 'password'}
          autoComplete="new-password"
          value={value.access_token}
          onChange={(e) => onChange({ ...value, access_token: e.target.value })}
          placeholder="dapi..."
          className={`${inputCls} font-mono`}
        />
      </div>
    </>
  )
}
