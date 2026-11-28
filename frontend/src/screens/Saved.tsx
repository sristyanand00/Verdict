// Saved: answers the analyst named and kept, upgraded with scheduled anomaly monitoring.
// Monitors can run manually, hourly, daily, or weekly and flag significant metric shifts.

import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { LevelBadge } from '../components/LevelBadge'
import { api, notifyChanged } from '../lib/api'
import { formatDate, timeAgo } from '../lib/format'
import type { MonitorCadence, SavedHistoryPoint, SavedItem } from '../lib/types'

const CADENCES: { value: MonitorCadence; label: string }[] = [
  { value: 'manual', label: 'Manual only' },
  { value: 'hourly', label: 'Hourly' },
  { value: 'daily', label: 'Daily' },
  { value: 'weekly', label: 'Weekly' },
]

export default function Saved() {
  const [items, setItems] = useState<SavedItem[] | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [checkingDue, setCheckingDue] = useState(false)
  const [statusMsg, setStatusMsg] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [expandedId, setExpandedId] = useState<string | null>(null)

  useEffect(() => {
    api.saved().then(setItems).catch((e) => setError(e instanceof Error ? e.message : 'Could not load saved answers'))
  }, [])

  async function rerun(id: string) {
    setBusy(id)
    try {
      setError(null)
      const s = await api.rerunSaved(id)
      setItems((list) => (list ?? []).map((x) => (x.id === id ? { ...s } : x)))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not run it again')
    } finally {
      notifyChanged()
      setBusy(null)
    }
  }

  async function changeCadence(id: string, cadence: MonitorCadence) {
    setBusy(id)
    try {
      setError(null)
      const s = await api.scheduleSaved(id, cadence)
      setItems((list) => (list ?? []).map((x) => (x.id === id ? { ...s } : x)))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update monitor schedule')
    } finally {
      setBusy(null)
    }
  }

  async function checkDue() {
    setCheckingDue(true)
    setError(null)
    setStatusMsg(null)
    try {
      const res = await api.checkDueMonitors()
      if (res.items.length > 0) {
        const byId = new Map(res.items.map((x) => [x.id, x]))
        setItems((list) => (list ?? []).map((x) => byId.get(x.id) ?? x))
      }
      setStatusMsg(`Checked ${res.checked} due monitor${res.checked === 1 ? '' : 's'}; ${res.anomalies} anomal${res.anomalies === 1 ? 'y' : 'ies'} flagged.`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not check scheduled monitors')
    } finally {
      setCheckingDue(false)
    }
  }

  async function remove(id: string) {
    await api.deleteSaved(id)
    setItems((list) => (list ?? []).filter((x) => x.id !== id))
  }

  return (
    <div className="mx-auto max-w-[72rem]">
      <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="mb-1 text-3xl font-bold">Saved & Monitors</h1>
          <p className="text-muted">
            Answers you named and kept. Schedule automatic checks to detect statistically significant shifts from baseline.
          </p>
        </div>
        {items && items.length > 0 && (
          <button
            onClick={() => void checkDue()}
            disabled={checkingDue}
            className="rounded-full border border-line px-4 py-2 text-sm text-ink hover:border-brand disabled:opacity-50"
          >
            {checkingDue ? 'Checking monitors...' : 'Run due monitors now'}
          </button>
        )}
      </div>

      {statusMsg && <p className="mb-4 rounded-xl border border-brand/40 bg-brand/10 p-3 text-sm text-ink">{statusMsg}</p>}
      {error && <p className="mb-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm">{error}</p>}

      {items && items.length === 0 && (
        <div className="rounded-2xl border border-dashed border-line p-10 text-center text-muted">
          Nothing saved yet. Open a receipt on the <Link to="/ask" className="text-brand-text hover:underline">Ask page</Link> and press Save.
        </div>
      )}

      <ul className="space-y-3">
        {(items ?? []).map((s) => (
          <li key={s.id} className={`rounded-2xl border bg-surface px-5 py-4 ${s.anomaly_detected ? 'border-lv-yellow/60' : 'border-line'}`}>
            <div className="flex flex-wrap items-center gap-4">
              <div className="min-w-0 flex-1">
                <div className="mb-1 flex flex-wrap items-center gap-3">
                  <span className="text-lg font-semibold">{s.name}</span>
                  <LevelBadge level={s.level} />
                  {s.analysis_mode === 'investigation' && (
                    <span className="rounded-full border border-brand/40 bg-brand/10 px-2.5 py-0.5 text-xs font-medium text-brand-text">
                      Investigation
                    </span>
                  )}
                  {s.anomaly_detected && (
                    <span className="rounded-full bg-lv-yellow-tint px-2.5 py-0.5 text-xs font-bold text-lv-yellow">
                      Anomaly detected
                    </span>
                  )}
                </div>
                <div className="text-xs text-muted">
                  Checked {timeAgo(s.last_run_at)}.{' '}
                  {s.changed ? <b className="text-lv-yellow">Value changed since last check.</b> : 'Stable since last check.'}
                  {s.baseline_mean !== null && (
                    <span> | Baseline mean: {s.baseline_mean.toLocaleString('en-US', { maximumFractionDigits: 2 })}</span>
                  )}
                  {s.next_run_at && <span> | Next run: {formatDate(s.next_run_at)}</span>}
                </div>
                {s.anomaly_detected && s.anomaly_detail && (
                  <div className="mt-1.5 text-xs font-medium text-lv-yellow">{s.anomaly_detail}</div>
                )}
              </div>
              <div className="flex items-center gap-3">
                <Sparkline points={s.history} baseline={s.baseline_mean} />
                <span className="font-mono text-2xl font-bold">{s.last_value ?? '--'}</span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <select
                  aria-label={`Schedule for ${s.name}`}
                  value={s.cadence}
                  disabled={busy === s.id}
                  onChange={(e) => void changeCadence(s.id, e.target.value as MonitorCadence)}
                  className="rounded-full border border-line bg-surface-2 px-3 py-1.5 text-xs text-ink focus:border-brand focus:outline-none"
                >
                  {CADENCES.map((c) => (
                    <option key={c.value} value={c.value}>{c.label}</option>
                  ))}
                </select>
                <button onClick={() => void rerun(s.id)} disabled={busy === s.id} className="rounded-full bg-brand px-4 py-1.5 text-sm font-bold text-on-brand disabled:opacity-50">
                  {busy === s.id ? 'Running...' : 'Re-run'}
                </button>
                {s.history.length > 0 && (
                  <button
                    onClick={() => setExpandedId((cur) => (cur === s.id ? null : s.id))}
                    className="rounded-full border border-line px-4 py-1.5 text-sm text-muted hover:border-brand hover:text-ink"
                  >
                    {expandedId === s.id ? 'Hide history' : `History (${s.history.length})`}
                  </button>
                )}
                <Link to={`/ask?id=${s.ask_id}`} className="rounded-full border border-line px-4 py-1.5 text-sm hover:border-brand">Open</Link>
                <button onClick={() => void remove(s.id)} className="rounded-full border border-line px-4 py-1.5 text-sm text-muted hover:border-lv-red hover:text-lv-red">Delete</button>
              </div>
            </div>
            {expandedId === s.id && s.history.length > 0 && (
              <div className="mt-4 overflow-x-auto border-t border-line pt-3">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-line text-muted">
                      <th className="py-1.5 pr-4 font-semibold">Run time</th>
                      <th className="py-1.5 pr-4 font-semibold">Verdict</th>
                      <th className="py-1.5 pr-4 font-semibold">Value</th>
                      <th className="py-1.5 font-semibold">Numeric</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...s.history].reverse().map((pt, idx) => (
                      <tr key={`${pt.at}-${idx}`} className="border-b border-line/40 last:border-b-0">
                        <td className="py-1.5 pr-4 text-muted">{formatDate(pt.at)}</td>
                        <td className="py-1.5 pr-4"><LevelBadge level={pt.level} /></td>
                        <td className="py-1.5 pr-4 font-mono">{pt.value ?? '--'}</td>
                        <td className="py-1.5 font-mono text-muted">
                          {pt.numeric_value !== null ? pt.numeric_value.toLocaleString('en-US', { maximumFractionDigits: 4 }) : '--'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  )
}

function Sparkline({ points, baseline }: { points: SavedHistoryPoint[]; baseline: number | null }) {
  const nums = points
    .map((p) => p.numeric_value)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
  if (nums.length < 2) return null

  const w = 108
  const h = 32
  const pad = 4
  const minV = Math.min(...nums, ...(baseline !== null ? [baseline] : []))
  const maxV = Math.max(...nums, ...(baseline !== null ? [baseline] : []))
  const span = maxV - minV || 1
  const toY = (v: number) => h - pad - ((v - minV) / span) * (h - pad * 2)
  const stepX = (w - pad * 2) / Math.max(1, nums.length - 1)
  const d = nums.map((v, i) => `${i === 0 ? 'M' : 'L'} ${pad + i * stepX} ${toY(v)}`).join(' ')
  const lastX = pad + (nums.length - 1) * stepX
  const lastY = toY(nums[nums.length - 1])

  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      width={w}
      height={h}
      role="img"
      aria-label={`Metric history trend (${nums.length} runs)`}
      className="shrink-0 overflow-visible"
    >
      {baseline !== null && (
        <line
          x1={pad}
          x2={w - pad}
          y1={toY(baseline)}
          y2={toY(baseline)}
          stroke="var(--color-muted)"
          strokeOpacity={0.45}
          strokeDasharray="2 2"
        />
      )}
      <path d={d} fill="none" stroke="var(--color-accent)" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" />
      <circle cx={lastX} cy={lastY} r={2.5} fill="var(--color-accent)" />
    </svg>
  )
}
