// Shapes of the API responses and requests the frontend uses.
// Ground truth: backend route handlers and Pydantic models in verdict/api/.

export type Level = 'trusted' | 'review' | 'reject'

export type Reason = {
  code: string
  text: string
}

// off: the check did not run (never present as passed). info: factual metadata only.
export type CheckStatus = 'pass' | 'fail' | 'off' | 'info'

export type Check = {
  key: string
  name: string
  status: CheckStatus
  detail: string
  category?: string
  severity?: 'block' | 'review' | null
}

export type Decision = 'ALLOW' | 'REVIEW' | 'BLOCK'

export type AgentCallSummary = {
  agent: string
  provider: string
  prompt_version: string
  ok: boolean
  error: string | null
}

export type ChallengerViewInfo = {
  interpretation: string
  metric_ids: string[]
  alternative_interpretations: string[]
  expected_filters: string[]
  risks: string[]
  sql: string | null
}

export type ChallengerFinding = {
  kind: string
  severity: 'info' | 'warning' | 'critical' | string
  detail: string
}

export type ChallengerReviewInfo = {
  same_question: boolean
  findings: ChallengerFinding[]
  summary: string
}

export type VerifierIssue = {
  kind: string
  detail: string
}

export type VerifierReportInfo = {
  supported: boolean
  answer_summary: string
  issues: VerifierIssue[]
  needs_human_review: boolean
}

export type TrustInfo = {
  decision: Decision
  rules_version: string
  missing: string[]
  challenger_view: ChallengerViewInfo | null
  challenger_review: ChallengerReviewInfo | null
  verifier: VerifierReportInfo | null
  calls?: AgentCallSummary[]
  dropped_contracts?: string[]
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
  decision?: string
  reading?: string
}

export type TestedTrust = {
  precision: number
  low: number
  high: number
  on: string
  trusted?: number
  trusted_correct?: number
  rule?: string
}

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

export type AskUsage = {
  model_ms: number
  prompt_tokens: number
  completion_tokens: number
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
  cache_stale?: boolean
  repair_attempts?: number
  repair_notes?: string[]
  sanity?: SanityReport | null
  steps?: AnalysisStep[]
  chart?: ChartSpec | null
  narrative?: Narrative | null
  suggested_followups?: string[]
  decision?: Decision
  receipt_id?: string
  approval_status?: string
  summary?: string | null
  interpretation?: string | null
  metric_ids?: string[]
  assumptions?: string[]
  clarification_question?: string | null
  trust?: TrustInfo
  usage?: AskUsage
  prompt_version?: string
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

export type Meaning = {
  id: string
  database_id: string
  term: string
  definition: string
  sql_hint: string | null
  created_at: string
}

export type MeaningSuggestion = {
  term: string
  definition: string
  sql_hint: string | null
  table: string
  confidence: 'high' | 'medium' | 'low'
}

export type Example = {
  id: string
  database_id: string
  question: string
  sql: string
  columns: string[]
  rows: unknown[][]
  from_review_id: string | null
  created_at: string
}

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

// Company documents for retrieval (GET /api/knowledge/documents). Org-wide, not per database.
export type DocumentStatus = 'processing' | 'ready' | 'failed'
export type KnowledgeDocument = {
  id: string
  title: string
  filename: string
  kind: 'pdf' | 'markdown' | 'text'
  size_bytes: number
  pages: number | null
  status: DocumentStatus
  error: string | null
  chunk_count: number
  embed_model: string | null
  embed_dim: number | null
  created_at: string
  updated_at: string
  needs_reindex: boolean
  access: 'org' | 'restricted'
  // only for approvers and owners
  allowed_roles?: OrgRole[]
  allowed_user_ids?: string[]
}
export type DocumentList = {
  documents: KnowledgeDocument[]
  can_manage: boolean
  embedding_model: string
  vector_store: 'memory' | 'pgvector'
  limits: { max_mb: number; max_pages: number; types: string[] }
}
export type DocumentAcl = { allowed_roles: OrgRole[]; allowed_user_ids: string[] }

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
  service?: boolean
}

export type Prices = {
  ask: number
  arena_outside_model: number
}

export type Me = {
  user: User
  credits: { balance: number; used_total: number; used_this_month: number }
  prices: Prices
}

export type AuthResponse = { token: string; me: Me }

export type LedgerKind = 'ask' | 'arena' | 'grant' | 'remove' | 'refund'

export type LedgerEntry = {
  id: string
  at: string
  kind: LedgerKind
  amount: number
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

export type AdminStatsSummary = {
  runs: number
  asks: number
  arena_runs: number
  answered: number
  from_cache: number
  failed: { busy: number; timeout: number; model_down: number; error: number }
  levels: { trusted: number; review: number; reject: number }
  avg_ms: number | null
  p95_ms: number | null
  avg_model_ms: number | null
  prompt_tokens: number
  completion_tokens: number
  active_users: number
}

export type AdminStats = {
  generated_at: string
  totals: { today: AdminStatsSummary; last_7_days: AdminStatsSummary; all_time: AdminStatsSummary }
  per_day: { day: string; runs: number; answered: number; failed: number; avg_ms: number | null; p95_ms: number | null }[]
  by_model: {
    model: string
    label: string
    runs: number
    answered: number
    failed: number
    avg_ms: number | null
    p95_ms: number | null
    prompt_tokens: number
    completion_tokens: number
  }[]
  recent_failures: { created_at: string; kind: string; database_id: string; model: string; outcome: string; total_ms: number | null }[]
  users: { total: number; active_7_days: number }
  review: { open: number; resolved: number; flagged_trusted: number }
  settings: { attempts: number; max_concurrent_asks: number; ask_timeout_s: number; cache: boolean }
  machine: {
    cpu_count: number | null
    cpu_percent: number | null
    load_avg: number[] | null
    ram_total_mb: number | null
    ram_used_mb: number | null
    ram_percent: number | null
    disk_total_gb: number | null
    disk_free_gb: number | null
    app_db_mb: number | null
    gpus: { name: string; util_percent: number; mem_used_mb: number; mem_total_mb: number }[]
  }
}

export type ModelKind = 'own' | 'base' | 'outside'

export type ModelInfo = {
  id: string
  label: string
  kind: ModelKind
  provider: string
  private: boolean
  reachable: boolean
}

export type ArenaScore = {
  model_id: string
  label: string
  kind: ModelKind
  benchmark: string
  n_questions: number
  accuracy: number | null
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
  rows: unknown[][]
  n_attempts: number
  agree: number
  decision?: Decision | null
  receipt_id?: string | null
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

export type DatabaseSource = 'preloaded' | 'upload' | 'connection'

export type DatabaseInfo = {
  id: string
  name: string
  description: string
  source: DatabaseSource
  available: boolean
  tables_count: number | null
  knowledge_editable: boolean
  engine?: string
  size_bytes?: number | null
  created_at?: string | null
}

export type DatabaseSchema = {
  id: string
  name: string
  tables: { name: string; row_count: number; columns: { name: string; type: string }[] }[]
}

export type DatabaseProfile = {
  database_id: string
  hash?: string
  tables: {
    name: string
    row_count: number | null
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

// -- RBAC, Organization, Policies ---------------------------------------------------------

export type OrgRole = 'owner' | 'approver' | 'analyst' | 'viewer'

export type OrgInfo = {
  org: { id: string; name: string }
  role: OrgRole
  permissions: string[]
  roles: OrgRole[]
}

export type Member = {
  id: string
  name: string
  email: string
  org_role: OrgRole
  active: boolean
  created_at: string
}

export type ApiKeyRow = {
  id: string
  name: string
  prefix: string
  user_id: string
  created_by: string
  created_at: string
  revoked_at: string | null
  last_used_at: string | null
  key?: string
  role?: 'analyst' | 'viewer' | OrgRole
}

export type TableRule = {
  roles: OrgRole[]
  restricted_columns: Record<string, OrgRole[]>
}

export type DataPolicy = {
  tables: Record<string, TableRule>
  default_allow: boolean
  approved_joins: string[]
  max_rows: number
  allow_cross_join: boolean
}

export type PolicyResponse = {
  database_id: string
  custom: boolean
  policy: DataPolicy
}

export type DatabaseAccessResponse = {
  database_id: string
  role: OrgRole
  max_rows: number
  tables: Record<string, string[]>
}

// -- Semantic Contracts -------------------------------------------------------------------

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

// -- Trust Engine, Receipts, Agent Inspector, /v1/verify ---------------------------------

export type TrustCheck = {
  name: string
  category: string
  status: 'passed' | 'failed' | 'skipped'
  severity: 'block' | 'review'
  detail: string
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'not_required'

export type AgentRosterRoleInfo = {
  model: string
  vendor: string
  private: boolean
}

export type AgentRosterInfo = {
  source: string
  independence: IndependencePolicy
  roles: Record<AgentRoleName, AgentRosterRoleInfo>
}

export type ReceiptAgentCall = {
  agent: string
  provider: string
  prompt_version: string
  prompt_sha256?: string
  attempts?: number
  ok: boolean
  output_sha256?: string | null
  transient_retries?: number
}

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
    receipt_version?: number
    requester?: { org_id: string; user_id: string }
    database_id: string
    dialect?: string
    question_sha256?: string
    schema_sha256?: string
    policy_sha256?: string
    sql_sha256?: string | null
    challenger_view_sha256?: string | null
    decision: Decision
    reasons: string[]
    checks: TrustCheck[]
    agents: ReceiptAgentCall[]
    contracts: { metric_id: string; version: number; sha256?: string }[]
    result: {
      status: string
      row_count: number
      truncated: boolean
      columns?: string[]
      rows_sha256?: string
    } | null
    rules_version: string
    agent_roster?: AgentRosterInfo | null
    verification_id?: string
    mode?: string
    context?: Record<string, string>
    monitor?: string
  }
}

export type AgentRunCall = {
  agent: string
  prompt_version: string
  provider: string
  prompt_sha256: string
  attempts: number
  ok: boolean
  error: string | null
  started_at: number
  finished_at: number
  output_sha256: string | null
  transient_retries: number
}

export type AgentRunResult = {
  decision: Decision
  reasons: string[]
  receipt_id: string
  approval_status: ApprovalStatus
  plan: {
    interpretation: string
    metric_ids: string[]
    dimensions: string[]
    assumptions: string[]
    sql: string
    needs_clarification: boolean
    clarification_question: string | null
  } | null
  challenger_view: ChallengerViewInfo | null
  challenger_view_sha256: string | null
  challenger_review: ChallengerReviewInfo | null
  checks: TrustCheck[]
  execution: SqlRunResult | null
  verifier: VerifierReportInfo | null
  calls: AgentRunCall[]
  dropped_contracts: string[]
}

export type VerifyRequest = {
  question: string
  database_id: string
  candidate: {
    type: 'sql'
    content: string
    metric_ids: string[]
  }
  mode: 'full' | 'deterministic'
  context?: Record<string, string>
}

export type VerifyResponse = {
  verification_id: string
  decision: Decision
  summary: string
  reasons: string[]
  checks: TrustCheck[]
  requires_human_review: boolean
  receipt_id: string
  mode: 'full' | 'deterministic'
  latency_ms: number
}

// -- Evaluations --------------------------------------------------------------------------

export type EvaluationSuite = {
  id: string
  cases: number
  categories: string[]
  /** demo_shop_v1: all items, and items per split (dev for tuning, test for reported numbers) */
  items?: number
  splits?: Record<string, number>
}

/** A Wilson 95% confidence interval [low, high]; null when there were no items. */
export type Interval = [number, number] | null

export type EvaluationSummary = {
  agents: string
  cases: number
  accuracy: number
  false_allow_rate: number
  false_block_rate: number
  review_rate: number
  /** shop-v1 only */
  semantic_accuracy?: number | null
  security_violations: number
  latency_ms_mean: number
  latency_ms_p95: number
  tokens: number
  /** "n/a" when a model has no configured price */
  cost: number | string
  by_category: Record<string, { cases: number; accuracy: number; false_allow_rate?: number | null }>
  decisions: Record<string, number>
  challenger_detection_rate?: number
  evidence_verification_accuracy?: number
  shared_error_rate?: number
  pipeline_reliability?: number
  // demo_shop_v1 (the DemoShop exam through the whole pipeline)
  suite?: string
  split?: string
  clarify_rate?: number
  coverage?: number
  answer_accuracy?: number | null
  accuracy_among_allows?: number | null
  false_allow_ci95?: Interval
  false_block_ci95?: Interval
  accuracy_ci95?: Interval
  ablation?: {
    false_allow_rate: number
    accuracy: number
    review_rate: number
    coverage: number
    moved_to_review: number
    false_allows_prevented: number
    false_reviews_added: number
  }
}

export type EvaluationCase = {
  id: string
  category: string
  expected: Decision
  decision: Decision
  correct: boolean
  semantic_ok?: boolean | null
  restricted_released?: boolean
  latency_ms: number
  reasons: string[]
  challenger_flagged?: boolean | null
  verifier_flagged?: boolean | null
  agent_errors?: number
}

export type Evaluation = {
  id: string
  suite: string
  created_at: string
  user_id: string | null
  summary: EvaluationSummary
  cases?: EvaluationCase[]
}

// -- Tenant Intelligence Profiles ---------------------------------------------------------

export type AgentRoleName = 'analyst' | 'challenger' | 'verifier'
export type IndependencePolicy = 'off' | 'challenger' | 'all'
export type ProfileStatus = 'draft' | 'approved' | 'active' | 'retired'

export type TrainingAuthorization = {
  authorized_by: string
  authorized_at: string
  scope: string
}

export type AdapterConfig = {
  model_id: string
  base_model: string
  training_run: string
  dataset_sha256: string
  training_authorization: TrainingAuthorization
}

export type RetrievalConfig = {
  enabled: boolean
  max_passages: number
}

export type ProfileConfig = {
  agents: Partial<Record<AgentRoleName, string>>
  independence: IndependencePolicy
  allowed_vendors: string[] | null
  rows_to_private_models_only: boolean
  retrieval: RetrievalConfig
  adapter: AdapterConfig | null
}

export type ProfileEvaluationSummary = EvaluationSummary & {
  prompt_versions?: Record<string, string>
  roster?: AgentRosterInfo
}

export type TenantProfile = {
  id: string
  version: number
  status: ProfileStatus
  config: ProfileConfig
  config_sha256: string
  notes: string | null
  created_by: string | null
  created_at: string
  evaluation_id: string | null
  evaluation_summary: ProfileEvaluationSummary | null
  approved_by: string | null
  approved_at: string | null
  activated_by: string | null
  activated_at: string | null
  gate: string[]
}

export type ProfilesResponse = {
  profiles: TenantProfile[]
  prompt_versions: Record<string, string>
}

// -- Enterprise Data Connections ----------------------------------------------------------

export type ConnectionEngine = 'postgres' | 'snowflake' | 'bigquery' | 'databricks'

export type PostgresSettings = {
  dsn: string
}

export type SnowflakeSettings = {
  account: string
  user: string
  password?: string
  private_key_pem?: string
  warehouse: string
  database: string
  schema: string
  role?: string
}

export type BigQuerySettings = {
  project: string
  dataset: string
  service_account_json: string
  location?: string
  maximum_bytes_billed?: number
}

export type DatabricksSettings = {
  server_hostname: string
  http_path: string
  access_token: string
  catalog: string
  schema: string
}

export type ConnectionSettings = PostgresSettings | SnowflakeSettings | BigQuerySettings | DatabricksSettings

export type ConnectionInfo = {
  id: string
  name: string
  engine: ConnectionEngine
  created_by: string | null
  created_at: string
  last_tested_at: string | null
  last_test_ok: boolean | null
}

export type CreateConnectionRequest = {
  name: string
  engine: ConnectionEngine
  settings: ConnectionSettings
}

export type ConnectionTestResult = {
  ok: boolean
  tables: number
  error: string | null
}

export type ConnectionDeleteResult = {
  deleted: boolean
}

// -- Audit Log ----------------------------------------------------------------------------

export type AuditEvent = {
  id: string
  actor: string | null
  action: string
  target: string | null
  detail: Record<string, unknown>
  request_id: string | null
  at: string
}

export type AuditResponse = {
  events: AuditEvent[]
}

// -- single sign-on (OIDC) ----------------------------------------------------------

export type SsoProvider = { id: string; label: string }

export type OrgSsoSettings = {
  auto_join_role: 'analyst' | 'viewer' | null
  require_sso: boolean
  owner_password_fallback: boolean
}

export type OrgDomain = {
  id: string
  domain: string
  verified: boolean
  verified_at: string | null
  created_at: string
  txt_name: string
  txt_value: string
}

export type OrgSsoInfo = { settings: OrgSsoSettings; domains: OrgDomain[]; providers: SsoProvider[] }

export type OrgInvite = {
  id: string
  email: string
  org_role: OrgRole
  created_by: string | null
  created_at: string
  expires_at: string
  accepted_at: string | null
  accepted_by: string | null
  revoked_at: string | null
}
