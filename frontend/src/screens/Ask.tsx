// Ask: the main page. The verdict and its reasons come first, the answer and SQL below,
// and the receipt one click away. The analyst can flag a Trusted answer as wrong.
// Follow-up questions stay in the same thread; the stages of a running check are shown live.

import { useEffect, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { AutoChart } from '../components/AutoChart'
import { LevelBadge, ReasonChip } from '../components/LevelBadge'
import { DatabasePicker } from '../components/DatabasePicker'
import { Receipt } from '../components/Receipt'
import { Replay } from '../components/Replay'
import { ResultTable, SqlBlock } from '../components/ResultTable'
import { api, ApiError, notifyChanged } from '../lib/api'
import { replayOn, setReplay } from '../lib/replay'
import { useDatabase } from '../lib/useDatabase'
import { download, downloadThreadBrief } from '../lib/export'
import { formatCell, formatDate, seconds } from '../lib/format'
import { describeError } from '../lib/errors'
import { useSession } from '../lib/useSession'
import type { AskResponse, AskStageEvent, Level, MeaningOption, VerifiedCitation } from '../lib/types'

// Example questions, only for databases we know. Other databases show none.
const TRY: Record<string, string[]> = {
  olist: [
    'How many orders were canceled?',
    'Which payment type is used most often?',
    'How many orders were delivered late in 2018?',
    'What was our return on ad spend in 2018?',
  ],
}

const HEADLINE: Record<Level, string> = {
  trusted: 'Trusted answer',
  review: 'Needs review',
  reject: 'Rejected',
}

const LEVEL_BORDER: Record<Level, string> = {
  trusted: 'border-lv-green/50',
  review: 'border-lv-yellow/50',
  reject: 'border-lv-red/50',
}

type Mode = 'auto' | 'investigation'

export default function Ask() {
  const [params, setParams] = useSearchParams()
  const dbParam = params.get('db')
  const qParam = params.get('q')
  const idParam = params.get('id')
  const threadParam = params.get('thread')
  const replayParam = params.get('replay')

  const [question, setQuestion] = useState(() => qParam ?? '')
  // /ask?db=...&q=... (from "Ask a similar question") fills in the question
  const [prevQParam, setPrevQParam] = useState<string | null>(qParam)
  if (qParam !== prevQParam) {
    setPrevQParam(qParam)
    if (qParam) setQuestion(qParam)
  }
  const [followUp, setFollowUp] = useState('')
  const [pending, setPending] = useState('')
  const [mode, setMode] = useState<Mode>('auto')
  const [loading, setLoading] = useState(false)
  const [stages, setStages] = useState<AskStageEvent[]>([])
  const [error, setError] = useState<{ title: string; text: string } | null>(null)
  const [noCredits, setNoCredits] = useState<string | null>(null)
  const { me } = useSession()
  const { current: db, databases, choose } = useDatabase()
  // the questions of this thread, oldest first; the last one is the current answer
  const [thread, setThread] = useState<AskResponse[]>([])
  const [receiptFor, setReceiptFor] = useState<AskResponse | null>(null)
  // a stored answer being shown step by step (recordings only, see Replay.tsx)
  const [replaying, setReplaying] = useState<{ ask: AskResponse; followUp: boolean } | null>(null)

  useEffect(() => {
    if (replayParam === '1') setReplay(true)
    if (replayParam === '0') setReplay(false)
  }, [replayParam])

  useEffect(() => {
    if (dbParam) choose(dbParam)
  }, [dbParam, choose])

  // /ask?id=... opens a past question (from History, Saved or the review queue),
  // /ask?thread=... a whole thread (from History)
  useEffect(() => {
    if (!idParam && !threadParam) return
    let cancelled = false
    const load = threadParam
      ? api.thread(threadParam)
      : api.getAsk(idParam as string).then((a) => (a.thread_id ? api.thread(a.thread_id).catch(() => [a]) : [a]))
    load
      .then((turns) => {
        if (cancelled) return
        if (turns[0]) choose(turns[0].database_id)
        setThread(turns)
        setError(null)
      })
      .catch((e) => {
        if (!cancelled) setError({ title: 'Could not open that question', text: e instanceof Error ? e.message : '' })
      })
    return () => {
      cancelled = true
    }
  }, [idParam, threadParam, choose])

  function show(res: AskResponse, isFollowUp: boolean) {
    setThread((prev) => (isFollowUp ? [...prev, res] : [res]))
  }

  async function submit(q: string, isFollowUp = false) {
    const text = q.trim()
    if (!text || loading || replaying || !db) return
    if (isFollowUp) setFollowUp('')
    else setQuestion(text)
    setPending(text)
    setStages([])
    setLoading(true)
    setError(null)
    setNoCredits(null)
    if (!isFollowUp) setThread([])
    if (idParam || threadParam || dbParam || qParam) setParams({}, { replace: true })

    const last = thread[thread.length - 1]
    try {
      const res = await api.askStream(text, db.id, {
        threadId: isFollowUp ? (last?.thread_id ?? last?.ask_id) : undefined,
        parentAskId: isFollowUp ? last?.ask_id : undefined,
        mode,
        onStage: (ev) => setStages((prev) => [...prev, ev]),
      })
      if (res.cache_hit && replayOn()) setReplaying({ ask: res, followUp: isFollowUp })
      else show(res, isFollowUp)
      notifyChanged()
    } catch (e) {
      if (e instanceof ApiError && e.status === 402) setNoCredits(e.message)
      else setError(describeError(e))
      notifyChanged()
    } finally {
      setPending('')
      setStages([])
      setLoading(false)
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault()
    void submit(question)
  }

  function onFollowUp(e: FormEvent) {
    e.preventDefault()
    void submit(followUp, true)
  }

  function newThread() {
    setThread([])
    setQuestion('')
    setFollowUp('')
    setError(null)
  }

  const latest = thread[thread.length - 1] ?? null
  const busy = loading || !!replaying

  return (
    <div className="mx-auto max-w-4xl">
      <div className="min-w-0">
        <div className="mb-6 flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="mb-1 text-3xl font-bold">Ask</h1>
            <p className="text-muted">Ask in plain English. Verdict writes the SQL 8 times, checks the answers and tells you whether to trust them.</p>
          </div>
          {thread.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              {thread.length >= 2 && (
                <button type="button" onClick={() => downloadThreadBrief(thread)} className="rounded-full border border-line px-4 py-1.5 text-xs text-ink hover:border-brand">
                  Download thread (.md)
                </button>
              )}
              <button type="button" onClick={newThread} disabled={busy} className="rounded-full border border-line px-4 py-1.5 text-xs text-muted hover:border-brand hover:text-ink disabled:opacity-50">
                New question
              </button>
            </div>
          )}
        </div>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <DatabasePicker disabled={busy} />
          <div className="flex items-center gap-1 rounded-full border border-line bg-surface p-0.5 text-xs" role="group" aria-label="How to check">
            {(['auto', 'investigation'] as const).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => setMode(m)}
                disabled={busy}
                title={m === 'auto' ? 'Write the SQL 8 times and compare the answers' : 'Several SQL and Python steps for "why" questions. Always goes to review.'}
                className={`rounded-full px-3 py-1 ${mode === m ? 'bg-brand text-on-brand' : 'text-muted hover:text-ink'}`}
              >
                {m === 'auto' ? 'Check' : 'Investigate'}
              </button>
            ))}
          </div>
        </div>

        {/* question box */}
        <form onSubmit={onSubmit} className="mb-3 flex gap-3 rounded-2xl border border-brand/40 bg-surface p-3 focus-within:border-brand">
          <input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="How many orders were canceled?"
            aria-label="Your question"
            className="min-w-0 flex-1 bg-transparent px-3 text-lg text-ink placeholder:text-muted/60 focus:outline-none"
          />
          <button type="submit" disabled={busy || !question.trim() || !db} className="rounded-xl bg-brand px-7 py-3 font-bold text-on-brand disabled:opacity-50">
            {busy ? 'Checking...' : 'Ask'}
          </button>
        </form>
        {me && me.user.role === 'admin' && <p className="mb-3 text-xs text-muted">Your own questions are free (provider account).</p>}
        {me && me.user.role !== 'admin' && (
          <p className={`mb-3 text-xs ${me.credits.balance < me.prices.ask ? 'text-lv-yellow' : 'text-muted'}`}>
            Each question uses {me.prices.ask} {me.prices.ask === 1 ? 'credit' : 'credits'}. You have {me.credits.balance.toLocaleString('en-US')} left.{' '}
            <Link to="/account" className="text-brand-text hover:underline">See usage</Link>
          </p>
        )}
        {db && TRY[db.id] && (
        <div className="mb-8 flex flex-wrap items-center gap-2 text-xs text-muted">
          Try:
          {TRY[db.id].map((t) => (
            <button key={t} type="button" onClick={() => void submit(t)} disabled={busy || !db} className="rounded-full border border-line bg-surface-2 px-3 py-1 text-ink hover:border-brand disabled:opacity-50">
              {t}
            </button>
          ))}
        </div>
        )}
        {databases && !db && <p className="mb-8 text-sm text-muted">Pick a database to ask a question.</p>}

        {noCredits && (
          <div className="mb-6 rounded-2xl border border-lv-yellow/50 bg-lv-yellow-tint p-5">
            <div className="mb-1 font-bold text-lv-yellow">No credits left</div>
            <p className="text-sm text-ink">
              {noCredits}{' '}
              <Link to="/account" className="text-brand-text hover:underline">See your usage</Link>
            </p>
          </div>
        )}
        {error && (
          <div className="mb-6 rounded-2xl border border-lv-red/50 bg-lv-red-tint p-5">
            <div className="mb-1 font-bold text-lv-red">{error.title}</div>
            <p className="text-sm text-ink">{error.text}</p>
          </div>
        )}

        <div className="space-y-6">
          {thread.map((turn, idx) => (
            <VerdictCard
              key={turn.ask_id}
              ask={turn}
              turn={thread.length > 1 ? idx + 1 : null}
              onReceipt={() => setReceiptFor(turn)}
              onApproved={(askId, chosenIdx, opt) => {
                const updated: AskResponse = {
                  ...turn,
                  review_status: 'approved',
                  chosen_option: chosenIdx,
                  sql: opt.sql,
                  columns: opt.columns,
                  rows: opt.rows,
                  answer_text: opt.answer_text,
                }
                setThread((prev) => prev.map((t) => (t.ask_id === askId ? updated : t)))
                setReceiptFor((cur) => (cur?.ask_id === askId ? updated : cur))
              }}
            />
          ))}
        </div>

        {loading && (
          <div className={thread.length > 0 ? 'mt-6' : ''}>
            <Loading question={pending || question} stages={stages} investigation={mode === 'investigation'} />
          </div>
        )}
        {replaying && !loading && (
          <div className={thread.length > 0 ? 'mt-6' : ''}>
            <Replay
              ask={replaying.ask}
              onDone={() => {
                show(replaying.ask, replaying.followUp)
                setReplaying(null)
              }}
            />
          </div>
        )}

        {latest && !busy && latest.suggested_followups && latest.suggested_followups.length > 0 && (
          <div className="mt-5 flex flex-wrap items-center gap-2">
            <span className="text-xs text-muted">Ask next:</span>
            {latest.suggested_followups.map((q) => (
              <button key={q} type="button" onClick={() => void submit(q, true)} className="rounded-full border border-line bg-surface px-3 py-1 text-xs text-ink hover:border-brand">
                {q}
              </button>
            ))}
          </div>
        )}

        {latest && !busy && (
          <form onSubmit={onFollowUp} className="mt-6 flex gap-3 rounded-2xl border border-line bg-surface p-3 focus-within:border-brand">
            <input
              value={followUp}
              onChange={(e) => setFollowUp(e.target.value)}
              placeholder="Ask a follow-up about this answer..."
              aria-label="Follow-up question"
              className="min-w-0 flex-1 bg-transparent px-3 text-sm text-ink placeholder:text-muted/60 focus:outline-none"
            />
            <button type="submit" disabled={!followUp.trim() || !db} className="rounded-xl bg-brand px-5 py-2 text-sm font-bold text-on-brand disabled:opacity-50">
              Follow up
            </button>
          </form>
        )}

        {thread.length === 0 && !busy && !error && !noCredits && (
          <div className="rounded-2xl border border-dashed border-line p-10 text-center text-muted">
            Your answer will appear here, with its verdict first.
          </div>
        )}
      </div>

      {receiptFor && <Receipt ask={receiptFor} onClose={() => setReceiptFor(null)} />}
    </div>
  )
}

// The steps the server reports while a question is being checked.
const STAGES: { key: string; label: string; investigation?: boolean }[] = [
  { key: 'profiling', label: 'Reading the tables' },
  { key: 'investigating', label: 'Running the analysis steps', investigation: true },
  { key: 'generating', label: 'Writing the SQL' },
  { key: 'executing', label: 'Running it safely' },
  { key: 'repairing', label: 'Fixing a failed query' },
  { key: 'verifying', label: 'Comparing and checking' },
  { key: 'narrating', label: 'Writing the summary' },
]

function Loading({ question, stages, investigation }: { question: string; stages: AskStageEvent[]; investigation: boolean }) {
  const seen = new Set(stages.map((s) => s.stage))
  const now = stages[stages.length - 1]?.stage
  // optional steps are shown only once the server reports them
  const shown = STAGES.filter((s) => (s.key === 'repairing' ? seen.has(s.key) : s.investigation ? investigation : true))
  return (
    <div className="rounded-2xl border border-brand/40 bg-surface p-6">
      <div className="mb-4 text-sm text-muted">"{question}"</div>
      <div className="flex items-center gap-3">
        <svg viewBox="0 0 24 24" className="anim-spin h-5 w-5" fill="none" stroke="var(--color-accent)" strokeWidth={2.5}>
          <path d="M12 3a9 9 0 1 0 9 9" strokeLinecap="round" />
        </svg>
        <span className="font-semibold">Checking your question</span>
      </div>
      <p className="mt-2 text-sm text-muted">
        {investigation
          ? 'Planning a few SQL and Python steps, running each one safely and checking the result. On a laptop this can take a minute.'
          : 'Writing 8 SQL attempts, running each one safely, comparing the results and running the checks. On a laptop this can take a minute.'}
      </p>
      {stages.length > 0 && (
        <ol className="mt-4 flex flex-wrap gap-2">
          {shown.map((s) => {
            const current = now === s.key
            const done = seen.has(s.key) && !current
            return (
              <li
                key={s.key}
                className={`rounded-full border px-2.5 py-0.5 text-xs ${current ? 'border-brand bg-brand/15 text-ink' : done ? 'border-lv-green/40 text-lv-green' : 'border-line text-muted'}`}
              >
                {s.label}
              </li>
            )
          })}
        </ol>
      )}
    </div>
  )
}

function VerdictCard({
  ask,
  turn,
  onReceipt,
  onApproved,
}: {
  ask: AskResponse
  turn: number | null
  onReceipt: () => void
  onApproved: (askId: string, chosenIdx: number, opt: MeaningOption) => void
}) {
  // a two-meanings question that was already decided (reopened from History)
  const savedIdx =
    ask.options && (ask.review_status === 'approved' || ask.review_status === 'fixed')
      ? typeof ask.chosen_option === 'number' && ask.chosen_option >= 0 && ask.chosen_option < ask.options.length
        ? ask.chosen_option
        : ask.options.findIndex((o) => o.sql === ask.sql)
      : -1
  const [chosen, setChosen] = useState<number | null>(savedIdx >= 0 ? savedIdx : null)
  const [approved, setApproved] = useState(savedIdx >= 0)
  const [meaningTerm, setMeaningTerm] = useState('')
  const [flagOpen, setFlagOpen] = useState(false)
  const [flagNote, setFlagNote] = useState('')
  const [flagged, setFlagged] = useState(ask.flagged)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [cited, setCited] = useState<VerifiedCitation | null>(null)
  const [stepsOpen, setStepsOpen] = useState(false)

  async function flag() {
    setBusy(true)
    try {
      await api.flagAsk(ask.ask_id, flagNote)
      setFlagged(true)
      setFlagOpen(false)
      notifyChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not flag it')
    } finally {
      setBusy(false)
    }
  }

  async function approveChoice() {
    if (chosen === null || !ask.options) return
    setBusy(true)
    setErr(null)
    try {
      const term = meaningTerm.trim()
      const picked = ask.options[chosen]
      await api.chooseOption(ask.ask_id, chosen, term ? { term, definition: picked.label } : undefined)
      setApproved(true)
      onApproved(ask.ask_id, chosen, picked)
      notifyChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not save the choice')
    } finally {
      setBusy(false)
    }
  }

  const option = chosen !== null && ask.options ? ask.options[chosen] : null
  const showAnswer = option !== null || ask.answer_text !== null
  const highlight = cited ? { row: cited.row, col: cited.col } : null
  const sanityWarnings = ask.sanity && !ask.sanity.ok ? ask.sanity.warnings : []

  return (
    <div className={`anim-pop rounded-3xl border bg-surface ${LEVEL_BORDER[ask.level]}`}>
      {/* verdict and reasons first */}
      <div className="border-b border-line p-6">
        <div className="mb-4 flex flex-wrap items-center gap-4">
          {turn !== null && <span className="font-mono text-xs text-muted">#{turn}</span>}
          <span className="anim-stamp"><LevelBadge level={ask.level} big /></span>
          <span className="text-xl font-bold">{HEADLINE[ask.level]}</span>
          {ask.analysis_mode === 'investigation' && (
            <span className="rounded-full border border-brand/50 bg-brand/15 px-2.5 py-0.5 text-xs font-semibold text-brand-text">Investigation</span>
          )}
          <span className="ml-auto text-sm text-muted">"{ask.question}"</span>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {ask.reasons.map((r) => <ReasonChip key={r.code + r.text}>{r.text}</ReasonChip>)}
        </div>
        {ask.level === 'review' && !ask.options && (
          <p className="mt-4 text-sm text-muted">Not sure enough to call this Trusted. The draft below is unverified until it is approved in the review queue.</p>
        )}
        {(ask.repair_notes?.length ?? 0) > 0 && (
          <p className="mt-2 text-xs text-brand-text">Fixed automatically: {ask.repair_notes?.join('; ')}</p>
        )}
        {sanityWarnings.length > 0 && <p className="mt-2 text-xs text-lv-yellow">Sanity check: {sanityWarnings.join(' ')}</p>}
      </div>

      {/* two meanings: pick one */}
      {ask.options && (
        <div className="border-b border-line p-6">
          <p className="mb-3 text-sm">This question can mean two things. Pick the one you meant:</p>
          <div className="grid gap-3 md:grid-cols-2">
            {ask.options.map((o, i) => (
              <button
                key={o.label}
                onClick={() => !approved && setChosen(i)}
                disabled={approved}
                className={`rounded-2xl border p-4 text-left transition-colors ${chosen === i ? 'border-brand bg-brand/15' : 'border-line bg-surface-2 hover:border-brand/60'}`}
              >
                <div className="mb-2 flex items-center gap-2">
                  <span className="grid h-7 w-7 place-items-center rounded-full bg-lv-violet-tint text-xs font-black text-lv-violet">{String.fromCharCode(65 + i)}</span>
                  <span className="font-semibold">{o.label}</span>
                </div>
                <div className="font-mono text-2xl font-bold">{o.answer_text}</div>
                <div className="mt-1 text-xs text-muted">{o.size} of {ask.n_attempts} attempts chose this</div>
              </button>
            ))}
          </div>
          {option && !approved && (
            <div className="mt-4 flex flex-wrap items-center gap-3 rounded-2xl border border-line bg-surface-2 p-4">
              <span className="text-sm">Approve "{option.label}" as the right reading?</span>
              <input
                value={meaningTerm}
                onChange={(e) => setMeaningTerm(e.target.value)}
                placeholder='Save as a meaning, e.g. "revenue" (optional)'
                className="min-w-[16rem] flex-1 rounded-xl border border-line bg-surface px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
              />
              <button onClick={() => void approveChoice()} disabled={busy} className="rounded-xl bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50">
                Approve this reading
              </button>
            </div>
          )}
          {approved && option && (
            <p className="mt-4 text-sm text-lv-green">
              Approved "{option.label}". Saved as an approved answer{meaningTerm.trim() ? ` and as the meaning of "${meaningTerm.trim()}"` : ''}.
            </p>
          )}
        </div>
      )}

      {/* not in the data */}
      {ask.level === 'reject' && ask.reasons.some((r) => r.code === 'not_in_data') && (
        <div className="border-b border-line p-6">
          <p className="mb-2">{ask.missing ? <>Your data does not contain <b>{ask.missing}</b>.</> : 'Your data does not seem to contain what this question needs.'}</p>
          {ask.tables_available && <p className="text-sm text-muted">Tables available: {ask.tables_available.join(', ')}.</p>}
          {ask.n_cannot_answer > 0 && <p className="mt-2 text-sm text-muted">{ask.n_cannot_answer} of {ask.n_attempts} attempts said this cannot be answered.</p>}
        </div>
      )}

      {/* summary: every number in it points at a cell of the result */}
      {ask.narrative && !option && (
        <div className="border-b border-line p-6">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-extrabold uppercase tracking-[0.14em] text-muted">Summary</span>
            {ask.narrative.citations.length > 0 && <span className="text-xs text-muted">Click a number to see where it comes from</span>}
          </div>
          <p className="text-base text-ink">{ask.narrative.summary}</p>
          {ask.narrative.bullets.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-muted">
              {ask.narrative.bullets.map((b) => <li key={b}>{b}</li>)}
            </ul>
          )}
          {ask.narrative.citations.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {ask.narrative.citations.map((c) => {
                const on = cited?.id === c.id
                return (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => {
                      setCited(on ? null : c)
                      if (!on && c.step_id !== 'main') setStepsOpen(true)
                    }}
                    title={`Step ${c.step_id}, row ${c.row + 1}, column ${c.col}`}
                    className={`rounded-full border px-2.5 py-0.5 font-mono text-xs ${on ? 'border-accent bg-accent font-bold text-on-accent' : 'border-line bg-surface text-muted hover:border-brand hover:text-ink'}`}
                  >
                    [{c.id}] {c.col} = {formatCell(c.value)}
                  </button>
                )
              })}
            </div>
          )}
        </div>
      )}

      {/* chart, when the result has a shape that charts well */}
      {ask.chart && !option && (
        <div className="border-b border-line p-6">
          <AutoChart spec={ask.chart} />
        </div>
      )}

      {/* answer and SQL */}
      {showAnswer && (
        <div className="grid gap-6 p-6 lg:grid-cols-2">
          <div className="min-w-0">
            <div className="mb-2 text-xs font-extrabold uppercase tracking-[0.14em] text-muted">
              Answer{option ? `: ${option.label}` : ''}
              {ask.level !== 'trusted' && !approved && ' (unverified)'}
              {approved && ' (approved by you)'}
            </div>
            <div className="mb-4 font-mono text-4xl font-bold">{option ? option.answer_text : ask.answer_text}</div>
            <ResultTable columns={option ? option.columns : ask.columns} rows={option ? option.rows : ask.rows} highlightCell={cited?.step_id === 'main' ? highlight : null} />
          </div>
          <div className="min-w-0">
            <div className="mb-2 text-xs font-extrabold uppercase tracking-[0.14em] text-muted">SQL used</div>
            <SqlBlock sql={(option ? option.sql : ask.sql) ?? ''} />
          </div>
        </div>
      )}

      {/* the steps of an investigation */}
      {ask.steps && ask.steps.length > 1 && (
        <div className="border-t border-line px-6 py-4">
          <button type="button" onClick={() => setStepsOpen((v) => !v)} className="text-xs font-semibold text-brand-text hover:underline">
            {stepsOpen ? 'Hide the steps' : `Show the ${ask.steps.length} steps (SQL and Python)`}
          </button>
          {stepsOpen && (
            <div className="mt-4 space-y-3">
              {ask.steps.map((st) => (
                <div key={st.step_id} className="rounded-xl border border-line bg-surface-2 p-4">
                  <div className="mb-2 flex items-center justify-between gap-3 text-xs">
                    <span className="font-semibold text-ink">{st.step_id}: {st.title}</span>
                    <span className="font-mono text-muted">{st.kind.toUpperCase()} | {st.status} | {st.elapsed_ms} ms</span>
                  </div>
                  {st.sql && <SqlBlock sql={st.sql} />}
                  {st.code && <pre className="mt-2 max-h-48 overflow-auto rounded-lg border border-line bg-bg p-3 font-mono text-xs text-muted">{st.code}</pre>}
                  {st.error && <p className="mt-2 text-xs text-lv-red">{st.error}</p>}
                  {st.rows.length > 0 && (
                    <div className="mt-3">
                      <ResultTable columns={st.columns} rows={st.rows} max={8} highlightCell={cited?.step_id === st.step_id ? highlight : null} />
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* actions */}
      <div className="flex flex-wrap items-center gap-3 border-t border-line p-5">
        <button onClick={onReceipt} className="rounded-full bg-brand px-5 py-2 text-sm font-bold text-on-brand">
          Open the receipt
        </button>
        {(showAnswer || ask.narrative) && (
          <button type="button" onClick={() => download(ask, 'brief')} className="rounded-full border border-line px-4 py-2 text-sm text-ink hover:border-brand">
            Download brief (.md)
          </button>
        )}

        {ask.level === 'trusted' && !flagged && (
          <button onClick={() => setFlagOpen((v) => !v)} className="rounded-full border border-line px-5 py-2 text-sm text-ink hover:border-lv-red">
            Flag as wrong
          </button>
        )}
        {ask.level !== 'trusted' && !approved && (
          <span className="text-sm text-muted">
            This question is in the review queue.{' '}
            {ask.review_id && <Link to={`/review/${ask.review_id}`} className="text-brand-text hover:underline">Open it</Link>}
          </span>
        )}
        {flagged && <span className="text-sm text-lv-yellow">Flagged. It is now in the review queue.</span>}
        {err && <span className="text-sm text-lv-red">{err}</span>}

        <span className="ml-auto text-xs text-muted">
          {ask.cache_hit && ask.cached_at ? `Answered from cache, first checked at ${formatDate(ask.cached_at)}. ` : ''}
          {ask.cache_stale ? 'The model is not reachable now, so this is the answer from before the last knowledge change. ' : ''}
          {ask.model_label}, {seconds(ask.latency_ms)}
        </span>
      </div>

      {flagOpen && (
        <div className="border-t border-line p-5">
          <label className="mb-2 block text-sm">What looks wrong? (optional)</label>
          <div className="flex gap-3">
            <input
              value={flagNote}
              onChange={(e) => setFlagNote(e.target.value)}
              placeholder="For example: this should exclude cancelled orders"
              className="min-w-0 flex-1 rounded-xl border border-line bg-surface-2 px-4 py-2 text-sm text-ink focus:border-brand focus:outline-none"
            />
            <button onClick={() => void flag()} disabled={busy} className="rounded-xl bg-lv-red px-5 py-2 text-sm font-bold text-bg disabled:opacity-50">
              Flag it
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
