// Data: the databases this account can ask about (GET /api/databases): the user's own uploads
// and the provided ones. Upload a SQLite file, view a database's tables, start asking, remove an upload.
// Sizes and dates are shown only when the server reports them; nothing is filled in.
// An upload is private to the person who uploaded it. The server may have uploads turned off (403).
// The provider also sets the server defaults here (PUT /api/settings is admin only).

import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ResultTable } from '../components/ResultTable'
import { SQLITE_ACCEPT } from '../components/DatabasePicker'
import { api, notifyChanged } from '../lib/api'
import { csvCell } from '../lib/export'
import { useDatabase } from '../lib/useDatabase'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type { DatabaseInfo, DatabaseProfile, DatabaseSchema, ModelInfo, Settings, SqlRunResult } from '../lib/types'

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

export default function Data() {
  const { me } = useSession()
  const { databases, current, error, choose, reload } = useDatabase()
  const navigate = useNavigate()
  const [openId, setOpenId] = useState<string | null>(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  async function removeDatabase(id: string) {
    setDeletingId(id)
    setDeleteError(null)
    try {
      await api.deleteDatabase(id)
      if (openId === id) setOpenId(null)
      setConfirmDeleteId(null)
      await reload()
      notifyChanged()
    } catch (e) {
      setDeleteError(describeError(e, 'Could not remove the database').text)
    } finally {
      setDeletingId(null)
    }
  }

  function askAbout(id: string) {
    choose(id)
    navigate('/ask')
  }

  const uploads = (databases ?? []).filter((d) => d.source === 'upload')
  const provided = (databases ?? []).filter((d) => d.source !== 'upload')

  const card = (d: DatabaseInfo) => (
    <DatabaseCard
      key={d.id}
      d={d}
      inUse={current?.id === d.id}
      schemaOpen={openId === d.id}
      confirming={confirmDeleteId === d.id}
      deleting={deletingId === d.id}
      onAsk={() => askAbout(d.id)}
      onToggleSchema={() => setOpenId(openId === d.id ? null : d.id)}
      onRemove={() => setConfirmDeleteId(d.id)}
      onConfirmRemove={() => void removeDatabase(d.id)}
      onCancelRemove={() => setConfirmDeleteId(null)}
    />
  )

  return (
    <div className="max-w-[64rem]">
      <h1 className="text-2xl font-semibold">Your databases</h1>
      <p className="mt-1 text-sm text-muted">
        Manage the databases you want Verdict to analyze. Verdict only reads them: every query runs read-only, and your data is never changed.
      </p>

      <UploadPanel />

      {error && <p className="mt-6 text-sm text-lv-red">{error}</p>}
      {deleteError && <p className="mt-4 text-sm text-lv-red">{deleteError}</p>}
      {!databases && !error && <p className="mt-6 text-sm text-muted">Loading databases...</p>}

      {databases && (
        <>
          <section className="mt-10">
            <h2 className="text-base font-semibold">Your uploads</h2>
            {uploads.length === 0 ? (
              <div className="mt-3 rounded-xl border border-dashed border-line px-6 py-8 text-center">
                <div className="font-semibold text-ink">No databases uploaded yet</div>
                <p className="mx-auto mt-1 max-w-[30rem] text-sm text-muted">
                  Upload a SQLite database above to ask questions about your own data. Only you can see your uploads.
                </p>
              </div>
            ) : (
              <ul className="mt-3 space-y-3">{uploads.map(card)}</ul>
            )}
          </section>

          {provided.length > 0 && (
            <section className="mt-10">
              <h2 className="text-base font-semibold">Provided databases</h2>
              <p className="mt-1 text-sm text-muted">Ready-made databases everyone on this server can ask about.</p>
              <ul className="mt-3 space-y-3">{provided.map(card)}</ul>
            </section>
          )}
        </>
      )}

      <SqlWorkbench />

      {me?.user.role === 'admin' && <ServerDefaults />}
    </div>
  )
}

function DatabaseCard({
  d,
  inUse,
  schemaOpen,
  confirming,
  deleting,
  onAsk,
  onToggleSchema,
  onRemove,
  onConfirmRemove,
  onCancelRemove,
}: {
  d: DatabaseInfo
  inUse: boolean
  schemaOpen: boolean
  confirming: boolean
  deleting: boolean
  onAsk: () => void
  onToggleSchema: () => void
  onRemove: () => void
  onConfirmRemove: () => void
  onCancelRemove: () => void
}) {
  // only facts the server reported
  const facts: string[] = [d.engine === 'postgres' ? 'PostgreSQL' : 'SQLite']
  if (d.available && typeof d.tables_count === 'number') facts.push(`${d.tables_count} ${d.tables_count === 1 ? 'table' : 'tables'}`)
  if (typeof d.size_bytes === 'number') facts.push(formatBytes(d.size_bytes))
  if (d.created_at) facts.push(`Added ${formatDate(d.created_at)}`)

  const btn = 'rounded-md border border-line px-3 py-1.5 text-sm text-ink hover:border-brand disabled:opacity-50'

  return (
    <li className={`rounded-xl border bg-surface p-4 ${inUse ? 'border-brand/60' : 'border-line'}`}>
      <div className="flex flex-wrap items-start gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span title={d.name} className={`truncate font-semibold ${d.available ? 'text-ink' : 'text-muted'}`}>{d.name}</span>
            {inUse && <span className="rounded-full bg-brand/15 px-2 py-0.5 text-xs text-brand-text">In use</span>}
            {d.available ? (
              <span className="text-xs text-lv-green">Ready</span>
            ) : (
              <span className="text-xs text-lv-yellow">Not available: the file is not on the server</span>
            )}
          </div>
          <div className="mt-0.5 text-sm text-muted">{facts.join(' · ')}</div>
          {d.description && <div className="mt-1 text-sm text-muted">{d.description}</div>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {d.available && (
            <>
              <button type="button" onClick={onAsk} className="rounded-md bg-brand px-3 py-1.5 text-sm font-semibold text-on-brand">
                Ask questions
              </button>
              <button type="button" onClick={onToggleSchema} className={btn}>
                {schemaOpen ? 'Hide schema' : 'View schema'}
              </button>
            </>
          )}
          {d.source === 'upload' &&
            (confirming ? (
              <>
                <button type="button" disabled={deleting} onClick={onConfirmRemove} className="rounded-md border border-lv-red/60 px-3 py-1.5 text-sm font-semibold text-lv-red disabled:opacity-50">
                  {deleting ? 'Removing...' : 'Confirm remove'}
                </button>
                <button type="button" onClick={onCancelRemove} className="px-2 py-1.5 text-sm text-muted hover:text-ink">
                  Cancel
                </button>
              </>
            ) : (
              <button type="button" onClick={onRemove} className="rounded-md px-3 py-1.5 text-sm text-muted hover:text-lv-red">
                Remove
              </button>
            ))}
        </div>
      </div>
      {confirming && (
        <p className="mt-2 text-xs text-muted">Removing deletes the uploaded copy and the questions, answers and knowledge made from it.</p>
      )}
      {schemaOpen && <Schema id={d.id} />}
    </li>
  )
}

function Schema({ id }: { id: string }) {
  const [schema, setSchema] = useState<DatabaseSchema | null>(null)
  const [profile, setProfile] = useState<DatabaseProfile | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    Promise.all([api.schema(id), api.profile(id).catch(() => null)])
      .then(([s, p]) => {
        setSchema(s)
        setProfile(p)
      })
      .catch((e) => setError(e instanceof Error ? e.message : 'Could not load the tables'))
  }, [id])

  if (error) return <p className="mt-3 text-sm text-lv-red">{error}</p>
  if (!schema) return <p className="mt-3 text-sm text-muted">Loading tables...</p>
  if (schema.tables.length === 0) return <p className="mt-3 text-sm text-muted">This database has no tables.</p>
  const profByTable = new Map((profile?.tables ?? []).map((t) => [t.name, t]))

  return (
    <div className="mt-3 space-y-4">
      <div className="grid gap-x-8 gap-y-4 md:grid-cols-2">
        {schema.tables.map((t) => {
          const tp = profByTable.get(t.name)
          const colMap = new Map((tp?.columns ?? []).map((c) => [c.name, c]))
          return (
            <div key={t.name} className="min-w-0">
              <div className="text-sm">
                <span className="font-mono text-ink">{t.name}</span>
                <span className="ml-2 text-xs text-muted">{t.row_count.toLocaleString('en-US')} rows</span>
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


// The upload runs in the workspace (lib/workspace.tsx): leaving the page does not stop it, and
// when it finishes the new database becomes the one in use.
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
        <div className="min-w-0 max-w-[40rem]">
          <h2 className="text-base font-semibold">Upload a SQLite database</h2>
          <p className="mt-1 text-sm text-muted">
            A .sqlite, .sqlite3 or .db file, up to 50 MB. Verdict checks that it is a real SQLite database with tables, keeps a private copy that
            only you can see, and makes it the database in use. Then open Ask and ask questions about it in plain English.
          </p>
        </div>
        <input ref={input} type="file" accept={SQLITE_ACCEPT} className="hidden" onChange={(e) => pick(e.target.files?.[0])} />
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => input.current?.click()}
            disabled={busy}
            className="rounded-md bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-60"
          >
            {busy ? 'Uploading...' : 'Upload SQLite database'}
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
          Uploading and checking {task?.fileName}... {elapsedSeconds(task?.startedAt ?? null, now)} s
        </p>
      )}
      {task?.message && !busy && <p className={`mt-3 text-sm ${task.message.ok ? 'text-lv-green' : 'text-lv-red'}`}>{task.message.text}</p>}
    </section>
  )
}

// Provider only: the defaults every account starts with.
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
      .catch((e) => setMsg({ ok: false, text: e instanceof Error ? e.message : 'Could not load the settings' }))
  }, [])

  async function save(change: Partial<Settings>) {
    setMsg(null)
    try {
      setSettings(await api.saveSettings(change))
      notifyChanged()
      setMsg({ ok: true, text: 'Saved.' })
    } catch (e) {
      const d = describeError(e, 'Could not save the settings')
      setMsg({ ok: false, text: `${d.title}. ${d.text}` })
    }
  }

  const select = 'rounded-md border border-line bg-surface px-2.5 py-1.5 text-sm text-ink focus:border-brand focus:outline-none'
  return (
    <section className="mt-12 border-t border-line pt-8">
      <h2 className="text-sm font-semibold">Server defaults (provider only)</h2>
      <p className="mt-1 text-sm text-muted">Shared by every account. Each analyst can still pick another database for themselves.</p>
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
            Model for Ask
            <select value={settings.model} onChange={(e) => void save({ model: e.target.value })} className={select}>
              {models
                .filter((m) => m.kind === 'own')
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
  const [sql, setSql] = useState('SELECT name FROM sqlite_master WHERE type = \'table\'')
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
    const lines = [
      result.columns.map(csvCell).join(','),
      ...result.rows.map((r) => r.map(csvCell).join(',')),
    ]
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
          <p className="mt-0.5 text-xs text-muted">Run read-only SQL directly against any available database. The result is not checked for correctness.</p>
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
                    {d.name}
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
              <button
                type="button"
                onClick={exportCsv}
                className="rounded-md border border-line px-3 py-1.5 text-xs text-ink hover:border-brand"
              >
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
              {result.error ? (
                <p className="text-sm text-lv-red">{result.error}</p>
              ) : (
                <ResultTable columns={result.columns} rows={result.rows} max={100} />
              )}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
