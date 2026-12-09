// Consistent status badges across Decisions, Profiles, Contracts, Approvals, and Connections.

import type { ApprovalStatus, ContractStatus, Decision, ProfileStatus } from '../lib/types'

const DECISION_STYLE: Record<Decision, { cls: string; desc: string }> = {
  ALLOW: {
    cls: 'border-lv-green/60 bg-lv-green-tint text-lv-green',
    desc: 'Every required check passed',
  },
  REVIEW: {
    cls: 'border-lv-yellow/60 bg-lv-yellow-tint text-lv-yellow',
    desc: 'Human review required',
  },
  BLOCK: {
    cls: 'border-lv-red/60 bg-lv-red-tint text-lv-red',
    desc: 'Blocked by policy or safety rule',
  },
}

export function DecisionBadge({ decision, big = false }: { decision: Decision; big?: boolean }) {
  const s = DECISION_STYLE[decision]
  return (
    <span
      title={s.desc}
      className={`inline-flex items-center gap-1.5 rounded-md border font-mono font-black uppercase tracking-[0.12em] ${s.cls} ${
        big ? 'px-3.5 py-1.5 text-sm' : 'px-2.5 py-0.5 text-[0.7rem]'
      }`}
    >
      <span className={`rounded-full bg-current ${big ? 'h-2 w-2' : 'h-1.5 w-1.5'}`} />
      {decision}
    </span>
  )
}

const PROFILE_STYLE: Record<ProfileStatus, { label: string; cls: string }> = {
  active: { label: 'Active', cls: 'border-lv-green/60 bg-lv-green-tint text-lv-green' },
  approved: { label: 'Approved', cls: 'border-brand/60 bg-brand/15 text-brand-text' },
  draft: { label: 'Draft', cls: 'border-lv-yellow/60 bg-lv-yellow-tint text-lv-yellow' },
  retired: { label: 'Retired', cls: 'border-line bg-surface-2 text-muted' },
}

export function ProfileStatusBadge({ status }: { status: ProfileStatus }) {
  const s = PROFILE_STYLE[status] ?? PROFILE_STYLE.draft
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[0.7rem] font-bold uppercase tracking-wider ${s.cls}`}>
      {status === 'active' && <span className="h-1.5 w-1.5 rounded-full bg-current" />}
      {s.label}
    </span>
  )
}

const CONTRACT_STYLE: Record<ContractStatus, { label: string; cls: string }> = {
  approved: { label: 'Approved', cls: 'border-lv-green/60 bg-lv-green-tint text-lv-green' },
  draft: { label: 'Draft', cls: 'border-lv-yellow/60 bg-lv-yellow-tint text-lv-yellow' },
  superseded: { label: 'Superseded', cls: 'border-line bg-surface-2 text-muted' },
}

export function ContractStatusBadge({ status }: { status: ContractStatus }) {
  const s = CONTRACT_STYLE[status] ?? CONTRACT_STYLE.draft
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[0.7rem] font-semibold uppercase tracking-wider ${s.cls}`}>
      {s.label}
    </span>
  )
}

const APPROVAL_STYLE: Record<ApprovalStatus, { label: string; cls: string }> = {
  pending: { label: 'Pending review', cls: 'border-lv-yellow/50 bg-lv-yellow-tint text-lv-yellow' },
  approved: { label: 'Approved', cls: 'border-lv-green/50 bg-lv-green-tint text-lv-green' },
  rejected: { label: 'Rejected', cls: 'border-lv-red/50 bg-lv-red-tint text-lv-red' },
  not_required: { label: 'No approval needed', cls: 'border-line bg-surface-2 text-muted' },
}

export function ApprovalBadge({ status }: { status: ApprovalStatus }) {
  const s = APPROVAL_STYLE[status] ?? APPROVAL_STYLE.not_required
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[0.7rem] font-semibold ${s.cls}`}>
      {s.label}
    </span>
  )
}

export function EngineBadge({ engine }: { engine: string }) {
  const label =
    engine === 'postgres'
      ? 'PostgreSQL'
      : engine === 'snowflake'
        ? 'Snowflake'
        : engine === 'bigquery'
          ? 'BigQuery'
          : engine === 'databricks'
            ? 'Databricks'
            : engine === 'sqlite'
              ? 'SQLite'
              : engine
  return (
    <span className="inline-flex items-center rounded-md border border-line bg-surface-2 px-2 py-0.5 font-mono text-[0.7rem] text-ink">
      {label}
    </span>
  )
}
