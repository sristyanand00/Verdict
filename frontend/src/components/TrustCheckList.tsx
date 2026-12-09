// Unified check ledger for deterministic trust checks and agent checks.
// Never presents an unexecuted/skipped check as passed.

import { CATEGORY_LABEL, CATEGORY_ORDER, type NormalizedCheck } from '../lib/trustChecks'

function badgeFor(c: NormalizedCheck): { label: string; cls: string } {
  if (c.status === 'pass') return { label: 'PASS', cls: 'bg-lv-green-tint text-lv-green' }
  if (c.status === 'fail') {
    if (c.severity === 'block') return { label: 'BLOCK', cls: 'bg-lv-red-tint text-lv-red' }
    return { label: 'REVIEW', cls: 'bg-lv-yellow-tint text-lv-yellow' }
  }
  if (c.status === 'off') return { label: 'NOT RUN', cls: 'bg-lv-slate-tint text-lv-slate' }
  return { label: 'INFO', cls: 'border border-line text-muted' }
}

export function TrustCheckList({
  checks,
  grouped = true,
  compact = false,
}: {
  checks: NormalizedCheck[]
  grouped?: boolean
  compact?: boolean
}) {
  if (checks.length === 0) {
    return <p className="text-sm text-muted">No checks recorded for this run.</p>
  }

  if (!grouped) {
    return (
      <ul className="divide-y divide-line rounded-xl border border-line bg-surface">
        {checks.map((c, idx) => {
          const b = badgeFor(c)
          return (
            <li key={`${c.key}-${idx}`} className={`flex items-start gap-3 ${compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}>
              <span className={`mt-0.5 w-16 shrink-0 rounded px-1.5 py-0.5 text-center text-[0.65rem] font-black tracking-wider ${b.cls}`}>
                {b.label}
              </span>
              <div className="min-w-0 flex-1">
                <span className="font-semibold text-ink">{c.label}</span>
                {c.key !== c.label && <span className="ml-2 font-mono text-[0.7rem] text-muted">{c.key}</span>}
                {c.detail && <div className="mt-0.5 text-muted">{c.detail}</div>}
              </div>
              <span className="shrink-0 text-[0.6875rem] uppercase tracking-wider text-muted">
                {CATEGORY_LABEL[c.category] ?? c.category}
              </span>
            </li>
          )
        })}
      </ul>
    )
  }

  const byCat = new Map<string, NormalizedCheck[]>()
  for (const c of checks) {
    const cat = (CATEGORY_ORDER as readonly string[]).includes(c.category) ? c.category : 'other'
    const list = byCat.get(cat) ?? []
    list.push(c)
    byCat.set(cat, list)
  }

  return (
    <div className="space-y-3">
      {CATEGORY_ORDER.filter((cat) => byCat.has(cat)).map((cat) => {
        const list = byCat.get(cat)!
        const failedCount = list.filter((x) => x.status === 'fail').length
        const offCount = list.filter((x) => x.status === 'off').length
        return (
          <div key={cat} className="overflow-hidden rounded-xl border border-line bg-surface">
            <div className="flex items-center justify-between border-b border-line bg-surface-2 px-4 py-2 text-xs">
              <span className="font-bold uppercase tracking-[0.12em] text-muted">{CATEGORY_LABEL[cat] ?? cat}</span>
              <span className="text-muted">
                {list.filter((x) => x.status === 'pass').length} passed
                {failedCount > 0 && <span className="ml-2 font-semibold text-lv-yellow">{failedCount} failed</span>}
                {offCount > 0 && <span className="ml-2 text-lv-slate">{offCount} not run</span>}
              </span>
            </div>
            <ul className="divide-y divide-line">
              {list.map((c, idx) => {
                const b = badgeFor(c)
                return (
                  <li key={`${c.key}-${idx}`} className={`flex items-start gap-3 ${compact ? 'px-3 py-2 text-xs' : 'px-4 py-2.5 text-sm'}`}>
                    <span className={`mt-0.5 w-16 shrink-0 rounded px-1.5 py-0.5 text-center text-[0.65rem] font-black tracking-wider ${b.cls}`}>
                      {b.label}
                    </span>
                    <div className="min-w-0 flex-1">
                      <span className="font-semibold text-ink">{c.label}</span>
                      <span className="ml-2 font-mono text-[0.6875rem] text-muted">{c.key}</span>
                      {c.detail && <div className="mt-0.5 text-muted">{c.detail}</div>}
                    </div>
                  </li>
                )
              })}
            </ul>
          </div>
        )
      })}
    </div>
  )
}
