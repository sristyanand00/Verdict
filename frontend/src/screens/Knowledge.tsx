// What Verdict has learned for the current database (GET /api/knowledge).
// Two pages share this file:
//   Metrics   (/metrics):   meanings, the metric definitions the team saved ("revenue = ...")
//   Knowledge (/knowledge): approved examples and known numbers that came from the review queue
// Any user can add a meaning. Only the provider can delete knowledge (the server returns 403 for analysts),
// so delete buttons are shown to the provider only.

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { DatabasePicker } from '../components/DatabasePicker'
import { SqlBlock } from '../components/ResultTable'
import { api } from '../lib/api'
import { useDatabase } from '../lib/useDatabase'
import { describeError } from '../lib/errors'
import { formatCell, formatDate } from '../lib/format'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type { Knowledge as KnowledgeData, MeaningSuggestion } from '../lib/types'

type Mode = 'meanings' | 'learned'

export default function Knowledge({ mode }: { mode: Mode }) {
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
      <h1 className="text-2xl font-semibold">{mode === 'meanings' ? 'Metrics' : 'Knowledge'}</h1>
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
