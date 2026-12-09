// Company Intelligence: semantic contracts, the org's approved metric definitions.
// Analysts draft; approvers and owners approve. Only approved versions reach the agents
// and the trust checks. Invariants are rules the metric's values must satisfy.

import { useCallback, useEffect, useState } from 'react'
import { api } from '../lib/api'
import { describeError } from '../lib/errors'
import { useDatabase } from '../lib/useDatabase'
import type { Contract, ContractBody, Invariant } from '../lib/types'

const EMPTY = {
  metric_id: '', description: '', expression: '', required_filters: '', dimensions: '', grain: '', owner: '',
  invariants: '',
}

const lines = (s: string) => s.split('\n').map((x) => x.trim()).filter(Boolean)

const STATUS_STYLE: Record<string, string> = {
  approved: 'border-lv-green/50 text-lv-green',
  draft: 'border-lv-yellow/50 text-lv-yellow',
  superseded: 'border-line text-muted',
}

export default function Contracts() {
  const { current } = useDatabase()
  const [rows, setRows] = useState<Contract[] | null>(null)
  const [form, setForm] = useState(EMPTY)
  const [problems, setProblems] = useState<string[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [exported, setExported] = useState<string | null>(null)

  const load = useCallback(() => {
    if (!current) return
    api.contracts(current.id).then(setRows).catch((e) => setError(describeError(e, 'Could not load contracts').text))
  }, [current])
  useEffect(load, [load])

  async function save() {
    if (!current) return
    setBusy(true)
    setProblems([])
    setError(null)
    try {
      const invariants: Invariant[] = form.invariants.trim() ? JSON.parse(form.invariants) : []
      const body: ContractBody = {
        metric_id: form.metric_id.trim(), description: form.description.trim(), expression: form.expression.trim(),
        required_filters: lines(form.required_filters), dimensions: lines(form.dimensions),
        grain: form.grain.trim(), owner: form.owner.trim(), invariants,
      }
      await api.createContract(current.id, body)
      setForm(EMPTY)
      load()
    } catch (e) {
      if (e instanceof SyntaxError) setProblems(['invariants: not valid JSON'])
      else {
        const text = describeError(e, 'Could not save the contract').text
        setError(text)
      }
    } finally {
      setBusy(false)
    }
  }

  async function approve(id: string) {
    setError(null)
    try {
      await api.approveContract(id)
      load()
    } catch (e) {
      setError(describeError(e, 'Could not approve it').text)
    }
  }

  async function exportAll() {
    if (!current) return
    try {
      setExported(await api.exportContracts(current.id, 'yaml'))
    } catch (e) {
      setError(describeError(e, 'Could not export').text)
    }
  }

  const field = (key: keyof typeof EMPTY, label: string, hint: string, multiline = false) => (
    <label className="block text-sm">
      <span className="text-muted">{label}</span>
      {multiline ? (
        <textarea value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} placeholder={hint} rows={2}
          className="mt-1 w-full rounded-xl border border-line bg-surface px-3 py-2 font-mono text-xs text-ink focus:border-brand focus:outline-none" />
      ) : (
        <input value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} placeholder={hint}
          className="mt-1 w-full rounded-xl border border-line bg-surface px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none" />
      )}
    </label>
  )

  return (
    <div className="mx-auto max-w-[72rem]">
      <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="mb-1 text-3xl font-bold">Contracts</h1>
          <p className="text-muted">
            Approved definitions of your business metrics on {current?.name ?? 'this database'}. Only approved versions are used to answer and to check answers.
          </p>
        </div>
        <button onClick={() => void exportAll()} className="rounded-full border border-line px-4 py-1.5 text-xs hover:border-brand">Export YAML</button>
      </div>

      {error && <p className="mb-4 rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm">{error}</p>}
      {exported && (
        <pre className="mb-4 max-h-64 overflow-auto rounded-xl border border-line bg-surface-2 p-4 text-xs">{exported}</pre>
      )}

      <ul className="mb-8 overflow-hidden rounded-2xl border border-line">
        {rows && rows.length === 0 && <li className="p-6 text-sm text-muted">No contracts yet. Draft one below.</li>}
        {rows?.map((c) => (
          <li key={c.id} className="border-b border-line bg-surface px-5 py-4 last:border-b-0">
            <div className="flex flex-wrap items-center gap-3">
              <span className="font-mono font-semibold">{c.metric_id}</span>
              <span className="text-xs text-muted">v{c.version}</span>
              <span className={`rounded-full border px-2 py-0.5 text-xs ${STATUS_STYLE[c.status]}`}>{c.status}</span>
              <span className="text-xs text-muted">owner: {c.contract.owner}</span>
              {c.status === 'draft' && (
                <button onClick={() => void approve(c.id)} className="ml-auto rounded-xl bg-accent px-4 py-1.5 text-xs font-bold text-on-accent">Approve</button>
              )}
            </div>
            <p className="mt-1 text-sm">{c.contract.description}</p>
            <div className="mt-2 font-mono text-xs text-muted">
              {c.contract.expression}
              {c.contract.required_filters.length > 0 && <> WHERE {c.contract.required_filters.join(' AND ')}</>}
            </div>
            {(c.contract.invariants?.length ?? 0) > 0 && (
              <div className="mt-1 text-xs text-muted">Invariants: {c.contract.invariants?.map((i) => JSON.stringify(i)).join(', ')}</div>
            )}
          </li>
        ))}
      </ul>

      <div className="rounded-2xl border border-line bg-surface p-6">
        <h2 className="mb-4 text-lg font-semibold">Draft a contract</h2>
        <div className="grid gap-4 md:grid-cols-2">
          {field('metric_id', 'Metric id', 'net_revenue')}
          {field('grain', 'Grain', 'order_line')}
          {field('description', 'Description', 'Revenue of delivered orders, with freight')}
          {field('owner', 'Owner', 'Finance')}
          {field('expression', 'Expression', 'SUM(order_items.price + order_items.freight_value)')}
          {field('required_filters', 'Required filters (one per line)', "orders.order_status = 'delivered'", true)}
          {field('dimensions', 'Approved dimensions (one per line)', 'customers.customer_state', true)}
          {field('invariants', 'Invariants (JSON list, optional)', '[{"kind": "range", "min": 0}]', true)}
        </div>
        {problems.length > 0 && <ul className="mt-3 list-disc pl-5 text-sm text-lv-red">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        <button onClick={() => void save()} disabled={busy || !current} className="mt-4 rounded-xl bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50">
          Save draft
        </button>
      </div>
    </div>
  )
}
