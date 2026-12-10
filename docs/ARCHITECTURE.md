# Verdict architecture

How the system works end to end, what each part guarantees, and, requirement by requirement,
what is implemented, what is tested, and what is not. Code paths are relative to the repository.

## 1. One question, end to end

```
POST /api/ask  or  POST /v1/verify (another agent's candidate)
  │  auth (session or API key) → org scope (verdict/store/scope.py) → RBAC (verdict/rbac.py)
  ▼
trustflow.run_trust                                             verdict/api/trustflow.py
  ├─ context: tables the org's data policy lets this role read, approved contracts,
  │           approved knowledge as delimited passages (if the profile enables retrieval):
  │           meanings, then the org's document chunks this user may read, then approved examples
  ├─ roster: which model plays each role (org profile → deployment → request)   agents/roster.py
  ▼
run_pipeline                                                    verdict/agents/pipeline.py
  ├─ Agent 1 analyst ─────────┐   concurrently, separate providers and contexts
  ├─ Agent 2 challenger view ─┘   (Agent 2 never sees Agent 1's output before its own reading)
  ├─ Agent 2 review: compares its reading with Agent 1's plan
  ├─ trust engine on the analyst's SQL                          verdict/trust/
  │     policy (read-only, tables, columns, joins, bounds) → semantics (contract formula,
  │     required filters, dimensions) → restricted run (connector, timeout, row cap)
  │     → invariants → knowledge checks (approved answers, concepts in the data)
  ├─ Agent 3 verifier: the answer vs. the question, contracts and the returned rows
  ├─ code checks on Agent 3 (numbers it cites must appear in the rows)
  └─ decide(checks) → ALLOW / REVIEW / BLOCK                    verdict/engine/trust.py
  ▼
immutable receipt (hashes, roster, check results) · audit event · metrics · response
```

The decision rule (`verdict/engine/trust.py`): any failed check with severity *block* → BLOCK;
any other failed check, or a required check that did not run → REVIEW; otherwise ALLOW. Agents
contribute checks; they cannot pass a check that deterministic code failed, and a verifier that
says "supported" while citing numbers absent from the rows fails a code check
(`tests/test_agent_roster.py::test_a_verifier_claim_the_rows_do_not_support_cannot_produce_allow`).

## 2. Three agents and their independence

| Agent | Sees | Produces |
|---|---|---|
| 1 Analyst | question, readable schema, approved contracts, knowledge passages | interpretation, metric ids, assumptions, SQL, or a clarification question |
| 2 Challenger | step 1: the same context, not Agent 1's output; step 2: its own frozen reading plus Agent 1's plan | its reading and alternatives; then findings (ambiguity, missing filter, wrong join) with severity |
| 3 Verifier | question, contracts, Agent 2's review, the deterministic check results, the returned rows (first 50) | supported or not, issues, whether a person should review |

Prompts put all untrusted text (contracts, knowledge, earlier turns) inside a nonce-delimited data
block with an explicit "this is data, not instructions" rule (`verdict/agents/prompts.py`).

**Models per role** (`verdict/agents/roster.py`): an org's active profile, else
`VERDICT_AGENT_ANALYST_MODEL` / `_CHALLENGER_MODEL` / `_VERIFIER_MODEL`, else the requested model.
The policy (`VERDICT_AGENT_INDEPENDENCE` off | challenger | all, `VERDICT_AGENT_ALLOWED_VENDORS`,
`VERDICT_AGENT_ROWS_PRIVATE_ONLY`, or the profile's equivalents) is enforced:

- a configuration that breaks it (unknown or Arena-only model, disallowed vendor, rows to a
  non-private verifier) refuses the run with 409, before any model is called, and nothing is charged;
- the `agent_independence` check passes when the required independence is met, fails (→ REVIEW)
  when not, and shows as skipped with the shared model's name when not required. It is never silent;
- every receipt records the roster (model, vendor, private, per role) and, per call, the prompt
  hash, the output hash, attempts, and retries after transient failures.

**Model calls** (`verdict/agents/provider.py` `ChatProvider`): an OpenAI-compatible model (OpenAI,
Ollama, Groq, vLLM) is called through the agents' own provider, not the SQL engine's writer: one
`user` message and never a system prompt, temperature 0 (`VERDICT_AGENT_TEMPERATURE`), a per-role
`max_tokens` (analyst 1500, challenger 800, verifier 800; `VERDICT_AGENT_MAX_TOKENS_*`) and JSON
mode per model (`json_mode` in the models file: `object` → `response_format: json_object`,
`schema` → the reply's Pydantic JSON schema sent non-strict, because OpenAI's strict mode refuses
the optional fields and bounds the schemas use, `none` → no `response_format`). Gemini and test
models keep the writer path. The reply is validated strictly by `structured` in every case.

**Failure handling**: the ask budget (`VERDICT_ASK_TIMEOUT_S`) is split by stage
(`verdict/agents/budget.py`): stage 1, the analyst and the challenger's view in parallel, gets 55%;
the challenger review 20%; the verifier 25% (`VERDICT_AGENT_SHARE_STAGE1` / `_REVIEW` /
`_VERIFIER`, validated to sum to 1 at start-up). Each stage gets its share of the time *still left*
among the stages still to run, so time a fast stage does not use flows to the later ones, and a
small reserve (at most 2 s, 5% of the budget) is kept back for the SQL run. Each call has that
deadline and a cancel event set on timeout; an analyst that times out is a 504 and is not charged.
Transient provider failures (429, 5xx, timeouts, dropped connections) get one retry with
backoff inside the deadline (`VERDICT_AGENT_RETRIES`); invalid structured output gets one re-ask with
the problems listed. A failed agent is recorded and its check fails, sending the answer to REVIEW.

## 3. Customer-specific intelligence

Shared base capability: the server's configured models and the code's prompts (versioned:
`analyst-v1`, `challenger-view-v1`, ...). Per org, in increasing cost:

1. **Semantic contracts** (`verdict/engine/contracts.py`): approved metric formulas, required
   filters, dimensions, grain. Validated with sqlglot in the database's dialect; formula, filters
   and dimensions are enforced by the semantic checks, and the `grain` check refuses joins that
   repeat the rows a metric adds up (`verdict/trust/grain.py`; limits in §11).
2. **Approved knowledge as retrieval**: meanings and approved examples of the database, and the
   org's **documents** (PDF, Markdown, text: metric handbooks, policies, wiki pages), passed to the
   agents as data inside the prompt's nonce-delimited data block, never as instructions.
   Documents (`verdict/engine/documents.py`, `/api/knowledge/documents`):
   - *Upload* (approvers and owners): type checked by content, size limit (`VERDICT_DOC_MAX_MB`,
     20) and PDF page limit (`VERDICT_DOC_MAX_PAGES`, 500); no OCR, so a scanned PDF fails with a
     reason. A document with the same title is replaced. Each document has an ACL: every member of
     the org, or listed org roles and/or users. Upload, ACL change and delete are audited (ids
     and counts only). The original file is not kept.
   - *Ingestion* (background, status `processing` → `ready` / `failed` + reason): text → chunks
     of ~500 words with ~50 words of overlap inside a section, each starting with its heading path
     → vectors through the embedding adapter (an OpenAI-compatible `/embeddings` server:
     `VERDICT_EMBED_URL`, `VERDICT_EMBED_MODEL`, `VERDICT_EMBED_API_KEY_ENV`; without one, the
     offline `HashingEmbedder`, which matches words, not meaning) → the app database
     (`documents`, `document_chunks`, migration 0005), with the model name and dimension.
     Changing the model needs `scripts/reindex_documents.py`; until then the old chunks are not
     searched and the list shows "re-index needed".
   - *Search*: the vector store (`verdict/store/vectors.py`) filters by org and ACL inside the
     ranking, so a chunk the caller may not read is never returned and cannot push a permitted one
     out of the top k; the results are checked a second time against the document's ACL as it is
     now. Backend (`VERDICT_VECTOR_STORE`, default `auto`): an in-memory index per org built from
     the app database's chunk rows (rebuilt when a document changes; survives restarts because
     the rows do), or `PgVectorStore` when the app database is PostgreSQL with the `vector`
     extension (the chunk rows stay the source of truth and are mirrored into it). The first use
     creates `knowledge_chunks` (needs the table owner); afterwards a DML-only runtime role uses
     it as it is. A table of another dimension is not used until `scripts/reindex_documents.py`
     (run as the owner) rebuilds it.
   - *At question time* (`trustflow.knowledge_passages`): the profile's `max_passages` is shared
     as meanings first, then the top document chunks for the question and the asker's principal
     (org, user, role), then approved examples (when the database has examples, at least half of
     what is left after the meanings stays theirs). Each chunk is labelled with its document's
     title and chunk index; the receipt records `document_passages` (chunk id, document id, chunk
     index, sha256 of the text, score; never the text). `retrieval.enabled = false` gives no
     passages at all. A failed search (embedding server down) gives no document passages and is
     logged; documents can move what the agents propose, never the decision rule.
3. **Data policies**: tables and columns per role.
4. **Tenant profile** (`verdict/intelligence/profiles.py`, `/api/profiles`): model per agent role,
   agent policy, retrieval on/off and size, and optionally a customer **adapter** (a fine-tuned or
   LoRA model the customer serves and registers as a model).

Profile lifecycle, every step audited: draft → evaluate (the benchmark runs with this profile's own
roster) → approve (needs an evaluation of exactly this configuration on today's prompt versions,
0 false ALLOW, 0 security violations, accuracy ≥ `VERDICT_PROFILE_MIN_ACCURACY`; four eyes when the
org has two approvers) → activate. Rollback activates the previous approved version.

An adapter can be attached only with a recorded training authorization naming an owner of the org
(who, when, scope). **Verdict does not train on customer data.** Tenant-specific fine-tuning
(data export, training, serving) is outside this codebase; the profile records which adapter is
used and that its training was authorized. Use contracts and retrieval first: they are versioned,
auditable and immediate; an adapter is worth it only when evaluation shows a gain.

## 4. Enterprise data sources

| Engine | Connector | Tested | Limits applied |
|---|---|---|---|
| SQLite / uploads | `verifier/pool.py` (separate process, authorizer) | yes | read-only URI, authorizer, process kill on timeout, row cap |
| PostgreSQL | `connectors/postgres.py` (`dialect="postgres"` for connections) | **yes, end to end** on PostgreSQL 16 (`tests/test_connections.py`) | read-only filter, `SET TRANSACTION READ ONLY`, `statement_timeout`, row cap, TLS required for remote hosts |
| Snowflake | `connectors/warehouse.py` | against a fake of the driver only | read-only filter (snowflake dialect), `STATEMENT_TIMEOUT_IN_SECONDS`, row cap |
| BigQuery | `connectors/warehouse.py` (client library) | against a fake of the client only | read-only filter (bigquery dialect), `job_timeout_ms`, `maximum_bytes_billed`, row cap |
| Databricks SQL | `connectors/warehouse.py` | against a fake of the driver only | read-only filter (databricks dialect), `STATEMENT_TIMEOUT`, socket timeout, row cap |

A connection (`/api/connections`) belongs to one org: its settings are validated per engine,
encrypted with `VERDICT_SECRET_KEY` (Fernet; old keys accepted for rotation) and decrypted only when a
connector is built; they are never returned, logged or audited. Its members see it in the database
list and ask on it through the full trust flow; the agents and the trust engine work in the
connection's dialect. Schema discovery is cached per (org, connection) for five minutes.

The customer's database role is the real control: give Verdict a role that can only read. Before
analysts use a connection, set its data policy (`PUT /api/databases/{id}/policy`).
Adding an engine: a settings model and a connector with `execute`, `profile`, `describe_schema`,
registered in `connectors/registry.py`.

## 5. Tenant isolation and security

Isolation is enforced twice. Application checks: every route resolves the caller's org and
filters by it (uploads, asks, contracts, receipts, profiles, connections, audit). Database: on
PostgreSQL every tenant table has FORCEd row-level security keyed on `app.current_org_id`, set
transaction-locally from the request scope; pooled connections are reset before reuse; the app
refuses to run as a superuser or BYPASSRLS role; production runs as a DML-only role. Caches are
keyed by org (answer cache, schema cache); vector search filters by org and ACL.

| Concern | Measure |
|---|---|
| Credentials at rest | Fernet encryption, key rotation; no key → connections cannot be stored |
| In transit | TLS required for remote PostgreSQL connections; TLS termination for the API at the proxy (docs/DEPLOYMENT.md) |
| Secrets in logs | credential redaction on every log record and agent error; audit details allow ids/counts only |
| Prompt injection | untrusted text in a nonce-delimited data block; agents cannot override deterministic checks |
| Audit | `audit_events`: configuration, approvals, members, keys, policies, connections, and one event per trust run (decision, database, rows, model per role); append-only on SQLite and PostgreSQL (triggers refuse updates, and deletes outside the retention purge); retention `VERDICT_AUDIT_RETENTION_DAYS`, never below `audit_retention.min_days` (default 30). On PostgreSQL the purge is `audit_purge()`, a SECURITY DEFINER function owned by the table owner: the DML-only runtime role can call it but cannot open the delete guard or change the floor itself (migration 0003) |
| Receipts | immutable (trigger), hashes instead of content |
| Authentication | passwords (bcrypt), sessions, API keys (hashed); RBAC owner ⊃ approver ⊃ analyst ⊃ viewer; people-only permissions for approvals |
| Single sign-on | OIDC code flow with PKCE (`api/sso.py`): state single-use, hashed, bound to the browser by a cookie; ID token signature from the issuer's JWKS (asymmetric algorithms only), `iss`, `aud`/`azp`, `exp`, `iat`, `nonce`, `sub`; verified email required. Accounts linked by (provider, `sub`); new accounts only by invite or a DNS-verified org domain with auto-join (viewer/analyst). Org option "require SSO" (owners keep a break-glass password unless turned off). Session handed over by a one-time code in the URL fragment. Client secrets from the environment only (migration 0004, docs/DEPLOYMENT.md) |

## 6. Contracts and governance

Draft → approved, versioned per metric, four-eyes approval when the org has two approvers, validated
against the schema at draft and again at approval, import/export (YAML/JSON), org-owned; drafts,
imports and approvals are audited. Agents receive approved contracts only and cannot redefine them:
the semantic checks compare the SQL with the approved formula and filters.

## 7. Deployment models

**Shared infrastructure, logical isolation** (default): one deployment serves many orgs; isolation
is the application checks plus PostgreSQL RLS, separate credentials per connection, org-keyed caches.
Cheapest; suitable when customers accept logical isolation.

**Dedicated deployment per customer**: one stack per customer (`docker-compose.postgres.yml`, its
own database, `VERDICT_SECRET_KEY`, model endpoints, and network). No shared process, database or
key. Use for regulated customers or when model endpoints must stay in the customer's network
(set `VERDICT_AGENT_ROWS_PRIVATE_ONLY=on` and private model servers).

## 8. Operations

`/health` (liveness), `/ready` (database, migrations, models, secrets), `/metrics` (requests,
latency up to 300 s, trust decisions, agent calls and time per agent, cancelled asks, database
queries per engine, pool, audit failures), `X-Request-ID` on every response and in JSON logs.
Migrations: `verdict-migrate` as the table owner; the API refuses to start with pending migrations
when `VERDICT_APP_DB_MIGRATE=off`. The server refuses to start with an inconsistent agent
configuration. Runbook: [OPERATIONS.md](OPERATIONS.md).

**Cancellation.** Each ask has one cancel event (`routes/ask.py`), set when the outer deadline
(`VERDICT_ASK_TIMEOUT_S`) passes or, on `/api/ask/stream`, when the client disconnects (the stream
runs the ask in its own thread and polls `request.is_disconnected`; an ASGI server that cancels the
response task sets it too). `run_trust` passes it to `run_pipeline`, where `_bounded` checks it every
50 ms next to the call's own deadline: the agent calls in flight have their cancel events set (the
OpenAI-compatible provider abandons the request and shuts its socket), and no later stage (review,
SQL run, verifier) starts. A cancelled run raises `Cancelled` before any receipt is written; the ask
is not charged, cached or saved, and is audited as `ask.cancelled` ("cancelled by client" or
"deadline passed"). `/api/ask` resolves the roster first (profile, deployment, request) and then
checks that the models the roster uses are reachable, so a down *requested* model no longer refuses
an org whose roster does not use it.

**Monitoring.** `docker-compose.monitoring.yml` adds Prometheus (scraping `/metrics`, probing
`/ready` through a blackbox exporter), alert rules (`docker/monitoring/rules/verdict.yml`: 5xx rate,
p95 ask latency against the budget, REVIEW-rate spike against the 7-day baseline, `/ready` failing,
`/metrics` down, agent error rate per role, audit write failures, pool waits) and a Grafana
dashboard (`docker/monitoring/grafana/dashboards/verdict-overview.json`). `tests/test_monitoring.py`
fails if a rule or panel names a metric that does not exist.

**Backup and recovery.** Back up the app database (`pg_dump -Fc`, as the superuser or a `BYPASSRLS`
backup role: forced row-level security stops even the table owner from dumping) and, separately and
securely, `VERDICT_SECRET_KEY` (and old keys): without the key, stored connection settings cannot be
decrypted and connections must be re-entered. Restore: `pg_restore` into an empty database as the
owner, run `verdict-migrate`, start the API. Receipts and audit events restore as written (their
triggers prevent edits). `scripts/restore_check.sh` restores a dump into a scratch database and
checks row counts against the source, receipt hashes, that every connection decrypts with the
configured key, and `/ready`; run on 2026-12-09 against PostgreSQL 16 + pgvector (passed; see
OPERATIONS.md section 5).

**Regression gate.** Every pull request runs the DemoShop exam offline with the scripted agents and
the mutation suite (`python -m verdict.eval.regression_gate`, CI job `regression-gate`); any false
ALLOW, any security violation, or mutation detection below 100% fails it.

## 9. Testing and evaluation

Per area: `test_agents.py` (isolation, schemas), `test_agent_roster.py` (roles on different
providers, challenger independence, verifier sees rows, unsupported claims, policy refusals,
retries), `test_trust_engine.py`, `test_mutations.py`, `test_contracts.py`, `test_profiles.py`,
`test_connections.py`, `test_tenancy.py`, `test_store_postgres.py`, `test_pool_and_migrations.py`,
`test_audit_and_ops.py`, `test_observability.py`, `test_verify_and_org.py`, `test_logs.py`
(redaction; uvicorn access lines format cleanly), `test_demo_shop.py` (DemoShop data,
determinism, seeding, and trust decisions on hand-written SQL for each contract).

DemoShop (`examples/demo_shop/`, `make demo`) is the fixed demo and rehearsal database: seed 42,
as-of date 2025-12-31, five approved contracts, a data policy, planted traps, and
`smoke_questions.json` (ten questions with expected decisions) for the live smoke test.

The benchmark (`verdict/eval/benchmark.py`) reports accuracy, false ALLOW, false BLOCK, review rate,
semantic accuracy, security violations, latency and cost, and agent-level measures: challenger
detection rate, evidence-verification accuracy, shared-error rate (both agents miss), pipeline
reliability. Offline it runs with scripted agents, so the agent measures describe the scripts.
Meaningful agent numbers need a live run with the customer's profile.

The DemoShop exam (`verdict/eval/questions/demo_shop_v1.jsonl`, 105 business questions in six
categories, 32 `dev` / 73 `test`, with an answer key bound to the data's SHA-256) goes through the
**whole** pipeline, Agent 1 included, with the same flow as `/api/ask` (`verdict/eval/pipeline_eval.py`:
the demo analyst's context, stage budget, trust engine, knowledge and independence checks, receipt).
It scores rows against the key (`verifier/compare.py` plus display precision and extra columns) and
reports false ALLOW (headline), false BLOCK, accuracy, answer accuracy, review/clarify rates and
coverage with Wilson 95% intervals, per category, latency p50/p95 per agent, tokens and cost, and an
ablation without Agents 2-3 (the `mode: "deterministic"` decision from the same run). CLI:
`python -m verdict.eval.pipeline_eval --split test [--live]`; API: suite `demo_shop_v1` in
`POST /api/evaluations/run` and `POST /api/profiles/{id}/evaluate?suite=demo_shop_v1`. Prompts may be
tuned on `dev` only. Rules and the review checklist: `verdict/eval/questions/README.md`.

## 10. Requirement status

| Requirement | Status | Where |
|---|---|---|
| Three agents, independent contexts, concurrent | done | `agents/pipeline.py` |
| Per-agent model/vendor, no silent same-model default | done (configurable; recorded; enforceable) | `agents/roster.py` |
| Timeouts, retries, cancellation, structured errors | done | `pipeline._bounded`, `provider.RetryingProvider`, `structured` |
| An abandoned stream or a passed ask deadline stops every agent call (not charged, not cached, audited) | done, tested with scripted slow agents and a raw ASGI disconnect (ASGI 2.3 and 2.4) and a fake model server; live asks ran on Ollama, cancellation itself not yet triggered against a live model server | `routes/ask.py` `ask_stream`, `_stream_ask`, `pipeline._bounded`, `provider._fetch`, `tests/test_cancellation.py` |
| Agents call models without the SQL engine's system prompt, at temperature 0, with per-role token limits and JSON mode | done, tested against a local fake OpenAI-compatible server and run live on Ollama (Qwen2.5-Coder 7B; `schema` JSON mode verified for Qwen, Llama 3.1 8B and Mistral NeMo 12B) | `provider.ChatProvider`, `roster.agent_provider` |
| Ask time budget by stage, unused time flowing to later stages | done | `agents/budget.py` |
| Credits charged only for an answer (plan with SQL, not a clarification, query ran or policy-blocked); unanswered responses not cached | done (`/api/ask`, `/api/ask/stream`) | `routes/ask.py` `run_answered`, `_finalize_ask` |
| Agent outputs recorded for audit | done (hashes in receipts; full outputs in the ask record) | `trust/receipts.py`, `present.py` |
| Disagreement / missing evidence → REVIEW/BLOCK | done | `agent_checks`, `decide` |
| Customer intelligence: contracts, retrieval, profiles, adapters, versions, gate, rollback | done; tenant fine-tuning pipeline not in scope | `intelligence/profiles.py` |
| Document RAG: upload (PDF, Markdown, text), ACL per document, background ingestion with status, embedding adapter, permission-aware retrieval at question time, receipts reference the chunks, re-index script, Documents tab | done, tested offline (hashing embedder; a fake OpenAI-compatible `/embeddings` server) on SQLite and on PostgreSQL 16 with pgvector 0.8 (RLS, ACL, top-k); **no real embedding model run yet**, so retrieval quality is not measured; no OCR | `engine/documents.py`, `routes/knowledge.py`, `store/documents.py`, migration 0005, §11 |
| Training only with authorization | enforced for adapters; Verdict itself never trains | `routes/profiles.py` |
| PostgreSQL in the full flow | done, tested end to end | `connectors/postgres.py`, `routes/connections.py` |
| Snowflake, BigQuery, Databricks | adapters done, **not tested against live services** | `connectors/warehouse.py` |
| Tenant credentials, read-only, limits, dialect validation | done | `secretbox.py`, `registry.py`, `safety.read_only_problem` |
| Deterministic checks: SQL policy, permissions, formula and aggregation, required filters, dimensions, invariants, evidence consistency | done | `verdict/trust/` |
| Grain validation (join fan-out against the metric's grain) | done: `grain` check (semantic, review) on primary keys / unique constraints from SQLite and PostgreSQL; **skipped with a reason** where keys are unknown (warehouses, views, tables that declare no key) | `trust/grain.py`, `trust/keys.py`, §11 |
| Contracts and approved joins in the database's SQL dialect | done (tested: PostgreSQL `::`, BigQuery backticks) | `engine/contracts.py`, `trust/policy.py` |
| RLS, RBAC, audit log, retention, prompt-injection guards | done; audit deletes only through the purge on SQLite and PostgreSQL, purge as the table owner on PostgreSQL (tested on PostgreSQL 16) | `store/`, `rbac.py`, `audit_log.py`, migration 0003 |
| SSO / OIDC | done: code flow + PKCE, ID-token verification, sub-based linking, invites, DNS-verified domains with auto-join, "require SSO"; tested against a mock IdP; **Google and Entra not yet run live**; no SCIM or SAML | `api/sso.py`, `routes/sso.py`, migration 0004, §11 |
| Encryption at rest of the whole database | infrastructure (disk/volume encryption); credentials encrypted in-app | §5 |
| Docker, migrations, readiness, metrics, config validation | done | `docker-compose.postgres.yml`, `migrate.py`, `readiness.py` |
| Monitoring: Prometheus scrape config, alert rules, Grafana dashboard | done; started locally with `docker-compose.monitoring.yml` and shown with live metrics; no Alertmanager included; not yet on a managed service | `docker/monitoring/`, `docker-compose.monitoring.yml`, `tests/test_monitoring.py` |
| Backup and restore runbook with a tested restore | done; restore tested on PostgreSQL 16 + pgvector in Docker (2026-12-09); not yet on a managed service or a large database | `docs/OPERATIONS.md`, `scripts/restore_check.sh`, `scripts/restore_reads.py` |
| Deployment guide for managed containers (ECS + RDS + Secrets Manager + TLS at the load balancer, with Azure and GCP equivalents) | written as parameters; **not yet deployed** | `docs/DEPLOYMENT.md` |
| CI regression gate: scripted exam (0 false ALLOW, 0 security violations) and mutation suite (100% detection) on every PR | done; passes locally (105 items, 31 mutants); not yet run on GitHub Actions (no push) | `eval/regression_gate.py`, `.github/workflows/ci.yml` |
| Web UI: Ask, Trust Center, Contracts, Agents, Profiles, Connections, Audit Log, Performance, Organization | done (`frontend/tests/` unit/UI tests + `e2e_browser_check.py`) | `frontend/` |
| Evidence that independence improves accuracy | **not measured yet**; the exam's ablation reports it once run live | §9 |
| A fixed question set with an answer key, and a runner through the whole pipeline (Agent 1 included) with honest metrics | done, tested offline with scripted agents (scripted test split: 0 false ALLOW, 95.9% accuracy); **not yet run live**; questions not yet human-reviewed | `eval/questions/`, `eval/pipeline_eval.py`, `scripts/build_answer_key.py`, `results/pipeline_eval/` |
| Demo data on a fresh clone: database, approved contracts, policy, demo logins | done, tested; built on server start if missing; run with live agents (smoke and demo questions, `docs/DEMO-SCRIPT.md`) | `examples/demo_shop/`, `demo_shop.py`, `scripts/seed_demo.py` |
| Clean server logs (credential redaction without breaking uvicorn access lines) | done, tested | `api/logs.py` |
| Python SDK for `/v1/verify` (and ask, receipt, databases), sync and async | done: unit tests with mocked HTTP; quickstart and opt-in live test run against a local server in deterministic mode; `full` mode not run live; not published to PyPI | `clients/python/` |

## 11. Remaining gaps

- **Document RAG limits**: retrieval quality has not been measured with a real embedding model
  (the offline `HashingEmbedder` matches words, not meaning); the scripted DemoShop exam's agents
  do not read passages, so it cannot show a gain: with retrieval on it was unchanged (73/73 cases
  the same outcome), also with a metric handbook, an owners-only note and a prompt-injection
  document seeded into the demo org (57 of 73 receipts referenced document chunks; the
  owners-only chunk never reached the analyst). A live run is needed to measure the benefit. No OCR
  (scanned PDFs fail with a reason). Documents are org-wide, not per database. The ACL is by org
  role or user id; the UI sets roles only (user ids through the API). The in-memory index holds
  each org's vectors in each server process (fine for thousands of chunks; use pgvector beyond).
  Ingestion runs in the API process (FastAPI background task), not a job queue; a document cut
  off by a restart shows as failed after 30 minutes. pypdf parses PDFs in-process (its own
  decompression limits apply; no subprocess isolation as for data uploads). A failed search at
  question time is logged but not recorded in the receipt.

- **SSO limits**: tested against a mock IdP only; Google and Microsoft Entra are configured
  from documentation and need one live login each (Entra needs the `xms_edov` optional claim).
  No SCIM provisioning or deprovisioning: removing someone at the IdP does not turn off their
  Verdict account or end its sessions (an owner turns the member off). No SAML. No single
  logout. Requiring SSO does not end password sessions already open. A member's Verdict
  email is not updated when the IdP's email changes (the link is by `sub`). Accounts made by SSO start with 0
  credits, like members an owner adds. Domain verification is checked once (removing the TXT
  record later does not unverify the domain).
- **Live warehouse validation**: Snowflake, BigQuery and Databricks need a run against real
  read-only accounts (the connection test endpoint does this) and dialect-specific tuning of the
  trust policy's function allowlist, which today may refuse some warehouse functions (fail-closed: REVIEW/BLOCK).
- **An aggregate over no rows is not caught**: `SUM(...)` with a filter that matches nothing
  returns one NULL row, which passes `non_empty_result` and `zero_result`, so "revenue at a store
  that does not exist" is ALLOWed by the deterministic checks (DemoShop question ds-10;
  `tests/test_demo_shop.py`, xfail). A NULL-only result should go to REVIEW.
- **Composite metrics and sub-expression matching**: the semantic validator recognizes a
  contract's expression inside a larger one, so a ratio such as `SUM(x) / COUNT(DISTINCT id)` is
  also read as uses of the `SUM(x)` and `COUNT(DISTINCT id)` contracts, and their required filters
  are demanded. DemoShop writes such metrics as `AVG(...)` over a one-row-per-order table to avoid it.
- **Grain validation limits** (`verdict/trust/grain.py`): keys come from declared primary keys and
  unique constraints only. Warehouses (keys not collected; Snowflake, Databricks and BigQuery do not
  enforce them), views, and tables that declare no key (every CSV/Excel upload) are unknown, so the
  check is skipped there with the reason in the receipt, and is then not required for ALLOW. Join
  equalities are read from top-level `AND` conditions only (an `OR`-ed join condition is not proven
  many-to-one and can fail); keys are not traced through `UNION`; a metric that multiplies columns
  of two tables (`SUM(o.x * i.y)`) takes both as its anchor and does not check them against each
  other. The agents still see the grain, and the challenger is still asked to flag fan-out.
- **Row-level permissions inside customer databases** are delegated to the customer's role or RLS.
- **Agents on a live model**: run on Ollama with Qwen2.5-Coder 7B in every role (smoke and demo
  questions, 10 Dec 2026). Not yet run: the full live exam, hosted vendors (OpenAI, Groq), and a
  challenger from another model family that does not over-flag (Llama 3.1 8B and Mistral NeMo 12B
  did, `docs/DEPLOYMENT.md`). The Ask page does not yet show the API's
  `notice` ("You were not charged.") for an unanswered ask.
- **Measured benefit of agent independence**: run the benchmark and real-question evaluations with
  live, different-vendor rosters (`python -m verdict.eval.pipeline_eval --split test --live`; its
  ablation table is the measurement).
- **The DemoShop exam** has had no human review yet (`verdict/eval/questions/README.md` lists the
  judgement calls), and its live run is S8's. Correct queries the engine holds at REVIEW today, found
  by the exam: an approved expression used only in `ORDER BY` (n06, n40); an undeclared
  `COUNT(DISTINCT orders.customer_id)` matched to `active_customers` (n31, t03); `HAVING COUNT(*) > 3`
  reported as a tautology (t12). A live `/api/evaluations/run` of the whole split runs inside the HTTP
  request (no background job), and the run's receipts live in a temporary store: the CLI copies the
  worst cases' receipts next to its report, the API does not keep them.
- **Cancellation limits**: the non-streaming `/api/ask` stops on its deadline only (a plain HTTP
  client that disconnects is not detected; use `/api/ask/stream`). A SQL query already running when
  the cancel arrives runs to its own query timeout. Model writers other than the agents'
  OpenAI-compatible provider (Gemini, the legacy SQL writers) stop at their next check, not
  mid-request. If the client leaves after the trust engine decided but before the answer is saved,
  the receipt exists without an ask. On Windows the abandoned request's thread ends at its socket
  timeout (the agent itself returns at once); on Linux and macOS at once.
- **Operations limits**: Alertmanager and alert routing are not included; the ask-budget recording
  rule (180 s) must be kept equal to `VERDICT_ASK_TIMEOUT_S` by hand; rate limits and credit holds
  are per API process, so with several replicas they apply per replica (DEPLOYMENT.md, managed
  containers). There is no bulk re-encryption command for a `VERDICT_SECRET_KEY` rotation.
- **Python SDK** (`clients/python/`): installed from the repository only (not on PyPI). The server
  sends no `Retry-After` on 429 (rate limit) or on the 503 "busy" of `/v1/verify` and `/api/ask`,
  so the client falls back to short backoff (1 s, 2 s) that rarely outlasts a per-minute limit.
  `mode="full"` verification through the SDK has not been run against a live model.
- **Tenant fine-tuning pipeline** (data export with consent, training, evaluation, serving) is
  outside this codebase; profiles only reference authorized adapters.
- **From the security review, not yet done** (each bounded, none a tenant-isolation hole):
  - The audit retention floor (`audit_retention.min_days`) on SQLite is in the same file the app
    writes, so it guards against mistakes, not against someone with the file; on PostgreSQL only
    the table owner can change it.
  - A caller-supplied `X-Request-ID` is kept for correlation; it is not proof of anything.
