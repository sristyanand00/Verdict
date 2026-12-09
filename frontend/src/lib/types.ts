// Shapes of the API responses the frontend uses.
// Source of truth: docs/API.md (owned by the Backend chat). If it changes, change it here.
// Fields marked "proposed" are in plan section 8 but not in API.md yet, so they are optional.

export type Level = 'trusted' | 'review' | 'reject'

export type Reason = {
  // not_in_data, two_meanings, failed, low_agreement, agreement, empty, zero, conflict, second_model, not_empty, sanity, investigation
  code: string
  text: string
}

// off: the check did not run. info: a fact, not evidence about this answer (never a green tick).
export type CheckStatus = 'pass' | 'fail' | 'off' | 'info'

export type Check = {
  key: string // a trust-engine check: read_only_sql, authorized_columns, contract_filters, execution_ok, ...
  name: string
  status: CheckStatus
  detail: string
  category?: string // policy, permission, semantic, execution, invariant, agent, evidence
  severity?: 'block' | 'review' | null
}

export type Decision = 'ALLOW' | 'REVIEW' | 'BLOCK'

export type TrustInfo = {
  decision: Decision
  rules_version: string
  missing: string[]
  challenger_view: { interpretation: string; alternative_interpretations: string[]; risks: string[] } | null
  challenger_review: { same_question: boolean; findings: { kind: string; severity: string; detail: string }[]; summary: string } | null
  verifier: { supported: boolean; answer_summary: string } | null
}

export type Group = {
  size: number
  sql: string
  columns: string[]
  preview: unknown[][]
  row_count: number
  empty: boolean
}

export type Attempt = {
  index: number
  kind: 'sql' | 'cannot_answer' | 'empty'
  sql: string | null
  status: 'ok' | 'blocked' | 'timeout' | 'error' | 'crashed' | null
  error: string | null
  group: number | null
}

export type MeaningOption = {
  label: string
  sql: string
  columns: string[]
  rows: unknown[][]
  size: number
  answer_text: string | null
  decision?: string // the trust engine's decision for this reading
  reading?: string // the analyst's or the challenger's interpretation
}

export type TestedTrust = {
  precision: number
  low: number
  high: number
  on: string
  // written by scripts/trust_run.py publish; older files may not have them
  trusted?: number
  trusted_correct?: number
  rule?: string
}

// proposed: where the number came from, read only from the SQL
export type Lineage = {
  output: string
  formula: string
  tables: string[]
  columns: string[]
  filters: string[]
  period: string | null
  group_by: string[]
}

export type AnalysisMode = 'direct' | 'investigation'

export type SanityReport = {
  ok: boolean
  warnings: string[]
  checks: { key: string; status: 'pass' | 'warn' | 'fail'; detail: string }[]
}

export type AnalysisStep = {
  step_id: string
  title: string
  kind: 'sql' | 'python'
  sql: string | null
  code: string | null
  status: string
  columns: string[]
  rows: unknown[][]
  row_count: number
  summary: Record<string, unknown> | null
  error: string | null
  elapsed_ms: number
}

export type ChartSpec = {
  type: 'line' | 'bar' | 'scatter'
  title: string
  x_key: string
  y_keys: string[]
  x_label: string
  y_label: string
  points: Record<string, string | number | null>[]
}

export type VerifiedCitation = {
  id: string
  text: string
  step_id: string
  row: number
  col: string
  value: unknown
}

export type Narrative = {
  summary: string
  bullets: string[]
  citations: VerifiedCitation[]
}

export type AskResponse = {
  ask_id: string
  thread_id?: string
  parent_ask_id?: string | null
  question: string
  database_id: string
  analysis_mode?: AnalysisMode
  level: Level
  reasons: Reason[]
  answer_text: string | null
  columns: string[]
  rows: unknown[][]
  row_count: number
  sql: string | null
  groups: Group[]
  attempts: Attempt[]
  n_attempts: number
  n_cannot_answer: number
  n_failed: number
  checks: Check[]
  options: MeaningOption[] | null
  missing: string | null
  tables_available: string[] | null
  knowledge_used: string[]
  tested_trust: TestedTrust | null
  model: string
  model_label: string
  latency_ms: number
  created_at: string
  review_id: string | null
  review_status?: ReviewStatus | null
  chosen_option?: number | null
  flagged: boolean
  flag_note: string | null
  lineage?: Lineage | null
  elapsed_ms?: number
  cache_hit?: boolean
  cached_at?: string | null
  cache_stale?: boolean // model was down: this is the answer saved before the last knowledge change
  repair_attempts?: number
  repair_notes?: string[]
  sanity?: SanityReport | null
  steps?: AnalysisStep[]
  chart?: ChartSpec | null
  narrative?: Narrative | null
  suggested_followups?: string[]
  // trust engine (ALLOW / REVIEW / BLOCK) and its receipt
  decision?: Decision
  receipt_id?: string
  approval_status?: string
  summary?: string | null
  interpretation?: string | null
  assumptions?: string[]
  clarification_question?: string | null
  trust?: TrustInfo
}

export type AskSummary = {
  ask_id: string
  database_id: string
  question: string
  level: Level
  answer_text: string | null
  created_at: string
  flagged: boolean
}

// review queue
export type ReviewStatus = 'open' | 'approved' | 'fixed' | 'rejected'

export type ReviewItem = {
  review_id: string
  ask_id: string
  question: string
  database_id: string
  level: Level
  reasons: Reason[]
  source: 'auto' | 'flagged'
  status: ReviewStatus
  created_at: string
  resolved_at: string | null
}

export type ReviewList = {
  items: ReviewItem[]
  open_counts: { review: number; reject: number }
  today: { asked: number; trusted: number; review: number; reject: number }
}

export type ReviewDetail = {
  review_id: string
  source: 'auto' | 'flagged'
  status: ReviewStatus
  final_sql: string | null
  final_columns: string[] | null
  final_rows: unknown[][] | null
  note: string | null
  created_at: string
  resolved_at: string | null
  ask: AskResponse
  // set on approve/fix/choose: false when the answer stayed on the item only (shared database)
  knowledge_saved?: boolean
}

export type ResolveBody = {
  action: 'approve' | 'fix' | 'reject'
  sql?: string
  note?: string
  save_meaning?: { term: string; definition: string; sql_hint?: string }
  save_known_number?: { name: string }
}

export type SqlRunResult = {
  status: 'ok' | 'blocked' | 'timeout' | 'error' | 'crashed'
  columns: string[]
  rows: unknown[][]
  row_count: number
  truncated: boolean
  error: string | null
  elapsed_ms: number
}

// knowledge
export type Meaning = { id: string; database_id: string; term: string; definition: string; sql_hint: string | null; created_at: string }
export type MeaningSuggestion = {
  term: string
  definition: string
  sql_hint: string | null
  table: string
  confidence: 'high' | 'medium' | 'low'
}
export type Example = { id: string; database_id: string; question: string; sql: string; columns: string[]; rows: unknown[][]; from_review_id: string | null; created_at: string }
export type KnownNumber = {
  id: string
  database_id: string
  name: string
  question: string
  sql: string
  columns: string[]
  value: unknown
  created_at: string
  last_checked_at: string | null
  last_ok: boolean | null
}
export type Knowledge = { meanings: Meaning[]; examples: Example[]; known_numbers: KnownNumber[] }

// proposed: event log
export type AskEvent = { actor: 'verdict' | 'analyst'; action: string; detail: string | null; created_at: string }

export type MonitorCadence = 'manual' | 'hourly' | 'daily' | 'weekly'

export type SavedHistoryPoint = {
  at: string
  value: string | null
  numeric_value: number | null
  level: Level
}

export type SavedItem = {
  id: string
  ask_id: string
  name: string
  sql: string
  level: Level
  last_value: string | null
  last_run_at: string
  changed: boolean
  database_id: string | null
  question: string | null
  analysis_mode?: AnalysisMode
  cadence: MonitorCadence
  next_run_at: string | null
  baseline_mean: number | null
  baseline_std: number | null
  anomaly_detected: boolean
  anomaly_detail: string | null
  history: SavedHistoryPoint[]
}

export type CheckDueResult = {
  checked: number
  anomalies: number
  items: SavedItem[]
}

// accounts and credits (proposed, see frontend/ACCOUNTS-API.md; not in docs/API.md yet)
export type Role = 'analyst' | 'admin'

export type User = {
  id: string
  name: string
  email: string
  role: Role
  active: boolean
  created_at: string
  org_id?: string
  org_role?: OrgRole
}

export type Prices = {
  ask: number // credits for one question on the Ask page (your own model)
  arena_outside_model: number // credits for each outside model in a live Arena run
}

export type Me = {
  user: User
  credits: { balance: number; used_total: number; used_this_month: number }
  prices: Prices
}

export type AuthResponse = { token: string; me: Me }

// remove: the provider took credits back. refund: credits given back because an ask failed on the server.
export type LedgerKind = 'ask' | 'arena' | 'grant' | 'remove' | 'refund'

export type LedgerEntry = {
  id: string
  at: string
  kind: LedgerKind
  amount: number // positive adds credits, negative uses them
  balance_after: number
  ask_id: string | null
  question: string | null
  note: string | null
}

export type AdminUserRow = User & {
  balance: number
  used_total: number
  asks_count: number
  last_active_at: string | null
}

// models and the Model Arena
// own: the trained Qwen that answers analysts. base: the untrained Qwen, Arena only.
// outside: Gemini, ChatGPT and others, Arena only.
export type ModelKind = 'own' | 'base' | 'outside'

export type ModelInfo = {
  id: string
  label: string
  kind: ModelKind
  provider: string // how the server reaches it: openai (vLLM or Ollama) or gemini
  private: boolean
  reachable: boolean
}

export type ArenaScore = {
  model_id: string
  label: string
  kind: ModelKind
  benchmark: string
  n_questions: number
  accuracy: number | null // null: not measured yet
  measured_at: string | null
}

export type ArenaRunResult = {
  model_id: string
  label: string
  kind: ModelKind
  provider: string
  status: 'ok' | 'off' | 'error'
  level: Level | null
  reasons: Reason[]
  answer_text: string | null
  sql: string | null
  columns: string[]
  rows: unknown[][] // at most 20
  n_attempts: number
  agree: number // attempts in the largest group
  latency_ms: number
  cache_hit: boolean
  error: string | null
}

export type ArenaRunResponse = {
  question: string
  database_id: string
  credits_charged: number
  results: ArenaRunResult[]
}

// databases and settings
export type DatabaseInfo = {
  id: string
  name: string
  description: string // one line about the data; empty for uploads
  source: 'preloaded' | 'upload'
  available: boolean // false: the file is not on the server yet
  tables_count: number
  // may this user add meanings, approved examples and known numbers? Shared databases: provider only
  knowledge_editable: boolean
  engine?: string // "sqlite" or "postgres"
  size_bytes?: number | null // file size on disk; null when unknown
  created_at?: string | null // upload time; null for provided databases
}

export type DatabaseSchema = {
  id: string
  name: string
  tables: { name: string; row_count: number; columns: { name: string; type: string }[] }[]
}

export type DatabaseProfile = {
  database_id: string
  hash: string
  tables: {
    name: string
    row_count: number
    columns: {
      name: string
      type: string
      null_pct: number
      distinct_count: number
      min: string | number | null
      max: string | number | null
      top_values: { value: string; count: number }[]
    }[]
  }[]
  relationships: {
    from_table: string
    from_column: string
    to_table: string
    to_column: string
    source: 'fk' | 'inferred'
  }[]
}

export type UploadResult = DatabaseInfo & { tables: string[]; columns: unknown }

export type Settings = {
  database_id: string
  model: string
  second_model: boolean | string | null
  second_model_id: string | null
}

export type ThreadSummary = {
  thread_id: string
  database_id: string
  root_question: string
  latest_level: Level
  turn_count: number
  latest_answer_text: string | null
  updated_at: string
}

export type AdminCacheEntry = {
  database_id: string
  question: string
  created_at: string
}

export type HealthStatus = {
  ok: boolean
  app_db: boolean
  app_db_engine?: 'sqlite' | 'postgresql'
  databases: Record<string, boolean>
  models: Record<string, boolean>
  trust_rules?: string
  results_ready: boolean
}

export type AskStageEvent = {
  stage: string
  detail: string
}

// -- trust engine, contracts, receipts, organization, evaluations (docs/API.md) -----------------

export type OrgRole = 'owner' | 'approver' | 'analyst' | 'viewer'

export type OrgInfo = { org: { id: string; name: string }; role: OrgRole; permissions: string[]; roles: OrgRole[] }

export type Member = { id: string; name: string; email: string; org_role: OrgRole; active: boolean; created_at: string }

export type ApiKeyRow = {
  id: string
  name: string
  prefix: string
  user_id: string
  created_by: string
  created_at: string
  revoked_at: string | null
  last_used_at: string | null
  key?: string // only in the answer to POST, shown once
  role?: OrgRole
}

export type TableRule = { roles: OrgRole[]; restricted_columns: Record<string, OrgRole[]> }
export type DataPolicy = {
  tables: Record<string, TableRule>
  default_allow: boolean
  approved_joins: string[]
  max_rows: number
  allow_cross_join: boolean
}
export type PolicyResponse = { database_id: string; custom: boolean; policy: DataPolicy }

export type ContractStatus = 'draft' | 'approved' | 'superseded'
export type Invariant =
  | { kind: 'range'; min?: number | null; max?: number | null }
  | { kind: 'at_most'; other_metric: string }
  | { kind: 'sum_of'; parts: string[]; minus?: string[]; tolerance?: number }
export type ContractBody = {
  metric_id: string
  description: string
  expression: string
  required_filters: string[]
  dimensions: string[]
  grain: string
  owner: string
  invariants?: Invariant[]
}
export type Contract = {
  id: string
  database_id: string
  metric_id: string
  version: number
  status: ContractStatus
  contract: ContractBody
  created_by: string
  created_at: string
  approved_by: string | null
  approved_at: string | null
}

export type TrustCheck = {
  name: string
  category: string
  status: 'passed' | 'failed' | 'skipped'
  severity: 'block' | 'review'
  detail: string
}
export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'not_required'
export type Receipt = {
  id: string
  user_id: string
  ask_id: string | null
  decision: Decision
  approval_status: ApprovalStatus
  approved_by: string | null
  approved_at: string | null
  approval_note: string | null
  created_at: string
  payload_sha256: string
  payload: {
    decision: Decision
    reasons: string[]
    checks: TrustCheck[]
    database_id: string
    agents: { agent: string; provider: string; prompt_version: string; ok: boolean }[]
    contracts: { metric_id: string; version: number }[]
    result: { status: string; row_count: number; truncated: boolean } | null
    rules_version: string
    verification_id?: string
    mode?: string
  }
}

export type EvaluationSummary = {
  agents: string
  cases: number
  accuracy: number
  false_allow_rate: number
  false_block_rate: number
  review_rate: number
  semantic_accuracy: number
  security_violations: number
  latency_ms_mean: number
  latency_ms_p95: number
  tokens: number
  cost: number
  by_category: Record<string, { cases: number; accuracy: number }>
  decisions: Record<string, number>
}
export type EvaluationCase = {
  id: string
  category: string
  expected: Decision
  decision: Decision
  correct: boolean
  latency_ms: number
  reasons: string[]
}
export type Evaluation = { id: string; suite: string; created_at: string; user_id: string | null; summary: EvaluationSummary; cases?: EvaluationCase[] }
