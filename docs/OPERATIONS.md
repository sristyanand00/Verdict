# Operations runbook

For whoever runs a Verdict deployment: backups and restores, monitoring and alerts, and the
CI regression gate. Settings are in [DEPLOYMENT.md](DEPLOYMENT.md); the design is in
[ARCHITECTURE.md](ARCHITECTURE.md) (section 8).

## 1. What to back up

| What | Where | How often | Notes |
|---|---|---|---|
| App database | PostgreSQL `verdict` | nightly `pg_dump -Fc`, plus point-in-time recovery where the platform offers it | users, orgs, asks, **receipts**, **audit events**, contracts, policies, profiles, encrypted connection settings |
| `VERDICT_SECRET_KEY` and every key in `VERDICT_SECRET_KEYS_OLD` | a secrets manager, **never next to the dumps** | when it changes | without the key a restored database cannot read its connection settings (they must be re-entered) |
| Configuration | `.env` or the platform's settings, `VERDICT_MODELS_FILE`, OIDC client secrets | when it changes | secrets in the secrets manager as well |
| Uploaded files | the `uploads/` volume | nightly, with the dump | CSV and Excel uploads analysts asked questions about |
| SQLite deployments only | `data/app.db` | nightly (`sqlite3 data/app.db ".backup ..."` while running) | the demo layout; production uses PostgreSQL |

The `results/` folder is reproducible (evaluation reports) and needs no backup.

## 2. Taking the backup

**Dump as a role that bypasses row-level security.** Every Verdict table has `FORCE ROW LEVEL
SECURITY`, so even the table owner (`verdict_app`) sees no rows without an org scope, and
`pg_dump` as the owner fails ("query would be affected by row-level security policy", tested).
Use the superuser, or better a dedicated read-only backup role, created once as the superuser:

```sql
CREATE ROLE verdict_backup LOGIN BYPASSRLS PASSWORD '...';   -- the password from your secrets manager
GRANT pg_read_all_data TO verdict_backup;                    -- PostgreSQL 14+: read every table, write none
```

On a managed service where only the platform's admin user may grant `BYPASSRLS`, dump as that user.

```bash
# nightly, e.g. from cron or a scheduled container task (PGPASSWORD from the secrets manager)
pg_dump -Fc -h "$PGHOST" -U verdict_backup -d verdict -f "verdict-$(date +%F).dump"

# with the bundled compose stack
docker compose -f docker-compose.yml -f docker-compose.postgres.yml exec -T postgres \
  pg_dump -Fc -U postgres -d verdict > "verdict-$(date +%F).dump"
```

Schedule and retention (a sensible start; adjust to the customer's policy): daily dumps kept 7
days, weekly kept 4 weeks, monthly kept 12 months. Copy each dump off the database host,
encrypted (object storage with server-side encryption and versioning, or `age`/`gpg` before
upload). Managed PostgreSQL (RDS, Cloud SQL, Azure) should also keep automated snapshots with
point-in-time recovery; the dump is the portable copy you can restore anywhere and test.

To compare a restore with its source later, save the source's row counts when you dump:

```bash
VERDICT_APP_DB_URL=postgresql://verdict_app:...@host/verdict \
  uv run python scripts/restore_reads.py --out "verdict-$(date +%F).counts.json"
```

## 3. The secret key

`VERDICT_SECRET_KEY` (a Fernet key) encrypts every tenant connection's settings in the app
database. Store it, and every earlier key, in a secrets manager (AWS Secrets Manager, Azure Key
Vault, GCP Secret Manager, Vault), with access limited to the deployment and two named people.

- **Rotation**: generate a new key, set it as `VERDICT_SECRET_KEY` and move the old one into
  `VERDICT_SECRET_KEYS_OLD` (comma-separated). Old settings still decrypt; new and updated
  connections use the new key. There is no bulk re-encryption command yet: a connection is
  re-encrypted when it is saved again.
- **Keep old keys as long as any backup that needs them is retained.** A dump from before a
  rotation holds settings encrypted with the old key; restoring it needs that key in
  `VERDICT_SECRET_KEYS_OLD`.
- The restore test (below) proves the stored key matches the backup: it decrypts every stored
  connection with the configured keys and fails if one does not.

## 4. Restoring

Into a new, empty database (a new server, or a scratch database next to production). Never
`pg_restore --clean` over the live database.

1. As the superuser: create the database owned by the table owner and create the extension
   (pgvector needs a superuser; the dump's own `CREATE EXTENSION` is skipped below).
   ```sql
   CREATE DATABASE verdict OWNER verdict_app;
   \connect verdict
   CREATE EXTENSION IF NOT EXISTS vector;
   ```
   The roles `verdict_app` and `verdict_runtime` must exist (`docker/postgres/init-app-role.sh`
   creates them on a new compose volume).
2. Restore as the owner, without the extension entries:
   ```bash
   pg_restore -l verdict.dump | grep -v ' EXTENSION ' > restore.list
   pg_restore --exit-on-error --no-owner --role=verdict_app -L restore.list \
     -h "$PGHOST" -U postgres -d verdict verdict.dump
   ```
3. Migrate and grant the API role its row rights (applies migrations newer than the dump):
   ```bash
   VERDICT_APP_DB_URL=postgresql://verdict_app:...@host/verdict verdict-migrate --grant-runtime verdict_runtime
   VERDICT_APP_DB_URL=postgresql://verdict_app:...@host/verdict verdict-migrate --status   # exit 0: nothing pending
   ```
4. Start the API as `verdict_runtime` with `VERDICT_APP_DB_MIGRATE=off`, the same
   `VERDICT_SECRET_KEY` (and old keys), and check `GET /ready` answers 200 with every check true.

Receipts and audit events come back exactly as written: their immutability triggers are
restored with them, and the restore test re-hashes the receipts.

## 5. The restore test

`scripts/restore_check.sh` does steps 1 to 4 against a scratch database and checks the result.
It never writes to the source database, and drops the scratch database afterwards (`KEEP=1`
keeps it).

```bash
PGHOST=db.internal PGPORT=5432 PGADMIN_PASSWORD=... VERDICT_DB_PASSWORD=... \
VERDICT_RUNTIME_PASSWORD=... VERDICT_SECRET_KEY=... \
  scripts/restore_check.sh verdict-2026-12-09.dump verdict-2026-12-09.counts.json
```

It checks: the dump restores with `--exit-on-error`; `verdict-migrate` leaves nothing pending;
row counts of the main tables equal the source's (when a counts file is given); every receipt's
`payload_sha256` matches its payload (newest 500); every stored connection decrypts with the
configured keys; the API starts on the restored database as the runtime role and `/ready`
answers 200; `/metrics` answers. With no local PostgreSQL client, set `PG_DOCKER=<container>`
to run `psql` and `pg_restore` inside the postgres container.

Run it after every change to the backup job, and at least monthly on the latest real dump.

**Last run (2026-12-09)**, PostgreSQL 16.16 with pgvector (`pgvector/pgvector:pg16` in Docker,
Windows 11 host), a database seeded through the API (3 orgs, 3 users, 4 asks, 4 receipts, 4 audit
events, 1 encrypted connection):

| Run | Result |
|---|---|
| `pg_dump -Fc` as `verdict_app` (the table owner) | refused by row-level security, as expected |
| `pg_dump -Fc` as `postgres`, restore check with the source counts | **passed**: counts equal, 4 receipts re-hashed, 1 connection decrypted, `/ready` 200 as `verdict_runtime` |
| `pg_dump -Fc` as `verdict_backup` (BYPASSRLS + `pg_read_all_data`), restore check | **passed** |
| Restore check with a different `VERDICT_SECRET_KEY` | **failed**, as it should: "1 connection(s) do not decrypt with the configured keys" |

Not yet tested: a restore on a managed service (RDS, Cloud SQL), a large database (restore
time), point-in-time recovery.

## 6. Monitoring

`docker-compose.monitoring.yml` adds Prometheus, Grafana and a blackbox exporter (probing
`/ready`) to either compose setup:

```bash
GRAFANA_ADMIN_PASSWORD=... docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d
```

Grafana on http://localhost:3000 opens the "Verdict overview" dashboard; Prometheus on
http://localhost:9090 shows the alert rules and their state. Both bind to 127.0.0.1. If the API
has `VERDICT_METRICS_TOKEN`, export the same variable before `up` and Prometheus sends it.
Alertmanager is not included: point the `alerting` section of `docker/monitoring/prometheus.yml`
at yours (or use your platform's managed Prometheus and import `docker/monitoring/rules/` and the
dashboard JSON).

| File | What |
|---|---|
| `docker/monitoring/prometheus.yml` | scrape `/metrics` (job `verdict`) and probe `/ready` (job `verdict-ready`) |
| `docker/monitoring/rules/verdict.yml` | recording rules and alerts |
| `docker/monitoring/grafana/dashboards/verdict-overview.json` | the dashboard |
| `docker/monitoring/blackbox.yml` | `/ready` must answer 200 with `"ready": true` |

The dashboard shows: readiness, 5xx share, p95 ask latency against the budget, audit write
failures; requests and errors per second by route, p95 latency by route, ask p50/p95/p99;
decisions per minute (ALLOW/REVIEW/BLOCK), the REVIEW share against its 7-day baseline, asks
cancelled (client gone or deadline); agent calls by role and outcome, mean time per call, error
share per role; customer-database queries and time per engine; the app-database pool (in use,
idle, max, waiting) and pool errors.

### Alerts and what to do

| Alert | Fires when | First steps |
|---|---|---|
| `VerdictNotReady` (page) | the `/ready` probe fails for 2 min | `curl /ready`: the false check names the cause (database, migrations, models, secrets). Migrations pending: run `verdict-migrate`. Secrets: `VERDICT_SECRET_KEY` missing or wrong. |
| `VerdictDown` (page) | `/metrics` cannot be scraped for 2 min | the API is down, or `VERDICT_METRICS_TOKEN` differs between the API and Prometheus |
| `VerdictHighErrorRate` (page) | over 5% of requests answer 5xx for 5 min | logs by `request_id`; the dashboard's errors-by-route panel shows which route |
| `VerdictAuditWriteFailures` (page) | any audit event could not be written in 10 min | the actions went ahead but the audit trail has a gap: check the app database (disk, connections, permissions of the runtime role) |
| `VerdictAskLatencyOverBudget` (ticket) | p95 of ask and verify is above 90% of the ask budget for 10 min | agent time per role on the dashboard; a slow or overloaded model server; raise the budget (`VERDICT_ASK_TIMEOUT_S`, and the `verdict:ask_budget_seconds` rule with it) only if answers are good but slow |
| `VerdictAgentErrorRate` (ticket) | one role's calls fail or time out over 20% of the time (5+ calls) for 10 min | that role's model server and vendor status; its answers go to REVIEW, never to ALLOW, so this is lost automation, not wrong answers |
| `VerdictReviewRateSpike` (ticket) | the last hour's REVIEW share is over twice the 7-day share and 10 points above it, on 20+ decisions | something changed: a profile activation, a contract approval, a data policy, a model or prompt change, or agent errors. The audit log shows the configuration changes. |
| `VerdictDbPoolWaiting` (ticket) | requests wait for an app-database connection for 5 min | raise `VERDICT_APP_DB_POOL_MAX` within the server's `max_connections`, or add replicas |

**Last run (2026-12-09)**, Windows 11 + Docker Desktop: the stack started with the API on SQLite and
the default `qwen` model served by Ollama on the host (`qwen2.5-coder:1.5b`). After a signup, reads,
two asks and one `/api/ask/stream` disconnected after 3 s, Prometheus had both targets up
(`up` 1, `probe_success` 1), all 14 rules healthy and none firing, and these live series:
`verdict_trust_decisions_total{decision="REVIEW"}` 2, agent calls by role and outcome (ok, error,
cancelled), `verdict_asks_cancelled_total{reason="client"}` 1, and a measured ask p95 of 118.5 s.
Grafana opened the provisioned "Verdict overview" (24 panels) and its Prometheus datasource
answered. The disconnected stream left an `ask.cancelled` audit event ("cancelled by client", not
charged), with both agent calls in flight cancelled against the real model server.

The ask budget in the rules (`verdict:ask_budget_seconds`, 180 s) must equal
`VERDICT_ASK_TIMEOUT_S`; `tests/test_monitoring.py` checks it against the default.

## 7. Cancelled asks

An ask is stopped when its outer deadline (`VERDICT_ASK_TIMEOUT_S`) passes, or, on
`/api/ask/stream`, when the client disconnects. One cancel event per ask reaches every agent
call: calls in flight stop waiting for their model (the OpenAI-compatible provider shuts the
request's socket, so the model server sees the client leave), and no later stage starts. A
cancelled ask is not charged, not cached and not saved; it is recorded as an `ask.cancelled`
audit event (`reason`: "cancelled by client" or "deadline passed"), a usage-log row with outcome
`cancelled`, and `verdict_asks_cancelled_total{reason}`.

## 8. The regression gate (CI)

Every pull request runs `python -m verdict.eval.regression_gate` (job `regression-gate` in
`.github/workflows/ci.yml`): the DemoShop exam offline with the scripted agents (all 105 items,
no model, no network) and the mutation suite. It fails on any false ALLOW or security violation
on the exam, or mutation detection below 100%. Accuracy is reported, not gated: the scripted run
has known false REVIEWs, which are safe. The report is in the job summary and the
`regression-gate` artifact. Run it locally the same way (about 30 s).

The live evaluation with real models stays a manual run (`python -m verdict.eval.pipeline_eval
--split test --live`).
