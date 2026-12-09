// Organization Audit Log (approvers and owners): GET /api/audit
// Records trust runs, profile lifecycle, connections, contracts, receipts, members, API keys, and policies.

import { Fragment, useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../lib/api'
import { describeError, sanitizeErrorText } from '../lib/errors'
import { formatDate } from '../lib/format'
import { PERMS } from '../lib/rbac'
import { useSession } from '../lib/useSession'
import type { AuditEvent, Member } from '../lib/types'

const ACTION_PREFIXES: { prefix: string; label: string }[] = [
  { prefix: '', label: 'All events' },
  { prefix: 'trust.', label: 'Trust runs' },
  { prefix: 'profile.', label: 'Profiles' },
  { prefix: 'connection.', label: 'Connections' },
  { prefix: 'contract.', label: 'Contracts' },
  { prefix: 'receipt.', label: 'Receipts' },
  { prefix: 'member.', label: 'Members' },
  { prefix: 'apikey.', label: 'API keys' },
  { prefix: 'policy.', label: 'Data policies' },
]

const PREFIX_RE = /^[a-z.]*$/

export default function AuditLog() {
  const { can } = useSession()
  const canReadAudit = can(PERMS.READ_AUDIT)

  const [prefix, setPrefix] = useState('')
  const [customPrefix, setCustomPrefix] = useState('')
  const [limit, setLimit] = useState(100)
  const [events, setEvents] = useState<AuditEvent[] | null>(null)
  const [membersById, setMembersById] = useState<Record<string, Member>>({})
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const invalidPrefix = Boolean(prefix && !PREFIX_RE.test(prefix))

  const load = useCallback(() => {
    if (!canReadAudit || invalidPrefix) return
    const membersPromise = can(PERMS.MANAGE_MEMBERS)
      ? api.members().catch(() => [] as Member[])
      : Promise.resolve([] as Member[])
    Promise.all([api.audit({ limit, action: prefix || undefined }), membersPromise])
      .then(([res, mems]) => {
        setEvents(res.events)
        const map: Record<string, Member> = {}
        for (const m of mems) map[m.id] = m
        setMembersById(map)
        setError(null)
      })
      .catch((e) => setError(describeError(e, 'Could not load audit events').text))
      .finally(() => setLoading(false))
  }, [can, canReadAudit, invalidPrefix, limit, prefix])

  useEffect(() => {
    load()
  }, [load])

  if (!canReadAudit) {
    return (
      <div className="mx-auto max-w-[60rem] rounded-2xl border border-line bg-surface p-8">
        <h1 className="text-2xl font-bold">Audit Log</h1>
        <p className="mt-2 text-sm text-muted">
          Only organization approvers and owners can view the audit log.
        </p>
      </div>
    )
  }

  function applyCustomPrefix() {
    const clean = customPrefix.trim().toLowerCase()
    if (!PREFIX_RE.test(clean)) {
      setError('Action prefix may contain only lowercase letters and dots.')
      return
    }
    setError(null)
    setPrefix(clean)
  }

  return (
    <div className="mx-auto max-w-[82rem] space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold">Audit Log</h1>
          <p className="mt-1 text-sm text-muted">
            Append-only governance and trust trail for your organization. Records IDs, counts, and outcomes only — never credentials, SQL, or query rows.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            aria-label="Event limit"
            value={limit}
            onChange={(e) => setLimit(Number(e.target.value))}
            className="rounded-lg border border-line bg-surface px-3 py-1.5 text-xs text-ink"
          >
            {[50, 100, 250, 500, 1000].map((n) => (
              <option key={n} value={n}>
                Last {n} events
              </option>
            ))}
          </select>
          <button
            type="button"
            disabled={loading}
            onClick={load}
            className="rounded-lg border border-line px-3.5 py-1.5 text-xs text-ink hover:border-brand disabled:opacity-50"
          >
            {loading ? 'Refreshing...' : 'Refresh'}
          </button>
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-wrap items-center gap-2 text-xs">
        {ACTION_PREFIXES.map((item) => (
          <button
            key={item.prefix || 'all'}
            type="button"
            onClick={() => {
              setPrefix(item.prefix)
              setCustomPrefix(item.prefix)
            }}
            className={`rounded-full px-3 py-1.5 ${
              prefix === item.prefix ? 'bg-brand text-on-brand font-semibold' : 'border border-line text-muted hover:text-ink'
            }`}
          >
            {item.label}
          </button>
        ))}
        <div className="ml-auto flex items-center gap-1.5">
          <input
            value={customPrefix}
            onChange={(e) => setCustomPrefix(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') applyCustomPrefix()
            }}
            placeholder="Custom prefix (e.g. profile.)"
            aria-label="Action prefix filter"
            className="w-44 rounded-lg border border-line bg-surface px-3 py-1.5 font-mono text-xs text-ink focus:border-brand focus:outline-none"
          />
          <button
            type="button"
            onClick={applyCustomPrefix}
            className="rounded-lg border border-line px-3 py-1.5 text-ink hover:border-brand"
          >
            Filter
          </button>
        </div>
      </div>

      {error && <p className="rounded-xl border border-lv-red/50 bg-lv-red-tint p-4 text-sm text-lv-red">{error}</p>}

      <div className="overflow-hidden rounded-2xl border border-line bg-surface">
        {loading && !events ? (
          <div className="space-y-2 p-6">
            {[1, 2, 3, 4].map((i) => (
              <div key={i} className="h-10 animate-pulse rounded bg-surface-2" />
            ))}
          </div>
        ) : events && events.length === 0 ? (
          <div className="p-10 text-center text-sm text-muted">No audit events match this filter.</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-line bg-surface-2 text-left text-muted">
                  <th className="px-4 py-2.5 font-medium">Timestamp</th>
                  <th className="px-4 py-2.5 font-medium">Action</th>
                  <th className="px-4 py-2 font-medium">Actor</th>
                  <th className="px-4 py-2.5 font-medium">Target</th>
                  <th className="px-4 py-2.5 font-medium">Summary</th>
                  <th className="px-4 py-2.5 font-medium">Request ID</th>
                </tr>
              </thead>
              <tbody>
                {(events ?? []).map((ev) => {
                  const member = ev.actor ? membersById[ev.actor] : undefined
                  const isOpen = expandedId === ev.id
                  const detailText = sanitizeErrorText(
                    Object.entries(ev.detail ?? {})
                      .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : String(v)}`)
                      .join(' · '),
                  )
                  return (
                    <Fragment key={ev.id}>
                      <tr className="border-t border-line/60 hover:bg-surface-2/60">
                        <td className="whitespace-nowrap px-4 py-2.5 text-muted" title={ev.at}>
                          {formatDate(ev.at)}
                        </td>
                        <td className="whitespace-nowrap px-4 py-2.5">
                          <span className="rounded-md border border-line bg-surface-2 px-2 py-0.5 font-mono font-semibold text-ink">
                            {ev.action}
                          </span>
                        </td>
                        <td className="px-4 py-2.5">
                          {member ? (
                            <div>
                              <span className="text-ink">{member.name}</span>
                              <span className="ml-1.5 font-mono text-[0.65rem] text-muted">{ev.actor}</span>
                            </div>
                          ) : (
                            <span className="font-mono text-muted">{ev.actor ?? 'system'}</span>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-4 py-2.5 font-mono text-muted">
                          {ev.target && ev.target.startsWith('rcpt_') ? (
                            <Link to={`/trust?receipt=${encodeURIComponent(ev.target)}`} className="text-brand-text hover:underline">
                              {ev.target}
                            </Link>
                          ) : (
                            ev.target ?? '—'
                          )}
                        </td>
                        <td className="max-w-[24rem] truncate px-4 py-2.5 text-muted">
                          <button
                            type="button"
                            onClick={() => setExpandedId(isOpen ? null : ev.id)}
                            className="max-w-full truncate text-left hover:text-ink"
                            title="Inspect sanitized detail JSON"
                          >
                            {detailText || 'No detail metadata'}
                          </button>
                        </td>
                        <td className="whitespace-nowrap px-4 py-2.5 font-mono text-muted">
                          {ev.request_id ?? '—'}
                        </td>
                      </tr>
                      {isOpen && (
                        <tr className="border-t border-line/40 bg-bg">
                          <td colSpan={6} className="px-4 py-3">
                            <div className="mb-1 flex items-center justify-between text-[0.7rem] text-muted">
                              <span>Event ID: <span className="font-mono text-ink">{ev.id}</span> · Timestamp: <span className="font-mono text-ink">{ev.at}</span></span>
                              <button type="button" onClick={() => setExpandedId(null)} className="hover:text-ink">
                                Close
                              </button>
                            </div>
                            <pre className="overflow-auto rounded-lg border border-line bg-surface p-3 font-mono text-[0.7rem] text-ink">
                              {sanitizeErrorText(JSON.stringify(ev.detail, null, 2))}
                            </pre>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}
