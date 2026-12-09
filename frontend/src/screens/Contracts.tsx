// Semantic Contracts: approved, versioned metric definitions per database.
// Supports listing/filtering, drafting new contracts and versions, structured invariants,
// YAML/JSON export (approved or all), YAML/JSON import, and four-eyes approval.

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { DatabasePicker } from '../components/DatabasePicker'
import { ContractStatusBadge } from '../components/StatusBadge'
import { api } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate } from '../lib/format'
import { isServiceAccount, PERMS } from '../lib/rbac'
import { useDatabase } from '../lib/useDatabase'
import { useSession } from '../lib/useSession'
import type { Contract, ContractBody, ContractStatus, Invariant } from '../lib/types'

const EMPTY_FORM = {
  metric_id: '',
  description: '',
  expression: '',
  required_filters: '',
  dimensions: '',
  grain: '',
  owner: '',
  invariants: '',
}

const lines = (s: string) => s.split('\n').map((x) => x.trim()).filter(Boolean)
const inputCls =
  'mt-1 w-full rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink placeholder:text-muted/50 focus:border-brand focus:outline-none'

function formatInvariant(inv: Invariant): string {
  if (inv.kind === 'range') {
    const lo = inv.min !== undefined && inv.min !== null ? `${inv.min}` : '-∞'
    const hi = inv.max !== undefined && inv.max !== null ? `${inv.max}` : '+∞'
    return `range [${lo}, ${hi}]`
  }
  if (inv.kind === 'at_most') return `at_most ${inv.other_metric}`
  const minus = inv.minus?.length ? ` - (${inv.minus.join(' + ')})` : ''
  return `sum_of (${inv.parts.join(' + ')})${minus} ±${((inv.tolerance ?? 0.001) * 100).toFixed(2)}%`
}

export default function Contracts() {
  const { me, can } = useSession()
  const { current } = useDatabase()
  const canDraft = can(PERMS.DRAFT_CONTRACT)
  const canApprove = can(PERMS.APPROVE_CONTRACT) && !isServiceAccount(me)

  const [rows, setRows] = useState<Contract[] | null>(null)
  const [statusFilter, setStatusFilter] = useState<ContractStatus | ''>('')
  const [metricFilter, setMetricFilter] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [actionMsg, setActionMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const [form, setForm] = useState(EMPTY_FORM)
  const [problems, setProblems] = useState<string[]>([])
  const [saving, setSaving] = useState(false)
  const [approvingId, setApprovingId] = useState<string | null>(null)

  // Export state
  const [exportFmt, setExportFmt] = useState<'yaml' | 'json'>('yaml')
  const [exportStatus, setExportStatus] = useState<'approved' | 'all'>('approved')
  const [exportedText, setExportedText] = useState<string | null>(null)

  // Import state
  const [importOpen, setImportOpen] = useState(false)
  const [importFmt, setImportFmt] = useState<'yaml' | 'json'>('yaml')
  const [importText, setImportText] = useState('')
  const [importing, setImporting] = useState(false)
  const [importProblems, setImportProblems] = useState<string[]>([])

  // Structured invariant helper
  const [invKind, setInvKind] = useState<'range' | 'at_most' | 'sum_of'>('range')
  const [invMin, setInvMin] = useState('0')
  const [invMax, setInvMax] = useState('')
  const [invOther, setInvOther] = useState('')
  const [invParts, setInvParts] = useState('')
  const [invMinus, setInvMinus] = useState('')
  const [invTol, setInvTol] = useState('0.001')

  const load = useCallback(() => {
    if (!current) return
    api
      .contracts(current.id, {
        status: statusFilter || undefined,
        metricId: metricFilter.trim() || undefined,
      })
      .then((list) => {
        setRows(list)
        setError(null)
      })
      .catch((e) => setError(describeError(e, 'Could not load contracts').text))
      .finally(() => setLoading(false))
  }, [current, statusFilter, metricFilter])

  useEffect(() => {
    load()
  }, [load])

  function appendInvariantHelper() {
    let parsed: Invariant | null = null
    if (invKind === 'range') {
      const min = invMin.trim() ? Number(invMin) : null
      const max = invMax.trim() ? Number(invMax) : null
      if (min === null && max === null) return
      parsed = { kind: 'range', ...(min !== null ? { min } : {}), ...(max !== null ? { max } : {}) }
    } else if (invKind === 'at_most') {
      if (!invOther.trim()) return
      parsed = { kind: 'at_most', other_metric: invOther.trim() }
    } else {
      const parts = invParts.split(',').map((s) => s.trim()).filter(Boolean)
      const minus = invMinus.split(',').map((s) => s.trim()).filter(Boolean)
      if (parts.length === 0) return
      parsed = {
        kind: 'sum_of',
        parts,
        ...(minus.length > 0 ? { minus } : {}),
        tolerance: Number(invTol) || 0.001,
      }
    }
    try {
      const currentList: Invariant[] = form.invariants.trim() ? JSON.parse(form.invariants) : []
      setForm({ ...form, invariants: JSON.stringify([...currentList, parsed], null, 2) })
    } catch {
      setForm({ ...form, invariants: JSON.stringify([parsed], null, 2) })
    }
  }

  function prefillNewVersion(c: Contract) {
    setForm({
      metric_id: c.metric_id,
      description: c.contract.description,
      expression: c.contract.expression,
      required_filters: c.contract.required_filters.join('\n'),
      dimensions: c.contract.dimensions.join('\n'),
      grain: c.contract.grain,
      owner: c.contract.owner,
      invariants: c.contract.invariants?.length ? JSON.stringify(c.contract.invariants, null, 2) : '',
    })
    setProblems([])
    setActionMsg({
      ok: true,
      text: `Loaded ${c.metric_id} v${c.version} into the draft editor. Saving creates the next draft version without changing the approved version.`,
    })
  }

  async function saveDraft(e: FormEvent) {
    e.preventDefault()
    if (!current || !canDraft || saving) return
    setSaving(true)
    setProblems([])
    setError(null)
    setActionMsg(null)
    try {
      const invariants: Invariant[] = form.invariants.trim() ? JSON.parse(form.invariants) : []
      const body: ContractBody = {
        metric_id: form.metric_id.trim(),
        description: form.description.trim(),
        expression: form.expression.trim(),
        required_filters: lines(form.required_filters),
        dimensions: lines(form.dimensions),
        grain: form.grain.trim(),
        owner: form.owner.trim(),
        invariants,
      }
      const created = await api.createContract(current.id, body)
      setForm(EMPTY_FORM)
      setActionMsg({ ok: true, text: `Saved ${created.metric_id} v${created.version} as draft.` })
      load()
    } catch (err) {
      if (err instanceof SyntaxError) {
        setProblems(['invariants: must be valid JSON list'])
      } else {
        const d = describeError(err, 'Could not save the contract')
        setProblems(d.problems.length > 0 ? d.problems : [d.text])
      }
    } finally {
      setSaving(false)
    }
  }

  async function approve(c: Contract) {
    if (!canApprove || approvingId) return
    setError(null)
    setActionMsg(null)
    setApprovingId(c.id)
    try {
      const approved = await api.approveContract(c.id)
      setActionMsg({
        ok: true,
        text: `Approved ${approved.metric_id} v${approved.version}. Earlier approved versions are now superseded.`,
      })
      load()
    } catch (err) {
      const d = describeError(err, 'Could not approve contract')
      setError(d.problems.length > 0 ? `${d.text}: ${d.problems.join('; ')}` : d.text)
    } finally {
      setApprovingId(null)
    }
  }

  async function runExport(downloadFile: boolean) {
    if (!current) return
    setError(null)
    try {
      const text = await api.exportContracts(current.id, exportFmt, exportStatus)
      setExportedText(text)
      if (downloadFile) {
        const mime = exportFmt === 'json' ? 'application/json' : 'application/yaml'
        const url = URL.createObjectURL(new Blob([text], { type: mime }))
        const link = document.createElement('a')
        link.href = url
        link.download = `contracts-${current.id}.${exportFmt}`
        link.click()
        URL.revokeObjectURL(url)
      }
    } catch (err) {
      setError(describeError(err, 'Could not export contracts').text)
    }
  }

  async function runImport(e: FormEvent) {
    e.preventDefault()
    if (!current || !canDraft || !importText.trim() || importing) return
    setImporting(true)
    setImportProblems([])
    setError(null)
    setActionMsg(null)
    try {
      const created = await api.importContracts(current.id, importFmt, importText)
      setImportText('')
      setImportOpen(false)
      setActionMsg({
        ok: true,
        text: `Imported ${created.length} ${created.length === 1 ? 'contract' : 'contracts'} as new drafts.`,
      })
      load()
    } catch (err) {
      const d = describeError(err, 'Import failed')
      setImportProblems(d.problems.length > 0 ? d.problems : [d.text])
    } finally {
      setImporting(false)
    }
  }

  function loadImportFile(file: File | undefined) {
    if (!file) return
    if (file.name.endsWith('.json')) setImportFmt('json')
    else if (file.name.endsWith('.yaml') || file.name.endsWith('.yml')) setImportFmt('yaml')
    const reader = new FileReader()
    reader.onload = () => {
      if (typeof reader.result === 'string') setImportText(reader.result)
    }
    reader.readAsText(file)
  }

  return (
    <div className="mx-auto max-w-[78rem] space-y-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Semantic Contracts</h1>
          <p className="mt-1 text-sm text-muted">
            Governed definitions of business metrics on <b className="text-ink">{current?.name ?? 'selected database'}</b>. Only approved versions reach the three-agent pipeline and semantic checks.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Export status scope"
            value={exportStatus}
            onChange={(e) => setExportStatus(e.target.value as 'approved' | 'all')}
            className="rounded-lg border border-line bg-surface px-2.5 py-1.5 text-xs text-ink"
          >
            <option value="approved">Approved only</option>
            <option value="all">All versions</option>
          </select>
          <select
            aria-label="Export format"
            value={exportFmt}
            onChange={(e) => setExportFmt(e.target.value as 'yaml' | 'json')}
            className="rounded-lg border border-line bg-surface px-2.5 py-1.5 text-xs text-ink"
          >
            <option value="yaml">YAML</option>
            <option value="json">JSON</option>
          </select>
          <button
            type="button"
            disabled={!current}
            onClick={() => void runExport(false)}
            className="rounded-lg border border-line px-3 py-1.5 text-xs text-ink hover:border-brand disabled:opacity-50"
          >
            Preview export
          </button>
          <button
            type="button"
            disabled={!current}
            onClick={() => void runExport(true)}
            className="rounded-lg border border-line px-3 py-1.5 text-xs text-ink hover:border-brand disabled:opacity-50"
          >
            Download
          </button>
          {canDraft && (
            <button
              type="button"
              onClick={() => {
                setImportOpen((v) => !v)
                setImportProblems([])
              }}
              className="rounded-lg bg-brand px-3.5 py-1.5 text-xs font-semibold text-on-brand"
            >
              {importOpen ? 'Close import' : 'Import contracts'}
            </button>
          )}
        </div>
      </div>

      {/* Database & Status Filters */}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-line bg-surface px-4 py-3">
        <DatabasePicker allowUpload={false} />
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <input
            value={metricFilter}
            onChange={(e) => setMetricFilter(e.target.value)}
            placeholder="Filter metric_id..."
            className="rounded-lg border border-line bg-bg px-3 py-1.5 font-mono text-xs text-ink focus:border-brand focus:outline-none"
          />
          {(['', 'approved', 'draft', 'superseded'] as const).map((st) => (
            <button
              key={st || 'all'}
              type="button"
              onClick={() => setStatusFilter(st)}
              className={`rounded-full px-3 py-1 ${
                statusFilter === st ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'
              }`}
            >
              {st ? st[0].toUpperCase() + st.slice(1) : 'All'}
            </button>
          ))}
        </div>
      </div>

      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{error}</p>}
      {actionMsg && (
        <p
          className={`rounded-xl border p-4 text-sm ${
            actionMsg.ok ? 'border-lv-green/50 bg-lv-green-tint text-lv-green' : 'border-lv-red/50 bg-lv-red-tint text-lv-red'
          }`}
        >
          {actionMsg.text}
        </p>
      )}

      {exportedText !== null && (
        <div className="rounded-2xl border border-line bg-surface p-4">
          <div className="mb-2 flex items-center justify-between text-xs text-muted">
            <span>Exported {exportFmt.toUpperCase()} ({exportStatus})</span>
            <button type="button" onClick={() => setExportedText(null)} className="hover:text-ink">
              Close preview
            </button>
          </div>
          <pre className="max-h-72 overflow-auto rounded-xl border border-line bg-bg p-3 font-mono text-xs text-ink">
            {exportedText}
          </pre>
        </div>
      )}

      {/* Import Panel */}
      {importOpen && canDraft && (
        <section className="rounded-2xl border border-brand/40 bg-surface p-6">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="text-lg font-semibold">Import contracts as drafts</h2>
              <p className="text-xs text-muted">
                All-or-nothing validation against the schema of {current?.name ?? 'this database'}. Imported versions always start as drafts.
              </p>
            </div>
            <div className="flex items-center gap-3 text-xs">
              <label className="cursor-pointer rounded-lg border border-line px-3 py-1.5 text-ink hover:border-brand">
                Load YAML/JSON file
                <input type="file" accept=".yaml,.yml,.json" className="hidden" onChange={(e) => loadImportFile(e.target.files?.[0])} />
              </label>
              <select
                value={importFmt}
                onChange={(e) => setImportFmt(e.target.value as 'yaml' | 'json')}
                className="rounded-lg border border-line bg-bg px-2.5 py-1.5 text-ink"
              >
                <option value="yaml">YAML</option>
                <option value="json">JSON</option>
              </select>
            </div>
          </div>

          <form onSubmit={(e) => void runImport(e)} className="space-y-3">
            <textarea
              rows={8}
              value={importText}
              onChange={(e) => setImportText(e.target.value)}
              placeholder={
                importFmt === 'yaml'
                  ? 'verdict_contracts: 1\ncontracts:\n  - metric_id: net_revenue\n    description: ...\n    expression: SUM(...)\n    required_filters: []\n    dimensions: []\n    grain: order_line\n    owner: Finance'
                  : '{"verdict_contracts": 1, "contracts": [...]}'
              }
              spellCheck={false}
              className="w-full rounded-xl border border-line bg-bg p-3 font-mono text-xs text-ink focus:border-brand focus:outline-none"
            />
            {importProblems.length > 0 && (
              <div className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-3 text-xs text-lv-red">
                <div className="font-semibold">Import rejected:</div>
                <ul className="mt-1 list-disc pl-5">
                  {importProblems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              </div>
            )}
            <button
              type="submit"
              disabled={importing || !current || !importText.trim()}
              className="rounded-xl bg-accent px-5 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
            >
              {importing ? 'Importing...' : 'Import drafts'}
            </button>
          </form>
        </section>
      )}

      {/* Contracts List */}
      <section>
        {loading && !rows ? (
          <div className="h-40 animate-pulse rounded-2xl border border-line bg-surface" />
        ) : (
          <ul className="overflow-hidden rounded-2xl border border-line">
            {rows && rows.length === 0 && (
              <li className="p-8 text-center text-sm text-muted">
                No contracts match this view. {canDraft ? 'Draft a contract below or import a YAML/JSON bundle.' : ''}
              </li>
            )}
            {rows?.map((c) => {
              const isDrafter = c.created_by === me?.user.id
              return (
                <li key={c.id} className="border-b border-line bg-surface p-5 last:border-b-0">
                  <div className="flex flex-wrap items-center gap-3">
                    <span className="font-mono text-base font-bold text-ink">{c.metric_id}</span>
                    <span className="rounded bg-surface-2 px-2 py-0.5 font-mono text-xs text-muted">v{c.version}</span>
                    <ContractStatusBadge status={c.status} />
                    <span className="text-xs text-muted">
                      Owner: <b className="text-ink">{c.contract.owner}</b> · Grain: <b className="font-mono text-ink">{c.contract.grain}</b>
                    </span>
                    <div className="ml-auto flex flex-wrap items-center gap-2">
                      {canDraft && (
                        <button
                          type="button"
                          onClick={() => prefillNewVersion(c)}
                          className="rounded-lg border border-line px-3 py-1 text-xs text-ink hover:border-brand"
                        >
                          Draft new version
                        </button>
                      )}
                      {c.status === 'draft' && canApprove && (
                        <button
                          type="button"
                          disabled={approvingId === c.id}
                          onClick={() => void approve(c)}
                          className="rounded-lg bg-accent px-4 py-1 text-xs font-bold text-on-accent disabled:opacity-50"
                        >
                          {approvingId === c.id ? 'Approving...' : 'Approve'}
                        </button>
                      )}
                    </div>
                  </div>

                  <p className="mt-2 text-sm text-ink/90">{c.contract.description}</p>

                  <div className="mt-3 grid gap-2 rounded-xl border border-line bg-surface-2 p-3 font-mono text-xs">
                    <div>
                      <span className="text-muted">Expression: </span>
                      <span className="text-ink">{c.contract.expression}</span>
                    </div>
                    <div>
                      <span className="text-muted">Required filters: </span>
                      <span className="text-ink">
                        {c.contract.required_filters.length > 0 ? c.contract.required_filters.join(' AND ') : 'none'}
                      </span>
                    </div>
                    <div>
                      <span className="text-muted">Approved dimensions: </span>
                      <span className="text-ink">
                        {c.contract.dimensions.length > 0 ? c.contract.dimensions.join(', ') : 'none'}
                      </span>
                    </div>
                    {(c.contract.invariants?.length ?? 0) > 0 && (
                      <div>
                        <span className="text-muted">Invariants: </span>
                        <span className="text-brand-text">{c.contract.invariants!.map(formatInvariant).join(' | ')}</span>
                      </div>
                    )}
                  </div>

                  <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[0.7rem] text-muted">
                    <span>Drafted {formatDate(c.created_at)}</span>
                    {c.approved_at && <span>Approved {formatDate(c.approved_at)}</span>}
                    {c.status === 'draft' && isDrafter && canApprove && (
                      <span className="text-lv-yellow">
                        Four-eyes rule: if your organization has another approver or owner, they must approve your draft.
                      </span>
                    )}
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </section>

      {/* Draft Contract Form */}
      {canDraft ? (
        <section className="rounded-2xl border border-line bg-surface p-6">
          <h2 className="text-lg font-semibold">Draft a semantic contract</h2>
          <p className="mt-1 text-xs text-muted">
            Saving an existing <code className="font-mono">metric_id</code> creates the next draft version; approved versions stay immutable until superseded.
          </p>

          <form onSubmit={(e) => void saveDraft(e)} className="mt-4 space-y-4">
            <div className="grid gap-4 md:grid-cols-2">
              <label className="block text-sm">
                <span className="text-muted">Metric ID (lowercase_snake_case)</span>
                <input
                  value={form.metric_id}
                  onChange={(e) => setForm({ ...form, metric_id: e.target.value })}
                  placeholder="net_revenue"
                  className={`${inputCls} font-mono`}
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Grain (lowercase_snake_case)</span>
                <input
                  value={form.grain}
                  onChange={(e) => setForm({ ...form, grain: e.target.value })}
                  placeholder="order_line"
                  className={`${inputCls} font-mono`}
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Business description</span>
                <input
                  value={form.description}
                  onChange={(e) => setForm({ ...form, description: e.target.value })}
                  placeholder="Revenue recognized for delivered orders"
                  className={inputCls}
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Owner (team or person)</span>
                <input
                  value={form.owner}
                  onChange={(e) => setForm({ ...form, owner: e.target.value })}
                  placeholder="Finance"
                  className={inputCls}
                />
              </label>
              <label className="block text-sm md:col-span-2">
                <span className="text-muted">Metric SQL expression (no alias, no subquery)</span>
                <input
                  value={form.expression}
                  onChange={(e) => setForm({ ...form, expression: e.target.value })}
                  placeholder="SUM(order_items.price + order_items.freight_value)"
                  className={`${inputCls} font-mono`}
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Required filters (one condition per line)</span>
                <textarea
                  rows={3}
                  value={form.required_filters}
                  onChange={(e) => setForm({ ...form, required_filters: e.target.value })}
                  placeholder={"orders.order_status = 'delivered'"}
                  className={`${inputCls} font-mono text-xs`}
                />
              </label>
              <label className="block text-sm">
                <span className="text-muted">Approved dimensions (one column per line)</span>
                <textarea
                  rows={3}
                  value={form.dimensions}
                  onChange={(e) => setForm({ ...form, dimensions: e.target.value })}
                  placeholder="customers.customer_state"
                  className={`${inputCls} font-mono text-xs`}
                />
              </label>
            </div>

            {/* Invariant builder */}
            <div className="rounded-xl border border-line bg-surface-2 p-4">
              <div className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Invariants (optional)</div>
              <div className="flex flex-wrap items-end gap-2 text-xs">
                <label className="block">
                  <span className="text-muted">Kind</span>
                  <select
                    value={invKind}
                    onChange={(e) => setInvKind(e.target.value as 'range' | 'at_most' | 'sum_of')}
                    className="mt-1 block rounded-lg border border-line bg-bg px-2.5 py-1.5 text-ink"
                  >
                    <option value="range">range</option>
                    <option value="at_most">at_most</option>
                    <option value="sum_of">sum_of</option>
                  </select>
                </label>

                {invKind === 'range' && (
                  <>
                    <label className="block">
                      <span className="text-muted">Min</span>
                      <input value={invMin} onChange={(e) => setInvMin(e.target.value)} className="mt-1 block w-24 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                    </label>
                    <label className="block">
                      <span className="text-muted">Max</span>
                      <input value={invMax} onChange={(e) => setInvMax(e.target.value)} className="mt-1 block w-24 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                    </label>
                  </>
                )}
                {invKind === 'at_most' && (
                  <label className="block">
                    <span className="text-muted">Other metric ID</span>
                    <input value={invOther} onChange={(e) => setInvOther(e.target.value)} placeholder="total_orders" className="mt-1 block w-40 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                  </label>
                )}
                {invKind === 'sum_of' && (
                  <>
                    <label className="block">
                      <span className="text-muted">Parts (comma-sep)</span>
                      <input value={invParts} onChange={(e) => setInvParts(e.target.value)} placeholder="gross_revenue" className="mt-1 block w-44 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                    </label>
                    <label className="block">
                      <span className="text-muted">Minus (comma-sep)</span>
                      <input value={invMinus} onChange={(e) => setInvMinus(e.target.value)} placeholder="discounts" className="mt-1 block w-40 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                    </label>
                    <label className="block">
                      <span className="text-muted">Tolerance</span>
                      <input value={invTol} onChange={(e) => setInvTol(e.target.value)} className="mt-1 block w-20 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-ink" />
                    </label>
                  </>
                )}

                <button
                  type="button"
                  onClick={appendInvariantHelper}
                  className="rounded-lg border border-brand px-3 py-1.5 font-semibold text-ink hover:bg-brand/15"
                >
                  + Add invariant
                </button>
              </div>
              <textarea
                rows={2}
                value={form.invariants}
                onChange={(e) => setForm({ ...form, invariants: e.target.value })}
                placeholder='[{"kind": "range", "min": 0}]'
                className={`${inputCls} mt-3 font-mono text-xs`}
              />
            </div>

            {problems.length > 0 && (
              <div className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">
                <div className="font-semibold">Contract validation failed:</div>
                <ul className="mt-1 list-disc pl-5 text-xs">
                  {problems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              </div>
            )}

            <button
              type="submit"
              disabled={saving || !current}
              className="rounded-xl bg-accent px-5 py-2.5 text-sm font-bold text-on-accent disabled:opacity-50"
            >
              {saving ? 'Validating & saving...' : 'Save draft contract'}
            </button>
          </form>
        </section>
      ) : (
        <div className="rounded-xl border border-line bg-surface p-4 text-xs text-muted">
          View-only access: your role cannot draft or import contracts.
        </div>
      )}
    </div>
  )
}
