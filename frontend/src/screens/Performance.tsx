// Model Performance: the evaluation benchmark (normal, ambiguous, tricky-join, missing-filter,
// permission and invalid cases) and how the trust engine scored on each run.

import { useEffect, useState } from 'react'
import { api } from '../lib/api'
import { describeError } from '../lib/errors'
import { timeAgo } from '../lib/format'
import type { Evaluation } from '../lib/types'

const pct = (x: number) => `${(x * 100).toFixed(1)}%`

export default function Performance() {
  const [runs, setRuns] = useState<Evaluation[] | null>(null)
  const [open, setOpen] = useState<Evaluation | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = () => api.evaluations().then(setRuns).catch((e) => setError(describeError(e, 'Could not load evaluations').text))
  useEffect(() => { void load() }, [])

  async function run(agents: 'scripted' | 'live') {
    setBusy(true)
    setError(null)
    try {
      setOpen(await api.runEvaluation(agents))
      void load()
    } catch (e) {
      setError(describeError(e, 'Could not run the evaluation').text)
    } finally {
      setBusy(false)
    }
  }

  const shown = open ?? runs?.[0] ?? null
  const m = shown?.summary

  return (
    <div className="mx-auto max-w-[72rem]">
      <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="mb-1 text-3xl font-bold">Model performance</h1>
          <p className="text-muted">
            The benchmark checks the trust engine on curated cases. Scripted runs are repeatable and free (Agents 2 and 3 come from fixtures); live runs use your model.
          </p>
        </div>
        <div className="flex gap-2">
          <button onClick={() => void run('scripted')} disabled={busy} className="rounded-xl bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-50">Run benchmark</button>
          <button onClick={() => void run('live')} disabled={busy} className="rounded-xl border border-line px-4 py-2 text-sm disabled:opacity-50">Run with the live model</button>
        </div>
      </div>
      {error && <p className="mb-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm">{error}</p>}

      {m && (
        <>
          <div className="mb-2 text-xs text-muted">{shown?.suite}, {m.agents} agents, {timeAgo(shown?.created_at ?? '')}</div>
          <div className="mb-6 grid grid-cols-2 gap-3 md:grid-cols-4">
            {[
              ['Accuracy', pct(m.accuracy)], ['False allow', pct(m.false_allow_rate)], ['False block', pct(m.false_block_rate)],
              ['Review rate', pct(m.review_rate)], ['Semantic accuracy', pct(m.semantic_accuracy)],
              ['Security violations', String(m.security_violations)],
              ['Latency (mean / p95)', `${m.latency_ms_mean} / ${m.latency_ms_p95} ms`], ['Tokens / cost', `${m.tokens} / ${m.cost}`],
            ].map(([label, value]) => (
              <div key={label} className="rounded-2xl border border-line bg-surface p-4">
                <div className="text-xs text-muted">{label}</div>
                <div className="mt-1 font-mono text-xl font-bold tabular-nums">{value}</div>
              </div>
            ))}
          </div>
          <table className="mb-6 w-full text-sm">
            <thead><tr className="text-left text-xs text-muted"><th className="py-1">Category</th><th>Cases</th><th>Accuracy</th></tr></thead>
            <tbody>
              {Object.entries(m.by_category).map(([cat, v]) => (
                <tr key={cat} className="border-t border-line"><td className="py-1.5">{cat.replace('_', ' ')}</td><td>{v.cases}</td><td className="font-mono">{pct(v.accuracy)}</td></tr>
              ))}
            </tbody>
          </table>
          {shown?.cases && shown.cases.some((c) => !c.correct) && (
            <ul className="mb-6 list-disc pl-5 text-sm text-lv-yellow">
              {shown.cases.filter((c) => !c.correct).map((c) => <li key={c.id}>{c.id}: expected {c.expected}, got {c.decision}</li>)}
            </ul>
          )}
        </>
      )}

      <h2 className="mb-2 text-lg font-semibold">Earlier runs</h2>
      <ul className="overflow-hidden rounded-2xl border border-line">
        {runs && runs.length === 0 && <li className="p-6 text-sm text-muted">No runs yet.</li>}
        {runs?.map((r) => (
          <li key={r.id} className="border-b border-line last:border-b-0">
            <button onClick={() => void api.evaluation(r.id).then(setOpen)} className="flex w-full gap-4 bg-surface px-4 py-3 text-left text-sm hover:bg-surface-2">
              <span className="font-mono">{pct(r.summary.accuracy)}</span>
              <span className="text-muted">false allow {pct(r.summary.false_allow_rate)}, {r.summary.cases} cases, {r.summary.agents}</span>
              <span className="ml-auto text-xs text-muted">{timeAgo(r.created_at)}</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  )
}
