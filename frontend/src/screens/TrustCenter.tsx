// Trust Center: forensic inspection of every trust decision receipt, three-agent evidence,
// deterministic checks, cryptographic hashes, and one-time human approval/rejection of REVIEW receipts.

import { useCallback, useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ResultTable, SqlBlock } from '../components/ResultTable'
import { ApprovalBadge, DecisionBadge } from '../components/StatusBadge'
import { TrustCheckList } from '../components/TrustCheckList'
import { normalizeTrustChecks } from '../lib/trustChecks'
import { api, notifyChanged } from '../lib/api'
import { describeError } from '../lib/errors'
import { formatDate, timeAgo } from '../lib/format'
import { isServiceAccount, PERMS } from '../lib/rbac'
import { useSession } from '../lib/useSession'
import type { ApprovalStatus, AskResponse, Receipt } from '../lib/types'

export default function TrustCenter() {
  const { me, can } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const receiptParam = searchParams.get('receipt')

  const [filter, setFilter] = useState<ApprovalStatus | ''>(() => (receiptParam ? '' : 'pending'))
  const [rows, setRows] = useState<Receipt[] | null>(null)
  const [open, setOpen] = useState<Receipt | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [reloadTick, setReloadTick] = useState(0)

  const load = useCallback(() => {
    api
      .receipts(filter || undefined, 100)
      .then((list) => {
        setRows(list)
        setError(null)
        if (receiptParam) {
          const hit = list.find((r) => r.id === receiptParam)
          if (hit) {
            setOpen(hit)
          } else {
            void api
              .receipt(receiptParam)
              .then((single) => setOpen(single))
              .catch(() => undefined)
          }
        }
      })
      .catch((e) => setError(describeError(e, 'Could not load receipts').text))
      .finally(() => setLoading(false))
  }, [filter, receiptParam])

  useEffect(() => {
    load()
  }, [load, reloadTick])

  function selectReceipt(r: Receipt) {
    setOpen(r)
    setSearchParams({ receipt: r.id }, { replace: true })
  }

  return (
    <div className="mx-auto max-w-[82rem] space-y-6">
      <div>
        <h1 className="text-3xl font-bold">Trust Center</h1>
        <p className="mt-1 text-sm text-muted">
          Inspect how Verdict reached every <b className="text-ink">ALLOW</b>, <b className="text-ink">REVIEW</b>, or{' '}
          <b className="text-ink">BLOCK</b> decision: three-agent reasoning, deterministic checks, cryptographic hashes, and human sign-off.
        </p>
      </div>

      <div className="flex flex-wrap items-center gap-2 text-sm">
        {(
          [
            ['pending', 'Waiting for approval'],
            ['', 'All receipts'],
            ['approved', 'Approved'],
            ['rejected', 'Rejected'],
            ['not_required', 'Auto-allowed / Blocked'],
          ] as [ApprovalStatus | '', string][]
        ).map(([val, label]) => (
          <button
            key={val || 'all'}
            type="button"
            onClick={() => {
              setFilter(val)
              if (receiptParam) setSearchParams({}, { replace: true })
            }}
            className={`rounded-full px-3.5 py-1.5 text-xs font-medium ${
              filter === val ? 'bg-brand text-on-brand' : 'border border-line text-muted hover:text-ink'
            }`}
          >
            {label}
          </button>
        ))}
        <button
          type="button"
          onClick={() => setReloadTick((n) => n + 1)}
          className="ml-auto rounded-lg border border-line px-3 py-1.5 text-xs text-muted hover:border-brand hover:text-ink"
        >
          Refresh
        </button>
      </div>

      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{error}</p>}

      <div className="grid gap-6 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
        <ul className="self-start overflow-hidden rounded-2xl border border-line">
          {loading && !rows && (
            <li className="space-y-2 p-4">
              {[1, 2, 3].map((i) => (
                <div key={i} className="h-12 animate-pulse rounded-lg bg-surface-2" />
              ))}
            </li>
          )}
          {rows && rows.length === 0 && <li className="p-6 text-sm text-muted">No receipts match this filter.</li>}
          {rows?.map((r) => (
            <li key={r.id} className="border-b border-line last:border-b-0">
              <button
                type="button"
                onClick={() => selectReceipt(r)}
                className={`flex w-full flex-col gap-1.5 px-4 py-3 text-left transition-colors hover:bg-surface-2 ${
                  open?.id === r.id ? 'bg-surface-2' : 'bg-surface'
                }`}
              >
                <div className="flex w-full items-center gap-2">
                  <DecisionBadge decision={r.decision} />
                  <span className="font-mono text-[0.7rem] text-muted">{r.payload.database_id}</span>
                  <span className="ml-auto shrink-0 text-[0.7rem] text-muted">{timeAgo(r.created_at)}</span>
                </div>
                <div className="w-full truncate text-xs text-ink">
                  {r.payload.reasons[0] ?? 'All required deterministic and agent checks passed'}
                </div>
                <div className="flex w-full items-center justify-between text-[0.6875rem] text-muted">
                  <span className="font-mono">{r.id}</span>
                  <span>{r.approval_status.replace('_', ' ')}</span>
                </div>
              </button>
            </li>
          ))}
        </ul>

        {open ? (
          <ReceiptDetail
            key={open.id}
            receipt={open}
            myId={me?.user.id ?? ''}
            canResolve={can(PERMS.RESOLVE_REVIEW) && !isServiceAccount(me)}
            isApiKey={isServiceAccount(me)}
            onResolved={(updated) => {
              setOpen(updated)
              setReloadTick((n) => n + 1)
              notifyChanged()
            }}
          />
        ) : (
          <div className="rounded-2xl border border-dashed border-line p-10 text-center text-sm text-muted">
            Select a receipt on the left to inspect its three-agent evidence, deterministic policy checks, and cryptographic hashes.
          </div>
        )}
      </div>
    </div>
  )
}

function ReceiptDetail({
  receipt,
  myId,
  canResolve,
  isApiKey,
  onResolved,
}: {
  receipt: Receipt
  myId: string
  canResolve: boolean
  isApiKey: boolean
  onResolved: (updated: Receipt) => void
}) {
  const [loadedAsk, setLoadedAsk] = useState<AskResponse | null>(null)
  const [fetchedAskId, setFetchedAskId] = useState<string | null>(null)
  const [note, setNote] = useState('')
  const [resolving, setResolving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const p = receipt.payload
  const isBlocked = receipt.decision === 'BLOCK'
  const ask = receipt.ask_id && loadedAsk?.ask_id === receipt.ask_id ? loadedAsk : null
  const askLoading = Boolean(receipt.ask_id) && fetchedAskId !== receipt.ask_id

  useEffect(() => {
    const askId = receipt.ask_id
    if (!askId) return
    let cancelled = false
    api
      .getAsk(askId)
      .then((res) => {
        if (!cancelled) setLoadedAsk(res)
      })
      .catch(() => {
        if (!cancelled) setLoadedAsk(null)
      })
      .finally(() => {
        if (!cancelled) setFetchedAskId(askId)
      })
    return () => {
      cancelled = true
    }
  }, [receipt.ask_id])

  async function resolve(approve: boolean) {
    if (!canResolve || resolving) return
    setErr(null)
    setResolving(true)
    try {
      const updated = await api.resolveReceipt(receipt.id, approve, note.trim() || undefined)
      onResolved(updated)
    } catch (e) {
      setErr(describeError(e, 'Could not record the decision').text)
    } finally {
      setResolving(false)
    }
  }

  const view = ask?.trust?.challenger_view
  const review = ask?.trust?.challenger_review
  const verifier = ask?.trust?.verifier

  return (
    <div className="space-y-6 rounded-2xl border border-line bg-surface p-6 text-sm">
      {/* Decision Banner */}
      <div
        className={`rounded-xl border p-4 ${
          receipt.decision === 'ALLOW'
            ? 'border-lv-green/50 bg-lv-green-tint/30'
            : receipt.decision === 'REVIEW'
              ? 'border-lv-yellow/50 bg-lv-yellow-tint/30'
              : 'border-lv-red/50 bg-lv-red-tint/40'
        }`}
      >
        <div className="flex flex-wrap items-center gap-3">
          <DecisionBadge decision={receipt.decision} big />
          <ApprovalBadge status={receipt.approval_status} />
          <span className="font-mono text-xs text-muted">{receipt.id}</span>
          <span className="ml-auto text-xs text-muted">
            rules <b className="font-mono text-ink">{p.rules_version}</b>
            {p.dialect ? ` · ${p.dialect}` : ''}
            {p.mode ? ` · mode: ${p.mode}` : ''}
          </span>
        </div>

        <p className="mt-3 text-sm text-ink">
          {receipt.decision === 'ALLOW' && 'Every required deterministic rule and agent check passed.'}
          {receipt.decision === 'REVIEW' &&
            'One or more checks failed with review severity or did not run. An answer in REVIEW requires human sign-off before release.'}
          {receipt.decision === 'BLOCK' &&
            'A hard policy, permission, or safety check failed. Execution was blocked and protected rows are withheld.'}
        </p>

        {p.reasons.length > 0 && (
          <ul className="mt-2 list-disc space-y-1 pl-5 text-xs text-ink/90">
            {p.reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        )}
      </div>

      {/* Question & Protected Result Boundary */}
      {ask && (
        <div className="rounded-xl border border-line bg-surface-2 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs font-bold uppercase tracking-wider text-muted">Question</div>
            <Link to={`/ask?id=${encodeURIComponent(ask.ask_id)}`} className="text-xs text-brand-text hover:underline">
              Open in Ask thread &rarr;
            </Link>
          </div>
          <div className="mt-1 text-base font-semibold text-ink">&ldquo;{ask.question}&rdquo;</div>
          {isBlocked ? (
            <div className="mt-3 rounded-lg border border-lv-red/50 bg-lv-red-tint p-3 text-xs text-lv-red">
              Protected data withheld: SQL execution and result rows are blocked from display because this decision is BLOCK.
            </div>
          ) : (
            ask.rows.length > 0 && (
              <div className="mt-3">
                <div className="mb-1.5 text-xs text-muted">
                  Returned answer preview ({ask.row_count.toLocaleString('en-US')} total rows)
                </div>
                <ResultTable columns={ask.columns} rows={ask.rows} max={5} />
              </div>
            )
          )}
        </div>
      )}

      {askLoading && <p className="text-xs text-muted">Loading associated ask &amp; agent transcripts...</p>}

      {/* Three-Agent Evidence */}
      {(ask || p.agents.length > 0) && (
        <div className="space-y-3">
          <h2 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">Three-agent pipeline evidence</h2>
          <div className="grid gap-3 md:grid-cols-3">
            {/* Agent 1 */}
            <div className="rounded-xl border border-line bg-surface-2 p-4">
              <div className="text-xs font-bold uppercase tracking-wider text-muted">1. Primary Analyst</div>
              <p className="mt-2 text-sm text-ink">
                {ask?.interpretation ?? (p.verification_id ? 'External candidate submitted via /v1/verify' : 'No interpretation recorded')}
              </p>
              {ask?.clarification_question && (
                <p className="mt-2 text-xs text-lv-yellow">Asked clarification: {ask.clarification_question}</p>
              )}
              {(ask?.assumptions?.length ?? 0) > 0 && (
                <p className="mt-2 text-xs text-muted">Assumptions: {ask!.assumptions!.join('; ')}</p>
              )}
              {!isBlocked && ask?.sql && (
                <div className="mt-3">
                  <div className="mb-1 text-[0.7rem] text-muted">Analyst SQL plan</div>
                  <SqlBlock sql={ask.sql} />
                </div>
              )}
            </div>

            {/* Agent 2 */}
            <div
              className={`rounded-xl border p-4 ${
                review && !review.same_question ? 'border-lv-yellow/60 bg-lv-yellow-tint/20' : 'border-line bg-surface-2'
              }`}
            >
              <div className="text-xs font-bold uppercase tracking-wider text-muted">2. Independent Challenger</div>
              <p className="mt-2 text-sm text-ink">{view?.interpretation ?? 'No independent reading recorded'}</p>
              {(view?.alternative_interpretations?.length ?? 0) > 0 && (
                <p className="mt-2 text-xs text-muted">
                  Alternatives: {view!.alternative_interpretations.join('; ')}
                </p>
              )}
              {(view?.expected_filters?.length ?? 0) > 0 && (
                <p className="mt-1 text-xs text-muted">Expected filters: {view!.expected_filters.join('; ')}</p>
              )}
              {(view?.risks?.length ?? 0) > 0 && (
                <p className="mt-1 text-xs text-lv-yellow">Risks noted: {view!.risks.join('; ')}</p>
              )}
              {review && (
                <div className="mt-3 border-t border-line pt-2 text-xs">
                  <div>
                    Same reading: <b className={review.same_question ? 'text-lv-green' : 'text-lv-yellow'}>{review.same_question ? 'Yes' : 'No'}</b>
                  </div>
                  <div className="mt-1 text-muted">{review.summary}</div>
                  {review.findings.map((f, idx) => (
                    <div
                      key={idx}
                      className={`mt-1.5 rounded border px-2 py-1 ${
                        f.severity === 'critical'
                          ? 'border-lv-red/50 text-lv-red'
                          : f.severity === 'warning'
                            ? 'border-lv-yellow/50 text-lv-yellow'
                            : 'border-line text-muted'
                      }`}
                    >
                      [{f.severity}] {f.kind}: {f.detail}
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Agent 3 */}
            <div className="rounded-xl border border-line bg-surface-2 p-4">
              <div className="text-xs font-bold uppercase tracking-wider text-muted">3. Evidence Verifier</div>
              {verifier ? (
                <>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <span
                      className={`rounded-full px-2 py-0.5 text-[0.7rem] font-bold ${
                        verifier.supported ? 'bg-lv-green-tint text-lv-green' : 'bg-lv-red-tint text-lv-red'
                      }`}
                    >
                      {verifier.supported ? 'Supported' : 'Unsupported'}
                    </span>
                    {verifier.needs_human_review && (
                      <span className="rounded-full bg-lv-yellow-tint px-2 py-0.5 text-[0.7rem] font-semibold text-lv-yellow">
                        Requests review
                      </span>
                    )}
                  </div>
                  <p className="mt-2 text-sm text-ink">{verifier.answer_summary}</p>
                  {verifier.issues.length > 0 && (
                    <ul className="mt-2 space-y-1 text-xs text-lv-yellow">
                      {verifier.issues.map((iss, i) => (
                        <li key={i}>
                          {iss.kind}: {iss.detail}
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              ) : (
                <p className="mt-2 text-xs text-muted">Evidence verifier did not run for this receipt.</p>
              )}
            </div>
          </div>

          {ask?.trust?.dropped_contracts && ask.trust.dropped_contracts.length > 0 && (
            <div className="rounded-xl border border-lv-yellow/40 bg-lv-yellow-tint/30 px-3 py-2 text-xs text-lv-yellow">
              Dropped contracts (unapproved or unauthorized): {ask.trust.dropped_contracts.join(', ')}
            </div>
          )}
        </div>
      )}

      {/* Deterministic & Agent Checks */}
      <div className="space-y-3">
        <h2 className="text-xs font-extrabold uppercase tracking-[0.12em] text-muted">
          Deterministic &amp; agent checks ({p.checks.length})
        </h2>
        <TrustCheckList checks={normalizeTrustChecks(p.checks)} compact />
      </div>

      {/* Agent Roster & Cryptographic Provenance */}
      <div className="space-y-3 rounded-xl border border-line bg-surface-2 p-4 text-xs">
        <h2 className="font-extrabold uppercase tracking-[0.12em] text-muted">Roster, contracts &amp; hashes</h2>
        {p.agent_roster && (
          <div className="grid gap-2 sm:grid-cols-3">
            {(['analyst', 'challenger', 'verifier'] as const).map((r) => {
              const info = p.agent_roster!.roles[r]
              return (
                <div key={r} className="rounded-lg border border-line bg-surface px-3 py-2">
                  <div className="text-[0.6875rem] uppercase text-muted">{r}</div>
                  <div className="font-mono text-ink">{info.model}</div>
                  <div className="text-[0.6875rem] text-muted">
                    {info.vendor} · {info.private ? 'private' : 'cloud'}
                  </div>
                </div>
              )
            })}
          </div>
        )}
        <div className="grid gap-1.5 font-mono text-[0.7rem] text-muted">
          <div>
            Roster source: <span className="text-ink">{p.agent_roster?.source ?? 'n/a'}</span> · Independence:{' '}
            <span className="text-ink">{p.agent_roster?.independence ?? 'n/a'}</span>
          </div>
          <div>
            Agent calls:{' '}
            <span className="text-ink">
              {p.agents.map((a) => `${a.agent}(${a.provider}, ${a.prompt_version || 'n/a'}, ${a.ok ? 'ok' : 'err'})`).join('; ') || 'none'}
            </span>
          </div>
          <div>
            Contracts:{' '}
            <span className="text-ink">
              {p.contracts.map((c) => `${c.metric_id} v${c.version}`).join(', ') || 'none'}
            </span>
          </div>
          {p.result && (
            <div>
              Result summary: <span className="text-ink">{p.result.status}, {p.result.row_count} rows{p.result.truncated ? ' (truncated)' : ''}</span>
            </div>
          )}
          <div className="break-all">Payload SHA-256: <span className="text-ink">{receipt.payload_sha256}</span></div>
          {p.sql_sha256 && <div className="break-all">SQL SHA-256: <span className="text-ink">{p.sql_sha256}</span></div>}
          {p.challenger_view_sha256 && (
            <div className="break-all">Challenger View SHA-256: <span className="text-ink">{p.challenger_view_sha256}</span></div>
          )}
        </div>
      </div>

      {/* Human Approval Workflow */}
      {receipt.approval_status === 'pending' && (
        <div className="rounded-xl border border-brand/40 bg-surface-2 p-4">
          <div className="mb-2 text-xs font-bold uppercase tracking-wider text-muted">Human review sign-off</div>
          {!canResolve ? (
            <p className="text-xs text-muted">
              {isApiKey
                ? 'API keys cannot approve or reject REVIEW receipts. Sign in as an organization approver or owner.'
                : 'Only an organization approver or owner can approve or reject REVIEW receipts.'}
            </p>
          ) : (
            <>
              {receipt.user_id === myId && (
                <p className="mb-2 text-xs text-lv-yellow">
                  Four-eyes policy: If your organization has another approver or owner, they must decide a receipt from your own request.
                </p>
              )}
              <div className="flex flex-wrap items-center gap-2">
                <input
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="Approval or rejection note (optional)"
                  className="min-w-[14rem] flex-1 rounded-lg border border-line bg-bg px-3 py-2 text-sm text-ink focus:border-brand focus:outline-none"
                />
                <button
                  type="button"
                  disabled={resolving}
                  onClick={() => void resolve(true)}
                  className="rounded-lg bg-accent px-4 py-2 text-sm font-bold text-on-accent disabled:opacity-50"
                >
                  {resolving ? 'Saving...' : 'Approve'}
                </button>
                <button
                  type="button"
                  disabled={resolving}
                  onClick={() => void resolve(false)}
                  className="rounded-lg border border-lv-red/60 px-4 py-2 text-sm font-semibold text-lv-red hover:bg-lv-red-tint disabled:opacity-50"
                >
                  Reject
                </button>
              </div>
            </>
          )}
        </div>
      )}

      {receipt.approval_status !== 'pending' && receipt.approval_note && (
        <div className="rounded-xl border border-line bg-surface-2 px-4 py-3 text-xs">
          <span className="font-semibold text-ink">Reviewer note:</span> {receipt.approval_note}
          {receipt.approved_at && <span className="ml-2 text-muted">({formatDate(receipt.approved_at)})</span>}
        </div>
      )}

      {err && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-3 text-sm text-lv-red">{err}</p>}
    </div>
  )
}
