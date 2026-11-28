// History: every question asked, grouped by day, each with its level. Click one to open it.

import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { LevelBadge } from '../components/LevelBadge'
import { api } from '../lib/api'
import { useDatabase } from '../lib/useDatabase'
import type { AskSummary, Level, ThreadSummary } from '../lib/types'

function dayLabel(iso: string) {
  const d = new Date(iso)
  const today = new Date()
  const yesterday = new Date(Date.now() - 86_400_000)
  if (d.toDateString() === today.toDateString()) return 'Today'
  if (d.toDateString() === yesterday.toDateString()) return 'Yesterday'
  return d.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' })
}

export default function History() {
  const { current: db } = useDatabase()
  const [viewMode, setViewMode] = useState<'threads' | 'asks'>('threads')
  const [threads, setThreads] = useState<ThreadSummary[] | null>(null)
  const [asks, setAsks] = useState<AskSummary[] | null>(null)
  const [level, setLevel] = useState<Level | 'all'>('all')
  const [allDatabases, setAllDatabases] = useState(false)
  const [search, setSearch] = useState('')

  useEffect(() => {
    const dbFilter = allDatabases ? undefined : db?.id
    if (viewMode === 'threads') {
      api.threads(50, dbFilter).then(setThreads).catch(() => setThreads([]))
    } else {
      api.recentAsks(200, dbFilter).then(setAsks).catch(() => setAsks([]))
    }
  }, [db?.id, allDatabases, viewMode])

  const shownAsks = (asks ?? []).filter(
    (a) => (level === 'all' || a.level === level) && a.question.toLowerCase().includes(search.toLowerCase()),
  )
  const askDays: [string, AskSummary[]][] = []
  for (const a of shownAsks) {
    const label = dayLabel(a.created_at)
    const last = askDays[askDays.length - 1]
    if (last && last[0] === label) last[1].push(a)
    else askDays.push([label, [a]])
  }

  const shownThreads = (threads ?? []).filter(
    (t) => (level === 'all' || t.latest_level === level) && t.root_question.toLowerCase().includes(search.toLowerCase()),
  )
  const threadDays: [string, ThreadSummary[]][] = []
  for (const t of shownThreads) {
    const label = dayLabel(t.updated_at)
    const last = threadDays[threadDays.length - 1]
    if (last && last[0] === label) last[1].push(t)
    else threadDays.push([label, [t]])
  }

  return (
    <div className="mx-auto max-w-[72rem]">
      <h1 className="mb-1 text-3xl font-bold">History</h1>
      <p className="mb-6 text-muted">
        {allDatabases
          ? 'Every conversation and question asked across all databases, newest first.'
          : `Every conversation and question asked on ${db?.name ?? 'this database'}, newest first.`}
      </p>

      <div className="mb-6 flex flex-wrap items-center gap-2 text-sm">
        <div className="mr-2 inline-flex rounded-full border border-line bg-surface p-0.5">
          <button
            type="button"
            onClick={() => setViewMode('threads')}
            className={`rounded-full px-3.5 py-1 text-xs font-semibold ${viewMode === 'threads' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            Threads
          </button>
          <button
            type="button"
            onClick={() => setViewMode('asks')}
            className={`rounded-full px-3.5 py-1 text-xs font-semibold ${viewMode === 'asks' ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
          >
            All questions
          </button>
        </div>
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search questions"
          className="mr-2 w-64 rounded-full border border-line bg-surface px-4 py-1.5 focus:border-brand focus:outline-none"
        />
        {(['all', 'trusted', 'review', 'reject'] as const).map((l) => (
          <button
            key={l}
            onClick={() => setLevel(l)}
            className={`rounded-full px-3.5 py-1.5 ${level === l ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'}`}
          >
            {l === 'all' ? 'All levels' : l[0].toUpperCase() + l.slice(1)}
          </button>
        ))}
        <button
          onClick={() => setAllDatabases((v) => !v)}
          className={`ml-auto rounded-full px-3.5 py-1.5 ${allDatabases ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'}`}
        >
          {allDatabases ? 'All databases' : `Only ${db?.name ?? 'current'}`}
        </button>
      </div>

      {viewMode === 'threads' ? (
        <>
          {threads && shownThreads.length === 0 && (
            <div className="rounded-2xl border border-dashed border-line p-10 text-center text-muted">No threads match.</div>
          )}
          {threadDays.map(([label, list]) => (
            <section key={label} className="mb-6">
              <h2 className="mb-2 text-xs font-extrabold uppercase tracking-[0.14em] text-muted">{label}</h2>
              <ul className="overflow-hidden rounded-2xl border border-line">
                {list.map((t) => (
                  <li key={t.thread_id} className="border-b border-line last:border-b-0">
                    <Link to={`/ask?thread=${encodeURIComponent(t.thread_id)}`} className="flex items-center gap-4 bg-surface px-5 py-3.5 hover:bg-surface-2">
                      <div className="w-24 shrink-0"><LevelBadge level={t.latest_level} /></div>
                      <span className="min-w-0 flex-1 truncate">{t.root_question}</span>
                      <span className="shrink-0 rounded-full border border-line px-2 py-0.5 text-xs text-muted">
                        {t.turn_count} {t.turn_count === 1 ? 'turn' : 'turns'}
                      </span>
                      <span className="max-w-[14rem] shrink-0 truncate font-mono text-sm font-bold">
                        {t.latest_answer_text ?? <span className="font-sans font-normal text-muted">no answer</span>}
                      </span>
                      <span className="w-14 shrink-0 text-right text-xs text-muted">
                        {new Date(t.updated_at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}
                      </span>
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </>
      ) : (
        <>
          {asks && shownAsks.length === 0 && (
            <div className="rounded-2xl border border-dashed border-line p-10 text-center text-muted">No questions match.</div>
          )}
          {askDays.map(([label, list]) => (
            <section key={label} className="mb-6">
              <h2 className="mb-2 text-xs font-extrabold uppercase tracking-[0.14em] text-muted">{label}</h2>
              <ul className="overflow-hidden rounded-2xl border border-line">
                {list.map((a) => (
                  <li key={a.ask_id} className="border-b border-line last:border-b-0">
                    <Link to={`/ask?id=${a.ask_id}`} className="flex items-center gap-4 bg-surface px-5 py-3.5 hover:bg-surface-2">
                      <div className="w-24 shrink-0"><LevelBadge level={a.level} /></div>
                      <span className="min-w-0 flex-1 truncate">{a.question}</span>
                      {a.flagged && <span className="rounded-full bg-accent px-2 py-0.5 text-[0.65rem] font-bold text-on-accent">FLAGGED</span>}
                      <span className="shrink-0 font-mono text-sm font-bold">{a.answer_text ?? <span className="font-sans font-normal text-muted">no answer</span>}</span>
                      <span className="w-14 shrink-0 text-right text-xs text-muted">{new Date(a.created_at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </>
      )}
    </div>
  )
}
