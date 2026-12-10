# Verdict

**The trust layer for AI-generated analytics.** An analyst asks a data question in plain English.
Three AI agents work on it with separate contexts: an analyst writes the plan and SQL, an
independent challenger reads the question on its own before comparing, and an evidence verifier
checks the final answer against the rows the database returned. A deterministic trust engine,
not the agents, then decides **ALLOW**, **REVIEW** or **BLOCK** from policy, permission, semantic,
execution, invariant and agent evidence, and stores an immutable receipt of every check.

Architecture, the requirement-by-requirement status and the honest gaps are in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Deployment: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
API: [docs/API.md](docs/API.md).

## The problem

A wrong SQL answer does not look wrong. A query that misses a join or filters on the wrong value
returns a plausible number with no error and no warning. Verdict says, for each answer, whether it
may be released, needs a person, or must be refused, and shows why.

## What exists

| Part | Where | State |
|---|---|---|
| Three agents with per-role models, vendor policy, stage time budget, retries, cancellation (an abandoned stream or a passed deadline stops every agent call; not charged); their own model calls (no system prompt, temperature 0, per-role token limits, JSON mode); credits charged only for an answer | `verdict/agents/`, `verdict/api/routes/ask.py` | Done, tested with scripted models and a fake OpenAI-compatible server, and **run live on DemoShop** (10 Dec 2026): Qwen2.5-Coder 7B on Ollama in every role, laptop CPU and a Kaggle T4 GPU; see [`docs/DEMO-SCRIPT.md`](docs/DEMO-SCRIPT.md) |
| Deterministic trust engine: SQL policy, permissions, semantic contracts, invariants, ALLOW/REVIEW/BLOCK | `verdict/trust/`, `verdict/engine/trust.py` | Done, tested, mutation suite |
| Semantic contracts: drafts, versions, four-eyes approval, import/export | `verdict/engine/contracts.py`, `/api/contracts` | Done, tested |
| Tenant intelligence profiles: agents per role, policy, retrieval, adapters; evaluated before approval; rollback | `verdict/intelligence/`, `/api/profiles` | Done, tested |
| Company documents for retrieval (PDF, Markdown, text): upload with an ACL per document, background ingestion, embeddings through any OpenAI-compatible server, permission-aware passages for the agents, chunk ids and hashes in receipts | `verdict/engine/documents.py`, `/api/knowledge/documents`, Knowledge > Documents | Done, tested offline on SQLite and PostgreSQL 16 + pgvector; **not yet run with a real embedding model**, so retrieval quality is not measured |
| Tenant data sources: PostgreSQL (tested end to end), Snowflake, BigQuery, Databricks (adapters tested against driver fakes only) | `verdict/connectors/`, `/api/connections` | See [ARCHITECTURE.md](docs/ARCHITECTURE.md#4-enterprise-data-sources) |
| Multi-tenancy: orgs, RBAC, PostgreSQL row-level security, encrypted credentials, audit log, retention | `verdict/store/`, `verdict/rbac.py` | Done, tested on SQLite and PostgreSQL 16 |
| Single sign-on (OIDC + PKCE): "Continue with Google / Microsoft", invites, DNS-verified domains with auto-join, "require SSO" | `verdict/api/sso.py`, `/api/auth/sso`, `/api/org/sso` | Done, tested against a mock IdP; **not yet run against live Google or Entra** |
| External verification API for other agents and apps | `POST /v1/verify` | Done, tested |
| Python client (`verdict-client`): `verify`, `ask`, `receipt`, `databases`; sync and async; typed models, error classes, retries on 429/503 | [`clients/python/`](clients/python/README.md) | Done, tested with mocked HTTP and against a local server in deterministic mode; not on PyPI |
| Operations: migrations, pooled connections, `/health`, `/ready`, `/metrics`, request ids, Docker | `verdict/store/migrate.py`, `verdict/api/` | Done; image smoke test runs in CI |
| Monitoring (Prometheus, alert rules, Grafana dashboard), backup and restore runbook with a restore test, managed-container deployment guide, CI regression gate | [`docs/OPERATIONS.md`](docs/OPERATIONS.md), `docker/monitoring/`, `scripts/restore_check.sh`, `verdict/eval/regression_gate.py` | Monitoring started locally with live metrics; restore tested on PostgreSQL 16 + pgvector in Docker; deployment guide not yet used on a cloud; gate passes locally, not yet run on GitHub |
| Web app: Ask, Trust Center, Contracts, Agents, Profiles, Connections, Audit Log, Performance, Organization | `frontend/` | Done |
| DemoShop: a deterministic demo database (10,000 orders) with five approved contracts, a data policy and planted traps | `examples/demo_shop/`, `verdict/demo_shop.py`, `make demo` | Done, tested (data, seeding, trust decisions on hand-written SQL); run with live agents: the 10 smoke questions (`tests/test_live_smoke.py`) and the 8 demo questions |
| Fine-tuned model: Qwen2.5-Coder-1.5B (LoRA SFT, then GRPO) | `verdict/train/` (optional extra) | Done; research results below |

## Measured results

**What the current system has been measured on.** The offline benchmark (`python -m
verdict.eval.benchmark`: 31 cases on a synthetic shop database with scripted agents) and the mutation
suite (31 injected defects across 9 operators, including a one-to-many join that overcounts a
metric) show the deterministic engine's behaviour: 100% expected decisions,
0 false ALLOW, 100% of mutants detected. With scripted agents the agent-level metrics only reflect
the scripts (challenger detection 18%, shared-error rate 69%), and every decision there was made by
the deterministic checks. **No measurement yet shows that independent agents improve accuracy**;
that needs live models on real questions (`POST /api/profiles/{id}/evaluate` or the live benchmark
mode), and is the first thing to measure in a pilot.

**The DemoShop exam** (`verdict/eval/questions/`, 105 questions with an answer key) measures the
whole pipeline, Agent 1 included: `python -m verdict.eval.pipeline_eval --split test` (scripted) or
`--live`. With scripted agents answering with the reference queries, the test split gives 0 false
ALLOW (0/73, 95% CI 0-5.0%) and 95.9% accuracy: three correct queries are held at REVIEW by the
engine (`results/pipeline_eval/2026-12-09_scripted/report.md`). That checks the harness and the
engine, not a model. **The full live exam has not been run yet** (planned on the GPU server).

**Live agents on DemoShop (10 Dec 2026).** Roster: `qwen2.5-coder:7b-instruct-q4_K_M` on Ollama in
every agent role, prompts v2, cache off. Smoke test (`VERDICT_LIVE=1 pytest
tests/test_live_smoke.py`): 10/10 asks completed, 9/10 with SQL and rows, 9/10 at the expected
decision (the tenth, "Who are our best customers?", went to REVIEW instead of a clarifying
question); the email question was blocked; only answers were charged. The 8 demo questions gave
the same decision on every run (2 runs each, the email question 6). Time per ask: 13 to 28 s on a
Kaggle T4 GPU, 9 to 30 min on an 8 GB laptop CPU. Llama 3.1 8B and Mistral NeMo 12B were tried as
a separate challenger and rejected: they flagged the normal calendar-year reading as a critical
error on most questions (`docs/DEPLOYMENT.md`, "Rosters"). This is a smoke test and a demo
rehearsal, not an accuracy measurement.

**Research history (the retired agreement engine).** Before the three-agent design, Verdict wrote
the SQL 8 times and trusted answers when attempts agreed. On BIRD dev with the project's scorer:

| Model | Correct, one greedy answer, 1,534 questions |
|---|---|
| Qwen2.5-Coder-1.5B, not trained | 24.6% |
| After SFT (SFT v2) | 43.5% |
| After GRPO v1 / v2 | 44.3% / 44.7%: no significant gain over SFT (paired test, p = 0.13 for v2) |

On 300 held-out questions, answers the agreement rule labelled Trusted were right 88 of 105 times
(84%, 95% range 76-90%), below the 85% target; no agreement threshold reached the target
([method](docs/TRUST-RUN.md), `results/trust_eval/kaggle_2026-11-30/`). That result is why
agreement voting was replaced; the old engine lives in `verdict/eval/legacy/` for these evaluations only.

## Known limits

- Independence of the agents is configurable and recorded, but its benefit is not yet measured.
- Snowflake, BigQuery and Databricks adapters have not run against the live services: run the
  connection test with real, read-only credentials before relying on one.
- Row-level filtering inside a customer's database is the customer role's job (or their RLS);
  Verdict enforces table and column permissions and read-only execution on top.
- Single sign-on is OIDC only (no SAML, no SCIM provisioning) and has been tested against a mock
  identity provider, not yet live Google or Entra. See [ARCHITECTURE.md](docs/ARCHITECTURE.md#11-remaining-gaps).
- The Python analysis sandbox is used only by the legacy engine and is risk reduction, not a
  security boundary ([SECURITY.md](SECURITY.md)).

## Repository layout

```
verdict/
  agents/        analyst, challenger, verifier; providers, roster (model per role), prompts
  trust/         deterministic checks: policy, semantics, invariants, restricted execution, receipts
  engine/        trust decision, contracts, model writers, knowledge, schema and profiling
  intelligence/  tenant profiles (agents, policy, retrieval, adapters), evaluation gate
  connectors/    SQLite, DuckDB, PostgreSQL, Snowflake, BigQuery, Databricks; tenant registry
  store/         app database (SQLite or PostgreSQL 16 + RLS), migrations, tenant scope
  api/           FastAPI: routes, trust flow, audit log, observability, readiness
  verifier/      sandboxed SQLite execution, read-only filter
  eval/          benchmark, mutation suite, trust run, DemoShop exam (questions/, pipeline_eval.py);
                 legacy/ = the retired agreement engine
  train/         SFT and GRPO (optional extra, not in the image)
clients/python/  verdict-client, the Python SDK for /v1/verify (separate package)
frontend/        React + TypeScript web app
docs/            architecture, API, deployment, trust run, load test
docker/          PostgreSQL init (roles, pgvector)
tests/           pytest suite (SQLite; PostgreSQL tests run when a server is available)
```

## Try it in 2 minutes

Requires Python 3.11 or 3.12, [uv](https://docs.astral.sh/uv/), Node.js and `make`.

```bash
git clone <this repository> verdict && cd verdict
make install        # Python and frontend dependencies
make demo           # builds data/demo_shop/demo_shop.sqlite and seeds the demo org; prints the logins
make dev            # API on :8000 (in one terminal)
make dev-web        # web app on http://localhost:5173 (in another)
```

Log in as `analyst@demoshop.example` with the password `make demo` printed (or set
`VERDICT_DEMO_PASSWORD` before running it). DemoShop is selected on the Ask screen, its five
contracts are approved on the Contracts screen, and its policy makes customer email and phone
owner-only. Pick an example question. To see an answer, a model must be configured
([docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)); the checks, contracts and policy work without one.
Then ask *"List the email addresses of our top 10 customers"*, which the analyst may not read.
What the data holds and which traps are planted: [examples/demo_shop/README.md](examples/demo_shop/README.md).

Without `make` (Windows without it installed): `uv sync --extra app --extra dev --extra duckdb
--extra postgres`, `cd frontend && npm ci`, `uv run python scripts/seed_demo.py`, then
`uv run uvicorn verdict.api.main:app --reload --port 8000` and `cd frontend && npm run dev`.

## Getting started

Requires Python 3.11 or 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
make install        # uv sync (app, dev, duckdb, postgres) + npm ci
make demo           # the DemoShop database, demo org, approved contracts and policy (idempotent)
make test           # pytest (PostgreSQL tests skip without a server; make pg-start runs one locally)
make dev            # API on :8000 (SQLite data/app.db)
make dev-web        # web app on :5173
```

Production layout (PostgreSQL 16 + pgvector, migrations as the owner, API as a DML-only role):
see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). Every setting is listed there.

## Licence

See [`LICENSE`](LICENSE).

## Important disclaimer

Verdict is decision support. It runs read-only queries and refuses writes, but its decisions are
only as good as the checks and evidence behind them. Connect it to production data only through a
read-only role, with data policies set, and keep a person in the loop for REVIEW answers.
