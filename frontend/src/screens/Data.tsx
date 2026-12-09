// Data: preloaded databases, uploaded files (CSV, Excel, Parquet, SQLite), and enterprise connections.
// Displays schema, column profiling, effective role data access (GET /api/databases/{id}/access),
// and a read-only SQL workbench gated by ASK permission.

import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { UPLOAD_ACCEPT } from '../components/DatabasePicker'
import { ResultTable } from '../components/ResultTable'
import { EngineBadge } from '../components/StatusBadge'
import { api, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { csvCell } from '../lib/export'
import { formatDate } from '../lib/format'
import { PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type {
  DatabaseAccessResponse,
  DatabaseInfo,
  DatabaseProfile,
  DatabaseSchema,
  ModelInfo,
  Settings,
  SqlRunResult,
} from '../lib/types'

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

export default function Data() {
  const { me, can } = useSession()
  const { databases, current, error, choose, reload } = useDatabase()
  const navigate = useNavigate()
  const [openId, setOpenId] = useState<string | null>(null)
  const [confirmDeleteDb, setConfirmDeleteDb] = useState<DatabaseInfo | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  async function removeDatabase(id: string) {
    setDeleting(true)
    setDeleteError(null)
    try {
      await api.deleteDatabase(id)
      if (openId === id) setOpenId(null)
      setConfirmDeleteDb(null)
      await reload()
      notifyChanged()
    } catch (e) {
      setDeleteError(describeError(e, 'Could not remove the database').text)
    } finally {
      setDeleting(false)
    }
  }

  function askAbout(id: string) {
    choose(id)
    navigate('/ask')
  }

  const connections = (databases ?? []).filter((d) => d.source === 'connection')
  const uploads = (databases ?? []).filter((d) => d.source === 'upload')
  const provided = (databases ?? []).filter((d) => d.source === 'preloaded')

  const card = (d: DatabaseInfo) => (
    <DatabaseCard
      key={d.id}
      d={d}
      inUse={current?.id === d.id}
      schemaOpen={openId === d.id}
      canAsk={can(PERMS.ASK)}
      onAsk={() => askAbout(d.id)}
      onToggleSchema={() => setOpenId(openId === d.id ? null : d.id)}
      onRemove={() => setConfirmDeleteDb(d)}
    />
  )

  return (
    <div className="mx-auto max-w-[72rem]">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Data Sources</h1>
          <p className="mt-1 text-sm text-muted">
            Preloaded datasets, uploaded files, and connected enterprise warehouses. All queries run read-only under your organization&apos;s data policy.
          </p>
        </div>
        {can(PERMS.MANAGE_CONNECTIONS) && (
          <Link to="/connections" className="rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-on-brand">
            Manage connections
          </Link>
        )}
      </div>

      {can(PERMS.UPLOAD) && <UploadPanel />}

      {error && <p className="mt-6 text-sm text-lv-red">{error}</p>}
      {deleteError && <p className="mt-4 text-sm text-lv-red">{deleteError}</p>}
      {!databases && !error && <p className="mt-6 text-sm text-muted">Loading databases...</p>}

      {databases && (
        <>
          <section className="mt-10">
            <div className="flex items-center justify-between gap-3">
              <h2 className="text-base font-semibold">Enterprise connections ({connections.length})</h2>
              {can(PERMS.MANAGE_CONNECTIONS) && (
                <Link to="/connections" className="text-xs text-brand-text hover:underline">
                  Add or test connections &rarr;
                </Link>
              )}
            </div>
            {connections.length === 0 ? (
              <div className="mt-3 rounded-xl border border-dashed border-line px-6 py-7 text-center text-sm text-muted">
                No connected enterprise warehouses yet.
                {can(PERMS.MANAGE_CONNECTIONS) && (
                  <>
                    {' '}
                    <Link to="/connections" className="text-brand-text hover:underline">
                      Connect PostgreSQL, Snowflake, BigQuery, or Databricks
                    </Link>
                    .
                  </>
                )}
              </div>
            ) : (
              <ul className="mt-3 space-y-3">{connections.map(card)}</ul>
            )}
          </section>

          <section className="mt-10">
            <h2 className="text-base font-semibold">Organization uploads ({uploads.length})</h2>
            {uploads.length === 0 ? (
              <div className="mt-3 rounded-xl border border-dashed border-line px-6 py-7 text-center">
                <div className="font-semibold text-ink">No files uploaded yet</div>
                <p className="mx-auto mt-1 max-w-[30rem] text-sm text-muted">
                  Upload a CSV, Excel (.xlsx), Parquet, or SQLite file above to query it privately within your organization.
                </p>
              </div>
            ) : (
              <ul className="mt-3 space-y-3">{uploads.map(card)}</ul>
            )}
          </section>

          {provided.length > 0 && (
            <section className="mt-10">
              <h2 className="text-base font-semibold">Provided databases ({provided.length})</h2>
              <p className="mt-1 text-sm text-muted">Shared datasets available to your organization.</p>
              <ul className="mt-3 space-y-3">{provided.map(card)}</ul>
            </section>
          )}
        </>
      )}

      {can(PERMS.ASK) && <SqlWorkbench />}

      {me?.user.role === 'admin' && <ServerDefaults />}

      <ConfirmDialog
        open={confirmDeleteDb !== null}
        title="Delete uploaded database?"
        message={
          confirmDeleteDb
            ? `Remove "${confirmDeleteDb.name}"? This permanently deletes the uploaded file and the questions, answers, and knowledge created from it.`
            : ''
        }
        confirmLabel="Remove upload"
        destructive
        busy={deleting}
        onConfirm={() => confirmDeleteDb && void removeDatabase(confirmDeleteDb.id)}
        onCancel={() => setConfirmDeleteDb(null)}
      />
    </div>
  )
}

function DatabaseCard({
  d,
  inUse,
  schemaOpen,
  canAsk,
  onAsk,
  onToggleSchema,
  onRemove,
}: {
  d: DatabaseInfo
  inUse: boolean
  schemaOpen: boolean
  canAsk: boolean
  onAsk: () => void
  onToggleSchema: () => void
  onRemove: () => void
}) {
  const facts: string[] = []
  if (d.available && typeof d.tables_count === 'number') facts.push(`${d.tables_count} ${d.tables_count === 1 ? 'table' : 'tables'}`)
  if (typeof d.size_bytes === 'number') facts.push(formatBytes(d.size_bytes))
  if (d.created_at) facts.push(`Added ${formatDate(d.created_at)}`)

  const btn = 'rounded-md border border-line px-3 py-1.5 text-sm text-ink hover:border-brand disabled:opacity-50'

  return (
    <li className={`rounded-xl border bg-surface p-4 ${inUse ? 'border-brand/60' : 'border-line'}`}>
      <div className="flex flex-wrap items-start gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span title={d.name} className={`truncate font-semibold ${d.available ? 'text-ink' : 'text-muted'}`}>
              {d.name}
            </span>
            <EngineBadge engine={d.engine ?? 'sqlite'} />
            {inUse && <span className="rounded-full bg-brand/15 px-2 py-0.5 text-xs text-brand-text">In use</span>}
            {d.available ? (
              <span className="text-xs text-lv-green">Ready</span>
            ) : (
              <span className="text-xs text-lv-yellow">Unavailable</span>
            )}
          </div>
          {facts.length > 0 && <div className="mt-1 text-xs text-muted">{facts.join(' · ')}</div>}
          {d.description && <div className="mt-1 text-sm text-muted">{d.description}</div>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {d.available && (
            <>
              {canAsk && (
                <button type="button" onClick={onAsk} className="rounded-md bg-brand px-3 py-1.5 text-sm font-semibold text-on-brand">
                  Ask
                </button>
              )}
              <button type="button" onClick={onToggleSchema} className={btn}>
                {schemaOpen ? 'Hide schema' : 'View schema'}
              </button>
            </>
          )}
          {d.source === 'upload' && (
            <button type="button" onClick={onRemove} className="rounded-md px-3 py-1.5 text-sm text-muted hover:text-lv-red">
              Remove
            </button>
          )}
        </div>
      </div>
      {schemaOpen && <Schema id={d.id} />}
    </li>
  )
}

function Schema({ id }: { id: string }) {
  const [schema, setSchema] = useState<DatabaseSchema | null>(null)
  const [profile, setProfile] = useState<DatabaseProfile | null>(null)
  const [access, setAccess] = useState<DatabaseAccessResponse | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    Promise.all([api.schema(id), api.profile(id).catch(() => null), api.databaseAccess(id).catch(() => null)])
      .then(([s, p, acc]) => {
        setSchema(s)
        setProfile(p)
        setAccess(acc)
      })
      .catch((e) => setError(describeError(e, 'Could not load schema').text))
  }, [id])

  if (error) return <p className="mt-3 text-sm text-lv-red">{error}</p>
  if (!schema) return <p className="mt-3 text-sm text-muted">Loading tables and policy access...</p>
  if (schema.tables.length === 0) return <p className="mt-3 text-sm text-muted">No tables visible for your role.</p>
  const profByTable = new Map((profile?.tables ?? []).map((t) => [t.name, t]))

  return (
    <div className="mt-4 space-y-4 border-t border-line pt-4">
      {access && (
        <div className="flex flex-wrap items-center gap-3 rounded-lg border border-line bg-surface-2 px-3 py-2 text-xs text-muted">
          <span>
            Effective access for <b className="text-ink">{access.role}</b>:
          </span>
          <span>
            <b className="font-mono text-ink">{Object.keys(access.tables).length}</b> readable{' '}
            {Object.keys(access.tables).length === 1 ? 'table' : 'tables'}
          </span>
          <span>
            Max rows: <b className="font-mono text-ink">{access.max_rows.toLocaleString('en-US')}</b>
          </span>
        </div>
      )}
      <div className="grid gap-x-8 gap-y-4 md:grid-cols-2">
        {schema.tables.map((t) => {
          const tp = profByTable.get(t.name)
          const colMap = new Map((tp?.columns ?? []).map((c) => [c.name, c]))
          return (
            <div key={t.name} className="min-w-0">
              <div className="text-sm">
                <span className="font-mono text-ink">{t.name}</span>
                {typeof t.row_count === 'number' && (
                  <span className="ml-2 text-xs text-muted">{t.row_count.toLocaleString('en-US')} rows</span>
                )}
              </div>
              <div className="mt-1 space-y-1 font-mono text-xs leading-relaxed text-muted">
                {t.columns.map((c) => {
                  const cp = colMap.get(c.name)
                  return (
                    <div key={c.name} className="flex flex-wrap items-baseline gap-2">
                      <span className="text-ink/90">{c.name}</span>
                      {c.type && <span className="text-muted/60">{c.type.toLowerCase()}</span>}
                      {cp && cp.null_pct > 0 && <span>({cp.null_pct}% null)</span>}
                      {cp && cp.top_values.length > 0 && (
                        <span className="text-brand-text/90">
                          [{cp.top_values.slice(0, 4).map((v) => v.value).join(', ')}]
                        </span>
                      )}
                      {cp && cp.top_values.length === 0 && cp.min !== null && cp.max !== null && (
                        <span>
                          [{String(cp.min)}..{String(cp.max)}]
                        </span>
                      )}
                    </div>
                  )
                })}
              </div>
            </div>
          )
        })}
      </div>
      {profile && profile.relationships.length > 0 && (
        <div className="text-xs text-muted">
          Detected joins:{' '}
          {profile.relationships.map((r) => `${r.from_table}.${r.from_column} -> ${r.to_table}.${r.to_column}`).join(', ')}
        </div>
      )}
    </div>
  )
}

function UploadPanel() {
  const input = useRef<HTMLInputElement>(null)
  const w = useWorkspace()
  const task = w.ws.upload
  const busy = task?.status === 'running'
  const now = useNow(busy)

  function pick(file: File | undefined) {
    if (!file) return
    w.uploadFile(file)
    if (input.current) input.current.value = ''
  }

  return (
    <section className="mt-6 rounded-xl border border-line bg-surface p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 max-w-[42rem]">
          <h2 className="text-base font-semibold">Upload a file or SQLite database</h2>
          <p className="mt-1 text-sm text-muted">
            Accepts CSV, Excel (.xlsx/.xlsm), Parquet, or SQLite (.sqlite/.sqlite3/.db) up to 50 MB. Verdict validates and indexes it in an isolated process and shares it with your organization.
          </p>
        </div>
        <input ref={input} type="file" accept={UPLOAD_ACCEPT} className="hidden" onChange={(e) => pick(e.target.files?.[0])} />
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => input.current?.click()}
            disabled={busy}
            className="rounded-md bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-60"
          >
            {busy ? 'Uploading...' : 'Upload file'}
          </button>
          {busy && (
            <button onClick={w.cancelUpload} className="rounded-md border border-line px-3 py-2 text-xs text-muted hover:border-lv-red hover:text-lv-red">
              Cancel
            </button>
          )}
        </div>
      </div>
      {busy && (
        <p className="mt-3 text-sm text-muted">
          Uploading and indexing {task?.fileName}... {elapsedSeconds(task?.startedAt ?? null, now)} s
        </p>
      )}
      {task?.message && !busy && <p className={`mt-3 text-sm ${task.message.ok ? 'text-lv-green' : 'text-lv-red'}`}>{task.message.text}</p>}
    </section>
  )
}

function ServerDefaults() {
  const { databases } = useDatabase()
  const [settings, setSettings] = useState<Settings | null>(null)
  const [models, setModels] = useState<ModelInfo[] | null>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    Promise.all([api.settings(), api.models()])
      .then(([s, m]) => {
        setSettings(s)
        setModels(m)
      })
      .catch((e) => setMsg({ ok: false, text: describeError(e, 'Could not load settings').text }))
  }, [])

  async function save(change: Partial<Settings>) {
    setMsg(null)
    try {
      setSettings(await api.saveSettings(change))
      notifyChanged()
      setMsg({ ok: true, text: 'Saved.' })
    } catch (e) {
      const d = describeError(e, 'Could not save settings')
      setMsg({ ok: false, text: `${d.title}. ${d.text}` })
    }
  }

  const select = 'rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink focus:border-brand focus:outline-none'
  return (
    <section className="mt-12 border-t border-line pt-8">
      <h2 className="text-sm font-semibold">Server defaults (provider only)</h2>
      <p className="mt-1 text-sm text-muted">Default database and fallback model when no organization profile overrides them.</p>
      {settings && models && (
        <div className="mt-4 flex flex-wrap gap-6 text-sm">
          <label className="flex items-center gap-2 text-muted">
            Default database
            <select value={settings.database_id} onChange={(e) => void save({ database_id: e.target.value })} className={select}>
              {(databases ?? [])
                .filter((d) => d.source === 'preloaded')
                .map((d) => (
                  <option key={d.id} value={d.id} disabled={!d.available}>
                    {d.name}
                  </option>
                ))}
            </select>
          </label>
          <label className="flex items-center gap-2 text-muted">
            Default model
            <select value={settings.model} onChange={(e) => void save({ model: e.target.value })} className={select}>
              {models
                .filter((m) => m.kind !== 'base')
                .map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label}
                    {m.reachable ? '' : ' (not reachable)'}
                  </option>
                ))}
            </select>
          </label>
        </div>
      )}
      {msg && <p className={`mt-2 text-sm ${msg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{msg.text}</p>}
    </section>
  )
}

function SqlWorkbench() {
  const { databases, current } = useDatabase()
  const available = (databases ?? []).filter((d) => d.available)
  const [open, setOpen] = useState(false)
  const [selectedDb, setSelectedDb] = useState<string>('')
  const [sql, setSql] = useState('SELECT 1 AS ok')
  const [running, setRunning] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [result, setResult] = useState<SqlRunResult | null>(null)

  const targetDb = available.some((d) => d.id === selectedDb)
    ? selectedDb
    : current?.id && available.some((d) => d.id === current.id)
      ? current.id
      : available[0]?.id ?? ''

  async function run() {
    if (!targetDb || !sql.trim() || running) return
    setRunning(true)
    setErr(null)
    try {
      const res = await api.runSql(sql, targetDb)
      setResult(res)
    } catch (e) {
      setErr(describeError(e, 'Could not run SQL').text)
      setResult(null)
    } finally {
      setRunning(false)
    }
  }

  function exportCsv() {
    if (!result) return
    const lines = [result.columns.map(csvCell).join(','), ...result.rows.map((r) => r.map(csvCell).join(','))]
    const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/csv' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `${targetDb || 'query'}-results.csv`
    link.click()
    URL.revokeObjectURL(url)
  }

  return (
    <section className="mt-10 border-t border-line pt-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold">Read-only SQL Workbench</h2>
          <p className="mt-0.5 text-xs text-muted">
            Run read-only SQL against any available database or connected warehouse under your role&apos;s data policy.
          </p>
        </div>
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="rounded-md border border-line px-3 py-1.5 text-xs text-ink hover:border-brand"
        >
          {open ? 'Hide SQL Workbench' : 'Open SQL Workbench'}
        </button>
      </div>

      {open && (
        <div className="mt-4 space-y-3 rounded-xl border border-line bg-surface p-4">
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <label className="flex items-center gap-2 text-xs text-muted">
              Database
              <select
                value={targetDb}
                onChange={(e) => setSelectedDb(e.target.value)}
                className="rounded-md border border-line bg-surface-2 px-2.5 py-1.5 text-xs text-ink focus:border-brand focus:outline-none"
              >
                {available.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name} ({d.engine ?? 'sqlite'})
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              disabled={!targetDb || !sql.trim() || running}
              onClick={() => void run()}
              className="rounded-md bg-brand px-3.5 py-1.5 text-xs font-semibold text-on-brand disabled:opacity-50"
            >
              {running ? 'Running...' : 'Run SQL'}
            </button>
            {result && result.status === 'ok' && result.rows.length > 0 && (
              <button type="button" onClick={exportCsv} className="rounded-md border border-line px-3 py-1.5 text-xs text-ink hover:border-brand">
                Export CSV
              </button>
            )}
          </div>

          <textarea
            value={sql}
            onChange={(e) => setSql(e.target.value)}
            rows={4}
            spellCheck={false}
            aria-label="Read-only SQL query"
            className="w-full rounded-lg border border-line bg-bg p-3 font-mono text-xs text-ink focus:border-brand focus:outline-none"
          />

          {err && <p className="text-sm text-lv-red">{err}</p>}
          {result && (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-3 text-xs text-muted">
                <span>
                  Status: <span className={result.status === 'ok' ? 'text-lv-green' : 'text-lv-red'}>{result.status}</span>
                </span>
                <span>{result.row_count.toLocaleString('en-US')} rows</span>
                <span>{result.elapsed_ms} ms</span>
                {result.truncated && <span className="text-lv-yellow">Results truncated to row limit</span>}
              </div>
              {result.error ? <p className="text-sm text-lv-red">{result.error}</p> : <ResultTable columns={result.columns} rows={result.rows} max={100} />}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
