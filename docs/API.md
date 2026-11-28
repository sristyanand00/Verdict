# Verdict API contract

The frontend builds against this file. Only the backend changes it. If something here does not match what the server returns, the server is wrong. Report it.

- Base path: `/api`. Everything is JSON, except the file upload.
- Errors come back as `{"detail": "..."}` with a normal HTTP status code:
  - 400: bad request
  - 401: not logged in, or the login expired. Drop the token and show the login page.
  - 402: not enough credits (only on routes that cost credits)
  - 403: logged in but not allowed: the account is turned off, or an analyst called an `/admin` route
  - 404: not found. Also returned for another user's ask, review item or saved answer, so ids do not leak.
  - 409: conflict (for example, the item is already resolved, or the email has an account)
  - 422: a field is missing or invalid
  - 429: too many login or signup tries from one address, or too many questions from one user in a minute. Wait a minute.
  - 500: the server failed. An ask that fails this way is not charged.
  - 503: the model is not reachable, or the server is busy with other questions. Not charged. The text never shows server addresses or internal errors.
  - 504: the question took longer than the server's time limit and was stopped. Not charged.
- Live list of routes while the server runs: `http://localhost:8000/docs`.
- Code: `verdict/api/`. Tests: `tests/test_api.py`, `tests/test_accounts.py`.

## Login

- Every route needs `Authorization: Bearer <token>`, except `/api/health`, `/api/auth/*` and the website files.
- A token comes from signup or login and lasts 7 days, or until logout.
- Roles: `analyst` and `admin` (the provider). Signup always makes an `analyst`. The first `admin` is made on server start from `VERDICT_ADMIN_EMAIL` and `VERDICT_ADMIN_PASSWORD` (docs/DEPLOYMENT.md).
- Who sees what:
  - Asks, review items and saved answers belong to the user who made them. An analyst sees only their own. The provider sees all.
  - Knowledge (meanings, examples, known numbers) is shared by everyone using the same database, for now. An approval by one analyst helps the next analyst's question.
  - Settings (`/api/settings`) are shared by everyone, so only the provider can change them (`PUT` is admin only).
  - An uploaded database belongs to the user who uploaded it: only they and the provider see it in `/api/databases` or can use it. For anyone else it is 404.
  - Knowledge can be added by any user of a database, but only the provider deletes it.

## Levels and reasons

There are three levels: `trusted`, `review` and `reject`. Every answer carries a list of reasons. The frontend shows the reason text and can switch on the reason code.

| Code | Level | Meaning |
|---|---|---|
| `not_in_data` | reject | Most attempts said the data cannot answer it. |
| `two_meanings` | review | Attempts split into two big groups. `options` holds both readings. |
| `failed` | reject | Most attempts did not produce a working query. |
| `low_agreement` | reject | Agreement is below the review level. |
| `agreement` | review / trusted | Review: some agree, but not enough. Trusted: the agreement count. |
| `empty` | review | The answer is empty or only NULL. |
| `zero` | review | The whole answer is a single 0. A filter on a value the data does not use ('female' when the column holds 'F') also counts 0 rows, and several attempts easily make the same mistake, so a 0 is never Trusted on agreement alone. The `not_empty` check fails with the same reason. |
| `conflict` | review | Differs from an approved answer to a near-identical question. |
| `second_model` | review / trusted | The second model disagrees (review) or agrees (trusted). |
| `not_empty` | trusted | The answer has values. |
| `sanity` | review | Deterministic sanity checks flagged an anomaly (join fan-out, range bounds, zero count, or ungrounded output). |

Rules are checked in this order: not in data, two meanings, reject, review, trusted.

## Accounts and credits

| Method and path | Body | Returns |
|---|---|---|
| `POST /api/auth/signup` | `{name, email, password}` | `{token, me}`. 409 if the email has an account (case is ignored). 400 if the password is under 8 characters or the email is not valid. |
| `POST /api/auth/login` | `{email, password}` | `{token, me}`. 401 on a wrong email or password (same message for both). 403 if the account is turned off. |
| `POST /api/auth/logout` | none | `{ok: true}`. Ends the token. |
| `GET /api/me` | | `Me` |
| `GET /api/me/usage` | | `LedgerEntry[]`, newest first |

Login and signup allow 10 tries a minute from one address (429 after that).

Shapes:

```ts
type User = { id: string; name: string; email: string; role: 'analyst' | 'admin'; active: boolean; created_at: string }
type Me = {
  user: User
  credits: { balance: number; used_total: number; used_this_month: number }
  prices: { ask: number; arena_outside_model: number }
}
type LedgerEntry = {
  id: string
  at: string            // ISO time
  kind: 'ask' | 'arena' | 'grant' | 'remove' | 'refund'
  amount: number        // positive adds credits, negative uses them
  balance_after: number
  ask_id: string | null
  question: string | null
  note: string | null
}
type AdminUserRow = User & { balance: number; used_total: number; asks_count: number; last_active_at: string | null }
```

- `used_total` and `used_this_month` count only `ask` and `arena` rows. The month is the calendar month in UTC.
- The balance only changes through a ledger row, so it always equals the sum of the user's ledger.
- A new account starts with `VERDICT_SIGNUP_CREDITS` (default 20), written as a `grant` row with the note "Starting credits".
- Prices come from the server (`VERDICT_PRICE_ASK`, `VERDICT_PRICE_ARENA_OUTSIDE_MODEL`, both default 1).
- What costs credits: `POST /api/ask` and `POST /api/saved/{id}/rerun` (each `prices.ask`, flat, however many attempts run). Review, approve, fix, reject, knowledge, saving and viewing cached Arena results are free.
- The provider's (`admin`) own asks are free and write no ledger row.

## Provider panel (admin only, 403 for analysts)

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/admin/users` | | `AdminUserRow[]`. `last_active_at` is the time of the newest `ask` or `arena` row, or `null`. |
| `GET /api/admin/users/{id}/usage` | | That user's `LedgerEntry[]`, newest first |
| `POST /api/admin/users/{id}/credits` | `{amount, note}` | The updated `AdminUserRow`. `amount` is a whole number, not 0: positive writes a `grant` row, negative a `remove` row. 400 if the balance would go below 0. 404 for an unknown user. |
| `GET /api/admin/cache` | | Cached questions: `[{database_id, question, created_at}]`, newest first |
| `DELETE /api/admin/cache?database_id=` | | `{ok: true, removed}`. Empties the answer cache, for one database or all. |
| `GET /api/admin/stats` | | Usage and performance; see below. |

### `GET /api/admin/stats`

Every question run is written to a usage log: asks and Arena runs, answered, from the cache, or failed (busy, time limit, model down, server error). This endpoint sums it up. Times are milliseconds; days are UTC.

```
{
  generated_at,
  totals: { today, last_7_days, all_time },   // each a Summary
  per_day: [ {day, runs, answered, failed, avg_ms, p95_ms} ],   // last 14 days, oldest first
  by_model: [ {model, label, runs, answered, failed, avg_ms, p95_ms, prompt_tokens, completion_tokens} ],
  recent_failures: [ {created_at, kind, database_id, model, outcome, total_ms} ],   // newest first, at most 10
  users: { total, active_7_days },
  review: { open, resolved, flagged_trusted },
  settings: { attempts, max_concurrent_asks, ask_timeout_s, cache },
  machine: { cpu_count, cpu_percent, load_avg, ram_total_mb, ram_used_mb, ram_percent,
             disk_total_gb, disk_free_gb, app_db_mb, gpus: [ {name, util_percent, mem_used_mb, mem_total_mb} ] }
}

Summary = { runs, asks, arena_runs, answered, from_cache,
            failed: {busy, timeout, model_down, error},
            levels: {trusted, review, reject},
            avg_ms, p95_ms, avg_model_ms,        // fresh answers only; null when there are none
            prompt_tokens, completion_tokens, active_users }
```

- `avg_ms` and `p95_ms` count only fresh answers: a cache hit takes no time and would make the service look faster than it is.
- `flagged_trusted`: Trusted answers an analyst flagged as wrong. The number that matters most for trust.
- A `machine` figure that cannot be read is `null` (`load_avg` on Windows); `gpus` is `[]` without an NVIDIA GPU.
| `POST /api/admin/users/{id}/active` | `{active}` | The updated `AdminUserRow`. Turning an account off also ends its logins. 400 if the provider turns off their own account. |

## `POST /api/ask`

Costs `prices.ask` credits:

- Before anything runs: if the balance is below the price, the answer is 402 with `detail: "You have no credits left. Ask the provider for more."`. Nothing runs.
- The charge is written when the ask is saved, in the same transaction: one `ask` row with the `ask_id` and the question.
- A `review` or `reject` verdict is a real answer and is charged. A server failure (503, 500) is not charged.
- Two asks sent at the same time cannot take the balance below 0: the second gets 402 if the first already holds the last credit.

| `POST /api/ask` | `{question, database_id?, model?, thread_id?, parent_ask_id?, mode?}` |

Request. `database_id` and `model` are optional. If left out, the current values from `/api/settings` are used. `mode` is `"auto"` (default), `"direct"` (single verified SQL query), or `"investigation"` (multi-step SQL + sandboxed Python statistical analysis). Pass `thread_id` and `parent_ask_id` for follow-up questions in a multi-turn thread.

```json
{ "question": "How many accounts?", "database_id": "financial", "model": "qwen", "mode": "auto" }
```

Response:

```json
{
  "ask_id": "a_3f9c1e2b7d",
  "thread_id": "a_3f9c1e2b7d",
  "parent_ask_id": null,
  "question": "How many accounts?",
  "database_id": "financial",
  "analysis_mode": "direct",
  "level": "trusted",
  "reasons": [ { "code": "agreement", "text": "7 of 8 attempts agree." },
               { "code": "not_empty", "text": "The answer has values." } ],
  "answer_text": "4,500",
  "columns": ["COUNT(*)"],
  "rows": [[4500]],
  "row_count": 1,
  "sql": "SELECT COUNT(*) FROM account",
  "groups": [
    { "size": 7, "sql": "SELECT ...", "columns": ["COUNT(*)"], "preview": [[4500]], "row_count": 1, "empty": false },
    { "size": 1, "sql": "SELECT ...", "columns": ["n"], "preview": [[4499]], "row_count": 1, "empty": false }
  ],
  "attempts": [
    { "index": 0, "kind": "sql", "sql": "SELECT ...", "status": "ok", "error": null, "group": 0 }
  ],
  "n_attempts": 8, "n_cannot_answer": 0, "n_failed": 0,
  "checks": [
    { "key": "safe", "name": "Safe", "status": "info", "detail": "Read-only sandbox, nothing blocked." }
  ],
  "options": null,
  "missing": null,
  "tables_available": null,
  "knowledge_used": ["revenue = SUM(payment_value), delivered only", "Approved example: \"Revenue in 2017?\""],
  "lineage": { "output": "COUNT(*)", "formula": "COUNT(*)", "tables": ["account"], "columns": [],
               "filters": [], "period": null, "group_by": [] },
  "tested_trust": null,
  "agreement_level": "green",
  "model": "qwen",
  "model_label": "Qwen 1.5B (trained), private",
  "latency_ms": 3200,
  "usage": { "model_ms": 2900, "prompt_tokens": 9800, "completion_tokens": 410 },
  "cache_hit": false,
  "cached_at": null,
  "created_at": "2026-11-19T10:15:02+00:00",
  "review_id": null,
  "review_status": null,
  "chosen_option": null,
  "flagged": false,
  "flag_note": null,
  "repair_attempts": 0,
  "repair_notes": [],
  "sanity": { "ok": true, "warnings": [], "checks": [] },
  "steps": [],
  "chart": null,
  "narrative": { "summary": "Verified result for COUNT(*): 4,500.", "bullets": [], "citations": [] },
  "suggested_followups": []
}
```

Field notes:

- `answer_text`, `sql`, `columns` and `rows`:
  - Filled for `trusted` and `review`. For review the answer is a draft for the analyst.
  - Empty (`null` or `[]`) for `reject`, and also when `options` is set.
- `rows` holds at most 500 rows. `row_count` is the number of rows in what is sent.
- `attempts[].kind` is `sql`, `cannot_answer` or `empty`. `status` is the verifier result (`ok`, `blocked`, `timeout`, `error` or `crashed`), or `null` when no SQL ran. `group` is an index into `groups`, or `null`.
- `checks` lists `safe`, `ran`, `agreement`, `not_empty`, `no_split`, `known_numbers`, `second_model`, and `sanity` (when sanity checks ran).
  - Each `status` is `pass`, `fail`, `off` or `info`.
  - `off` means the check did not run, and `detail` says why. Never show `off` as passed.
  - `info` (added 25 Nov) is a fact, not evidence about this answer. Show it in a neutral style, never as a green tick. Used for:
    - `safe`: always `info`. The sandbox is the same for every question.
    - `no_split`: `info` when `agreement` passed, because a split is then impossible and a tick would count agreement twice. `fail` on a split. `pass` only when agreement failed but the answers did not split into two meanings.
  - `known_numbers` is `off` when no approved answer to a near-identical question exists, so nothing was compared. It is `pass` only after a real comparison.
  - So a Trusted answer with no approved history shows three ticks: `ran`, `agreement`, `not_empty`.
- `options`: only when the reason is `two_meanings`. Each option is `{label, sql, columns, rows, size, answer_text}`.
- `missing` and `tables_available`: only when the reason is `not_in_data`. `missing` is often `null` because the model usually does not say what is missing.
- `tested_trust`: `{precision, low, high, on}` from `results/results.json`. It is `null` until the evaluation step writes that file. Show nothing when it is `null`.
- `lineage` (added 25 Nov): where the answer came from, read only from `sql`, with table aliases replaced by table names. `{output, formula, tables, columns, filters, period, group_by}`. `output` is the result's column names, `formula` the select expressions, `filters` the WHERE and HAVING conditions one by one, `period` the filters on date-like columns joined by "and" (or `null`). It is `null` when no answer is shown or the SQL cannot be read; hide the section then.
- `agreement_level` is the older agreement-only level (`green`, `yellow`, `red` or `unanswerable`). It is kept for evaluation. The frontend can ignore it.
- `cache_hit` and `cached_at` (added 26 Nov): a repeated question (same database, same words ignoring case and spacing, same model and attempts, and no change to that database's knowledge since) is answered from the cache. `cache_hit` is then `true` and `cached_at` is when the answer was first made; show it ("Answered from cache, first checked at ..."). It is still saved as the user's own ask, goes to the review queue if not trusted, and is charged like any answer. Any approval, fix, meaning or known number on that database makes the next ask run fresh.
- `review_id`: anything that is not trusted is added to the review queue, and this is that item's id.
- `usage` (added 26 Nov): `model_ms` is the time spent waiting for the model; the rest of `latency_ms` is running the SQL and the checks. `prompt_tokens` and `completion_tokens` add up all attempts, as the model server reports them (0 when it does not). All three are 0 on a cache hit, because no model was called. Older saved asks have no `usage`.
- `review_status` and `chosen_option`: current review queue status (`"open"`, `"approved"`, `"fixed"`, `"rejected"`, or `null`) and resolved `options` index (`int` or `null`) so reloaded threads preserve disambiguation choices.
- `thread_id` and `parent_ask_id`: identifier of the multi-turn analysis thread and previous turn (`null` for the first turn).
- `analysis_mode`: `"direct"` or `"investigation"`.
- `repair_attempts` and `repair_notes`: number of autonomous inspect-plan-repair iterations performed and plain-English descriptions of any fixes applied (e.g. matched filter casing).
- `sanity`: `{ok, warnings, checks: [{key, status, detail}]}` from deterministic checks (empty/zero-count, join fan-out, range invariants).
- `steps`: `[{step_id, title, kind, sql, code, status, columns, rows, row_count, summary, error, elapsed_ms}]` for multi-step SQL and sandboxed Python analysis.
- `chart`: `{type: 'line' | 'bar' | 'scatter', title, x_key, y_keys, x_label, y_label, points}` inferred deterministically from result shape and types, or `null`.
- `narrative`: `{summary, bullets, citations: [{id, text, step_id, row, col, value}]}` where every cited number is programmatically bound to a verified cell.
- `suggested_followups`: up to 3 deterministic schema-grounded follow-up questions tailored to columns/tables not yet used (`[]` on `reject`).

## `POST /api/ask/stream`

Same request body and credit/review semantics as `POST /api/ask`, returning `text/event-stream` Server-Sent Events:

- `event: stage` -> `{"stage": "profiling" | "generating" | "executing" | "repairing" | "verifying" | "investigating" | "narrating" | "cache", "detail": "..."}`
- `event: done` -> the exact `AskResponse` JSON object
- `event: error` -> `{"status": 400 | 402 | 429 | 503 | 504 | 500, "detail": "..."}`

## Asks

The caller's own asks only (the provider sees all). Another user's ask is 404.

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/asks?limit=20&database_id=` | | `[{ask_id, database_id, question, level, answer_text, created_at, flagged}]`, newest first |
| `GET /api/asks/{ask_id}` | | The full `/api/ask` response, plus the current `review_id`, `flagged` and `flag_note` |
| `GET /api/threads?limit=50&database_id=` | | `[{thread_id, database_id, root_question, latest_level, turn_count, latest_answer_text, updated_at}]`, newest first |
| `GET /api/threads/{thread_id}` | | `AskResponse[]`, oldest first, for all turns in one analysis thread owned by caller (or admin). 404 if unknown. |
| `GET /api/asks/{ask_id}/events` | | The history of the ask, oldest first: `[{actor, action, detail, created_at}]`. `actor` is `verdict` or `analyst`. `action` is `asked`, `flagged`, `chosen`, `approved`, `fixed` or `rejected`. Asks made before 25 Nov have no events. |
| `POST /api/asks/{ask_id}/flag` | `{"note": "..."}` | `{"ok": true, "review_id": "r_..."}`. The analyst says a Trusted answer is wrong, and it goes to the review queue. |
| `POST /api/asks/{ask_id}/choose` | `{"option": 0, "save_meaning": {term, definition, sql_hint?}}` (`save_meaning` is optional) | Picks one reading of a two-meaning question. Approves it, saves it as an example, and returns the review item. |

## Review queue

The caller's own items only (the provider sees all). Another user's item is 404. `open_counts` and `today` count the caller's own asks.

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/review?status=open&level=review&database_id=` | | `{items: [...], open_counts: {"review": 4, "reject": 3}, today: {asked, trusted, review, reject}}`. Send `status=` empty to get all statuses. |
| `GET /api/review/{review_id}` | | `{review_id, source, status, final_sql, final_columns, final_rows, note, created_at, resolved_at, ask: {full ask}}` |
| `POST /api/review/{review_id}/resolve` | see below | The updated item |

Each item in `items` is `{review_id, ask_id, question, database_id, level, reasons, source, status, created_at, resolved_at}`:

- `source` is `auto` or `flagged`.
- `status` is `open`, `approved`, `fixed` or `rejected`.

Resolve body:

```json
{ "action": "fix", "sql": "SELECT ...", "note": "...",
  "save_meaning": { "term": "revenue", "definition": "SUM(payment_value), delivered only" },
  "save_known_number": { "name": "Revenue 2017" } }
```

- `approve`: uses `sql` if it is sent, otherwise the draft SQL.
- `fix`: `sql` is required.
- `reject`: needs no SQL.
- `approve` and `fix` run the SQL again through the verifier. If it does not run, the server returns 400 with `detail.result`.
- After that, the question and SQL are saved as an approved example, plus a known number if one was asked for.
- If the item is already resolved, the server returns 409.

## Saved answers and scheduled monitors

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/saved` | | `SavedItem[]`, newest first. The caller's own. |
| `POST /api/saved` | `{ask_id, name}` | The new `SavedItem`. 404 if the ask is not the caller's. |
| `DELETE /api/saved/{id}` | | `{ok: true}` |
| `PUT /api/saved/{id}/schedule` | `{cadence}` | The updated `SavedItem` (`cadence`: `manual`, `hourly`, `daily`, or `weekly`). |
| `POST /api/saved/{id}/rerun` | | The `SavedItem` after asking the same question again, always fresh (never from the cache). Costs `prices.ask` (402 if the balance is too low). |
| `POST /api/saved/check-due` | | `{checked, anomalies, items}` after running any due scheduled monitors for the caller (or all for admin). |

```ts
type SavedItem = {
  id: string
  ask_id: string              // the newest run
  name: string
  sql: string                 // "" when the newest run gave no answer (reject)
  level: 'trusted' | 'review' | 'reject'
  last_value: string | null   // answer_text of the newest run
  last_run_at: string
  changed: boolean            // true when the last rerun changed the answer or its level
  database_id: string | null
  question: string | null
  analysis_mode?: 'direct' | 'investigation'
  cadence: 'manual' | 'hourly' | 'daily' | 'weekly'
  next_run_at: string | null
  baseline_mean: number | null
  baseline_std: number | null
  anomaly_detected: boolean
  anomaly_detail: string | null
  history: { at: string; value: string | null; numeric_value: number | null; level: 'trusted' | 'review' | 'reject' }[]
}
```

## Running SQL

`POST /api/sql/run` with `{"database_id": "...", "sql": "..."}`.

It returns `{status, columns, rows, row_count, truncated, error, elapsed_ms}`.

The SQL goes through the same read-only verifier as every attempt, and anything that writes comes back as `status: "blocked"`.

## Knowledge

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/knowledge?database_id=olist` | | `{meanings: [...], examples: [...], known_numbers: [...]}` |
| `GET /api/knowledge/suggestions?database_id=olist` | | `[{term, definition, sql_hint, table, confidence}]` proposed from the profiled schema |
| `POST /api/knowledge/meanings` | `{database_id, term, definition, sql_hint?}` | The new meaning |
| `DELETE /api/knowledge/{kind}/{id}` | | `{"ok": true}`. `kind` is `meanings`, `examples` or `known`. Admin only (403 for analysts). |
| `POST /api/knowledge/known/{id}/recheck` | | `{ok, changed, saved_value, value_now, result}` |

What each item holds:

- Meaning: `{id, database_id, term, definition, sql_hint, created_at}`
- Example: `{id, database_id, question, sql, columns, rows, from_review_id, created_at}`
- Known number: `{id, database_id, name, question, sql, columns, value, created_at, last_checked_at, last_ok}`

## Databases, models, settings

| Method and path | Returns |
|---|---|
| `GET /api/databases` | `[{id, name, description, source, available, tables_count}]`. `source` is `preloaded` or `upload`. If `available` is false, the file is not there yet. `description` is one line about the data (empty for uploads). |
| `POST /api/databases/upload` | Multipart, with the file in the field `file` (CSV, XLSX, Parquet or SQLite, up to 50 MB). Returns `{id, name, source, available, tables_count, tables, columns}`. 403 when the server has uploads turned off. Old uploads may be deleted automatically (`VERDICT_UPLOAD_TTL_HOURS`). |
| `DELETE /api/databases/{id}` | Returns `{ok: true, id}` and deletes the uploaded SQLite file. 403 on preloaded databases; 404 on another user's upload. |
| `GET /api/databases/{id}/schema` | `{id, name, tables: [{name, row_count, columns: [{name, type}]}]}` |
| `GET /api/databases/{id}/profile` | `{database_id, hash, tables: [{name, row_count, columns: [{name, type, null_pct, distinct_count, min, max, top_values}]}], relationships: [{from_table, from_column, to_table, to_column, source}]}` |
| `GET /api/models` | `[{id, label, kind, provider, private, reachable}]`. `kind` is `own` (the trained Qwen that answers analysts), `base` (the untrained Qwen, `qwen-base`, Model Arena only) or `outside` (Gemini, ChatGPT and others, Model Arena only). Only `own` models can be used for Ask; asking with a `base` model gives 400. `provider` is how the server reaches it: `openai` (vLLM, Ollama or an OpenAI-style cloud API) or `gemini`. Outside models other than Gemini are listed only when their API key is set on the server. |
| `GET /api/settings` | `{database_id, model, second_model, second_model_id}` |
| `PUT /api/settings` | The same fields, all optional. Returns the new settings. Admin only (403 for analysts). |

The preloaded databases come from the server setting `VERDICT_DATABASES`. By default: `olist` (Olist e-commerce, the demo data), and four hard BIRD databases: `financial` (Czech bank), `formula_1`, `european_football_2` and `card_games`. Read the list from `/api/databases`; never hard-code a database id. Let the analyst pick one, and send its id as `database_id`.

The default model ids are `qwen` (vLLM or Ollama) and `gemini`. A setup can list other models, so the frontend should read `/api/models` instead of hard-coding ids.

## Proof pages and health

| Method and path | Returns |
|---|---|
| `GET /api/results` | `results/results.json` as written by the evaluation step. 404 until it exists. |
| `GET /api/arena/models` | Provider only (403 for analysts). The Arena scoreboard: `[{model_id, label, kind, benchmark, n_questions, accuracy, measured_at}]`, from the `arena_models` list in `results/results.json`. `kind` is `own`, `base` or `outside`. `accuracy` is 0 to 1, or `null` when not measured yet; the server never fills in a number. `[]` until the evaluation step writes that list. |
| `GET /api/arena` | Provider only. The list of scripted question keys |
| `GET /api/arena/{key}` | Provider only. The cached 4-model answers for one question, from `results/arena.json` |
| `GET /api/health` | `{ok, app_db, databases: {id: available}, models: {id: reachable}, attempts, thresholds_placeholder, results_ready}`. `databases` lists only the preloaded ones. |

## Live Model Arena

`POST /api/arena/run` with `{question, database_id, models: [model_id, ...]}` (1 to 4 models, ids from `/api/models`).

Provider only (403 for analysts). The Arena is for the provider to see how good the product is: the trained Qwen (`own`) next to the base Qwen (`base`) and outside models (`outside`). Analysts do not need it and do not see it.

Every model gets the same question, database and knowledge; its attempts go through the same verifier and trust rules as a normal ask. Arena runs are comparisons: they are not saved as asks and do not enter the review queue.

Response:

```json
{
  "question": "How many accounts are there?",
  "database_id": "financial",
  "credits_charged": 0,
  "results": [
    { "model_id": "qwen", "label": "Qwen 1.5B (trained), private", "kind": "own", "provider": "openai",
      "status": "ok", "level": "trusted", "reasons": [{"code": "agreement", "text": "8 of 8 attempts agree."}],
      "answer_text": "4,500", "sql": "SELECT COUNT(*) FROM account", "columns": ["COUNT(*)"], "rows": [[4500]],
      "n_attempts": 8, "agree": 8, "latency_ms": 15900, "cache_hit": false, "error": null },
    { "model_id": "gemini", "label": "Gemini (cloud)", "kind": "outside", "provider": "gemini",
      "status": "off", "level": null, "reasons": [], "answer_text": null, "sql": null, "columns": [], "rows": [],
      "n_attempts": 0, "agree": 0, "latency_ms": 0, "cache_hit": false,
      "error": "Outside models are turned off on this server." }
  ]
}
```

- `status`: `ok`; `off` (outside models are turned off on this server, `VERDICT_ARENA_OUTSIDE`); or `error` (that model failed, for example quota or time limit; `error` says why in plain words). One model failing does not stop the others.
- `agree`: attempts in the largest group. `rows`: at most 20.
- Arena runs use no credits: `credits_charged` is always 0.
- `fresh: true` in the request skips the cache and leaves it unchanged (used by `scripts/load_test.py`).
- A repeated run is answered from the cache (`cache_hit: true`), so outside models are not called again.

## Changes from plan section 8

- The levels are now `trusted`, `review` and `reject`, not green, yellow, red, did_you_mean and cannot_answer.
- `reason` became `reasons`, a list of `{code, text}`.
- The inbox is now the review queue, at `/api/review`.
- `/asks/{id}/choose` is now used by the analyst, not a manager. It approves the chosen reading.
- New: `/asks/{id}/flag`, `attempts`, `missing`, `tables_available`, `agreement_level`, `review_id`, and `key` on each check.
- 25 Nov: login, accounts, credits and the provider panel; asks, review items and saved answers belong to their user; `/api/saved`; `/asks/{id}/events`; check status `info`; `kind` on `/api/models` is now `own` or `outside`; `/api/arena/models`. This replaces frontend/ACCOUNTS-API.md.
- 26 Nov: `GET /api/admin/stats` and `usage` on each answer; reason `zero` (a single 0 is never Trusted on agreement alone); Arena `fresh`.
- 26 Nov: the Model Arena is provider only, uses no credits, and adds `kind: base` (the untrained Qwen) and OpenAI-style outside models (ChatGPT, Groq) when their keys are set.
