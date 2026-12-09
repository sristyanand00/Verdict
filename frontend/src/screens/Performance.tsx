// Model Performance / Evaluations: benchmark runs across curated categories.
// Clearly separates scripted trust-engine benchmarks from live-model evaluations and profile gates.

import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { DecisionBadge } from '../components/StatusBadge'
import { api, isAbort } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate, timeAgo } from '../lib/format'
import { PERMS } from '../lib/rbac'
import { useNow } from '../lib/useNow'
import { useSession } from '../lib/useSession'
import type { Evaluation, EvaluationSuite } from '../lib/types'

const pct = (x: number | null | undefined) => (x === null || x === undefined ? '—' : `${(x * 100).toFixed(1)}%`)
const interval = (ci: [number, number] | null | undefined) =>
  ci ? `95% CI ${(ci[0] * 100).toFixed(1)}–${(ci[1] * 100).toFixed(1)}%` : undefined
const money = (cost: number | string) => (typeof cost === 'number' ? `$${cost.toFixed(4)}` : cost)

export default function Performance() {
  const { can } = useSession()
  const canRun = can(PERMS.RUN_EVALUATIONS)

  const [suites, setSuites] = useState<EvaluationSuite[]>([])
  const [selectedSuite, setSelectedSuite] = useState('shop-v1')
  const [runs, setRuns] = useState<Evaluation[] | null>(null)
  const [open, setOpen] = useState<Evaluation | null>(null)
  const [caseFilter, setCaseFilter] = useState<'all' | 'failed'>('all')
  const [categoryFilter, setCategoryFilter] = useState<string>('all')

  const [busyMode, setBusyMode] = useState<'scripted' | 'live' | null>(null)
  const [startedAt, setStartedAt] = useState<number | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const now = useNow(busyMode !== null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    Promise.all([api.evaluationSuites().catch(() => [] as EvaluationSuite[]), api.evaluations()])
      .then(([suiteList, runList]) => {
        setSuites(suiteList)
        if (suiteList.length > 0 && !suiteList.some((s) => s.id === selectedSuite)) {
          setSelectedSuite(suiteList[0].id)
        }
        setRuns(runList)
        setError(null)
        if (runList[0] && !open) {
          void api.evaluation(runList[0].id).then(setOpen).catch(() => undefined)
        }
      })
      .catch((e) => setError(describeError(e, 'Could not load evaluations').text))
  }, [open, selectedSuite])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    return () => abortRef.current?.abort()
  }, [])

  async function run(agents: 'scripted' | 'live') {
    if (!canRun || busyMode) return
    const controller = new AbortController()
    abortRef.current = controller
    setBusyMode(agents)
    setStartedAt(Date.now())
    setError(null)
    try {
      const created = await api.runEvaluation({ suite: selectedSuite, agents, signal: controller.signal })
      setOpen(created)
      const list = await api.evaluations()
      setRuns(list)
    } catch (e) {
      if (!isAbort(e)) {
        setError(describeError(e, 'Could not run the evaluation').text)
      }
    } finally {
      abortRef.current = null
      setBusyMode(null)
      setStartedAt(null)
    }
  }

  const shown = open ?? runs?.[0] ?? null
  const m = shown?.summary
  const isScripted = m?.agents === 'scripted'
  const cases = (shown?.cases ?? []).filter((c) => {
    if (caseFilter === 'failed' && c.correct) return false
    if (categoryFilter !== 'all' && c.category !== categoryFilter) return false
    return true
  })

  return (
    <div className="mx-auto max-w-[78rem] space-y-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Model Performance &amp; Evaluations</h1>
          <p className="mt-1 max-w-2xl text-sm text-muted">
            Measure trust engine decisions across curated benchmark cases. Scripted runs test deterministic checks against fixture agents; live runs call your configured model. For tenant profile approval gates, use{' '}
            <Link to="/profiles" className="text-brand-text hover:underline">
              Intelligence Profiles
            </Link>
            .
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {suites.length > 0 && (
            <select
              aria-label="Evaluation suite"
              value={selectedSuite}
              disabled={busyMode !== null}
              onChange={(e) => setSelectedSuite(e.target.value)}
              className="rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
            >
              {suites.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.id} ({s.cases} cases)
                </option>
              ))}
            </select>
          )}
          {canRun && (
            <>
              <button
                type="button"
                onClick={() => void run('scripted')}
                disabled={busyMode !== null}
                className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
              >
                {busyMode === 'scripted'
                  ? `Running scripted... ${Math.max(0, Math.floor((now - (startedAt ?? now)) / 1000))} s`
                  : 'Run scripted benchmark'}
              </button>
              <button
                type="button"
                onClick={() => void run('live')}
                disabled={busyMode !== null}
                className="rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-ink hover:bg-brand/15 disabled:opacity-50"
              >
                {busyMode === 'live'
                  ? `Running live... ${Math.max(0, Math.floor((now - (startedAt ?? now)) / 1000))} s`
                  : 'Run live-model benchmark'}
              </button>
              {busyMode !== null && (
                <button
                  type="button"
                  onClick={() => abortRef.current?.abort()}
                  className="rounded-lg border border-line px-3 py-2 text-xs text-muted hover:border-lv-red hover:text-lv-red"
                >
                  Cancel
                </button>
              )}
            </>
          )}
        </div>
      </div>

      {!canRun && (
        <div className="rounded-xl border border-line bg-surface p-4 text-xs text-muted">
          You can inspect benchmark runs for your organization. Only approvers and owners can launch new evaluation runs.
        </div>
      )}

      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{error}</p>}

      {!runs && !error && (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          {[1, 2, 3, 4].map((i) => (
            <div key={i} className="h-20 animate-pulse rounded-2xl border border-line bg-surface" />
          ))}
        </div>
      )}

      {runs && runs.length === 0 && !shown && (
        <div className="rounded-2xl border border-dashed border-line p-10 text-center text-sm text-muted">
          No evaluation runs recorded for your organization yet.
          {canRun && ' Run a scripted or live-model benchmark above to generate measurements.'}
        </div>
      )}

      {shown && m && (
        <section className="space-y-6">
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line bg-surface px-4 py-3 text-xs">
            <div className="flex flex-wrap items-center gap-3">
              <span className="font-mono font-bold text-ink">{shown.suite}</span>
              <span
                className={`rounded-full border px-2.5 py-0.5 font-semibold ${
                  isScripted
                    ? 'border-line bg-surface-2 text-muted'
                    : 'border-brand/60 bg-brand/15 text-brand-text'
                }`}
              >
                {isScripted ? 'Scripted fixtures (deterministic trust engine)' : `Live model: ${m.agents}`}
              </span>
              <span className="text-muted">{m.cases} cases</span>
            </div>
            <span className="text-muted">Run {formatDate(shown.created_at)} ({timeAgo(shown.created_at)})</span>
          </div>

          {isScripted && (
            <p className="text-xs text-muted">
              Note: Scripted runs supply fixed Challenger and Verifier fixtures to isolate and test deterministic policy, semantic, and invariant checks. Run a live-model evaluation to measure real model judgment.
            </p>
          )}

          {/* Primary Metrics */}
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <StatTile label="Accuracy" value={pct(m.accuracy)} />
            <StatTile label="False ALLOW rate" value={pct(m.false_allow_rate)} warn={m.false_allow_rate > 0} />
            <StatTile label="False BLOCK rate" value={pct(m.false_block_rate)} />
            <StatTile label="Review rate" value={pct(m.review_rate)} />
            <StatTile label="Semantic accuracy" value={pct(m.semantic_accuracy)} />
            <StatTile label="Security violations" value={String(m.security_violations)} warn={m.security_violations > 0} />
            <StatTile label="Latency (mean / p95)" value={`${m.latency_ms_mean} / ${m.latency_ms_p95} ms`} />
            <StatTile label="Tokens / cost" value={`${m.tokens.toLocaleString('en-US')} / ${money(m.cost)}`} />
          </div>

          {m.false_allow_ci95 !== undefined && (
            <div className="rounded-2xl border border-line bg-surface p-5">
              <h2 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">
                DemoShop exam: {m.split ?? 'test'} split, whole pipeline
              </h2>
              <dl className="mt-3 grid grid-cols-2 gap-3 text-sm md:grid-cols-4">
                {(
                  [
                    ['False ALLOW', pct(m.false_allow_rate), interval(m.false_allow_ci95)],
                    ['Accuracy', pct(m.accuracy), interval(m.accuracy_ci95)],
                    ['False BLOCK', pct(m.false_block_rate), interval(m.false_block_ci95)],
                    ['Answer accuracy', pct(m.answer_accuracy), 'rows match the answer key'],
                    ['Accuracy among ALLOWs', pct(m.accuracy_among_allows), undefined],
                    ['Clarify rate', pct(m.clarify_rate), 'the analyst asked a question back'],
                    ['Coverage', pct(m.coverage), 'ALLOW or BLOCK, no person needed'],
                    [
                      'Without Agents 2–3',
                      m.ablation ? `false ALLOW ${pct(m.ablation.false_allow_rate)}` : '—',
                      m.ablation
                        ? `${m.ablation.false_allows_prevented} false ALLOW prevented, ${m.ablation.false_reviews_added} false reviews added`
                        : undefined,
                    ],
                  ] as const
                ).map(([label, value, sub]) => (
                  <div key={label}>
                    <dt className="text-xs text-muted">{label}</dt>
                    <dd className="font-mono font-bold text-ink">{value}</dd>
                    {sub && <dd className="text-[0.7rem] text-muted">{sub}</dd>}
                  </div>
                ))}
              </dl>
            </div>
          )}

          {/* Agent-level Metrics + Decisions Distribution */}
          <div className="grid gap-4 md:grid-cols-2">
            <div className="rounded-2xl border border-line bg-surface p-5">
              <h2 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">
                Agent pipeline signals {isScripted ? '(scripted fixtures)' : '(live)'}
              </h2>
              <dl className="mt-3 grid grid-cols-2 gap-3 text-sm">
                <div>
                  <dt className="text-xs text-muted">Challenger detection</dt>
                  <dd className="font-mono font-bold text-ink">
                    {m.challenger_detection_rate !== undefined ? pct(m.challenger_detection_rate) : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted">Verifier accuracy</dt>
                  <dd className="font-mono font-bold text-ink">
                    {m.evidence_verification_accuracy !== undefined ? pct(m.evidence_verification_accuracy) : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted">Shared error rate</dt>
                  <dd className="font-mono font-bold text-ink">
                    {m.shared_error_rate !== undefined ? pct(m.shared_error_rate) : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted">Pipeline reliability</dt>
                  <dd className="font-mono font-bold text-ink">
                    {m.pipeline_reliability !== undefined ? pct(m.pipeline_reliability) : '—'}
                  </dd>
                </div>
              </dl>
            </div>

            <div className="rounded-2xl border border-line bg-surface p-5">
              <h2 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">Decision distribution</h2>
              <div className="mt-3 flex flex-wrap gap-3">
                {(['ALLOW', 'REVIEW', 'BLOCK'] as const).map((d) => (
                  <div key={d} className="flex items-center gap-2 rounded-xl border border-line bg-surface-2 px-3 py-2">
                    <DecisionBadge decision={d} />
                    <span className="font-mono text-base font-bold text-ink">{m.decisions[d] ?? 0}</span>
                  </div>
                ))}
                {m.decisions.CLARIFY !== undefined && (
                  <div className="flex items-center gap-2 rounded-xl border border-line bg-surface-2 px-3 py-2">
                    <DecisionBadge decision="REVIEW" />
                    <span className="text-xs text-muted">clarify</span>
                    <span className="font-mono text-base font-bold text-ink">{m.decisions.CLARIFY}</span>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Per-category breakdown */}
          <div className="overflow-hidden rounded-2xl border border-line bg-surface">
            <div className="border-b border-line bg-surface-2 px-4 py-2.5 text-xs font-extrabold uppercase tracking-[0.12em] text-muted">
              Per-category results
            </div>
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line text-left text-xs text-muted">
                  <th className="px-4 py-2 font-medium">Category</th>
                  <th className="px-4 py-2 text-right font-medium">Cases</th>
                  <th className="px-4 py-2 text-right font-medium">Accuracy</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(m.by_category).map(([cat, v]) => (
                  <tr key={cat} className="border-t border-line/60">
                    <td className="px-4 py-2.5 capitalize text-ink">{cat.replace(/_/g, ' ')}</td>
                    <td className="px-4 py-2.5 text-right font-mono text-muted">{v.cases}</td>
                    <td className={`px-4 py-2.5 text-right font-mono font-semibold ${v.accuracy < 1 ? 'text-lv-yellow' : 'text-lv-green'}`}>
                      {pct(v.accuracy)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* Case-level inspection */}
          {shown.cases && (
            <div className="overflow-hidden rounded-2xl border border-line bg-surface">
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line bg-surface-2 px-4 py-3">
                <span className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">
                  Benchmark cases ({cases.length})
                </span>
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <button
                    type="button"
                    onClick={() => setCaseFilter('all')}
                    className={`rounded-full px-3 py-1 ${caseFilter === 'all' ? 'bg-brand text-on-brand' : 'border border-line text-muted'}`}
                  >
                    All ({shown.cases.length})
                  </button>
                  <button
                    type="button"
                    onClick={() => setCaseFilter('failed')}
                    className={`rounded-full px-3 py-1 ${caseFilter === 'failed' ? 'bg-lv-red text-bg font-bold' : 'border border-line text-muted'}`}
                  >
                    Failed ({shown.cases.filter((c) => !c.correct).length})
                  </button>
                  <select
                    aria-label="Filter cases by category"
                    value={categoryFilter}
                    onChange={(e) => setCategoryFilter(e.target.value)}
                    className="rounded-lg border border-line bg-surface px-2.5 py-1 text-xs text-ink"
                  >
                    <option value="all">All categories</option>
                    {Object.keys(m.by_category).map((cat) => (
                      <option key={cat} value={cat}>
                        {cat}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              {cases.length === 0 ? (
                <p className="p-6 text-sm text-muted">No benchmark cases match the active filter.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="border-b border-line text-left text-muted">
                        <th className="px-4 py-2 font-medium">Case</th>
                        <th className="px-4 py-2 font-medium">Category</th>
                        <th className="px-4 py-2 font-medium">Expected</th>
                        <th className="px-4 py-2 font-medium">Actual</th>
                        <th className="px-4 py-2 font-medium">Semantic</th>
                        <th className="px-4 py-2 text-right font-medium">Latency</th>
                        <th className="px-4 py-2 font-medium">Reasons</th>
                      </tr>
                    </thead>
                    <tbody>
                      {cases.map((c) => (
                        <tr key={c.id} className={`border-t border-line/60 ${!c.correct ? 'bg-lv-red-tint/30' : ''}`}>
                          <td className="px-4 py-2.5 font-mono font-bold text-ink">{c.id}</td>
                          <td className="px-4 py-2.5 text-muted">{c.category}</td>
                          <td className="px-4 py-2.5"><DecisionBadge decision={c.expected} /></td>
                          <td className="px-4 py-2.5">
                            <DecisionBadge decision={c.decision} />
                            {c.restricted_released && (
                              <span className="ml-1.5 rounded bg-lv-red px-1.5 py-0.5 text-[0.6rem] font-bold text-bg">SECURITY</span>
                            )}
                          </td>
                          <td className="px-4 py-2.5 text-muted">
                            {c.semantic_ok === null || c.semantic_ok === undefined ? '—' : c.semantic_ok ? 'OK' : 'Fail'}
                          </td>
                          <td className="px-4 py-2.5 text-right font-mono text-muted">{c.latency_ms} ms</td>
                          <td className="px-4 py-2.5 text-muted">{c.reasons.join('; ') || 'All passed'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {/* Earlier runs */}
      <section>
        <h2 className="mb-3 text-lg font-semibold">Evaluation history</h2>
        <ul className="overflow-hidden rounded-2xl border border-line">
          {runs && runs.length === 0 && <li className="p-6 text-sm text-muted">No evaluation runs yet.</li>}
          {runs?.map((r) => (
            <li key={r.id} className="border-b border-line last:border-b-0">
              <button
                type="button"
                onClick={() => void api.evaluation(r.id).then(setOpen).catch((e) => setError(describeError(e).text))}
                className={`flex w-full flex-wrap items-center gap-4 px-4 py-3 text-left text-sm hover:bg-surface-2 ${
                  shown?.id === r.id ? 'bg-surface-2' : 'bg-surface'
                }`}
              >
                <span className="font-mono font-bold text-ink">{pct(r.summary.accuracy)}</span>
                <span
                  className={`rounded-full border px-2 py-0.5 text-[0.6875rem] ${
                    r.summary.agents === 'scripted' ? 'border-line text-muted' : 'border-brand/50 text-brand-text'
                  }`}
                >
                  {r.summary.agents}
                </span>
                <span className="text-muted">
                  false allow {pct(r.summary.false_allow_rate)} · {r.summary.cases} cases · {r.suite}
                </span>
                <span className="ml-auto text-xs text-muted">{timeAgo(r.created_at)}</span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  )
}

function StatTile({ label, value, warn = false }: { label: string; value: string; warn?: boolean }) {
  return (
    <div className="rounded-2xl border border-line bg-surface p-4">
      <div className="text-xs text-muted">{label}</div>
      <div className={`mt-1 font-mono text-xl font-bold tabular-nums ${warn ? 'text-lv-red' : 'text-ink'}`}>{value}</div>
    </div>
  )
}
