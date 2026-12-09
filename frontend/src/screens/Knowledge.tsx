// What Verdict has learned for the current database (GET /api/knowledge).
// Two pages share this file:
//   Metrics   (/metrics):   meanings, the metric definitions the team saved ("revenue = ...")
//   Knowledge (/knowledge): approved examples and known numbers that came from the review queue,
//                           and a Documents tab (?tab=documents): the org's company documents
//                           (PDF, Markdown, text) that questions retrieve passages from
// Any user can add a meaning. Only the provider can delete knowledge (the server returns 403 for analysts),
// so delete buttons are shown to the provider only.

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { useSearchParams } from 'react-router-dom'
import { DatabasePicker } from '../components/DatabasePicker'
import { SqlBlock } from '../components/ResultTable'
import { api } from '../lib/api'
import { useDatabase } from '../lib/useDatabase'
import { describeError } from '../lib/errors'
import { formatCell, formatDate } from '../lib/format'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type { DocumentList, Knowledge as KnowledgeData, KnowledgeDocument, MeaningSuggestion, OrgRole } from '../lib/types'

type Mode = 'meanings' | 'learned'

export default function Knowledge({ mode }: { mode: Mode }) {
  const [params, setParams] = useSearchParams()
  const tab = mode === 'learned' && params.get('tab') === 'documents' ? 'documents' : 'learned'
  if (mode === 'learned') {
    return (
      <div className="max-w-[64rem]">
        <h1 className="text-2xl font-semibold">Knowledge</h1>
        <div role="tablist" aria-label="Knowledge" className="mt-3 flex gap-1 border-b border-line">
          {(['learned', 'documents'] as const).map((t) => (
            <button
              key={t}
              role="tab"
              aria-selected={tab === t}
              onClick={() => setParams(t === 'documents' ? { tab: 'documents' } : {})}
              className={`-mb-px border-b-2 px-3 py-2 text-sm ${tab === t ? 'border-brand font-semibold text-ink' : 'border-transparent text-muted hover:text-ink'}`}
            >
              {t === 'learned' ? 'Learned answers' : 'Documents'}
            </button>
          ))}
        </div>
        {tab === 'documents' ? <Documents /> : <KnowledgeBody mode={mode} />}
      </div>
    )
  }
  return <KnowledgeBody mode={mode} />
}

function KnowledgeBody({ mode }: { mode: Mode }) {
  const { me } = useSession()
  const { current: db, databases } = useDatabase()
  const isAdmin = me?.user.role === 'admin'
  const [loaded, setLoaded] = useState<{ dbId: string; knowledge: KnowledgeData } | null>(null)
  const [suggestions, setSuggestions] = useState<MeaningSuggestion[]>([])
  const [savingTerm, setSavingTerm] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [actionMsg, setActionMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [reloadTick, setReloadTick] = useState(0)
  const w = useWorkspace()
  const { rechecks, message: recheckMsg, version: recheckVersion } = w.ws.knowledge
  const now = useNow(Object.keys(rechecks).length > 0)

  const data = loaded && db && loaded.dbId === db.id ? loaded.knowledge : null
  const load = useCallback(() => setReloadTick((n) => n + 1), [])

  useEffect(() => {
    if (!db) return
    let cancelled = false
    api
      .knowledge(db.id)
      .then((knowledge) => {
        if (!cancelled) {
          setLoaded({ dbId: db.id, knowledge })
          setError(null)
        }
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : 'Could not load the knowledge')
      })
    if (mode === 'meanings') {
      api
        .knowledgeSuggestions(db.id)
        .then((s) => {
          if (!cancelled) setSuggestions(s)
        })
        .catch(() => {
          if (!cancelled) setSuggestions([])
        })
    }
    return () => {
      cancelled = true
    }
    // recheckVersion: a "Check again" finished, maybe while another page was open
  }, [db, mode, reloadTick, recheckVersion])

  async function confirmSuggestion(s: MeaningSuggestion) {
    if (!db) return
    setSavingTerm(s.term)
    setActionMsg(null)
    try {
      await api.addMeaning(
        { term: s.term, definition: s.definition, sql_hint: s.sql_hint ?? undefined },
        db.id,
      )
      setActionMsg({ ok: true, text: `Saved "${s.term}" to catalog.` })
      load()
    } catch (e) {
      const d = describeError(e, 'Could not save metric suggestion')
      setActionMsg({ ok: false, text: `${d.title}. ${d.text}` })
    } finally {
      setSavingTerm(null)
    }
  }

  async function remove(kind: 'meanings' | 'examples' | 'known', id: string) {
    setActionMsg(null)
    try {
      await api.deleteKnowledge(kind, id)
      load()
    } catch (e) {
      const d = describeError(e, 'Could not delete it')
      setActionMsg({ ok: false, text: `${d.title}. ${d.text}` })
    }
  }

  // runs in the workspace, so it keeps going when another page is opened
  function recheck(id: string) {
    if (!db) return
    setActionMsg(null)
    w.recheckKnown(id, db.id)
  }

  const shownMsg = actionMsg ?? recheckMsg

  return (
    <div className="max-w-[64rem]">
      {mode === 'meanings' && <h1 className="text-2xl font-semibold">Metrics</h1>}
      <p className="mt-1 text-sm text-muted">
        {mode === 'meanings'
          ? 'What words like "revenue" mean in this database. Verdict adds a matching meaning to the prompt when a question uses the word.'
          : 'Answers approved in the review queue. Similar questions use them as examples, and known numbers are checked against new answers.'}{' '}
        Knowledge never skips the checks.
      </p>
      <div className="mt-4">
        <DatabasePicker allowUpload={false} />
      </div>

      {shownMsg && <p className={`mt-4 text-sm ${shownMsg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{shownMsg.text}</p>}
      {databases && !db && <p className="mt-8 text-sm text-muted">Pick a database to see what Verdict has learned about it.</p>}
      {error && <p className="mt-8 text-sm text-lv-red">{error}</p>}
      {db && !data && !error && <p className="mt-8 text-sm text-muted">Loading...</p>}

      {data && db && mode === 'meanings' && (
        <>
          {suggestions.length > 0 && (
            <section className="mt-8 rounded-2xl border border-brand/30 bg-brand/[0.04] p-5">
              <div className="mb-3 flex items-center justify-between gap-3">
                <h2 className="text-sm font-semibold">Suggested metrics from your schema ({suggestions.length})</h2>
                <span className="text-xs text-muted">Auto-discovered from profiled columns and keys</span>
              </div>
              <ul className="divide-y divide-line border-y border-line">
                {suggestions.map((s) => (
                  <li key={`${s.table}-${s.term}`} className="flex flex-wrap items-center justify-between gap-4 py-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-ink">{s.term}</span>
                        <span className="rounded-full border border-line px-2 py-0.5 text-[10px] uppercase tracking-wider text-muted">
                          {s.confidence}
                        </span>
                      </div>
                      <div className="text-sm text-muted">{s.definition}</div>
                      {s.sql_hint && <code className="mt-1 block font-mono text-xs text-brand-text">{s.sql_hint}</code>}
                    </div>
                    {db.knowledge_editable && (
                      <button
                        type="button"
                        disabled={savingTerm === s.term}
                        onClick={() => void confirmSuggestion(s)}
                        className="shrink-0 rounded-full bg-accent px-4 py-1.5 text-xs font-bold text-on-accent disabled:opacity-50"
                      >
                        {savingTerm === s.term ? 'Saving...' : 'Confirm & save'}
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </section>
          )}
          {db.knowledge_editable ? (
            <AddMeaning databaseId={db.id} onAdded={load} />
          ) : (
            <p className="mt-8 text-sm text-muted">
              {db.name} is shared, so only the provider can add meanings here. You can add your own on databases you upload.
            </p>
          )}
          <section className="mt-10">
            <h2 className="text-sm font-semibold">Saved meanings ({data.meanings.length})</h2>
            {data.meanings.length === 0 ? (
              <p className="mt-2 text-sm text-muted">No meanings saved for {db.name} yet.</p>
            ) : (
              <ul className="mt-2 divide-y divide-line border-y border-line">
                {data.meanings.map((m) => (
                  <li key={m.id} className="flex items-start gap-4 py-3">
                    <div className="min-w-0 flex-1">
                      <div className="font-medium text-ink">{m.term}</div>
                      <div className="text-sm text-muted">{m.definition}</div>
                      {m.sql_hint && <code className="mt-1 block font-mono text-xs text-brand-text">{m.sql_hint}</code>}
                    </div>
                    <span className="shrink-0 text-xs text-muted">{formatDate(m.created_at)}</span>
                    {isAdmin && <DeleteBtn onClick={() => void remove('meanings', m.id)} />}
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}

      {data && db && mode === 'learned' && (
        <>
          <section className="mt-8">
            <h2 className="text-sm font-semibold">Known numbers ({data.known_numbers.length})</h2>
            <p className="mt-1 text-xs text-muted">Saved when an analyst approved an answer as a number to keep. "Check again" runs its SQL on today's data.</p>
            {data.known_numbers.length === 0 ? (
              <p className="mt-2 text-sm text-muted">No known numbers for {db.name} yet.</p>
            ) : (
              <table className="mt-3 w-full text-sm">
                <thead>
                  <tr className="border-b border-line text-left text-xs text-muted">
                    <th className="py-2 pr-4 font-medium">Name</th>
                    <th className="py-2 pr-4 text-right font-medium">Value</th>
                    <th className="py-2 pr-4 font-medium">Last checked</th>
                    <th className="py-2" />
                  </tr>
                </thead>
                <tbody>
                  {data.known_numbers.map((k) => (
                    <tr key={k.id} className="border-b border-line/60 align-top">
                      <td className="py-2.5 pr-4">
                        <div className="text-ink">{k.name}</div>
                        <div className="text-xs text-muted">{k.question}</div>
                      </td>
                      <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-ink">{formatCell(k.value)}</td>
                      <td className="py-2.5 pr-4 text-muted">
                        {k.last_checked_at ? formatDate(k.last_checked_at) : 'Never'}
                        {k.last_ok === false && <span className="ml-2 text-lv-yellow">changed</span>}
                      </td>
                      <td className="whitespace-nowrap py-2.5 text-right">
                        {rechecks[k.id] ? (
                          <>
                            <span className="text-sm text-muted">Checking... {elapsedSeconds(rechecks[k.id].startedAt, now)} s</span>
                            <button onClick={() => w.cancelRecheck(k.id)} className="ml-3 text-sm text-muted hover:text-lv-red">
                              Cancel
                            </button>
                          </>
                        ) : (
                          <button onClick={() => recheck(k.id)} className="text-sm text-brand-text hover:underline">
                            Check again
                          </button>
                        )}
                        {isAdmin && <DeleteBtn onClick={() => void remove('known', k.id)} />}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <section className="mt-10">
            <h2 className="text-sm font-semibold">Approved examples ({data.examples.length})</h2>
            <p className="mt-1 text-xs text-muted">Up to 3 similar examples are added to the prompt for a new question.</p>
            {data.examples.length === 0 ? (
              <p className="mt-2 text-sm text-muted">No approved examples for {db.name} yet. Approve or fix an item in the review queue to add one.</p>
            ) : (
              <ul className="mt-2 divide-y divide-line border-y border-line">
                {data.examples.map((x) => (
                  <li key={x.id} className="py-3">
                    <div className="flex items-start gap-4">
                      <div className="min-w-0 flex-1 text-ink">{x.question}</div>
                      <span className="shrink-0 text-xs text-muted">{formatDate(x.created_at)}</span>
                      {isAdmin && <DeleteBtn onClick={() => void remove('examples', x.id)} />}
                    </div>
                    <details className="mt-1">
                      <summary className="cursor-pointer text-xs text-brand-text">SQL</summary>
                      <div className="mt-2">
                        <SqlBlock sql={x.sql} />
                      </div>
                    </details>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </div>
  )
}

function DeleteBtn({ onClick }: { onClick: () => void }) {
  return (
    <button onClick={onClick} className="ml-3 shrink-0 text-sm text-muted hover:text-lv-red">
      Delete
    </button>
  )
}

function AddMeaning({ databaseId, onAdded }: { databaseId: string; onAdded: () => void }) {
  const [term, setTerm] = useState('')
  const [definition, setDefinition] = useState('')
  const [hint, setHint] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!term.trim() || !definition.trim()) return
    setBusy(true)
    setError(null)
    try {
      await api.addMeaning({ term: term.trim(), definition: definition.trim(), sql_hint: hint.trim() || undefined }, databaseId)
      setTerm('')
      setDefinition('')
      setHint('')
      onAdded()
    } catch (err) {
      const d = describeError(err, 'Could not save the meaning')
      setError(`${d.title}. ${d.text}`)
    } finally {
      setBusy(false)
    }
  }

  const input = 'rounded-md border border-line bg-surface px-3 py-1.5 text-sm text-ink placeholder:text-muted/60 focus:border-brand focus:outline-none'
  return (
    <form onSubmit={submit} className="mt-8">
      <h2 className="text-sm font-semibold">Add a meaning</h2>
      <div className="mt-2 grid gap-2 md:grid-cols-[12rem_1fr]">
        <input value={term} onChange={(e) => setTerm(e.target.value)} placeholder="Word, e.g. revenue" aria-label="Word" className={input} />
        <input
          value={definition}
          onChange={(e) => setDefinition(e.target.value)}
          placeholder="What it means, e.g. sum of payment_value, delivered orders only"
          aria-label="Meaning"
          className={input}
        />
        <span className="hidden md:block" />
        <input value={hint} onChange={(e) => setHint(e.target.value)} placeholder="SQL hint (optional), e.g. SUM(p.payment_value)" aria-label="SQL hint" className={`${input} font-mono`} />
      </div>
      {error && <p className="mt-2 text-sm text-lv-red">{error}</p>}
      <button type="submit" disabled={busy || !term.trim() || !definition.trim()} className="mt-3 rounded-md bg-brand px-4 py-1.5 text-sm font-semibold text-on-brand disabled:opacity-50">
        {busy ? 'Saving...' : 'Save meaning'}
      </button>
    </form>
  )
}

// -- Documents: company documents the agents retrieve passages from (org-wide) -------------------

const ROLES: OrgRole[] = ['owner', 'approver', 'analyst', 'viewer']

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`
  return `${(n / (1024 * 1024)).toFixed(1)} MB`
}

function accessText(d: KnowledgeDocument): string {
  if (d.access === 'org') return 'Everyone in the organization'
  const parts: string[] = []
  if (d.allowed_roles?.length) parts.push(d.allowed_roles.join(', '))
  if (d.allowed_user_ids?.length) parts.push(`${d.allowed_user_ids.length} named user${d.allowed_user_ids.length === 1 ? '' : 's'}`)
  return parts.length ? `Only ${parts.join(' and ')}` : 'Restricted'
}

function RolePicker({ value, onChange }: { value: OrgRole[] | null; onChange: (v: OrgRole[] | null) => void }) {
  // null: everyone in the organization; a list: only those roles
  return (
    <fieldset className="text-sm">
      <legend className="sr-only">Who may read it</legend>
      <label className="mr-4 inline-flex items-center gap-1.5">
        <input type="radio" checked={value === null} onChange={() => onChange(null)} /> Everyone in the organization
      </label>
      <label className="inline-flex items-center gap-1.5">
        <input type="radio" checked={value !== null} onChange={() => onChange(value ?? ['owner', 'approver'])} /> Only these roles:
      </label>
      {value !== null && (
        <span className="ml-2 inline-flex flex-wrap gap-3">
          {ROLES.map((r) => (
            <label key={r} className="inline-flex items-center gap-1">
              <input
                type="checkbox"
                checked={value.includes(r)}
                onChange={(e) => onChange(e.target.checked ? [...value, r] : value.filter((x) => x !== r))}
              />
              {r}
            </label>
          ))}
        </span>
      )}
    </fieldset>
  )
}

function StatusBadge({ d }: { d: KnowledgeDocument }) {
  if (d.status === 'processing') return <span className="text-lv-yellow">Processing...</span>
  if (d.status === 'failed') return <span className="text-lv-red" title={d.error ?? undefined}>Failed</span>
  return (
    <span className="text-lv-green">
      Ready
      <span className="ml-1 text-xs text-muted">({d.chunk_count} passage{d.chunk_count === 1 ? '' : 's'})</span>
      {d.needs_reindex && <span className="ml-2 text-xs text-lv-yellow">re-index needed</span>}
    </span>
  )
}

function Documents() {
  const [list, setList] = useState<DocumentList | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [tick, setTick] = useState(0)
  const [editing, setEditing] = useState<string | null>(null)
  const [editRoles, setEditRoles] = useState<OrgRole[] | null>(null)
  const reload = useCallback(() => setTick((n) => n + 1), [])

  useEffect(() => {
    const ctrl = new AbortController()
    api
      .documents(ctrl.signal)
      .then((l) => {
        setList(l)
        setError(null)
      })
      .catch((e) => {
        if (!ctrl.signal.aborted) setError(e instanceof Error ? e.message : 'Could not load the documents')
      })
    return () => ctrl.abort()
  }, [tick])

  // While a document is processing, check again every 2 seconds.
  const processing = list?.documents.some((d) => d.status === 'processing') ?? false
  useEffect(() => {
    if (!processing) return
    const t = window.setTimeout(reload, 2000)
    return () => window.clearTimeout(t)
  }, [processing, tick, reload])

  async function remove(d: KnowledgeDocument) {
    if (!window.confirm(`Delete "${d.title}" and its ${d.chunk_count} passages? Questions will stop using it.`)) return
    setMsg(null)
    try {
      await api.deleteDocument(d.id)
      setMsg({ ok: true, text: `Deleted "${d.title}".` })
      reload()
    } catch (e) {
      const x = describeError(e, 'Could not delete the document')
      setMsg({ ok: false, text: `${x.title}. ${x.text}` })
    }
  }

  async function saveAcl(d: KnowledgeDocument) {
    setMsg(null)
    try {
      await api.setDocumentAcl(d.id, { allowed_roles: editRoles ?? [], allowed_user_ids: editRoles === null ? [] : (d.allowed_user_ids ?? []) })
      setEditing(null)
      setMsg({ ok: true, text: `Changed who may read "${d.title}".` })
      reload()
    } catch (e) {
      const x = describeError(e, 'Could not change the access')
      setMsg({ ok: false, text: `${x.title}. ${x.text}` })
    }
  }

  return (
    <section className="mt-6">
      <p className="text-sm text-muted">
        Company documents such as metric handbooks, policies and wiki pages. Every database of your organization can draw on them:
        each question gets the most relevant passages its asker may read, as data for the agents. Documents never skip the checks.
      </p>
      {list?.can_manage && <UploadDocument limits={list.limits} onUploaded={reload} />}
      {msg && <p className={`mt-4 text-sm ${msg.ok ? 'text-lv-green' : 'text-lv-red'}`}>{msg.text}</p>}
      {error && <p className="mt-6 text-sm text-lv-red">{error}</p>}
      {!list && !error && <p className="mt-6 text-sm text-muted">Loading...</p>}
      {list && (
        <>
          <h2 className="mt-8 text-sm font-semibold">Documents ({list.documents.length})</h2>
          {list.documents.length === 0 ? (
            <p className="mt-2 text-sm text-muted">
              {list.can_manage ? 'No documents yet. Upload one above.' : 'No documents you may read yet. An approver or owner uploads them.'}
            </p>
          ) : (
            <table className="mt-3 w-full text-sm">
              <thead>
                <tr className="border-b border-line text-left text-xs text-muted">
                  <th className="py-2 pr-4 font-medium">Document</th>
                  <th className="py-2 pr-4 font-medium">Who may read it</th>
                  <th className="py-2 pr-4 font-medium">Status</th>
                  <th className="py-2 pr-4 font-medium">Updated</th>
                  <th className="py-2" />
                </tr>
              </thead>
              <tbody>
                {list.documents.map((d) => (
                  <tr key={d.id} className="border-b border-line/60 align-top">
                    <td className="py-2.5 pr-4">
                      <div className="text-ink">{d.title}</div>
                      <div className="text-xs text-muted">
                        {d.filename} · {d.kind.toUpperCase()} · {formatBytes(d.size_bytes)}
                        {d.pages ? ` · ${d.pages} page${d.pages === 1 ? '' : 's'}` : ''}
                      </div>
                    </td>
                    <td className="py-2.5 pr-4 text-muted">
                      {editing === d.id ? (
                        <div>
                          <RolePicker value={editRoles} onChange={setEditRoles} />
                          <div className="mt-2 flex gap-3">
                            <button
                              onClick={() => void saveAcl(d)}
                              disabled={editRoles !== null && editRoles.length === 0 && !(d.allowed_user_ids?.length)}
                              className="text-sm font-semibold text-brand-text hover:underline disabled:opacity-50"
                            >
                              Save
                            </button>
                            <button onClick={() => setEditing(null)} className="text-sm text-muted hover:text-ink">
                              Cancel
                            </button>
                          </div>
                        </div>
                      ) : (
                        accessText(d)
                      )}
                    </td>
                    <td className="py-2.5 pr-4">
                      <StatusBadge d={d} />
                      {d.status === 'failed' && d.error && <div className="mt-1 max-w-[18rem] text-xs text-muted">{d.error}</div>}
                    </td>
                    <td className="py-2.5 pr-4 text-muted">{formatDate(d.updated_at)}</td>
                    <td className="whitespace-nowrap py-2.5 text-right">
                      {list.can_manage && editing !== d.id && (
                        <button
                          onClick={() => {
                            setEditing(d.id)
                            setEditRoles(d.access === 'org' ? null : (d.allowed_roles ?? []))
                          }}
                          className="text-sm text-brand-text hover:underline"
                        >
                          Access
                        </button>
                      )}
                      {list.can_manage && <DeleteBtn onClick={() => void remove(d)} />}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <p className="mt-3 text-xs text-muted">
            Embedding model: {list.embedding_model} · search index: {list.vector_store === 'pgvector' ? 'PostgreSQL (pgvector)' : 'in memory, stored in the app database'}
          </p>
        </>
      )}
    </section>
  )
}

function UploadDocument({ limits, onUploaded }: { limits: DocumentList['limits']; onUploaded: () => void }) {
  const [file, setFile] = useState<File | null>(null)
  const [title, setTitle] = useState('')
  const [roles, setRoles] = useState<OrgRole[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!file) return
    if (file.size > limits.max_mb * 1024 * 1024) {
      setError(`The file is larger than ${limits.max_mb} MB.`)
      return
    }
    setBusy(true)
    setError(null)
    try {
      await api.uploadDocument(file, { title: title.trim() || undefined, allowed_roles: roles ?? [] })
      setFile(null)
      setTitle('')
      setRoles(null)
      if (fileRef.current) fileRef.current.value = ''
      onUploaded()
    } catch (err) {
      const d = describeError(err, 'Could not upload the document')
      setError(`${d.title}. ${d.text}`)
    } finally {
      setBusy(false)
    }
  }

  const input = 'rounded-md border border-line bg-surface px-3 py-1.5 text-sm text-ink placeholder:text-muted/60 focus:border-brand focus:outline-none'
  return (
    <form onSubmit={submit} className="mt-6 rounded-2xl border border-line p-5">
      <h2 className="text-sm font-semibold">Upload a document</h2>
      <p className="mt-1 text-xs text-muted">
        PDF, Markdown or plain text, up to {limits.max_mb} MB and {limits.max_pages} pages. Scanned PDFs without selectable text are not
        supported. A document with the same title is replaced.
      </p>
      <div className="mt-3 grid gap-2 md:grid-cols-[1fr_1fr]">
        <input
          ref={fileRef}
          type="file"
          accept={limits.types.join(',')}
          aria-label="Document file"
          onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          className="text-sm"
        />
        <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Title (optional; default: the file name)" aria-label="Title" className={input} />
      </div>
      <div className="mt-3">
        <RolePicker value={roles} onChange={setRoles} />
      </div>
      {error && <p className="mt-2 text-sm text-lv-red">{error}</p>}
      <button
        type="submit"
        disabled={busy || !file || (roles !== null && roles.length === 0)}
        className="mt-3 rounded-md bg-brand px-4 py-1.5 text-sm font-semibold text-on-brand disabled:opacity-50"
      >
        {busy ? 'Uploading...' : 'Upload'}
      </button>
    </form>
  )
}
