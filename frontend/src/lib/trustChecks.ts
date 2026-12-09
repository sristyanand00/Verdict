// Shared check normalization helpers for Trust Center, Ask, Receipt, Review, and Agents.
// Preserves exact backend check status: "off" is NEVER presented as passed.

import type { Check, TrustCheck } from './types'

export type NormalizedCheck = {
  key: string
  label: string
  category: string
  status: 'pass' | 'fail' | 'off' | 'info'
  severity: 'block' | 'review' | null
  detail: string
}

export const CHECK_LABELS: Record<string, string> = {
  read_only_sql: 'Read-only query',
  allowed_functions: 'Allowed functions',
  authorized_tables: 'Permitted tables',
  authorized_columns: 'Permitted columns',
  joins: 'Approved joins',
  query_bounds: 'Row limit',
  tautologies: 'No always-true conditions',
  contract_expression: 'Approved metric formula',
  contract_filters: 'Required filters',
  contract_dimensions: 'Approved breakdowns',
  execution_ok: 'Query executed',
  non_empty_result: 'Non-empty result',
  complete_result: 'Complete result',
  analyst_plan: 'Analyst plan',
  approved_metrics: 'Approved metrics',
  challenger_view: 'Independent challenger reading',
  challenger_review: 'Challenger comparison',
  verifier_supported: 'Evidence verifier support',
  numbers_grounded: 'Numbers grounded in rows',
  verifier_consistent: 'Verifier consistency',
  known_numbers: 'Matches approved answers',
  concept_in_schema: 'Schema concept check',
  agent_independence: 'Agent independence policy',
}

export const CATEGORY_ORDER = ['policy', 'permission', 'semantic', 'execution', 'invariant', 'agent', 'evidence', 'other'] as const

export const CATEGORY_LABEL: Record<string, string> = {
  policy: 'SQL Policy',
  permission: 'Permissions',
  semantic: 'Semantic Contracts',
  execution: 'Execution',
  invariant: 'Invariants',
  agent: 'Three-Agent Evidence',
  evidence: 'Evidence Grounding',
  other: 'Other',
}

export function normalizeAskChecks(checks: Check[]): NormalizedCheck[] {
  return checks.map((c) => ({
    key: c.key,
    label: c.name || CHECK_LABELS[c.key] || c.key.replace(/^invariant:/, 'Invariant: ').replace(/_/g, ' '),
    category: c.category || 'other',
    status: c.status,
    severity: c.severity ?? null,
    detail: c.detail,
  }))
}

export function normalizeTrustChecks(checks: TrustCheck[]): NormalizedCheck[] {
  return checks.map((c) => ({
    key: c.name,
    label: CHECK_LABELS[c.name] || c.name.replace(/^invariant:/, 'Invariant: ').replace(/_/g, ' '),
    category: c.category || 'other',
    status: c.status === 'passed' ? 'pass' : c.status === 'failed' ? 'fail' : 'off',
    severity: c.status === 'failed' ? c.severity : null,
    detail: c.detail,
  }))
}
