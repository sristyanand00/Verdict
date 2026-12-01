// Model Arena (provider only): three models answer the same question on the same data.
// Every answer goes through the same verifier and trust rules as Ask (POST /api/arena/run).
// One model failing or being off never hides the others. Arena runs are not saved as asks.
// Layout, top to bottom: what the Arena is, the test context (database and question), then one
// lane per model: robot, a connector, then that model's own result. Below: saved runs and the
// offline evaluation numbers.
// Saved runs come from GET /api/arena and /api/arena/{key}; the scoreboard from GET /api/arena/models;
// the tested Trusted rate from GET /api/tested-trust. A missing number stays missing.
// A run lives in the workspace (lib/workspace.tsx): leaving the page does not lose it, and
// since the server does not save Arena runs, that is the only place the result is kept.

import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { LevelBadge, ReasonChip } from '../components/LevelBadge'
import { ResultTable, SqlBlock } from '../components/ResultTable'
import { Robot, type RobotKind, type RobotMood } from '../components/Robot'
import { api } from '../lib/api'
import { useDatabase } from '../lib/useDatabase'
import { DatabasePicker } from '../components/DatabasePicker'
import { formatDate, seconds } from '../lib/format'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import { elapsedSeconds, useWorkspace } from '../lib/useWorkspace'
import type { ArenaRunResult, ArenaScore, Level, ModelInfo, TestedTrust } from '../lib/types'

const MAX_MODELS = 3

// The Arena shows three robots, in this order: one strong outside model,
// the base model before training, and the trained model.
// Outside model preference: Groq first (free tier, answers in about a second), then Gemini.
// A model whose key is not set is not reachable and is skipped.
const OUTSIDE_ORDER = ['groq', 'gemini']

function arenaThree(list: ModelInfo[]): ModelInfo[] {
  const outside = list.filter((m) => m.kind === 'outside')
  const strong =
    OUTSIDE_ORDER.map((id) => outside.find((m) => m.id === id && m.reachable)).find((m) => !!m) ??
    outside.find((m) => m.reachable) ??
    outside[0]
  const base = list.find((m) => m.kind === 'base')
  const own = list.find((m) => m.kind === 'own')
  return [strong, base, own].filter((m): m is ModelInfo => !!m)
}

// Example questions, only for databases we know. Other databases show none.
const TRY: Record<string, string[]> = {
  olist: ['Which payment type is used most often?', 'How many orders were canceled?', 'What is the average review score?'],
}

// GET /api/arena/{key} is not described field by field in docs/API.md. This page shows it only
// when it has the same shape as a live run (a "results" list); anything else is reported, not guessed.
function asRun(x: unknown): { question?: string; results: ArenaRunResult[] } | null {
  if (!x || typeof x !== 'object') return null
  const r = (x as { results?: unknown }).results
  if (!Array.isArray(r) || !r.every((i) => i && typeof i === 'object' && 'model_id' in i && 'status' in i)) return null
  return x as { question?: string; results: ArenaRunResult[] }
}

function robotKind(m: { kind: ModelInfo['kind'] }): RobotKind {
  if (m.kind === 'outside') return 'cloud'
  if (m.kind === 'base') return 'base'
  return 'grpo'
}

// What each model is. The trained model served today is SFT v2
// (verdict/engine/serving.py, PRODUCTION_CHECKPOINT); the GRPO runs are not served.
const STAGE: Record<ModelInfo['kind'], { tag: string; text: string }> = {
  outside: { tag: 'Outside model', text: 'A large cloud model, as a reference point' },
  base: { tag: 'Base model', text: 'The same Qwen before any training' },
  own: { tag: 'Fine-tuned · SFT v2', text: 'Trained on SQL examples. Ask uses this one' },
}

function mood(r: ArenaRunResult | undefined, running: boolean): RobotMood {
  if (running) return 'thinking'
  if (!r || r.status !== 'ok') return 'idle'
  if (r.level === 'trusted') return 'correct'
  if (r.level === 'reject') return 'wrong'
  return 'idle'
}

// The result card's top edge takes the verdict's colour, so verdict and card read as one.
const LEVEL_EDGE: Record<Level, string> = {
  trusted: 'border-t-lv-green',
  review: 'border-t-lv-yellow',
  reject: 'border-t-lv-red',
}

function gridCols(n: number): string {
  return n >= 3 ? 'md:grid-cols-3' : n === 2 ? 'md:grid-cols-2' : ''
}

type LaneModel = { model_id: string; label: string; kind: ModelInfo['kind']; reachable: boolean | null }

export default function Arena() {
  const { me } = useSession()
  const { current: db, databases } = useDatabase()
  const w = useWorkspace()
  const { setArenaPicked } = w
  const { question, task } = w.ws.arena
  const pickedRef = useRef(w.ws.arena.picked)
  useEffect(() => {
    pickedRef.current = w.ws.arena.picked
  }, [w.ws.arena.picked])
  const [keys, setKeys] = useState<string[] | null>(null)
  const [cached, setCached] = useState<{ key: string; data: unknown } | null>(null)
  const [cachedError, setCachedError] = useState<string | null>(null)
  const [models, setModels] = useState<ModelInfo[] | null>(null)
  const [modelsError, setModelsError] = useState<string | null>(null)
  const [scores, setScores] = useState<ArenaScore[] | null>(null)
  const [scoresError, setScoresError] = useState<string | null>(null)
  const [tested, setTested] = useState<TestedTrust | null>(null)

  useEffect(() => {
    api
      .models()
      .then((list) => {
        const three = arenaThree(list)
        setModels(three)
        // keep the user's earlier choice when coming back to the page; an earlier outside
        // model that is no longer in the lineup (say Gemini, now Groq) passes to the new one
        const before = pickedRef.current
        if (before === null) {
          setArenaPicked(three.map((m) => m.id))
        } else {
          const ids = new Set(three.map((m) => m.id))
          const kept = before.filter((id) => ids.has(id))
          const outsideNow = three.find((m) => m.kind === 'outside')
          const hadOutside = before.some((id) => !ids.has(id) && list.find((m) => m.id === id)?.kind === 'outside')
          if (outsideNow && hadOutside && !kept.includes(outsideNow.id)) kept.unshift(outsideNow.id)
          if (kept.length !== before.length || kept.some((id, i) => id !== before[i])) setArenaPicked(kept)
        }
      })
      .catch((e) => setModelsError(e instanceof Error ? e.message : 'Could not load the models'))
    api
      .arenaKeys()
      .then(setKeys)
      .catch(() => setKeys([]))
    api
      .arenaScores()
      .then(setScores)
      .catch((e) => setScoresError(e instanceof Error ? e.message : 'Could not load the scoreboard'))
    api
      .testedTrust()
      .then((r) => setTested(r.tested_trust && typeof r.tested_trust.precision === 'number' ? r.tested_trust : null))
      .catch(() => setTested(null))
  }, [setArenaPicked])

  const running = task?.status === 'running'
  const runModels = task?.models ?? []
  const run = task?.status === 'done' ? task.result : null
  const error = task?.status === 'error' ? task.error : null
  const picked = w.ws.arena.picked ?? []
  const now = useNow(running)
  const taskDb = task ? (databases?.find((d) => d.id === task.databaseId)?.name ?? task.databaseId) : null

  const isAdmin = me?.user.role === 'admin'
  const price = me?.prices.arena_outside_model ?? 0
  const outsidePicked = (models ?? []).filter((m) => picked.includes(m.id) && m.kind === 'outside').length
  const cost = isAdmin ? 0 : outsidePicked * price
  const cannotPay = !!me && !isAdmin && cost > me.credits.balance
  const ready = !!db && !!question.trim() && picked.length > 0

  function toggle(id: string) {
    if (running) return
    setArenaPicked(picked.includes(id) ? picked.filter((x) => x !== id) : picked.length >= MAX_MODELS ? picked : [...picked, id])
  }

  // One run at a time; the other pages stay free to use meanwhile.
  function start(q: string) {
    const text = q.trim()
    if (!text || running || picked.length === 0 || !db) return
    setCached(null)
    w.runArena(text, (models ?? []).filter((m) => picked.includes(m.id)), db.id)
  }

  async function openCached(key: string) {
    if (running) return
    setCachedError(null)
    w.clearArenaResult()
    try {
      setCached({ key, data: await api.arenaCached(key) })
    } catch (e) {
      setCachedError(e instanceof Error ? e.message : 'Could not open that saved run')
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault()
    void start(question)
  }

  const cacheHits = run?.results.filter((r) => r.cache_hit).length ?? 0
  // one lane per model in the lineup, plus any model of the last run that is no longer listed
  const lanes: LaneModel[] = [
    ...(models ?? []).map((m) => ({ model_id: m.id, label: m.label, kind: m.kind, reachable: m.reachable })),
    ...(run?.results ?? [])
      .filter((r) => !(models ?? []).some((m) => m.id === r.model_id))
      .map((r) => ({ model_id: r.model_id, label: r.label, kind: r.kind, reachable: null })),
  ]

  return (
    <div className="max-w-[80rem]">
      {/* 1. what the Arena is, and why it exists */}
      <header className="relative overflow-hidden rounded-2xl border border-line bg-surface px-6 py-6 sm:px-8">
        <div className="pointer-events-none absolute -right-24 -top-24 h-64 w-64 rounded-full bg-accent/5 blur-3xl" />
        <div className="text-xs font-semibold uppercase tracking-[0.18em] text-muted">Provider tool</div>
        <h1 className="mt-1 text-3xl font-bold tracking-tight">Model Arena</h1>
        <p className="mt-2 max-w-[46rem] text-ink/90">
          Compare how different SQL models read the same question on the same database, and inspect what each one produced, side by side.
        </p>
        <p className="mt-1 max-w-[46rem] text-sm text-muted">It makes model behaviour visible instead of treating the model as a black box.</p>
        <ul className="mt-5 flex flex-wrap gap-2 text-xs">
          {['Same question', 'Same database', 'Same 8 attempts and checks as Ask', 'Not saved, no review queue'].map((t) => (
            <li key={t} className="rounded-full border border-line bg-surface-2 px-3 py-1 text-muted">
              {t}
            </li>
          ))}
        </ul>
      </header>

      {/* 2. the test context */}
      <form onSubmit={onSubmit} className="mt-6 rounded-2xl border border-line bg-surface/60 p-5 sm:p-6">
        <h2 className="text-xs font-semibold uppercase tracking-[0.18em] text-muted">Test context</h2>
        <div className="mt-4 grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,20rem)_1fr]">
          <div className="min-w-0">
            <DatabasePicker disabled={running} />
          </div>
          <div className="min-w-0">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
              <label htmlFor="arena-q" className="shrink-0 text-sm text-muted">
                Question
              </label>
              <input
                id="arena-q"
                value={question}
                onChange={(e) => w.setArenaQuestion(e.target.value)}
                placeholder="Ask a data question"
                className="min-w-0 flex-1 rounded-md border border-line bg-bg px-4 py-2.5 text-ink placeholder:text-muted/60 focus:border-ink/40 focus:outline-none"
              />
              <button
                type="submit"
                disabled={running || !ready || cannotPay}
                className="shrink-0 rounded-md bg-accent px-6 py-2.5 text-sm font-bold text-on-accent disabled:opacity-40"
              >
                {running ? 'Running...' : 'Run comparison'}
              </button>
            </div>
          </div>
        </div>

        <div className="mt-3 space-y-1.5 text-xs text-muted">
          {!ready && !running && (
            <p>{picked.length === 0 ? 'Include at least one model below, then enter a question.' : 'Select a database and enter a question to compare the models.'}</p>
          )}
          {db && TRY[db.id] && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              Try:
              {TRY[db.id].map((t) => (
                <button
                  key={t}
                  type="button"
                  onClick={() => {
                    w.setArenaQuestion(t)
                    start(t)
                  }}
                  disabled={running || cannotPay || picked.length === 0}
                  className="text-ink/80 hover:text-ink hover:underline disabled:opacity-50"
                >
                  {t}
                </button>
              ))}
            </div>
          )}
          {me && (
            <p className={cannotPay ? 'text-lv-yellow' : ''}>
              {isAdmin
                ? 'Provider account: Arena runs are free.'
                : cost === 0
                  ? 'This run is free: only your own model is picked.'
                  : `This run costs up to ${cost} ${cost === 1 ? 'credit' : 'credits'}. You have ${me.credits.balance}. A model that fails or answers from the cache is not charged.`}
              {cannotPay && ' Not enough credits: pick fewer outside models, or ask your provider for more.'}
            </p>
          )}
        </div>
      </form>

      {/* what is being compared right now */}
      <div className="mt-8">
        {running && task && (
          <div className="flex flex-wrap items-center gap-3 text-sm text-muted">
            <span className="h-2 w-2 animate-pulse rounded-full bg-accent" />
            <span>
              Running <span className="text-ink">"{task.question}"</span>
              {taskDb ? (
                <>
                  {' '}
                  on <span className="text-ink">{taskDb}</span>
                </>
              ) : null}{' '}
              · <span className="tabular-nums text-ink">{elapsedSeconds(task.startedAt, now)}s</span>. The models run one after another and all results
              appear together. You can open other pages meanwhile.
            </span>
            <button type="button" onClick={w.cancelArena} className="rounded-md border border-line px-3 py-1 text-xs hover:border-lv-red hover:text-lv-red">
              Cancel
            </button>
          </div>
        )}
        {run && (
          <p className="text-sm text-muted">
            Results for <span className="text-ink">"{run.question}"</span>
            {taskDb ? (
              <>
                {' '}
                on <span className="text-ink">{taskDb}</span>
              </>
            ) : null}
          </p>
        )}
        {task?.status === 'cancelled' && task.note && (
          <p className="text-sm text-muted">
            "{task.question}": {task.note}
          </p>
        )}
        {error && (
          <div className="rounded-md border border-lv-red/50 bg-lv-red-tint p-4">
            <div className="font-semibold text-lv-red">{error.title}</div>
            <p className="mt-1 text-sm text-ink">{error.text}</p>
          </div>
        )}
      </div>

      {/* one lane per model: robot, connector, then that model's own result */}
      <section className="mt-4" aria-label="Models and their results">
        {modelsError && <p className="text-sm text-lv-red">{modelsError}</p>}
        {!models && !modelsError && <p className="text-sm text-muted">Loading models...</p>}
        {models && lanes.length === 0 && <p className="text-sm text-muted">The server lists no models.</p>}
        {lanes.length > 0 && (
          <div className={`grid grid-cols-1 gap-6 ${gridCols(lanes.length)}`}>
            {lanes.map((m) => {
              const listed = !!models?.some((x) => x.id === m.model_id)
              const on = picked.includes(m.model_id)
              return (
                <Lane
                  key={m.model_id}
                  model={m}
                  on={on}
                  canToggle={listed && !running && (on || picked.length < MAX_MODELS)}
                  onToggle={() => toggle(m.model_id)}
                  inRun={running && runModels.some((x) => x.id === m.model_id)}
                  hasRun={!!run}
                  result={run?.results.find((r) => r.model_id === m.model_id)}
                />
              )
            })}
          </div>
        )}
        {run && (
          <p className="mt-4 text-xs text-muted">
            {run.credits_charged > 0 ? `This run used ${run.credits_charged} ${run.credits_charged === 1 ? 'credit' : 'credits'}.` : 'This run used no credits.'}
            {cacheHits > 0 && ` ${cacheHits} ${cacheHits === 1 ? 'answer came' : 'answers came'} from the cache.`} One question shows how the models behave,
            not which is better; the evaluation below is measured on many questions.
          </p>
        )}
      </section>

      {/* saved runs of scripted questions: only when the server has some */}
      {keys && keys.length > 0 && (
        <Section title="Saved runs" note="Earlier runs of fixed questions, kept on the server. Opening one is free.">
          <div className="flex flex-wrap gap-2">
            {keys.map((k) => (
              <button
                key={k}
                onClick={() => void openCached(k)}
                className={`rounded-md border px-3 py-1.5 text-sm ${cached?.key === k ? 'border-ink/50 text-ink' : 'border-line text-muted hover:text-ink'}`}
              >
                {k.replace(/_/g, ' ')}
              </button>
            ))}
          </div>
          {cachedError && <p className="mt-3 text-sm text-lv-red">{cachedError}</p>}
          {cached && <CachedRun data={cached.data} />}
        </Section>
      )}

      {/* offline evaluation: real numbers from results.json, or "Not measured yet" */}
      <Section title="Evaluation" note="Measured offline on benchmark questions the models had not seen, not on this page.">
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_1.4fr]">
          <div className="rounded-xl border border-line bg-surface p-5">
            <div className="text-xs font-semibold uppercase tracking-wide text-muted">How often Trusted was right</div>
            {tested ? (
              <>
                <div className="mt-2 font-mono text-3xl font-bold text-ink">{Math.round(tested.precision * 100)}%</div>
                <p className="mt-2 text-xs leading-relaxed text-muted">
                  {tested.trusted != null && tested.trusted_correct != null && `${tested.trusted_correct} of ${tested.trusted} Trusted answers were right. `}
                  95% range {Math.round(tested.low * 100)}% to {Math.round(tested.high * 100)}%. On {tested.on}.
                  {tested.rule && ` ${tested.rule}.`}
                </p>
              </>
            ) : (
              <p className="mt-2 text-sm text-muted">Not measured yet.</p>
            )}
          </div>

          <div className="min-w-0 rounded-xl border border-line bg-surface p-5">
            <div className="text-xs font-semibold uppercase tracking-wide text-muted">Accuracy, one answer per question</div>
            {scoresError && <p className="mt-2 text-sm text-lv-red">{scoresError}</p>}
            {!scores && !scoresError && <p className="mt-2 text-sm text-muted">Loading...</p>}
            {scores && scores.length === 0 && <p className="mt-2 text-sm text-muted">Not measured yet.</p>}
            {scores && scores.length > 0 && (
              <div className="overflow-x-auto">
                <table className="mt-2 w-full text-sm">
                  <thead>
                    <tr className="border-b border-line text-left text-xs text-muted">
                      <th className="py-2 pr-4 font-medium">Model</th>
                      <th className="py-2 pr-4 font-medium">Benchmark</th>
                      <th className="py-2 pr-4 text-right font-medium">Questions</th>
                      <th className="py-2 pr-4 text-right font-medium">Accuracy</th>
                      <th className="py-2 font-medium">Measured</th>
                    </tr>
                  </thead>
                  <tbody>
                    {scores.map((s) => (
                      <tr key={`${s.model_id}-${s.benchmark}`} className="border-b border-line/60 last:border-b-0">
                        <td className="py-2.5 pr-4 text-ink">{s.label}</td>
                        <td className="py-2.5 pr-4 text-muted">{s.benchmark}</td>
                        <td className="py-2.5 pr-4 text-right font-mono tabular-nums text-muted">{s.n_questions.toLocaleString('en-US')}</td>
                        <td className="py-2.5 pr-4 text-right font-mono tabular-nums">
                          {s.accuracy === null ? <span className="font-sans text-muted">Not measured yet</span> : <span className="text-ink">{(s.accuracy * 100).toFixed(1)}%</span>}
                        </td>
                        <td className="whitespace-nowrap py-2.5 text-muted">{s.measured_at ? formatDate(s.measured_at) : ''}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </Section>
    </div>
  )
}

function Section({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <section className="mt-12 border-t border-line pt-8">
      <h2 className="text-base font-semibold">{title}</h2>
      {note && <p className="mt-1 text-sm text-muted">{note}</p>}
      <div className="mt-4">{children}</div>
    </section>
  )
}

// One model's lane: the model on top, a connector, and its own result underneath, so a result
// can never be read as belonging to another model.
function Lane({
  model,
  on,
  canToggle,
  onToggle,
  inRun,
  hasRun,
  result,
}: {
  model: LaneModel
  on: boolean
  canToggle: boolean
  onToggle: () => void
  inRun: boolean
  hasRun: boolean
  result: ArenaRunResult | undefined
}) {
  const own = model.kind === 'own'
  const stage = STAGE[model.kind]
  const active = on || inRun || !!result
  return (
    <div className={`flex min-w-0 flex-col transition-opacity ${active ? '' : 'opacity-50'}`}>
      {/* the model */}
      <div className={`rounded-2xl bg-surface px-4 pb-4 pt-3 border ${own ? 'border-ink/30 ring-1 ring-ink/15' : 'border-line'}`}>
        <div className="flex items-center justify-between gap-2">
          <span className={`rounded-full px-2.5 py-0.5 text-[0.6875rem] font-semibold uppercase tracking-wide ${own ? 'bg-ink text-bg' : 'border border-line text-muted'}`}>
            {stage.tag}
          </span>
          <button
            type="button"
            onClick={onToggle}
            disabled={!canToggle}
            aria-pressed={on}
            className={`rounded-full border px-2.5 py-0.5 text-[0.6875rem] font-medium disabled:cursor-default ${
              on ? 'border-ink/30 text-ink' : 'border-line text-muted hover:text-ink'
            } ${canToggle ? 'hover:border-ink/50' : ''}`}
            title={on ? 'Leave this model out of the next run' : 'Include this model in the next run'}
          >
            {on ? 'Included' : 'Left out'}
          </button>
        </div>
        <div className="mt-1 flex h-40 items-end justify-center">
          <Robot kind={robotKind(model)} mood={mood(result, inRun)} title={`${model.label} robot`} className="h-36" />
        </div>
        <div className="mt-3 text-center">
          <div className={`truncate text-ink ${own ? 'font-bold' : 'font-semibold'}`} title={model.label}>
            {model.label}
          </div>
          <div className="mt-0.5 text-xs text-muted">{stage.text}</div>
          {model.reachable !== null && !result && (
            <div className="mt-2 inline-flex items-center gap-1.5 text-xs text-muted">
              <span className={`h-1.5 w-1.5 rounded-full ${model.reachable ? 'bg-lv-green' : 'bg-lv-yellow'}`} />
              {model.reachable ? 'Reachable' : 'Not reachable'}
            </div>
          )}
        </div>
      </div>

      {/* the connector: this model's result hangs directly under it */}
      <div className="flex flex-col items-center" aria-hidden="true">
        <div className={`h-8 w-px ${active ? 'bg-muted/50' : 'bg-line'}`} />
        <svg width="12" height="8" viewBox="0 0 12 8" className={active ? 'text-muted/70' : 'text-line'}>
          <path d="M1 1 L6 7 L11 1" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </div>

      {/* its result */}
      <ResultCard label={model.label} on={on} inRun={inRun} hasRun={hasRun} result={result} />
    </div>
  )
}

function ResultCard({
  label,
  on,
  inRun,
  hasRun,
  result,
}: {
  label: string
  on: boolean
  inRun: boolean
  hasRun: boolean
  result: ArenaRunResult | undefined
}) {
  const edge = result?.status === 'ok' && result.level ? `border-t-2 ${LEVEL_EDGE[result.level]}` : ''
  return (
    <div className={`mt-1 flex min-w-0 flex-1 flex-col rounded-2xl border border-line bg-surface p-4 ${edge}`} aria-label={`Result of ${label}`}>
      <div className="mb-3 flex items-center justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-[0.14em] text-muted">Result</span>
        {result?.status === 'ok' && result.level && <LevelBadge level={result.level} />}
      </div>
      {result ? (
        <ResultBody r={result} />
      ) : inRun ? (
        <div className="space-y-2" aria-live="polite">
          <p className="text-sm text-muted">Writing 8 attempts and checking each one...</p>
          <div className="h-2 w-3/4 animate-pulse rounded bg-surface-2" />
          <div className="h-2 w-1/2 animate-pulse rounded bg-surface-2" />
        </div>
      ) : (
        <p className="text-sm text-muted">{hasRun && !on ? 'Left out of this run.' : hasRun ? 'Not in the last run.' : on ? 'No result yet. Run a comparison to see this model’s answer here.' : 'Left out. Include it to see its answer here.'}</p>
      )}
    </div>
  )
}

function Field({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <div className="mb-1 text-[0.6875rem] font-semibold uppercase tracking-[0.12em] text-muted">{title}</div>
      {children}
    </div>
  )
}

function ResultBody({ r }: { r: ArenaRunResult }) {
  if (r.status === 'off') {
    return <p className="text-sm text-muted">Not run. {r.error ?? 'This model is turned off on this server.'}</p>
  }
  if (r.status === 'error') {
    return (
      <Field title="Execution">
        <p className="text-sm">
          <span className="font-semibold text-lv-red">Failed.</span> <span className="break-words text-ink">{r.error ?? 'This model did not answer.'}</span>
        </p>
      </Field>
    )
  }
  const showAgree = r.n_attempts > 0 && !r.reasons.some((x) => x.code === 'agreement')
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <Field title="Answer">
        <div className="break-words font-mono text-lg text-ink">{r.answer_text ?? <span className="font-sans text-sm text-muted">No answer shown</span>}</div>
      </Field>

      <Field title="Generated SQL">
        {r.sql ? (
          <div className="max-h-56 overflow-auto text-sm">
            <SqlBlock sql={r.sql} />
          </div>
        ) : (
          <p className="text-sm text-muted">No SQL returned.</p>
        )}
      </Field>

      <Field title="Verification">
        <div className="space-y-2 text-sm">
          {showAgree && (
            <p className="text-ink">
              {r.agree} of {r.n_attempts} attempts agree.
            </p>
          )}
          {r.reasons.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {r.reasons.map((x) => (
                <ReasonChip key={x.code + x.text}>{x.text}</ReasonChip>
              ))}
            </div>
          )}
          {!showAgree && r.reasons.length === 0 && <p className="text-muted">No checks reported.</p>}
        </div>
      </Field>

      <Field title="Execution">
        <p className="text-sm text-ink">
          {r.answer_text !== null || r.columns.length > 0 ? (
            <span className="text-lv-green">Executed, read-only.</span>
          ) : (
            <span className="text-lv-red">No attempt returned a result.</span>
          )}{' '}
          <span className="text-muted">{r.cache_hit ? 'From the cache.' : `Took ${seconds(r.latency_ms)} to write and check all attempts.`}</span>
        </p>
      </Field>

      {r.columns.length > 0 && r.rows.length > 1 && (
        <details className="text-sm">
          <summary className="cursor-pointer text-xs text-muted hover:text-ink">Rows ({r.rows.length})</summary>
          <div className="mt-2 overflow-x-auto">
            <ResultTable columns={r.columns} rows={r.rows} max={20} />
          </div>
        </details>
      )}
    </div>
  )
}

function CachedRun({ data }: { data: unknown }) {
  const run = asRun(data)
  if (!run) {
    return <p className="mt-4 text-sm text-muted">This saved run is in a format this page does not know yet, so it is not shown.</p>
  }
  return (
    <div className="mt-4">
      {run.question && <p className="mb-2 text-sm text-ink">{run.question}</p>}
      <div className={`grid grid-cols-1 gap-6 ${gridCols(run.results.length)}`}>
        {run.results.map((r) => (
          <Lane
            key={r.model_id}
            model={{ model_id: r.model_id, label: r.label, kind: r.kind, reachable: null }}
            on
            canToggle={false}
            onToggle={() => {}}
            inRun={false}
            hasRun
            result={r}
          />
        ))}
      </div>
    </div>
  )
}
