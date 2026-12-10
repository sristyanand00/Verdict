# Deployment plan

How Verdict runs in each of its three setups. The same code runs in all of them. Only a few settings change, and they are all environment variables.

## Settings

| Variable | What it sets | Default |
|---|---|---|
| `VERDICT_QWEN_URL` | Address of the Qwen server (vLLM or Ollama, OpenAI-compatible) | `http://127.0.0.1:11434/v1` (Ollama on this machine). Use 127.0.0.1, not localhost: on Windows, localhost first tries IPv6 and adds about 2 seconds to every call. |
| `VERDICT_QWEN_MODEL` | Model name on that server | `verdict-qwen` |
| `VERDICT_QWEN_BASE_MODEL` | The untrained Qwen shown in the Model Arena next to the trained one. `off` hides it. | `qwen2.5-coder:1.5b` |
| `VERDICT_QWEN_MAX_PARALLEL` | Max concurrent requests sent to local private Qwen models (keep 1-2 on CPU Ollama, higher for vLLM) | `1` |
| `VERDICT_CLOUD_MAX_PARALLEL` | Max concurrent requests sent to cloud OpenAI-compatible models | `8` |
| `VERDICT_REPAIR_MAX_ITERS` | Max autonomous inspect-plan-repair iterations on SQL errors, empty results, or sanity failures | `3` |
| `VERDICT_PYTHON_TIMEOUT_S` | Wall-clock timeout in seconds for the sandboxed Python analytics subprocess | `10` |
| `VERDICT_MONITOR_LOOP` | `on` runs the background scheduled-monitor checker every 60 seconds; `off` disables it | `on` |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | With a key, ChatGPT joins the Model Arena | not set; model `gpt-4o-mini` |
| `GROQ_API_KEY`, `GROQ_MODEL` | With a key, a large open model on Groq (free tier) joins the Model Arena: by default OpenAI's GPT-OSS 120B. Groq retires models; check `GET https://api.groq.com/openai/v1/models` if it stops working. | not set; model `openai/gpt-oss-120b` |
| `VERDICT_MODELS_FILE` | Optional JSON list of models. Replaces the two defaults, for example to list base, SFT and GRPO separately. | not set |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Only if Gemini is used (cloud mode or second model) | read from `.env` |
| `VERDICT_ATTEMPTS` | Arena: attempts per question for the own models (`/api/ask` runs the agents once) | `8` |
| `VERDICT_DATABASES` | Databases offered to analysts, comma-separated ids: `demo_shop` (built in; the first is the default), `olist`, and BIRD dev databases (`financial`, `formula_1`, `european_football_2`, `card_games`, `california_schools`, `codebase_community`, `debit_card_specializing`, `student_club`, `superhero`, `thrombosis_prediction`, `toxicology`) | `demo_shop,olist,financial,formula_1,european_football_2,card_games` |
| `VERDICT_DEMO_SHOP_PATH` | Location of the DemoShop SQLite file. The server builds it on start when missing (1-2 s, no network); `make demo` also seeds the demo org, contracts and policy | `data/demo_shop/demo_shop.sqlite` |
| `VERDICT_DEMO_PASSWORD` | Password of the demo logins `make demo` creates (`owner@` / `analyst@demoshop.example`) | random, printed once |
| `VERDICT_WARM_DATABASES` | `off` skips reading the database files once at start. On by default: the first query on a large file not yet in memory can otherwise take seconds and hit the 5 s query limit. | `on` |
| `VERDICT_OLIST_PATH` | Location of the Olist SQLite file | `datasets/olist/olist.sqlite` |
| `VERDICT_APP_DB` | Location of the app's own database (asks, review queue, knowledge) | `data/app.db` |
| `VERDICT_APP_DB_URL` | `postgresql://user:pass@host:5432/db` puts the app database on PostgreSQL 16 (row-level security). Empty: SQLite at `VERDICT_APP_DB`. | not set |
| `VERDICT_APP_DB_MIGRATE` | `off`: the API applies no migrations and refuses to start while one is pending (run `verdict-migrate` as the table owner first). For the DML-only runtime role. | `on` |
| `VERDICT_APP_DB_POOL_MIN`, `VERDICT_APP_DB_POOL_MAX` | PostgreSQL connections the pool keeps open / opens at most (per API process) | `1`, `10` |
| `VERDICT_APP_DB_POOL_TIMEOUT` | Seconds a request waits for a free connection; then 503 with `Retry-After` | `10` |
| `VERDICT_LOG_FORMAT` | `json`: one JSON object per line (`ts, level, logger, msg, request_id, exc`); `text` otherwise. Credentials are removed from every log line either way. | `text` |
| `VERDICT_LOG_LEVEL` | Log level | `INFO` |
| `VERDICT_METRICS` | `off` removes `/metrics` | `on` |
| `VERDICT_METRICS_TOKEN` | If set, `/metrics` needs `Authorization: Bearer <token>`. Set it, or block `/metrics` at the proxy, on a public server. | not set |
| `VERDICT_AGENT_ANALYST_MODEL`, `VERDICT_AGENT_CHALLENGER_MODEL`, `VERDICT_AGENT_VERIFIER_MODEL` | Model id (from `/api/models`) per agent role, for orgs without an active profile. A role left unset uses the model the request asked for. A SQL-only model (`qwen`) is refused for every role. See "Agent models" below for the laptop and server rosters. | not set |
| `VERDICT_AGENT_QWEN_MODEL`, `VERDICT_AGENT_LLAMA_MODEL` | Pinned Ollama tags of the agent models `qwen-coder-7b` and `llama31-8b` (Llama is offered only when set; `off` hides Qwen) | `qwen2.5-coder:7b-instruct-q4_K_M`, not set |
| `VERDICT_AGENT_QWEN_JSON_MODE`, `VERDICT_AGENT_LLAMA_JSON_MODE` | How the agents ask each model for JSON: `schema`, `object` or `none` | `schema` |
| `VERDICT_AGENT_OLLAMA_URL`, `VERDICT_AGENT_QWEN_URL`, `VERDICT_AGENT_LLAMA_URL` | Ollama address of the agent models (all, or per model), e.g. an SSH tunnel to a GPU server | `VERDICT_QWEN_URL` |
| `VERDICT_AGENT_CALL_TIMEOUT_S` | Longest wait for one agent model call (the ask's stage budget can cut it shorter) | `120` |
| `VERDICT_AGENT_PROMPTS` | Agent prompt set: `v2` or `v1` | `v2` |
| `VERDICT_AGENT_INDEPENDENCE` | `off`, `challenger` (Agent 2 on a different model from Agent 1) or `all` (three different models). When required and not met, answers go to REVIEW; the server will not start if the configured roster itself breaks it. | `off` |
| `VERDICT_AGENT_ALLOWED_VENDORS` | Comma-separated vendors agents may use (`openai`, `google`, `groq`, `anthropic`, `self-hosted`, or a model's `vendor`). Empty allows any. A run that would use another vendor is refused (409). | empty |
| `VERDICT_AGENT_ROWS_PRIVATE_ONLY` | `on`: the verifier (which sees result rows) must be a private model | `off` |
| `VERDICT_AGENT_RETRIES` | Extra tries per agent call after a transient provider failure (429, 5xx, timeout) | `1` |
| `VERDICT_PROFILE_MIN_ACCURACY` | Benchmark accuracy a tenant profile needs before it can be approved (also: 0 false ALLOW, 0 security violations) | `0.9` |
| `VERDICT_SECRET_KEY` | Fernet key that encrypts tenant connection settings. Without it, connections cannot be added. **Back it up separately**: losing it makes stored connections unreadable. Generate: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` | not set |
| `VERDICT_SECRET_KEYS_OLD` | Comma-separated earlier keys, still accepted for decryption during rotation | empty |
| `VERDICT_CONNECTION_QUERY_TIMEOUT_S` | Per-query limit on tenant connections (warehouses) | `30` |
| `VERDICT_ALLOW_PLAINTEXT_DB` | `on` allows a remote PostgreSQL connection without TLS (same private network only) | `off` |
| `VERDICT_AUDIT_RETENTION_DAYS` | Audit events older than this are deleted by the background sweep (`VERDICT_MONITOR_LOOP=on`); `0` keeps them. A value below the database's floor (`audit_retention.min_days`, default 30) is refused and logged, and nothing is deleted; on PostgreSQL only the owner of the tables can lower the floor (`UPDATE audit_retention SET min_days = 7;` as `verdict_app`) | `365` |
| `VERDICT_POSTGRES_DSN` | Optional PostgreSQL DSN, offered as database `postgres` on `/api/sql/run` to the provider (admin) only. Use a role that can only read: `CREATE ROLE verdict_ro LOGIN PASSWORD '...'; GRANT CONNECT ON DATABASE analytics TO verdict_ro; GRANT USAGE ON SCHEMA public TO verdict_ro; GRANT SELECT ON ALL TABLES IN SCHEMA public TO verdict_ro;` (no superuser, no `pg_read_server_files`). The role is the real control; the query filter is a second wall. | not set |
| `VERDICT_FRONTEND_DIST` | Optional path to built frontend static files (`dist`) | `frontend/dist` |
| `VERDICT_CORS_ORIGINS` | Website addresses allowed to call the API, comma-separated, each exactly `http(s)://host[:port]`. `*` or a malformed entry stops the server at start. Same-origin use (the API serving the website) needs none. | `http://localhost:5173,http://127.0.0.1:5173` |
| `VERDICT_DATA_ROOT`, `VERDICT_RESULTS_ROOT`, `VERDICT_UPLOADS_ROOT` | Where BIRD, results files and uploads live | `datasets/`, `results/`, `uploads/` |
| `VERDICT_ADMIN_EMAIL`, `VERDICT_ADMIN_PASSWORD` | The provider (admin) account. Made on server start if no account has that email. Without both, no admin is made; there is no default password. Changing the password here later does not change an existing account. | not set |
| `VERDICT_SIGNUP_CREDITS` | Starting credits for a new account. Set 0 to hand out every credit yourself. | `20` |
| `VERDICT_PRICE_ASK` | Credits for one question (flat, however many attempts) | `1` |
| `VERDICT_CACHE` | `off` answers every question fresh. When on, a repeated question on the same database is answered from the cache until that database's knowledge changes. | `on` |
| `VERDICT_UPLOADS` | `off` turns file uploads off (do this on a public server) | `on` |
| `VERDICT_UPLOAD_TTL_HOURS` | Delete uploaded databases older than this many hours, with the questions, answers, review items and knowledge made from them; `0` keeps them | `168` (one week) |
| `VERDICT_UPLOAD_MAX_FILES`, `VERDICT_UPLOAD_MAX_TOTAL_MB` | Per-user upload quota (429 after that). The provider has none. | `20`, `500` |
| `VERDICT_INGEST_MEMORY_MB` | Memory limit of the process that parses an upload (Linux only; `0` for none). The process is also stopped after 120 s. | `2048` |
| `VERDICT_ASK_TIMEOUT_S` | Stop a question after this many seconds (504, not charged) | `180` |
| `VERDICT_ASK_RATE` | Questions per user per minute (429 after that) | `10` |
| `VERDICT_MAX_CONCURRENT_ASKS` | Fresh questions running at the same time; the rest wait. Keep it low on a CPU-only machine. | `2` |
| `VERDICT_QUEUE_WAIT_S` | How long a question waits for a free slot before 503 "busy" | `60` |
| `VERDICT_ARENA_OUTSIDE` | `off` stops the Model Arena from calling outside models (Gemini, ChatGPT, Groq). Only the provider can run the Arena. | `on` |
| `VERDICT_ARENA_OUTSIDE_ATTEMPTS` | Attempts asked of an outside model in the Arena (8 gives a full verdict; 1 saves quota) | `8` |
| `VERDICT_AUTH_RATE` | Login and signup tries per minute from one address | `10` |
| `VERDICT_TRUST_PROXY` | Set to `1` behind Cloudflare Tunnel, so the rate limit sees each visitor's address (`CF-Connecting-IP`) instead of the tunnel's. Leave unset when the server is reached directly. | not set |

Put these in a `.env` file or the shell, never in code or in git. For example, on the laptop (PowerShell):

```
$env:VERDICT_ADMIN_EMAIL = "you@example.com"
$env:VERDICT_ADMIN_PASSWORD = "<a long password>"
uvicorn verdict.api.main:app --port 8000
```

Run the server as one process (no `--workers`): the login rate limit and the credit hold for running asks live in that process.

Example `VERDICT_MODELS_FILE`, with vLLM serving three versions of Qwen:

```json
[
  {"id": "qwen-grpo", "label": "Qwen 1.5B SFT+GRPO", "kind": "openai", "private": true,
   "base_url": "http://gpu-pc:8000/v1", "model": "qwen-grpo"},
  {"id": "qwen-sft", "label": "Qwen 1.5B SFT", "kind": "openai", "private": true,
   "base_url": "http://gpu-pc:8000/v1", "model": "qwen-sft"},
  {"id": "gemini", "label": "Gemini (cloud)", "kind": "gemini", "private": false}
]
```

## Agent models (open-weight, Ollama; no API keys)

Every agent role runs on an open-weight model behind Ollama's OpenAI-compatible endpoint
(`/v1/chat/completions`). There is no vendor code: a model is an id, a pinned tag, a JSON mode
and an address (`verdict/api/state.py`, `agent_models`). The rosters are chosen by environment
variables only (`.env.example`, "Agent models").

| Model id | Ollama tag (pinned quantization) | Digest | RAM (loaded, 4k context) | Licence |
|---|---|---|---|---|
| `qwen-coder-7b` | `qwen2.5-coder:7b-instruct-q4_K_M` (same blob as `qwen2.5-coder:7b`) | `dae161e27b0e` | 5.1 GB | Apache 2.0 |
| `llama31-8b` | `llama3.1:8b-instruct-q4_K_M` (set `VERDICT_AGENT_LLAMA_MODEL` to offer it) | `46e0c10c039e` | 7.0 GB (8k context, GPU) | Llama 3.1 Community Licence |
| `mistral-nemo-12b` | `mistral-nemo:12b-instruct-2407-q4_K_M` (set `VERDICT_AGENT_MISTRAL_MODEL` to offer it) | `daf673741712` | 10 GB (8k context, GPU) | Apache 2.0 |
| `qwen` (verdict-qwen 1.5B, fine-tuned) | `verdict-qwen` | `6225e8b19087` | 1.6 GB | Apache 2.0 (base model) |

`qwen` is the old engine's SQL-only model (`sql_only`): it writes a SQL block and cannot fill in
the agents' JSON forms, so the roster refuses it for every role (409 "Agent configuration
refused"), whether it is configured or requested. It stays available for the Model Arena and
the research code.

### Rosters

Three challengers were tried live on DemoShop on 10 Dec 2026 (Kaggle T4 GPU, prompts v2, the
10 smoke questions plus the demo questions, each at least twice). Only one gave reliable
decisions, so **both rosters use `qwen-coder-7b` for every role**:

| Challenger tried | Expected decisions | What went wrong |
|---|---|---|
| `qwen-coder-7b` (same model as the analyst) | 9 of 10 smoke questions, every demo question the same twice | "Who are our best customers?" goes to REVIEW (not wrong, not the expected clarification) |
| `llama31-8b` (Llama 3.1 8B) | 0 of 6 expected ALLOWs, two runs | calls the plain reading "2025 = calendar year by order date" a critical unsupported assumption on every dated question, even when told it is not; the verifier then repeats it |
| `mistral-nemo-12b` (Mistral NeMo 12B) | 4 of 6 ALLOWs on one run, 1 of 6 on the next | the same date objection, unstable between runs; it did catch one real error (the analyst read "last quarter" as Q4 2023) |

| | Analyst | Challenger | Verifier | Independence |
|---|---|---|---|---|
| **Laptop** (CPU, 8 GB RAM) | `qwen-coder-7b` | `qwen-coder-7b` | `qwen-coder-7b` | `off` |
| **Server** (Vultr GPU, S13) | `qwen-coder-7b` | `qwen-coder-7b` | `qwen-coder-7b` | `off` |

Independence `off` is honest, not hidden: every receipt records that the challenger is the same
model as the analyst, so the challenger is a second reading with its own prompt and no view of
the analyst's plan, not a second opinion from another model. The deterministic checks (policy,
contracts, the grain check) are what catch the demo's traps; they do not depend on the model.
To try another challenger later, offer it and switch one variable:

```
VERDICT_AGENT_LLAMA_MODEL=llama3.1:8b-instruct-q4_K_M          # offers model id llama31-8b
VERDICT_AGENT_MISTRAL_MODEL=mistral-nemo:12b-instruct-2407-q4_K_M  # offers mistral-nemo-12b
VERDICT_AGENT_CHALLENGER_MODEL=llama31-8b                       # or mistral-nemo-12b
VERDICT_AGENT_INDEPENDENCE=challenger
```

and rerun `VERDICT_LIVE=1 uv run pytest tests/test_live_smoke.py -s` before trusting it.

Both rosters keep result rows on the machine: every model is self-hosted, so set
`VERDICT_AGENT_ALLOWED_VENDORS=self-hosted` and `VERDICT_AGENT_ROWS_PRIVATE_ONLY=on`.

Laptop:

```
ollama pull qwen2.5-coder:7b-instruct-q4_K_M
# Ollama app settings: OLLAMA_MAX_LOADED_MODELS=1
VERDICT_AGENT_ANALYST_MODEL=qwen-coder-7b
VERDICT_AGENT_CHALLENGER_MODEL=qwen-coder-7b
VERDICT_AGENT_VERIFIER_MODEL=qwen-coder-7b
VERDICT_ASK_TIMEOUT_S=2400
VERDICT_AGENT_CALL_TIMEOUT_S=1200
VERDICT_QUEUE_WAIT_S=2400
VERDICT_MAX_CONCURRENT_ASKS=1
```

Server (GPU):

```
ollama pull qwen2.5-coder:7b-instruct-q4_K_M
# Ollama: OLLAMA_NUM_PARALLEL=2 (analyst and challenger view run at the same time), OLLAMA_KEEP_ALIVE=-1
VERDICT_AGENT_ANALYST_MODEL=qwen-coder-7b
VERDICT_AGENT_CHALLENGER_MODEL=qwen-coder-7b
VERDICT_AGENT_VERIFIER_MODEL=qwen-coder-7b
VERDICT_AGENT_MAX_PARALLEL=2
VERDICT_ASK_TIMEOUT_S=300
VERDICT_AGENT_CALL_TIMEOUT_S=180
VERDICT_AGENT_OLLAMA_URL=http://ollama:11434/v1      # the compose service
```

To use a remote GPU from the laptop before the server app is deployed, tunnel to its Ollama
(never expose port 11434 publicly) and point the agent models at the tunnel:

```
ssh -N -L 11435:127.0.0.1:11434 root@<server-ip>
VERDICT_AGENT_OLLAMA_URL=http://127.0.0.1:11435/v1
```

`VERDICT_AGENT_QWEN_URL`, `VERDICT_AGENT_LLAMA_URL` and `VERDICT_AGENT_MISTRAL_URL` override the
address per model.

**Kaggle (free GPU, for testing only).** `scripts/kaggle/verdict_ollama_gpu.ipynb` runs Ollama on
a Kaggle T4 and opens a Cloudflare quick tunnel; `scripts/kaggle/kaggle.env.example` has the
laptop settings. The tunnel URL has no password and changes every session, and Kaggle sessions
end after 12 hours or when idle: use it to measure and rehearse, not on stage.

### JSON mode (verified, not assumed)

Checked on Ollama with a small fixed form (object and schema), and on the agents' real forms
through the smoke test.

| Model | `schema` | `object` | Setting |
|---|---|---|---|
| `qwen-coder-7b` | valid (laptop CPU and Kaggle T4; real analyst and challenger forms) | valid | `schema` |
| `llama31-8b` | valid (Kaggle T4; real challenger forms in the smoke test) | valid | `schema` |
| `mistral-nemo-12b` | valid (Kaggle T4; real challenger forms in the smoke test) | valid | `schema` |

`schema` cost nothing measurable: on the laptop the challenger form took 147 s with `schema`
and 217 s with `object` (same prompt, cold). Every reply is still validated strictly by code
(`verdict/agents/provider.py`, `structured`); JSON mode only makes a valid reply more likely.

### Prompts

The agents' prompts are `v2` (`verdict/agents/prompts.py`): one short worked example per prompt,
about an invented car rental company (not the customer's database), fenced by
`=== EXAMPLE START ... ===` / `=== EXAMPLE END ===`, and a compact data block. v2 also adds
rules found on live runs: query exactly the columns asked for (never swap names in for email
addresses), group only when a breakdown is asked for, and (challenger) a plain calendar period
read by the metric's date column is not a finding. `VERDICT_AGENT_PROMPTS=v1` brings back the
first version, to reproduce old receipts. Changing the version invalidates cached answers and
profile evaluations (they record the versions).

### Hardware and latency

Measured 10 Dec 2026, roster `qwen-coder-7b` for every role, DemoShop, cache off, one ask at a
time. Raw results: `results/live_smoke/`.

| Machine | One agent call | One ask (4 calls; clarify and block stop after 3) |
|---|---|---|
| Laptop: 4-core CPU, 8 GB RAM, Ollama on CPU, 4k context | 2 min 40 s to 17 min 20 s, median about 5 min 20 s (26 calls) | 9 to 30 min (6 asks) |
| Kaggle T4 GPU (16 GB), 8k context, reached over a Cloudflare tunnel | analyst 7 to 11 s, challenger view 8 to 9 s, challenger review 3 to 5 s, verifier 3 to 10 s | 13 to 28 s (66 asks) |

On the laptop, prompt reading ran at about 17 tokens/s and writing at about 4.6 tokens/s (warm).
The prompts are 1,600 to 2,300 tokens, so reading the prompt is most of each call. With 8 GB
RAM the 7B model leaves under 1 GB free: anything else heavy (Docker/WSL, a browser with many
tabs, a test run) makes Windows swap and calls slow down 10 to 20 times. Ollama on CPU serves
one request at a time, so the analyst and the challenger view queue behind each other.

Memory per model (Ollama `ps`): `qwen-coder-7b` 5.1 GB at 4k context (CPU), 5.6 GB at 8k (GPU);
`llama31-8b` 7.0 GB at 8k; `mistral-nemo-12b` 10 GB at 8k. Two loaded at once need the sum.

Recommended settings: GPU `VERDICT_ASK_TIMEOUT_S=300`, `VERDICT_AGENT_CALL_TIMEOUT_S=180`;
laptop CPU `2400` and `1200`. Keep the stage shares at 0.55 / 0.20 / 0.25: on the GPU stage 1
(analyst and challenger view in parallel) takes about half of each ask, the review and the
verifier about a quarter each, and no stage came close to its share.

### Licences (open-weight models)

- **Qwen2.5-Coder 7B** (the model in use): Apache 2.0. Commercial use allowed; keep the licence
  and notice. (Not every Qwen2.5 size is Apache: the 3B and 72B use other Qwen licences. Check
  before swapping sizes.)
- **Llama 3.1 8B** (tested, not in use): Llama 3.1 Community Licence. If it is ever used, show
  "Built with Llama" prominently in the product or its documentation, include the licence with
  any distribution, follow the Acceptable Use Policy, give any model built from Llama output a
  name starting with "Llama", and note that services with more than 700 million monthly users
  need a separate licence from Meta. With the current roster nothing needs "Built with Llama".
- **Mistral NeMo 12B** (tested, not in use): Apache 2.0.

## Install (once per machine)

```
python -m venv .venv
.venv\Scripts\activate          (Windows)   or   source .venv/bin/activate
pip install -e ".[app,dev]"
```

## Docker

Verdict ships with a multi-stage `Dockerfile` (building `frontend/dist` with Node 22 and running FastAPI on Python 3.11 as a non-root user) and `docker-compose.yml`:

```bash
cp .env.example .env
docker compose up --build
```

- Persistent volumes mount `./data:/app/data`, `./uploads:/app/uploads`, and `./results:/app/results`.
- `extra_hosts` maps `host.docker.internal` so a containerized backend can reach Ollama running on the host (`VERDICT_QWEN_URL=http://host.docker.internal:11434/v1`).
- To run Ollama inside Docker alongside Verdict: `docker compose --profile ollama up --build`.
- To include optional DuckDB and PostgreSQL drivers in the image: `docker build --build-arg EXTRAS="app,duckdb,postgres" -t verdict:v1.0.0 .`.

### PostgreSQL app database (production layout)

```bash
VERDICT_DB_PASSWORD=... VERDICT_RUNTIME_PASSWORD=... POSTGRES_PASSWORD=... \
  docker compose -f docker-compose.yml -f docker-compose.postgres.yml up --build -d --wait verdict
```

- `postgres` is `pgvector/pgvector:pg16`. On a new data volume, `docker/postgres/init-app-role.sh` creates `verdict_app` (owns the tables), `verdict_runtime` (row read/write only) and the `vector` extension. Neither role is a superuser or has BYPASSRLS; the API refuses such roles.
- `migrate` runs once: `verdict-migrate --grant-runtime verdict_runtime` as `verdict_app`.
- `verdict` starts after it, as `verdict_runtime` with `VERDICT_APP_DB_MIGRATE=off`: it cannot alter the schema, and it refuses to start if a migration is pending.
- A volume made before `verdict_runtime` existed: create the role once as the superuser (`CREATE ROLE verdict_runtime LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '...'`), then the stack starts as above.

### Migrations

- `verdict-migrate` (or `python -m verdict.store.migrate`, `make migrate`) applies pending migrations to `$VERDICT_APP_DB_URL` and records them in `schema_migrations`; `--status` lists pending ones (exit 3 if any); `--grant-runtime ROLE` then gives ROLE row read/write rights only, also on tables later migrations create. It cannot change or delete audit events (only insert), cannot change `audit_retention`, and may call `audit_purge()`, the retention purge that runs as the table owner (migration 0003; a runtime role granted before 0003 keeps the right to call it).
- PostgreSQL migrations are `verdict/store/migrations/postgres/NNNN_name.sql`; SQLite steps are listed in `verdict/store/migrate.py` with the same versions. Never edit an applied migration (its checksum is checked): add the next one.
- Each migration runs in one transaction; concurrent migrators wait on an advisory lock.

### Operations

- `GET /health`: no login; 200, or 503 when the app database is down. For load balancers.
- `GET /ready`: no login; 200 only when the app database answers, no migration is pending, a model is configured, and stored connection settings can be decrypted (`VERDICT_SECRET_KEY` set when connections exist); 503 otherwise, with one boolean per check. Point orchestrator readiness probes here and liveness probes at `/health`.
- `GET /metrics`: Prometheus text. HTTP requests by method, route template and status class; request-duration histogram (up to 300 s); trust decisions (ALLOW/REVIEW/BLOCK); agent calls by outcome (ok/error/timeout/cancelled) and time per agent; asks cancelled by reason (client gone, deadline passed); customer-database queries and time per engine; audit-write failures; PostgreSQL pool gauges. No user, org, question or SQL in any label. Protect it with `VERDICT_METRICS_TOKEN` or at the proxy. Prometheus, alert rules and a Grafana dashboard: `docker-compose.monitoring.yml`, runbook in [OPERATIONS.md](OPERATIONS.md#6-monitoring).
- Startup validation: a server configured from the environment refuses to start when an agent model setting names an unknown model or the configured roster breaks its own independence or privacy policy.
- Backup, restore and the restore test: [OPERATIONS.md](OPERATIONS.md). Shared versus dedicated deployments: [ARCHITECTURE.md](ARCHITECTURE.md#7-deployment-models).

### Tenant connections

- Add with `POST /api/connections` (owner): `{"name", "engine": "postgres|snowflake|bigquery|databricks", "settings": {...}}`. Install the engine's driver extra in the image: `docker build --build-arg EXTRAS="app,postgres,snowflake" .` (`bigquery`, `databricks` likewise).
- Settings per engine: postgres `{dsn}` (TLS required for remote hosts); snowflake `{account, user, password | private_key_pem, warehouse, database, schema, role?}`; bigquery `{project, dataset, service_account_json, location?, maximum_bytes_billed?}`; databricks `{server_hostname, http_path, access_token, catalog, schema}`.
- Give each a database role or service account that can only read the tables Verdict should see; then `POST /api/connections/{id}/test` and set the data policy (`PUT /api/databases/{id}/policy`) before analysts use it.
- Every response carries `X-Request-ID` (a valid one sent by the caller is kept) and `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`. JSON logs include the request id.

## Managed containers (first customer)

The production shape for a customer's own cloud account: the Verdict image on a managed container
service, PostgreSQL 16 with pgvector as a managed database, secrets in the platform's secrets
manager, TLS at the load balancer. Below with AWS names (ECS on Fargate, RDS, Secrets Manager,
ALB); the same parameters map to Azure (Container Apps, Database for PostgreSQL Flexible Server,
Key Vault, Application Gateway) and Google Cloud (Cloud Run, Cloud SQL, Secret Manager, HTTPS
load balancer). This is a parameter list, not an infrastructure-as-code module. **Not yet deployed
on any of them**: the compose stack (`docker-compose.postgres.yml`) is the tested equivalent.

```
users --HTTPS--> load balancer (TLS, ACM certificate) --HTTP:8000--> Verdict tasks (private subnets)
                                                                      |-- PostgreSQL 16 + pgvector (private, TLS)
                                                                      |-- model servers / model APIs
                                                                      '-- customer warehouses (read-only roles)
```

**Image.** Build once per release and push to the registry (ECR): `docker build --build-arg
EXTRAS="app,postgres" -t <registry>/verdict:<version> .` (add `snowflake`, `bigquery`, `databricks`
for those connections). Deploy by version tag, never `latest`.

**Database (RDS for PostgreSQL 16).**

| Parameter | Value |
|---|---|
| Engine | PostgreSQL 16, Multi-AZ for production; storage encryption on (KMS) |
| Extension | `CREATE EXTENSION vector;` once, as the master user, in database `verdict` (pgvector is available on RDS, Cloud SQL and Azure Flexible Server) |
| Roles | as the master user: `verdict_app` (owns the tables, runs migrations), `verdict_runtime` (rows only), both `NOSUPERUSER NOBYPASSRLS` (the statements in `docker/postgres/init-app-role.sh`); `verdict_backup` if the platform allows `BYPASSRLS` ([OPERATIONS.md](OPERATIONS.md#2-taking-the-backup)) |
| TLS | require it (`rds.force_ssl=1`); the URL gets `?sslmode=verify-full` with the platform's CA bundle in the image, or `require` at least |
| Network | private subnets only; security group allows 5432 from the Verdict tasks' security group only |
| Backups | automated snapshots with point-in-time recovery (7-35 days) **and** the nightly `pg_dump -Fc` of [OPERATIONS.md](OPERATIONS.md) to a separate, versioned bucket |
| Size | start at 2 vCPU / 8 GB (db.m7g.large or equivalent); `max_connections` above tasks x `VERDICT_APP_DB_POOL_MAX` + 10 |

**Secrets (Secrets Manager), injected as environment variables by the task definition:**
`VERDICT_APP_DB_URL` (as `verdict_runtime`), `VERDICT_SECRET_KEY` and `VERDICT_SECRET_KEYS_OLD`,
`VERDICT_ADMIN_PASSWORD`, `VERDICT_METRICS_TOKEN`, model API keys, `VERDICT_SSO_<ID>_CLIENT_SECRET`.
`VERDICT_SECRET_KEY` is also kept, with every earlier key, where the database backups are **not**.
The migration task gets the `verdict_app` URL instead; the API task never sees it.

**Migrations: a one-off task per release**, before the service update, with the same image:
command `["verdict-migrate", "--grant-runtime", "verdict_runtime"]` and `VERDICT_APP_DB_URL` as
`verdict_app`. The service then starts with `VERDICT_APP_DB_MIGRATE=off` and refuses to start if a
migration is pending (so a forgotten migration fails the deployment instead of running half-way).

**API service (ECS service on Fargate).**

| Parameter | Value |
|---|---|
| Tasks | 2 or more, across availability zones; 1 vCPU / 2 GB each to start |
| Port | container 8000 (the image's `uvicorn` command) |
| Health checks | load balancer target group: `GET /ready` (200 only when the database answers, no migration is pending, a model is configured and connection secrets are readable); container health check: `/health` (already in the image) |
| Deregistration delay | at least `VERDICT_ASK_TIMEOUT_S` (180 s), so a deployment does not cut asks off mid-answer |
| Load balancer idle timeout | above `VERDICT_ASK_TIMEOUT_S` (e.g. 240 s): `/api/ask/stream` keeps one connection open per ask |
| Environment | `VERDICT_APP_DB_MIGRATE=off`, `VERDICT_LOG_FORMAT=json`, `VERDICT_UPLOADS=off` unless uploads are wanted (then a shared file system (EFS) at `/app/uploads`), `VERDICT_CORS_ORIGINS` only if the website is served from another origin, `VERDICT_SSO_REDIRECT_BASE=https://<public host>`, the agent roster and policy settings above |
| Logs | stdout to the platform's log service (CloudWatch); JSON lines carry `request_id` |
| Scaling | on CPU or on request count per target; the app database pool is per task |

With more than one task: the per-user ask and login rate limits and the credit hold taken while an
ask runs are kept in each task's memory, so they apply per task (the charge itself is checked in
the database and never takes a balance below 0; a user who sends asks to two tasks at once on a
balance for one gets a 402 on the second when it finishes). Put a per-client rate limit at the load
balancer or WAF as well. The answer cache, sessions and everything else are in PostgreSQL.

**TLS and the edge.** Terminate TLS at the load balancer with a managed certificate; redirect HTTP to
HTTPS; only the load balancer is public. Block `/metrics` at the load balancer (a listener rule
returning 404) and scrape it from inside the network with `VERDICT_METRICS_TOKEN`. The
OIDC redirect URI is `https://<public host>/api/auth/sso/<id>/callback`.

**Monitoring.** Use the platform's managed Prometheus and Grafana (or the self-hosted stack of
`docker-compose.monitoring.yml`) with `docker/monitoring/rules/verdict.yml` and the dashboard JSON;
probe `/ready` from outside the load balancer; route `page` alerts to on-call. Runbook:
[OPERATIONS.md](OPERATIONS.md#6-monitoring).

**Before the first customer logs in:** run `scripts/restore_check.sh` against a dump of the new
database (restore tested, key correct); `GET /ready` through the public URL; one SSO login; one
ask per model role; the alert rules loaded and one test alert delivered.

## Single sign-on

Verdict signs people in with OpenID Connect (authorization code flow with PKCE) next to passwords
and API keys. Code: `verdict/api/sso.py`, `verdict/api/routes/sso.py`; tests: `tests/test_sso.py`
(a mock IdP with a local signing key). Neither Google nor Entra has been run live yet: try one
login on a test account before announcing it.

**Settings** (environment only; `.env.example` lists them):

| Setting | What |
|---|---|
| `VERDICT_SSO_PROVIDERS` | provider ids to enable, comma-separated (`google,entra`); any lowercase id works |
| `VERDICT_SSO_REDIRECT_BASE` | the public URL of Verdict (`https://verdict.example.com`). The only place the IdP sends people back to; SSO is off without it |
| `VERDICT_SSO_<ID>_ISSUER` | the issuer URL; endpoints and keys come from `<issuer>/.well-known/openid-configuration` |
| `VERDICT_SSO_<ID>_CLIENT_ID`, `VERDICT_SSO_<ID>_CLIENT_SECRET` | the client registered with the IdP. The secret is read from the environment and never stored in the database or logged |
| `VERDICT_SSO_<ID>_EMAIL_VERIFIED_CLAIM` | the claim that must be `true` (default `email_verified`) |
| `VERDICT_SSO_<ID>_LABEL` | the button text (default Google / Microsoft / Okta for those ids) |

A listed provider with a missing setting, an `http://` issuer, or an `http://` redirect base
(other than localhost) stops the server from starting.

**Register this redirect URI with the IdP:** `<VERDICT_SSO_REDIRECT_BASE>/api/auth/sso/<id>/callback`,
for example `https://verdict.example.com/api/auth/sso/google/callback`. Behind Cloudflare Tunnel or
another proxy the base is the public https URL; the API must receive `/api/auth/sso/...`
unchanged and the browser must keep the `verdict_sso` cookie (HttpOnly, SameSite=Lax, Secure on
https, path `/api/auth/sso`, 10 minutes).

**Google (worked example).** Google Cloud console > APIs & Services > Credentials > Create OAuth
client ID > Web application. Authorised redirect URI: the callback above. Then:

```bash
VERDICT_SSO_PROVIDERS=google
VERDICT_SSO_REDIRECT_BASE=https://verdict.example.com
VERDICT_SSO_GOOGLE_ISSUER=https://accounts.google.com
VERDICT_SSO_GOOGLE_CLIENT_ID=1234-abc.apps.googleusercontent.com
VERDICT_SSO_GOOGLE_CLIENT_SECRET=...
```

Google sends `email_verified`; Verdict also accepts its documented `iss` spelling
`accounts.google.com` (for this issuer only).

**Microsoft Entra ID (worked example).** Entra admin center > App registrations > New registration,
"Accounts in this organizational directory only", redirect URI (Web): the callback above. Under
Certificates & secrets add a client secret. Under Token configuration > Add optional claim > ID,
add `email` and `xms_edov` (email domain owner verified): Entra does not send `email_verified`,
and without a verified-email claim every login is refused. Then:

```bash
VERDICT_SSO_PROVIDERS=entra
VERDICT_SSO_REDIRECT_BASE=https://verdict.example.com
VERDICT_SSO_ENTRA_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
VERDICT_SSO_ENTRA_CLIENT_ID=<application (client) id>
VERDICT_SSO_ENTRA_CLIENT_SECRET=...
VERDICT_SSO_ENTRA_EMAIL_VERIFIED_CLAIM=xms_edov
```

Use the tenant-specific issuer: the multi-tenant `common` endpoint's issuer does not match the
tokens, so it is refused.

**Who gets in** (an org owner sets this under Organization > Members > Single sign-on):

1. Someone whose IdP identity (provider + `sub`) is linked signs in to that account, whatever
   email the IdP now sends.
2. Otherwise an account with the same verified email is linked on first SSO login (not the
   provider's own admin account, and not an account already linked to another `sub` at that IdP).
3. Otherwise an open invite for the email (`POST /api/org/invites`, 7 days) creates the account
   in the inviting org with the invited role.
4. Otherwise, if an org has **verified** the email's domain and turned auto-join on, the account
   is created there as `viewer` (default) or `analyst`; never `owner` or `approver`. Verifying a
   domain means publishing a DNS TXT record `_verdict-challenge.<domain>` =
   `verdict-domain-verification=<value shown>`; a domain is verified for one org only.
5. Anyone else is refused ("ask your organization's owner to invite you"), never placed in a
   default org.

**Require SSO.** An owner can require SSO for the org: members can then no longer log in with a
password. Owners keep their password as a break-glass login unless the owner turns that off too
(allowed only after that owner has signed in with SSO once). The provider's admin account always
keeps its password. Existing sessions are not ended when SSO becomes required.

**Audit and logs.** `sso.login`, `sso.link`, `sso.join`, `sso.refused` (with a reason),
`sso.password.refused`, `sso.settings`, `sso.domain.*`, `sso.invite.*` are audit events with ids,
the provider and a reason only. The callback's `code` and `state` are removed from log lines; the
session hand-off code travels in the URL fragment, which never reaches a server.

## 1. While building

- **Backend** runs on the laptop: `uvicorn verdict.api.main:app --reload --port 8000`
- **Frontend** runs on the laptop: `cd frontend` then `npm run dev`. Vite passes `/api` calls to port 8000.
- **Model**:
  - Qwen on a college GPU PC with vLLM. vLLM needs Linux, so on a Windows PC it runs inside WSL2.
  - Point the backend at it with `VERDICT_QWEN_URL=http://<gpu-pc>:8000/v1`.
  - If the college network blocks the port, use an SSH tunnel: `ssh -L 8001:localhost:8000 <user>@<gpu-pc>`, then use `http://localhost:8001/v1`.
- If the GPU is busy with training, the backend still works with Gemini, or with the tests (which need no model).
- Check: `curl http://localhost:8000/api/health` shows `"qwen": true` under `models`.

## 2. Demo day: everything on the laptop, wifi off

The college computer is not needed on demo day. It is only needed before that, for training and the full evaluation.

1. **Model**:
   - The training step merges the LoRA weights, converts the model to a GGUF file (8-bit q8_0, about 1.6 GB; the training runbook is in git history) and writes an Ollama `Modelfile`.
   - On the laptop: `ollama create verdict-qwen -f Modelfile`, then `ollama serve`.
   - The default `VERDICT_QWEN_URL` already points at Ollama.
2. **One server for everything**:
   - Build the website once with `cd frontend` then `npm run build`.
   - The backend serves `frontend/dist` itself, so the whole product is one process at `http://localhost:8000`.
3. **Start**: `uvicorn verdict.api.main:app --port 8000`, then open `http://localhost:8000`.
4. **Proof pages**: `results/results.json` and `results/arena.json` come from the evaluation step. They are plain files, so they work offline.
5. **Speed**:
   - Measure how long one ask takes on the laptop (the analyst and challenger run side by side, then the verifier).
   - Arena runs several attempts per own model; if Arena is too slow, set `VERDICT_ATTEMPTS=4`.
6. **Demo cache**:
   - The scripted demo questions are answered ahead of time and saved, so a slow or unlucky run cannot break the demo on stage.
   - Build it with `scripts/warm_cache.py` once the demo question list exists.
7. **Rehearsal checklist**:
   - Reboot, turn the wifi off, start Ollama and the backend.
   - Run the full demo 10 times in a row.
   - Check `/api/health`: `qwen` is reachable and `olist` is available.
   - Check the database file hashes are unchanged after the runs.
   - Record the backup video.
8. **Backups**:
   - If the laptop is too slow: the GPU PC over a cable or local network (set `VERDICT_QWEN_URL`).
   - If anything else fails: the recorded video.

## 3. Public link on a cloud server (done 26 Nov, tested)

Live at `https://139-84-142-13.sslip.io`. One server runs everything: Caddy (HTTPS) in front of the
backend, which also serves the website; Ollama with the trained and the base Qwen; the databases.
No GPU: an ask with 8 attempts took 13 to 25 seconds.

**Server**: Vultr Cloud Compute, Shared CPU, plan `vhp-4c-8gb` (4 vCPU, 8 GB RAM, 180 GB NVMe,
$48 a month), Bangalore, Ubuntu 24.04 LTS, login by SSH key only. Automatic backups off.
A stopped server is still billed; only destroying it stops the bill.

Steps, as run (as root over SSH):

1. Packages and code:
   ```
   apt-get update && apt-get install -y git python3-venv python3-pip sqlite3 unzip
   git clone https://github.com/sristyanand00/Verdict.git /opt/verdict
   cd /opt/verdict && python3 -m venv .venv && .venv/bin/pip install -e ".[app]"
   ```
2. Ollama and the models:
   ```
   curl -fsSL https://ollama.com/install.sh | sh
   systemctl enable --now ollama
   ollama pull qwen2.5-coder:1.5b                       # the base model, for the Arena
   ollama create verdict-qwen -f /opt/verdict/deploy/Modelfile
   ```
   The trained GGUF (1.6 GB) is not online, so it is copied from the laptop. A home upload line
   dropped a single 1.6 GB `scp` more than once, so it was split into 100 MB parts
   (`split -b 100M`), each part copied with retries, joined with `cat`, and checked with
   `sha256sum`: Ollama's blob file name is the file's SHA-256, so the two must match.
   `deploy/Modelfile` is the laptop's (`ollama show verdict-qwen --modelfile`) with `FROM` changed
   to `/opt/model/verdict-qwen.gguf`.
3. Databases: Olist (`datasets/olist/olist.sqlite`) is copied from the laptop. The BIRD dev
   databases are downloaded on the server (much faster than uploading):
   `curl -LO https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip`, unzip it, unzip the
   `dev_databases.zip` inside, and copy each `<id>.sqlite` to `datasets/dev_databases/<id>/`.
   Check each copy: `sqlite3 <file> "pragma integrity_check"`. An upload cut off half way gives a
   short file that still opens.
4. Website: build it on the laptop (`cd frontend && npm run build`) and copy `frontend/dist` to
   `/opt/verdict/frontend/dist`. The server has no Node.
5. `/opt/verdict/.env` (`chmod 600`), never in git:
   ```
   VERDICT_ADMIN_EMAIL=...
   VERDICT_ADMIN_PASSWORD=...
   GEMINI_API_KEY=...          GEMINI_MODEL=...
   GROQ_API_KEY=...
   VERDICT_UPLOADS=off
   VERDICT_TRUST_PROXY=1
   VERDICT_CORS_ORIGINS=https://139-84-142-13.sslip.io
   VERDICT_MAX_CONCURRENT_ASKS=2
   VERDICT_QUEUE_WAIT_S=150      # from the load test: wait in a rush instead of failing
   ```
6. The app as a service, `/etc/systemd/system/verdict.service`, then
   `systemctl daemon-reload && systemctl enable --now verdict`:
   ```
   [Unit]
   Description=Verdict API and website
   After=network-online.target ollama.service
   Wants=ollama.service

   [Service]
   WorkingDirectory=/opt/verdict
   ExecStart=/opt/verdict/.venv/bin/uvicorn verdict.api.main:app --host 127.0.0.1 --port 8000
   Restart=always
   RestartSec=3

   [Install]
   WantedBy=multi-user.target
   ```
   Bound to 127.0.0.1, so only Caddy can reach it.
7. HTTPS with Caddy (install from Caddy's apt repository). `sslip.io` turns the IP into a name, so
   no domain is needed. `/etc/caddy/Caddyfile`, then `systemctl restart caddy`; Caddy gets the
   Let's Encrypt certificate by itself and renews it:
   ```
   139-84-142-13.sslip.io {
       encode gzip
       request_body {
           max_size 52MB
       }
       reverse_proxy 127.0.0.1:8000 {
           header_up -CF-Connecting-IP
           transport http {
               response_header_timeout 300s
           }
       }
   }
   ```
   Caddy sends each visitor's address in `X-Forwarded-For`, which `VERDICT_TRUST_PROXY=1` reads for
   the login limit. The `CF-Connecting-IP` header is removed so a visitor cannot fake it.
   `request_body max_size` stops oversized bodies at the proxy. The API refuses them too, before
   reading them (1 MB for JSON, 51 MB for an upload), so the limit holds even without Caddy.
8. Firewall: `ufw allow 22/tcp; ufw allow 80/tcp; ufw allow 443/tcp; ufw --force enable`.
9. Check: `curl -s http://127.0.0.1:8000/api/health` on the server, then the public link, then log
   in and ask one question.
10. Demo cache: `scripts/warm_cache.py --db <id> <questions.txt>` on the server for each database.

**Updating**: `cd /opt/verdict && git pull && systemctl restart verdict`. If the website changed,
build it on the laptop and copy `frontend/dist` again. After changing which model an id points to,
empty the answer cache (`DELETE /api/admin/cache` as the provider): cached answers are keyed by the
model id, not by the file behind it.

## Who provides what

| From | What |
|---|---|
| Training | vLLM server on the GPU PC (address, port, model names) |
| Training | GGUF file and Ollama `Modelfile` |
| Data and demo | `datasets/olist/olist.sqlite` |
| Data and demo | Demo question list for the cache |
| Evaluation | `verdict/eval/legacy/thresholds.json` (measured, legacy evaluation only), `results/results.json` with a `tested_trust` entry, `results/arena.json` |
| Frontend | A build that works when served from the backend (`npm run build`) |
