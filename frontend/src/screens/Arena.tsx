// Model Arena (provider only): three models answer the same question on the same data.
// Every answer goes through the same verifier and trust rules as Ask (POST /api/arena/run).
// One model failing or being off never hides the others. Arena runs are not saved as asks.
// Layout: the three robots (one per model) at the top, then the question, then the results of a
// real run (empty until one has run), saved runs, and the offline evaluation numbers.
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
import type { ArenaRunResult, ArenaScore, ModelInfo, TestedTrust } from '../lib/types'

const MAX_MODELS = 3

// The Arena shows three robots, in this order: one strong outside model,
// the base model before training, and the trained model.
const OUTSIDE_FIRST = 'gemini'

function arenaThree(list: ModelInfo[]): ModelInfo[] {
  const outside = list.filter((m) => m.kind === 'outside')
  const strong = outside.find((m) => m.id === OUTSIDE_FIRST) ?? outside.find((m) => m.reachable) ?? outside[0]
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

function role(kind: ModelInfo['kind']): string {
  if (kind === 'own') return 'Our trained model (the one Ask uses)'
  if (kind === 'base') return 'The same model before training'
  return 'Large outside model, for comparison'
}

function mood(r: ArenaRunResult | undefined, running: boolean): RobotMood {
  if (running) return 'thinking'
  if (!r || r.status !== 'ok') return 'idle'
  if (r.level === 'trusted') return 'correct'
  if (r.level === 'reject') return 'wrong'
  return 'idle'
}

function gridCols(n: number): string {
  return n >= 3 ? 'md:grid-cols-3' : n === 2 ? 'md:grid-cols-2' : ''
}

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
        // keep the user's earlier choice when coming back to the page
        if (pickedRef.current === null) setArenaPicked(three.map((m) => m.id))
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

  // result cards: the models of the current run, or the picked models while it runs
  const resultModels: { model_id: string; label: string; kind: ModelInfo['kind'] }[] = run
    ? run.results
    : running
      ? runModels.map((m) => ({ model_id: m.id, label: m.label, kind: m.kind }))
      : []
  const cacheHits = run?.results.filter((r) => r.cache_hit).length ?? 0

  return (
    <div className="max-w-[80rem]">
      <header>
        <h1 className="text-2xl font-semibold">Model Arena</h1>
        <p className="mt-1 max-w-[50rem] text-sm text-muted">
          See how three models answer the same question on the same data. Every answer goes through the same checks as Ask: 8 attempts, each run
          read-only, grouped, and given a verdict. Arena runs are not saved and do not go to the review queue.
        </p>
      </header>

      {/* the lineup: one robot per model; click a model to include or leave it out */}
      <section className="mt-8 rounded-2xl border border-line bg-surface/60 px-4 pb-5 pt-6">
        {modelsError && <p className="text-sm text-lv-red">{modelsError}</p>}
        {!models && !modelsError && <p className="text-sm text-muted">Loading models...</p>}
        {models && models.length === 0 && <p className="text-sm text-muted">The server lists no models.</p>}
        {models && models.length > 0 && (
          <div className={`grid grid-cols-1 gap-4 ${gridCols(models.length)}`}>
            {models.map((m) => {
              const on = picked.includes(m.id)
              const full = !on && picked.length >= MAX_MODELS
              const inRun = running && runModels.some((x) => x.id === m.id)
              const result = run?.results.find((r) => r.model_id === m.id)
              return (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => toggle(m.id)}
                  disabled={running || full}
                  aria-pressed={on}
                  className={`flex flex-col items-center rounded-xl border px-4 pb-4 pt-2 text-center transition-colors ${
                    on ? (m.kind === 'own' ? 'border-brand bg-brand/10' : 'border-muted/40 bg-surface') : 'border-transparent opacity-45 hover:opacity-80'
                  } disabled:cursor-default`}
                >
                  <div className="flex h-40 items-end justify-center">
                    <Robot kind={robotKind(m)} mood={mood(result, inRun)} title={`${m.label} robot`} className="h-36" />
                  </div>
                  <div className="mt-2 max-w-full truncate font-semibold text-ink" title={m.label}>{m.label}</div>
                  <div className="text-xs text-muted">{role(m.kind)}</div>
                  <div className="mt-2 flex items-center gap-2 text-xs">
                    <span className={`h-1.5 w-1.5 rounded-full ${m.reachable ? 'bg-lv-green' : 'bg-lv-yellow'}`} />
                    <span className="text-muted">{m.reachable ? 'Reachable' : 'Not reachable'}</span>
                    <span className="text-muted">·</span>
                    <span className={on ? 'text-ink' : 'text-muted'}>{on ? 'In this run' : 'Left out'}</span>
                  </div>
                </button>
              )
            })}
          </div>
        )}
      </section>

      {/* question */}
      <form onSubmit={onSubmit} className="mt-6">
        <div className="mb-3">
          <DatabasePicker disabled={running} />
        </div>
        <div className="flex gap-3">
          <input
            value={question}
            onChange={(e) => w.setArenaQuestion(e.target.value)}
            placeholder="Ask one question for all the models in the run"
            aria-label="Question for the Arena"
            className="min-w-0 flex-1 rounded-md border border-line bg-surface px-4 py-2.5 text-ink placeholder:text-muted/60 focus:border-brand focus:outline-none"
          />
          <button
            type="submit"
            disabled={running || !question.trim() || picked.length === 0 || cannotPay || !db}
            className="shrink-0 rounded-md bg-brand px-6 py-2.5 text-sm font-semibold text-on-brand disabled:opacity-50"
          >
            {running ? 'Running...' : `Compare ${picked.length} ${picked.length === 1 ? 'model' : 'models'}`}
          </button>
        </div>
        {db && TRY[db.id] && (
          <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted">
            Try:
            {TRY[db.id].map((t) => (
              <button key={t} type="button" onClick={() => void start(t)} disabled={running || cannotPay} className="text-ink/80 hover:text-ink hover:underline disabled:opacity-50">
                {t}
              </button>
            ))}
          </div>
        )}
        {me && (
          <p className={`mt-2 text-xs ${cannotPay ? 'text-lv-yellow' : 'text-muted'}`}>
            {isAdmin
              ? 'Provider account: Arena runs are free.'
              : cost === 0
                ? 'This run is free: only your own model is picked.'
                : `This run costs up to ${cost} ${cost === 1 ? 'credit' : 'credits'}. You have ${me.credits.balance}. A model that fails or answers from the cache is not charged.`}
            {cannotPay && ' Not enough credits: pick fewer outside models, or ask your provider for more.'}
          </p>
        )}
      </form>

      {/* results */}
      <Section title="Results">
        {error && (
          <div className="rounded-md border border-lv-red/50 bg-lv-red-tint p-4">
            <div className="font-semibold text-lv-red">{error.title}</div>
            <p className="mt-1 text-sm text-ink">{error.text}</p>
          </div>
        )}

        {running && task && (
          <div className="mb-4 flex flex-wrap items-center gap-3 text-sm text-muted">
            <span>
              Running "{task.question}"{taskDb ? ` on ${taskDb}` : ''}.{' '}
              <span className="font-mono tabular-nums text-ink">{elapsedSeconds(task.startedAt, now)} s</span>. Each model writes 8 attempts and every one
              is checked. This can take a minute or more; you can open other pages meanwhile.
            </span>
            <button type="button" onClick={w.cancelArena} className="rounded-md border border-line px-3 py-1 text-xs hover:border-lv-red hover:text-lv-red">
              Cancel
            </button>
          </div>
        )}
        {task?.status === 'cancelled' && task.note && <p className="mb-4 text-sm text-muted">"{task.question}": {task.note}</p>}

        {resultModels.length > 0 && !error ? (
          <>
            {run && <p className="mb-3 text-sm text-ink">"{run.question}"{taskDb ? <span className="text-muted"> on {taskDb}</span> : null}</p>}
            <div className={`grid grid-cols-1 gap-4 ${gridCols(resultModels.length)}`}>
              {resultModels.map((c) => (
                <ResultCard key={c.model_id} label={c.label} kind={c.kind} result={run?.results.find((x) => x.model_id === c.model_id)} running={running} />
              ))}
            </div>
            {run && (
              <p className="mt-3 text-xs text-muted">
                {run.credits_charged > 0 ? `This run used ${run.credits_charged} ${run.credits_charged === 1 ? 'credit' : 'credits'}.` : 'This run used no credits.'}
                {cacheHits > 0 && ` ${cacheHits} ${cacheHits === 1 ? 'answer came' : 'answers came'} from the cache.`} One question shows how the models
                behave, not which is better; the evaluation below is measured on many questions.
              </p>
            )}
          </>
        ) : (
          !error &&
          !running && (
            <div className="rounded-xl border border-dashed border-line px-6 py-8 text-center">
              <div className="font-semibold text-ink">No comparison run yet</div>
              <p className="mx-auto mt-1 max-w-[32rem] text-sm text-muted">
                Pick the models above, ask a question, and press Compare to see how each one answers the same question.
              </p>
            </div>
          )
        )}
      </Section>

      {/* saved runs of scripted questions: only when the server has some */}
      {keys && keys.length > 0 && (
        <Section title="Saved runs" note="Earlier runs of fixed questions, kept on the server. Opening one is free.">
          <div className="flex flex-wrap gap-2">
            {keys.map((k) => (
              <button
                key={k}
                onClick={() => void openCached(k)}
                className={`rounded-md border px-3 py-1.5 text-sm ${cached?.key === k ? 'border-brand text-ink' : 'border-line text-muted hover:text-ink'}`}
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

function ResultCard({
  label,
  kind,
  result,
  running,
}: {
  label: string
  kind: ModelInfo['kind']
  result: ArenaRunResult | undefined
  running: boolean
}) {
  return (
    <div className={`flex min-w-0 flex-col rounded-xl border bg-surface p-4 ${kind === 'own' ? 'border-brand/60' : 'border-line'}`}>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate font-semibold" title={label}>{label}</div>
          <div className="text-xs text-muted">{role(kind)}</div>
        </div>
        {result?.status === 'ok' && result.level && <LevelBadge level={result.level} />}
      </div>
      {running && !result && <p className="mt-4 text-sm text-muted">Working...</p>}
      {result && <ResultBody r={result} />}
    </div>
  )
}

function ResultBody({ r }: { r: ArenaRunResult }) {
  if (r.status === 'off') {
    return <p className="mt-4 text-sm text-muted">Not run. {r.error ?? 'This model is turned off on this server.'}</p>
  }
  if (r.status === 'error') {
    return (
      <p className="mt-4 text-sm">
        <span className="font-semibold text-lv-red">Failed.</span> <span className="text-ink">{r.error ?? 'This model did not answer.'}</span>
      </p>
    )
  }
  return (
    <div className="mt-4 flex min-w-0 flex-col gap-3">
      <div>
        <div className="text-xs text-muted">Answer</div>
        <div className="mt-0.5 break-words font-mono text-lg text-ink">{r.answer_text ?? <span className="font-sans text-sm text-muted">No answer shown</span>}</div>
      </div>
      {r.reasons.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {r.reasons.map((x) => (
            <ReasonChip key={x.code + x.text}>{x.text}</ReasonChip>
          ))}
        </div>
      )}
      <div className="text-xs text-muted">
        {r.n_attempts > 0 && !r.reasons.some((x) => x.code === 'agreement') && `${r.agree} of ${r.n_attempts} attempts agree. `}
        {r.cache_hit ? 'From the cache.' : `Took ${seconds(r.latency_ms)}.`}
      </div>
      {r.sql && (
        <details className="text-sm">
          <summary className="cursor-pointer text-xs text-brand-text">SQL</summary>
          <div className="mt-2 overflow-x-auto">
            <SqlBlock sql={r.sql} />
          </div>
        </details>
      )}
      {r.columns.length > 0 && r.rows.length > 1 && (
        <details className="text-sm">
          <summary className="cursor-pointer text-xs text-brand-text">Rows ({r.rows.length})</summary>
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
      <div className={`grid grid-cols-1 gap-4 ${gridCols(run.results.length)}`}>
        {run.results.map((r) => (
          <ResultCard key={r.model_id} label={r.label} kind={r.kind} result={r} running={false} />
        ))}
      </div>
    </div>
  )
}
