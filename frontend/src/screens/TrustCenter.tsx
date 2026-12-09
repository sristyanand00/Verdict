// Trust Center: every trust decision's receipt (checks, versions, hashes), the analyst's and the
// independent challenger's readings side by side, and the one-time human decision on REVIEW answers.

import { useEffect, useState } from 'react'
import { api, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { timeAgo } from '../lib/format'
import { useSession } from '../lib/useSession'
import type { ApprovalStatus, AskResponse, Decision, Receipt } from '../lib/types'

const DECISION_STYLE: Record<Decision, string> = {
  ALLOW: 'border-lv-green/50 bg-lv-green-tint text-lv-green',
  REVIEW: 'border-lv-yellow/50 bg-lv-yellow-tint text-lv-yellow',
  BLOCK: 'border-lv-red/50 bg-lv-red-tint text-lv-red',
}

export function DecisionBadge({ decision }: { decision: Decision }) {
  return <span className={`rounded-full border px-2.5 py-0.5 font-mono text-xs font-bold ${DECISION_STYLE[decision]}`}>{decision}</span>
}

export default function TrustCenter() {
  const { me } = useSession()
  const [filter, setFilter] = useState<ApprovalStatus | ''>('pending')
  const [rows, setRows] = useState<Receipt[] | null>(null)
  const [open, setOpen] = useState<Receipt | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reload, setReload] = useState(0)

  useEffect(() => {
    api.receipts(filter || undefined).then(setRows).catch((e) => setError(describeError(e, 'Could not load receipts').text))
  }, [filter, reload])

  return (
    <div className="mx-auto max-w-[72rem]">
      <div className="mb-6">
        <h1 className="mb-1 text-3xl font-bold">Trust Center</h1>
        <p className="text-muted">
          Every answer and verification leaves an immutable receipt: the checks, the versions used, and the decision. Answers marked REVIEW wait for a person.
        </p>
      </div>
      <div className="mb-4 flex flex-wrap gap-2 text-sm">
        {(['pending', '', 'approved', 'rejected'] as const).map((f) => (
          <button key={f || 'all'} onClick={() => setFilter(f)}
            className={`rounded-full px-3.5 py-1.5 ${filter === f ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'}`}>
            {f === 'pending' ? 'Waiting for approval' : f === '' ? 'All' : f[0].toUpperCase() + f.slice(1)}
          </button>
        ))}
      </div>
      {error && <p className="mb-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm">{error}</p>}
      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.3fr)]">
        <ul className="overflow-hidden rounded-2xl border border-line self-start">
          {rows && rows.length === 0 && <li className="p-6 text-sm text-muted">Nothing here.</li>}
          {rows?.map((r) => (
            <li key={r.id} className="border-b border-line last:border-b-0">
              <button onClick={() => setOpen(r)} className={`flex w-full items-center gap-3 px-4 py-3 text-left hover:bg-surface-2 ${open?.id === r.id ? 'bg-surface-2' : 'bg-surface'}`}>
                <DecisionBadge decision={r.decision} />
                <span className="min-w-0 flex-1 truncate text-sm">{r.payload.reasons[0] ?? 'All checks passed'}</span>
                <span className="shrink-0 text-xs text-muted">{timeAgo(r.created_at)}</span>
              </button>
            </li>
          ))}
        </ul>
        {open ? (
          <ReceiptDetail key={open.id} receipt={open} myId={me?.user.id ?? ''} onResolved={() => { setOpen(null); setReload((n) => n + 1); notifyChanged() }} />
        ) : (
          <p className="text-sm text-muted">Pick a receipt to see its checks.</p>
        )}
      </div>
    </div>
  )
}

function ReceiptDetail({ receipt, myId, onResolved }: { receipt: Receipt; myId: string; onResolved: () => void }) {
  const [ask, setAsk] = useState<AskResponse | null>(null)
  const [note, setNote] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const p = receipt.payload

  useEffect(() => {
    if (receipt.ask_id) api.getAsk(receipt.ask_id).then(setAsk).catch(() => setAsk(null))
  }, [receipt.ask_id])

  async function resolve(approve: boolean) {
    setErr(null)
    try {
      await api.resolveReceipt(receipt.id, approve, note || undefined)
      onResolved()
    } catch (e) {
      setErr(describeError(e, 'Could not record the decision').text)
    }
  }

  const view = ask?.trust?.challenger_view
  const review = ask?.trust?.challenger_review
  return (
    <div className="space-y-4 rounded-2xl border border-line bg-surface p-5 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <DecisionBadge decision={receipt.decision} />
        <span className="font-mono text-xs text-muted">{receipt.id}</span>
        <span className="text-xs text-muted">rules {p.rules_version}{p.mode ? `, ${p.mode}` : ''}</span>
        <span className="ml-auto text-xs">{receipt.approval_status.replace('_', ' ')}</span>
      </div>

      {ask && (
        <div className="grid gap-3 md:grid-cols-2">
          <div className="rounded-xl border border-line p-3">
            <div className="mb-1 text-xs font-semibold text-muted">Agent 1, the analyst</div>
            <p>{ask.interpretation ?? 'No plan'}</p>
            {ask.sql && <pre className="mt-2 overflow-auto text-xs text-muted">{ask.sql}</pre>}
          </div>
          <div className={`rounded-xl border p-3 ${review && !review.same_question ? 'border-lv-yellow/60' : 'border-line'}`}>
            <div className="mb-1 text-xs font-semibold text-muted">Agent 2, the independent challenger</div>
            <p>{view?.interpretation ?? 'No reading'}</p>
            {review?.findings.map((f) => <p key={f.detail} className="mt-1 text-xs text-lv-yellow">{f.kind} ({f.severity}): {f.detail}</p>)}
          </div>
        </div>
      )}

      <table className="w-full text-xs">
        <tbody>
          {p.checks.map((c) => (
            <tr key={c.name} className="border-b border-line last:border-b-0">
              <td className={`py-1.5 pr-3 font-semibold ${c.status === 'failed' ? (c.severity === 'block' ? 'text-lv-red' : 'text-lv-yellow') : c.status === 'passed' ? 'text-lv-green' : 'text-muted'}`}>
                {c.status === 'failed' ? (c.severity === 'block' ? 'BLOCK' : 'REVIEW') : c.status}
              </td>
              <td className="py-1.5 pr-3 font-mono">{c.name}</td>
              <td className="py-1.5 text-muted">{c.detail}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <div className="text-xs text-muted">
        Agents: {p.agents.map((a) => `${a.agent} (${a.provider}, ${a.prompt_version || 'n/a'})`).join('; ') || 'none'}
        <br />Contracts: {p.contracts.map((c) => `${c.metric_id} v${c.version}`).join(', ') || 'none'}
        <br />Payload SHA-256: <span className="font-mono">{receipt.payload_sha256}</span>
      </div>

      {receipt.approval_status === 'pending' && (
        receipt.user_id === myId ? (
          <p className="text-xs text-muted">You asked this; another approver or owner decides it (if your org has one).</p>
        ) : null
      )}
      {receipt.approval_status === 'pending' && (
        <div className="flex flex-wrap items-center gap-2">
          <input value={note} onChange={(e) => setNote(e.target.value)} placeholder="Note (optional)"
            className="min-w-[12rem] flex-1 rounded-xl border border-line bg-surface-2 px-3 py-2 text-sm focus:border-brand focus:outline-none" />
          <button onClick={() => void resolve(true)} className="rounded-xl bg-accent px-4 py-2 text-sm font-bold text-on-accent">Approve</button>
          <button onClick={() => void resolve(false)} className="rounded-xl border border-lv-red/60 px-4 py-2 text-sm text-lv-red">Reject</button>
        </div>
      )}
      {receipt.approval_note && <p className="text-xs">Note: {receipt.approval_note}</p>}
      {err && <p className="text-sm text-lv-red">{err}</p>}
    </div>
  )
}
