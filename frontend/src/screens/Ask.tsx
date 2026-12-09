// Ask: the main page. The verdict and its reasons come first, the answer and SQL below,
// and the receipt one click away. The analyst can flag a Trusted answer as wrong.
// Follow-up questions stay in the same thread; the stages of a running check are shown live.
// The question, the thread and a running check live in the workspace (lib/workspace.tsx),
// so they are still here after visiting another page.

import { useEffect, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { describeError } from '../lib/errors'
import { AutoChart } from '../components/AutoChart'
import { LevelBadge, ReasonChip } from '../components/LevelBadge'
import { DatabasePicker } from '../components/DatabasePicker'
import { Receipt } from '../components/Receipt'
import { Replay } from '../components/Replay'
import { ResultTable, SqlBlock } from '../components/ResultTable'
import { ApprovalBadge, DecisionBadge } from '../components/StatusBadge'
import { TrustCheckList } from '../components/TrustCheckList'
import { api, notifyChanged } from '../lib/api'
import { PERMS } from '../lib/rbac'
import { setReplay } from '../lib/replay'
import { normalizeAskChecks } from '../lib/trustChecks'
import { useDatabase } from '../lib/useDatabase'
import { download, downloadThreadBrief } from '../lib/export'
import { formatCell, formatDate, seconds } from '../lib/format'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace, type AskTask } from '../lib/useWorkspace'
import type { ApprovalStatus, AskResponse, Level, MeaningOption, VerifiedCitation } from '../lib/types'

// Example questions, only for databases we know. Other databases show none.
const TRY: Record<string, string[]> = {
  demo_shop: [
    'What was our total revenue in 2025?',
    'What was revenue by customer city in 2025?',
    'What is our average order value?',
    'How many active customers do we have?',
    'What is our refund rate?',
  ],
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
  reject: 'Blocked',
}

const LEVEL_BORDER: Record<Level, string> = {
  trusted: 'border-lv-green/50',
  review: 'border-lv-yellow/50',
  reject: 'border-lv-red/50',
}

export default function Ask() {
  const [params, setParams] = useSearchParams()
  const dbParam = params.get('db')
  const qParam = params.get('q')
  const idParam = params.get('id')
  const threadParam = params.get('thread')
  const replayParam = params.get('replay')

  const { me, can } = useSession()
  const canAsk = can(PERMS.ASK)
  const { current: db, databases, choose } = useDatabase()
  const w = useWorkspace()
  const { draft, followUp, thread, task, replay } = w.ws.ask
  const { setAskDraft, openThread } = w
  const [receiptFor, setReceiptFor] = useState<AskResponse | null>(null)
  const [openError, setOpenError] = useState<{ title: string; text: string } | null>(null)

  useEffect(() => {
    if (replayParam === '1') setReplay(true)
    if (replayParam === '0') setReplay(false)
  }, [replayParam])

  useEffect(() => {
    if (dbParam) choose(dbParam)
  }, [dbParam, choose])

  // /ask?db=...&q=... (from "Ask a similar question") fills in the question
  useEffect(() => {
    if (qParam) setAskDraft(qParam)
  }, [qParam, setAskDraft])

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
        openThread(turns)
        setOpenError(null)
      })
      .catch((e) => {
        if (!cancelled) setOpenError({ title: 'Could not open that question', text: e instanceof Error ? e.message : '' })
      })
    return () => {
      cancelled = true
    }
  }, [idParam, threadParam, choose, openThread])

  const checking = task?.status === 'running'
  const busy = checking || !!replay
  const dbUnavailable = Boolean(db && !db.available)

  function submit(q: string, isFollowUp = false) {
    if (!q.trim() || busy || !db || !db.available || !canAsk) return
    setOpenError(null)
    if (idParam || threadParam || dbParam || qParam) setParams({}, { replace: true })
    w.ask(q, db.id, isFollowUp)
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault()
    submit(draft)
  }

  function onFollowUp(e: FormEvent) {
    e.preventDefault()
    submit(followUp, true)
  }

  const latest = thread[thread.length - 1] ?? null
  const error = openError ?? (task?.status === 'error' ? task.error : null)
  const noCredits = task?.status === 'error' ? task.noCredits : null
  const stoppedNote = task?.status === 'cancelled' ? task.note : null
  const taskDb = task ? (databases?.find((d) => d.id === task.databaseId)?.name ?? task.databaseId) : null

  return (
    <div className="mx-auto max-w-4xl">
      <div className="min-w-0">
        <div className="mb-6 flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="mb-1 text-3xl font-bold">Ask</h1>
            <p className="text-muted">Ask in plain English. An analyst agent writes the SQL, an independent challenger checks its reading, and the trust engine decides: Allow, Review or Block.</p>
          </div>
          {thread.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              {thread.length >= 2 && (
                <button type="button" onClick={() => downloadThreadBrief(thread)} className="rounded-full border border-line px-4 py-1.5 text-xs text-ink hover:border-brand">
                  Download thread (.md)
                </button>
              )}
              <button type="button" onClick={w.newThread} disabled={busy} className="rounded-full border border-line px-4 py-1.5 text-xs text-muted hover:border-brand hover:text-ink disabled:opacity-50">
                New question
              </button>
            </div>
          )}
        </div>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          {/* Investigation mode (SQL + model-written Python) is retired: the server refuses it
              with 400, because its answers are not trust-checked. Every ask runs the three agents. */}
          <DatabasePicker disabled={busy} />
        </div>

        {/* question box */}
        <form onSubmit={onSubmit} className="mb-3 flex gap-3 rounded-2xl border border-brand/40 bg-surface p-3 focus-within:border-brand">
          <input
            value={draft}
            onChange={(e) => setAskDraft(e.target.value)}
            disabled={!canAsk}
            placeholder={!canAsk ? 'Read-only role: viewing shared questions and Saved answers only' : 'How many orders were canceled?'}
            aria-label="Your question"
            className="min-w-0 flex-1 bg-transparent px-3 text-lg text-ink placeholder:text-muted/60 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
          />
          <button type="submit" disabled={busy || !draft.trim() || !db || dbUnavailable || !canAsk} className="rounded-xl bg-brand px-7 py-3 font-bold text-on-brand disabled:opacity-50">
            {busy ? 'Checking...' : 'Ask'}
          </button>
        </form>
        {!canAsk && (
          <p className="mb-3 rounded-xl border border-line bg-surface-2 px-4 py-2 text-xs text-muted">
            Your role cannot submit new questions. Ask an Organization Owner to grant Analyst permissions if needed.
          </p>
        )}
        {dbUnavailable && (
          <div className="mb-4 rounded-xl border border-lv-yellow/50 bg-lv-yellow-tint px-4 py-3 text-sm text-ink">
            <span className="font-semibold text-lv-yellow">Database unavailable:</span> {db?.name ?? db?.id} is not reachable right now. Select another source or check{' '}
            {can(PERMS.MANAGE_CONNECTIONS) ? <Link to="/connections" className="text-brand-text hover:underline">Data Connections</Link> : 'Data'}.
          </div>
        )}
        {me && me.user.role === 'admin' && <p className="mb-3 text-xs text-muted">Your own questions are free (provider account).</p>}
        {me && me.user.role !== 'admin' && canAsk && (
          <p className={`mb-3 text-xs ${me.credits.balance < me.prices.ask ? 'text-lv-yellow' : 'text-muted'}`}>
            Each question uses {me.prices.ask} {me.prices.ask === 1 ? 'credit' : 'credits'}. You have {me.credits.balance.toLocaleString('en-US')} left.{' '}
            <Link to="/account" className="text-brand-text hover:underline">See usage</Link>
          </p>
        )}
        {db && db.available && canAsk && TRY[db.id] && (
        <div className="mb-8 flex flex-wrap items-center gap-2 text-xs text-muted">
          Try:
          {TRY[db.id].map((t) => (
            <button key={t} type="button" onClick={() => submit(t)} disabled={busy || !db} className="rounded-full border border-line bg-surface-2 px-3 py-1 text-ink hover:border-brand disabled:opacity-50">
              {t}
            </button>
          ))}
        </div>
        )}
        {databases && databases.length === 0 && (
          <div className="mb-8 rounded-xl border border-line bg-surface-2 p-4 text-sm text-muted">
            No databases available for your organization.{' '}
            {can(PERMS.MANAGE_CONNECTIONS) ? <Link to="/connections" className="text-brand-text hover:underline">Connect a warehouse</Link> : 'Contact your Owner to add a data source.'}
          </div>
        )}
        {databases && databases.length > 0 && !db && <p className="mb-8 text-sm text-muted">Pick a database to ask a question.</p>}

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
        {stoppedNote && !checking && (
          <div className="mb-6 rounded-2xl border border-line bg-surface p-5 text-sm text-muted">
            "{task?.question}": {stoppedNote} If it finished on the server, it is in <Link to="/history" className="text-brand-text hover:underline">History</Link>.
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
                w.updateTurn(updated)
                setReceiptFor((cur) => (cur?.ask_id === askId ? updated : cur))
              }}
            />
          ))}
        </div>

        {checking && task && (
          <div className={thread.length > 0 ? 'mt-6' : ''}>
            <Loading task={task} databaseName={taskDb} onCancel={w.cancelAsk} />
          </div>
        )}
        {replay && !checking && (
          <div className={thread.length > 0 ? 'mt-6' : ''}>
            <Replay ask={replay.ask} onDone={w.finishReplay} />
          </div>
        )}

        {latest && !busy && canAsk && latest.suggested_followups && latest.suggested_followups.length > 0 && (
          <div className="mt-5 flex flex-wrap items-center gap-2">
            <span className="text-xs text-muted">Ask next:</span>
            {latest.suggested_followups.map((q) => (
              <button key={q} type="button" onClick={() => submit(q, true)} disabled={dbUnavailable} className="rounded-full border border-line bg-surface px-3 py-1 text-xs text-ink hover:border-brand disabled:opacity-50">
                {q}
              </button>
            ))}
          </div>
        )}

        {latest && !busy && canAsk && (
          <form onSubmit={onFollowUp} className="mt-6 flex gap-3 rounded-2xl border border-line bg-surface p-3 focus-within:border-brand">
            <input
              value={followUp}
              onChange={(e) => w.setAskFollowUp(e.target.value)}
              placeholder="Ask a follow-up about this answer..."
              aria-label="Follow-up question"
              className="min-w-0 flex-1 bg-transparent px-3 text-sm text-ink placeholder:text-muted/60 focus:outline-none"
            />
            <button type="submit" disabled={!followUp.trim() || !db || dbUnavailable} className="rounded-xl bg-brand px-5 py-2 text-sm font-bold text-on-brand disabled:opacity-50">
              Follow up
            </button>
          </form>
        )}

        {thread.length === 0 && !busy && !error && !noCredits && !stoppedNote && (
          <div className="rounded-2xl border border-dashed border-line p-10 text-center text-muted">
            Your answer will appear here, with its verdict first.
          </div>
        )}
      </div>

      {receiptFor && <Receipt ask={receiptFor} onClose={() => setReceiptFor(null)} />}
    </div>
  )
}

// The SSE stages the backend emits while running the three-agent trust pipeline.
const STAGES: { key: string; label: string; optional?: boolean }[] = [
  { key: 'cache', label: 'Approved cache', optional: true },
  { key: 'generating', label: 'Analyst & Challenger agents' },
  { key: 'verifying', label: 'Policy, SQL & Evidence verifier' },
]

function Loading({ task, databaseName, onCancel }: { task: AskTask; databaseName: string | null; onCancel: () => void }) {
  const { stages } = task
  const now = useNow(true)
  const seen = new Set(stages.map((s) => s.stage))
  const latestStage = stages[stages.length - 1]
  const current = latestStage?.stage
  const shown = STAGES.filter((s) => !s.optional || seen.has(s.key))
  return (
    <div className="rounded-2xl border border-brand/40 bg-surface p-6">
      <div className="mb-4 flex flex-wrap items-baseline justify-between gap-2 text-sm text-muted">
        <span>"{task.question}"</span>
        {databaseName && <span className="text-xs">on {databaseName}</span>}
      </div>
      <div className="flex items-center gap-3">
        <svg viewBox="0 0 24 24" className="anim-spin h-5 w-5" fill="none" stroke="var(--color-accent)" strokeWidth={2.5}>
          <path d="M12 3a9 9 0 1 0 9 9" strokeLinecap="round" />
        </svg>
        <span className="font-semibold">Running three-agent trust check</span>
        <span className="font-mono text-sm tabular-nums text-muted">{elapsedSeconds(task.startedAt, now)} s</span>
        <button type="button" onClick={onCancel} className="ml-auto rounded-full border border-line px-4 py-1 text-xs text-muted hover:border-lv-red hover:text-lv-red">
          Cancel
        </button>
      </div>
      <p className="mt-2 text-sm text-muted">
        {latestStage?.detail
          ? `${latestStage.detail}. `
          : 'Analyst plans the query, an independent Challenger checks ambiguity, deterministic policy and semantic rules validate the SQL, and the Evidence Verifier grounds the result. '}
        You can open other pages meanwhile; this keeps running.
      </p>
      {stages.length > 0 && (
        <ol className="mt-4 flex flex-wrap gap-2">
          {shown.map((s) => {
            const active = current === s.key
            const done = seen.has(s.key) && !active
            return (
              <li
                key={s.key}
                className={`rounded-full border px-2.5 py-0.5 text-xs ${active ? 'border-brand bg-brand/15 text-ink' : done ? 'border-lv-green/40 text-lv-green' : 'border-line text-muted'}`}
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

// The trust engine's decision, three-agent breakdown, checks, and receipt link.
function TrustPanel({ ask }: { ask: AskResponse }) {
  const [checksOpen, setChecksOpen] = useState(false)
  if (!ask.decision && ask.checks.length === 0 && !ask.trust) return null
  const normalized = normalizeAskChecks(ask.checks)
  const passed = normalized.filter((c) => c.status === 'pass').length
  const failed = normalized.filter((c) => c.status === 'fail')
  const off = normalized.filter((c) => c.status === 'off').length
  const review = ask.trust?.challenger_review
  const verifier = ask.trust?.verifier
  const decision = ask.decision ?? (ask.level === 'trusted' ? 'ALLOW' : ask.level === 'review' ? 'REVIEW' : 'BLOCK')
  const approvalStatus = (ask.approval_status as ApprovalStatus | undefined) ?? 'not_required'
  return (
    <div className="mt-4 space-y-2.5 rounded-2xl border border-line bg-surface-2 p-4 text-sm">
      <div className="flex flex-wrap items-center gap-2.5">
        <DecisionBadge decision={decision} />
        <ApprovalBadge status={approvalStatus} />
        <span className="text-xs text-muted">
          {passed} passed{failed.length ? ` · ${failed.length} failed` : ''}{off > 0 ? ` · ${off} not run` : ''}
        </span>
        {ask.receipt_id && (
          <Link to={`/trust?receipt=${encodeURIComponent(ask.receipt_id)}`} className="ml-auto font-mono text-xs text-brand-text hover:underline">
            {ask.receipt_id}
          </Link>
        )}
      </div>
      {ask.interpretation && <p><span className="text-muted">Analyst reading:</span> {ask.interpretation}</p>}
      {(ask.assumptions?.length ?? 0) > 0 && <p><span className="text-muted">Assumptions:</span> {ask.assumptions?.join('; ')}</p>}
      {ask.clarification_question && <p className="text-lv-yellow">Clarification needed: {ask.clarification_question}</p>}
      {review && !review.same_question && (
        <p className="text-lv-yellow">
          Independent challenger read differently: {ask.trust?.challenger_view?.interpretation ?? review.summary}
        </p>
      )}
      {verifier && (
        <p className="text-xs text-muted">
          Evidence Verifier: <span className={verifier.supported ? 'text-lv-green' : 'text-lv-yellow'}>{verifier.supported ? 'Supported' : 'Unverified / Review'}</span>
          {verifier.answer_summary ? ` — ${verifier.answer_summary}` : ''}
        </p>
      )}
      {(ask.trust?.dropped_contracts?.length ?? 0) > 0 && (
        <p className="text-xs text-lv-yellow">
          Dropped unapproved/invalid contracts: {ask.trust?.dropped_contracts?.join(', ')}
        </p>
      )}
      {failed.length > 0 && (
        <ul className="list-disc pl-5 text-xs text-muted">
          {failed.map((c) => <li key={c.key}><span className="text-ink">{c.label}</span>{c.severity === 'block' ? ' (block)' : ' (review)'}: {c.detail}</li>)}
        </ul>
      )}
      {normalized.length > 0 && (
        <div>
          <button type="button" onClick={() => setChecksOpen((v) => !v)} className="text-xs font-semibold text-brand-text hover:underline">
            {checksOpen ? 'Hide all trust checks' : `Inspect all ${normalized.length} trust checks`}
          </button>
          {checksOpen && <div className="mt-3"><TrustCheckList checks={normalized} compact /></div>}
        </div>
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
  const [knowledgeSaved, setKnowledgeSaved] = useState(true)
  const { can } = useSession()
  const { databases } = useDatabase()
  // Shared databases: only the provider saves meanings and approved answers.
  const canTeach = databases?.find((d) => d.id === ask.database_id)?.knowledge_editable ?? false
  const blocked = ask.decision === 'BLOCK' || ask.level === 'reject'
  const [flagOpen, setFlagOpen] = useState(false)
  const [flagNote, setFlagNote] = useState('')
  const [flagged, setFlagged] = useState(ask.flagged)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [cited, setCited] = useState<VerifiedCitation | null>(null)
  const [stepsOpen, setStepsOpen] = useState(false)
  // Save: persisted on the server (POST /api/saved), listed on the Saved page
  const [saveState, setSaveState] = useState<'idle' | 'saving' | 'saved'>('idle')
  const canSave = !blocked && ask.sql !== null && ask.columns.length > 0

  async function save() {
    setSaveState('saving')
    setErr(null)
    try {
      await api.save(ask.ask_id, ask.question.trim().slice(0, 200))
      setSaveState('saved')
    } catch (e) {
      setSaveState('idle')
      setErr(describeError(e, 'Could not save it').text)
    }
  }

  async function flag() {
    setBusy(true)
    try {
      await api.flagAsk(ask.ask_id, flagNote)
      setFlagged(true)
      setFlagOpen(false)
      notifyChanged()
    } catch (e) {
      setErr(describeError(e, 'Could not flag it').text)
    } finally {
      setBusy(false)
    }
  }

  async function approveChoice() {
    if (chosen === null || !ask.options) return
    setBusy(true)
    setErr(null)
    try {
      const term = canTeach ? meaningTerm.trim() : ''
      const picked = ask.options[chosen]
      const done = await api.chooseOption(ask.ask_id, chosen, term ? { term, definition: picked.label } : undefined)
      setKnowledgeSaved(done.knowledge_saved !== false)
      setApproved(true)
      onApproved(ask.ask_id, chosen, picked)
      notifyChanged()
    } catch (e) {
      setErr(describeError(e, 'Could not save the choice').text)
    } finally {
      setBusy(false)
    }
  }

  const option = chosen !== null && ask.options ? ask.options[chosen] : null
  const showAnswer = !blocked && (option !== null || ask.answer_text !== null)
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
        <TrustPanel ask={ask} />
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
                <div className="mt-1 text-xs text-muted">{o.reading ?? 'Alternative reading'}</div>
              </button>
            ))}
          </div>
          {option && !approved && (
            <div className="mt-4 flex flex-wrap items-center gap-3 rounded-2xl border border-line bg-surface-2 p-4">
              <span className="text-sm">Approve "{option.label}" as the right reading?</span>
              {canTeach && (
                <input
                  value={meaningTerm}
                  onChange={(e) => setMeaningTerm(e.target.value)}
                  placeholder='Save as a meaning, e.g. "revenue" (optional)'
                  className="min-w-[16rem] flex-1 rounded-xl border border-line bg-surface px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
                />
              )}
              <button onClick={() => void approveChoice()} disabled={busy} className="rounded-xl bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50">
                Approve this reading
              </button>
            </div>
          )}
          {approved && option && (
            <p className="mt-4 text-sm text-lv-green">
              {knowledgeSaved
                ? <>Approved "{option.label}". Saved as an approved answer{canTeach && meaningTerm.trim() ? ` and as the meaning of "${meaningTerm.trim()}"` : ''}.</>
                : <>Approved "{option.label}" for this question. This database is shared, so it was not added to what Verdict knows.</>}
            </p>
          )}
        </div>
      )}

      {/* blocked or not in the data */}
      {blocked && (
        <div className="border-b border-line bg-lv-red-tint/40 p-6">
          <div className="mb-1 text-sm font-bold text-lv-red">Answer and protected rows withheld</div>
          {ask.reasons.some((r) => r.code === 'not_in_data') ? (
            <>
              <p className="mb-2 text-sm text-ink">{ask.missing ? <>Your data does not contain <b>{ask.missing}</b>.</> : 'Your data does not seem to contain what this question needs.'}</p>
              {ask.tables_available && <p className="text-xs text-muted">Tables available: {ask.tables_available.join(', ')}.</p>}
            </>
          ) : (
            <p className="text-sm text-ink">
              The trust engine blocked this query before returning data. Inspect the failed policy, permission, or invariant checks above or open the Trust Receipt.
            </p>
          )}
        </div>
      )}

      {/* summary: every number in it points at a cell of the result */}
      {!blocked && ask.narrative && !option && (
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
      {!blocked && ask.chart && !option && (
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
        {canSave &&
          (saveState === 'saved' ? (
            <Link to="/saved" className="rounded-full border border-lv-green/50 px-4 py-2 text-sm text-lv-green">
              Saved. Open Saved
            </Link>
          ) : (
            <button
              type="button"
              onClick={() => void save()}
              disabled={saveState === 'saving'}
              className="rounded-full border border-line px-4 py-2 text-sm text-ink hover:border-brand disabled:opacity-50"
            >
              {saveState === 'saving' ? 'Saving...' : 'Save'}
            </button>
          ))}
        {(showAnswer || ask.narrative) && (
          <button type="button" onClick={() => download(ask, 'brief')} className="rounded-full border border-line px-4 py-2 text-sm text-ink hover:border-brand">
            Download brief (.md)
          </button>
        )}

        {ask.level === 'trusted' && !flagged && can(PERMS.ASK) && (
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
