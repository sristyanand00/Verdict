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
  - 503: the model is not reachable, or the server is busy with other questions, or no app-database connection was free in time (then with `Retry-After`). Not charged. The text never shows server addresses or internal errors.
  - 504: the question took longer than the server's time limit and was stopped. Not charged.
- Every response has an `X-Request-ID` header: the caller's own if it sent a valid one (1-64 of `A-Z a-z 0-9 . _ -`), otherwise a new one. Quote it when reporting a problem; it is in the server logs.
- Every response also has `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`.
- Live list of routes while the server runs: `http://localhost:8000/docs`.
- Code: `verdict/api/`. Tests: `tests/test_api.py`, `tests/test_accounts.py`.

## Login

- Every route needs `Authorization: Bearer <token>`, except `/api/health`, `/api/auth/*` and the website files.
- A token comes from signup or login and lasts 7 days, or until logout.
- Account roles: `analyst` and `admin` (the provider, who runs the platform). Signup always makes an `analyst`. The first `admin` is made on server start from `VERDICT_ADMIN_EMAIL` and `VERDICT_ADMIN_PASSWORD` (docs/DEPLOYMENT.md).
- Organizations: every account belongs to one organization (org). Signup creates a new org and makes the account its `owner`; an owner adds others (see [Organization](#organization-members-api-keys-data-policies)). `GET /api/me` returns `user.org_id` and `user.org_role`.
- Org roles (`verdict/rbac.py`); each includes the one before:

  | Role | May |
  |---|---|
  | `viewer` | read contracts, receipts and answers that are theirs |
  | `analyst` | ask, verify, upload, run SQL, draft contracts |
  | `approver` | approve contracts, approve or reject REVIEW decisions, run evaluations |
  | `owner` | manage members, roles, API keys and data policies |

  A route the role may not use is 403 `"Your role (viewer) cannot do this."`. Older accounts with the role `member` are `analyst`.
- API keys: `Authorization: Bearer vk_...` works everywhere a login token does, as the key's own service account in the org, with the role chosen when it was made (`analyst` or `viewer`). A key can never approve, manage the org, or log in with a password.
- Who sees what:
  - Asks, review items and saved answers belong to the user who made them. An analyst sees only their own, not even other members of their org. The provider sees all.
  - An uploaded database belongs to the uploader's org: every member sees it in `/api/databases` and can use it. For anyone outside the org it is 404. Only the uploader (or the provider) deletes it.
  - Knowledge (meanings, examples, known numbers) on an upload is written by its uploader or an owner of its org. On a preloaded database it belongs to the provider: every org reads it, only the provider writes or deletes it.
  - Semantic contracts belong to an org, also on a preloaded database every org can see (see [Semantic contracts](#semantic-contracts)).
  - Cached answers are kept per org: one org's answer is never served to another.
  - Settings (`/api/settings`) are shared by everyone, so only the provider can change them (`PUT` is admin only).

### Single sign-on (OIDC)

Configured by environment (docs/DEPLOYMENT.md, "Single sign-on"). Code: `verdict/api/routes/sso.py`.

| Method and path | Who | Body | Returns |
|---|---|---|---|
| `GET /api/auth/sso/providers` | anyone | | `{providers: [{id, label}]}`; empty when SSO is off |
| `GET /api/auth/sso/{provider}/start` | anyone (browser) | | 302 to the IdP with `state`, `nonce`, PKCE `S256`; sets the `verdict_sso` cookie. 404 for an unknown provider |
| `GET /api/auth/sso/{provider}/callback` | the IdP's redirect | `?code&state` | 302 to `<base>/login/sso#code=<one-time code>`, or to `<base>/login?sso_error=<code>` |
| `POST /api/auth/sso/exchange` | anyone | `{code}` | `{token, me}` as for login. The code works once, for 60 seconds; 401 otherwise |

`sso_error` codes: `no_org` (no account, invite or verified domain), `email_unverified`,
`invalid_state` (unknown, used, expired, or another browser's), `invalid_token` (signature, `iss`,
`aud`/`azp`, `exp`, `iat`, `nonce` or `sub`), `token_exchange_failed`, `idp_unavailable`,
`cancelled`, `inactive`, `identity_conflict` (the email belongs to an account linked to another
identity at this IdP), `password_only` (the provider's admin account).

When the org requires SSO, `POST /api/auth/login` answers 403 for its members (owners keep a
password unless the org turned that off).

## Levels, decisions and reasons

Every answer is decided by the trust engine (see [Trust decisions](#trust-decisions-allow-review-block)) and shown as one of three levels:

| `decision` | `level` | Meaning |
|---|---|---|
| `ALLOW` | `trusted` | Every required check ran and passed. |
| `REVIEW` | `review` | A check failed or did not run; the answer is a draft until a person approves it. |
| `BLOCK` | `reject` | A hard rule failed (a write, a table or column the role may not read, a cross join). No rows are released. |

`reasons` lists what decided it: `{code, text}`, where `code` is the name of a failed check (`contract_filters`, `authorized_columns`, `challenger_review`, `zero_result`, `known_numbers`, `concept_in_schema`, ...), `two_meanings` when the analyst and the challenger read the question two ways (`options` holds both), or `checks` on an ALLOW.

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
- Only an answer is charged: the analyst made a plan with SQL, it is not a clarifying question, and the trust engine reached a verdict on it (the query ran, zero rows included, or the policy blocked it before it ran). A `review` or `reject` verdict on such a plan is a real answer and is charged.
- Not charged, and never cached: no valid plan from the analyst, a clarifying question, a query that failed while running, and server failures (503, 504, 500). The ask is still saved; the response has `answered: false`, `credits_charged: 0` and `notice` ("No answer was produced. You were not charged." or "The analyst asked a clarifying question. You were not charged."). An answer has `answered: true` and `credits_charged` set to the price. `POST /api/ask/stream` and `POST /api/saved/{id}/rerun` follow the same rule.
- Two asks sent at the same time cannot take the balance below 0: the second gets 402 if the first already holds the last credit.

| `POST /api/ask` | `{question, database_id?, model?, thread_id?, parent_ask_id?, mode?}` |

Request. `database_id` and `model` are optional. If left out, the current values from `/api/settings` are used. `mode` is `"auto"` (default), `"direct"` (single verified SQL query), or `"investigation"` (multi-step SQL + sandboxed Python statistical analysis). Pass `thread_id` and `parent_ask_id` for follow-up questions in a multi-turn thread.

`mode`: `"auto"` (default) or `"direct"`; `"investigation"` is 400, because its multi-step answers are not trust-checked. Follow-up turns (`thread_id`, `parent_ask_id`) give the earlier turns to the agents as data.

How it is answered: the analyst agent plans one query, the independent challenger reads the question on its own and then compares, the trust engine checks the query against the org's data policy and approved contracts, runs it (read-only, row-capped) only if nothing blocks, and the evidence verifier checks the result. Approved knowledge of the database (meanings, approved examples) and the passages of the org's documents the asker may read reach the agents as data. Every answer stores a receipt.

Response (shape kept for older screens; the new fields are marked):

```json
{
  "ask_id": "a_3f9c1e2b7d", "thread_id": "a_3f9c1e2b7d", "parent_ask_id": null,
  "question": "How many accounts?", "database_id": "financial", "analysis_mode": "direct",
  "decision": "ALLOW", "level": "trusted",
  "reasons": [{"code": "checks", "text": "All 19 checks passed."}],
  "answer_text": "4,500", "columns": ["COUNT(*)"], "rows": [[4500]], "row_count": 1,
  "sql": "SELECT COUNT(*) FROM account",
  "summary": "There are 4,500 accounts.",
  "interpretation": "Number of accounts", "assumptions": [], "metric_ids": [], "clarification_question": null,
  "checks": [{"key": "authorized_columns", "name": "Permitted columns", "status": "pass", "detail": "",
              "category": "permission", "severity": null}],
  "receipt_id": "rcpt_...", "approval_status": "not_required",
  "trust": {"decision": "ALLOW", "rules_version": "trust-v1", "missing": [],
            "challenger_view": {"interpretation": "...", "alternative_interpretations": [], "...": "..."},
            "challenger_review": {"same_question": true, "findings": [], "summary": "..."},
            "verifier": {"supported": true, "answer_summary": "...", "issues": [], "needs_human_review": false},
            "calls": [{"agent": "primary_analyst", "provider": "qwen", "prompt_version": "analyst-v1", "ok": true, "error": null}],
            "dropped_contracts": []},
  "options": null, "knowledge_used": ["revenue"], "lineage": {"...": "..."}, "chart": null,
  "narrative": {"summary": "There are 4,500 accounts.", "bullets": [], "citations": []},
  "model": "qwen", "model_label": "...", "latency_ms": 3200,
  "usage": {"model_ms": 2900, "prompt_tokens": 9800, "completion_tokens": 410},
  "cache_hit": false, "cached_at": null, "created_at": "...",
  "review_id": null, "review_status": null, "chosen_option": null, "flagged": false, "flag_note": null,
  "groups": [], "attempts": [], "n_attempts": 1, "n_cannot_answer": 0, "n_failed": 0,
  "missing": null, "tables_available": null, "agreement_level": null,
  "repair_attempts": 0, "repair_notes": [], "sanity": null, "steps": [], "suggested_followups": []
}
```

Field notes:

- `answer_text`, `sql`, `columns`, `rows`: filled for `trusted` and `review` (a review answer is a draft); empty for `reject`, and when `options` is set (then the person chooses).
- `checks[].status`: `pass`, `fail` or `off` (did not run; never show it as passed). `severity` of a failed check: `block` or `review`.
- `options`: when the challenger reads the question differently and its own query also passes every deterministic check. Each is `{label, sql, columns, rows, size, answer_text, decision, reading}`; `POST /api/asks/{id}/choose` approves one.
- `clarification_question`: the analyst could not answer from this data; no query ran.
- `summary`: the evidence verifier's statement of the answer (only numbers that are in the rows).
- `receipt_id` / `approval_status`: the immutable receipt; a REVIEW receipt is `pending` until an approver decides it in the Trust Center.
- `cache_hit`: a repeated question in the same org, by the same role, with no change since to the database's knowledge, contracts or data policy, and the same set of org documents the asker may read (same revisions), is answered from the cache.
- Kept for older screens and always empty or fixed: `groups`, `attempts`, `n_attempts` (1), `agreement_level` (null), `repair_*`, `sanity`, `steps`, `suggested_followups`.

## `POST /api/ask/stream`

Same request body and credit/review semantics as `POST /api/ask`, returning `text/event-stream` Server-Sent Events:

- `event: stage` -> `{"stage": "generating" | "verifying" | "cache", "detail": "..."}`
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

The SQL is checked like an agent's: read-only, only the tables and columns the caller's role may read under the org's data policy, allowed functions only, no cross joins, the row cap. Anything refused comes back as `status: "blocked"` with the reason in `error`, and nothing runs. The same applies to the SQL of a review fix (`POST /api/review/{id}/resolve`) and to a chosen option.

`GET /api/databases/{id}/schema` and `/profile` list only the tables and columns the caller's role may read.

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

### Documents

Company documents (PDF, Markdown, plain text) that questions retrieve passages from. They belong to the org, not to one database: every question in the org can draw on the documents its asker may read. Uploading, changing access and deleting need an approver or owner (people only: API keys get 403); anyone in the org may list the documents they may read.

| Method and path | Body | Returns |
|---|---|---|
| `POST /api/knowledge/documents` | multipart: `file` (`.pdf`, `.md`, `.txt`), `title?` (default: the file name), `allowed_roles?` and `allowed_user_ids?` (comma-separated) | `202` and the document, `status: "processing"`. A document of the org with the same title (case ignored) is replaced: same id, its chunks deleted and made again. |
| `GET /api/knowledge/documents` | | `{documents: [...], can_manage, embedding_model, vector_store, limits: {max_mb, max_pages, types}}` |
| `PATCH /api/knowledge/documents/{id}` | `{allowed_roles: [], allowed_user_ids: []}` | The document. Applies to the next question at once. |
| `DELETE /api/knowledge/documents/{id}` | | `{ok, id, chunks_removed}`: the document and its chunks are gone. |

A document: `{id, title, filename, kind ("pdf", "markdown", "text"), size_bytes, pages, status ("processing", "ready", "failed"), error, chunk_count, embed_model, embed_dim, created_at, updated_at, needs_reindex, access ("org" or "restricted")}`, plus `allowed_roles` and `allowed_user_ids` for approvers and owners.

- **Access**: both lists empty means every member of the org; otherwise members whose org role (`owner`, `approver`, `analyst`, `viewer`) is listed, or whose user id is listed. User ids must be members of the org. A passage the asker may not read is never given to the agents and cannot take the place of one they may read.
- **Upload checks** (synchronous): `413` over `VERDICT_DOC_MAX_MB` (default 20) or with more than `VERDICT_DOC_MAX_PAGES` pages (default 500); `415` for another type, or when the content does not match the extension (a PDF named `.txt`); `422` for an unreadable or password-protected PDF; `400` for an unknown role or a user outside the org; `429` past `VERDICT_DOC_MAX_PER_ORG` documents (default 500).
- **Processing** (in the background): text extraction (no OCR: a scanned PDF ends `failed` with the reason), chunks of about 500 words, embedding, storing. Poll the list for `ready` or `failed` with `error`. A document still `processing` 30 minutes after upload (cut off by a restart) shows as `failed`; upload it again.
- `needs_reindex`: the document was embedded with another model than the one configured now; its passages are not used until `scripts/reindex_documents.py` runs.
- Audit events `document.upload`, `document.acl_change` and `document.delete` record the document id, mode and counts, never the title or text.
- The ask's receipt lists the chunks given to the agents in `document_passages`: `[{chunk_id, document_id, chunk_index, sha256, score}]` (no text). It is left out when no chunk was given.

## Semantic contracts

A contract is the org's approved definition of one business metric. Only **approved** contracts are given to the agents and used to check answers. Code: `verdict/api/routes/contracts.py`, `verdict/engine/contracts.py`. Tests: `tests/test_contracts.py`.

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/contracts?database_id=olist&metric_id=&status=` | | `[contract]`, by metric, newest version first. `status`: `draft`, `approved` or `superseded` (optional). |
| `POST /api/contracts` | `{database_id, contract}` | The new draft. Saving a `metric_id` again makes its next version. |
| `GET /api/contracts/{id}` | | One contract. 404 for another org's contract. |
| `POST /api/contracts/{id}/approve` | | The approved contract; the version approved before it becomes `superseded`. |
| `GET /api/contracts/export?database_id=olist&format=yaml&status=approved` | | A file (`application/yaml` or `application/json`). `format`: `yaml` or `json`. `status`: `approved` (default) or `all`. |
| `POST /api/contracts/import` | `{database_id, format, text}` | `[contract]`: every contract in the document as a new draft, or none (422). At most 200 per import. |

A contract as returned:

```json
{
  "id": "ct_…", "database_id": "olist", "metric_id": "net_revenue", "version": 3,
  "status": "approved", "created_by": "u_…", "created_at": "…", "approved_by": "u_…", "approved_at": "…",
  "contract": {
    "metric_id": "net_revenue",
    "description": "Revenue recognized for delivered orders",
    "expression": "SUM(order_items.price + order_items.freight_value)",
    "required_filters": ["orders.order_status = 'delivered'"],
    "dimensions": ["customers.customer_state"],
    "grain": "order_items.order_id, order_items.order_item_id",
    "owner": "Finance"
  }
}
```

The `contract` fields, as sent in `POST /api/contracts`. Unknown fields are refused.

- `metric_id`: lower-case letters, digits and `_`, starting with a letter.
- `grain`: what one counted row is. Either a label with the same rule as `metric_id` (`order_line`), or the column(s) that identify one row, all of one table: `orders.order_id`, or `order_items.order_id, order_items.order_item_id`. The grain check (a review, never a block) refuses a query whose joins can repeat the rows the metric adds up; it uses the table's declared primary key and unique constraints, and a key grain's table for `COUNT(*)`.
- Every expression, filter, dimension and grain is read in the database's SQL dialect (PostgreSQL `amount::numeric`, BigQuery `` `orders`.`total` ``); the same applies to a data policy's `approved_joins`.
- `description` (3 to 2000 characters), `owner` (1 to 200).
- `expression`: one SQL expression, such as `SUM(…)`. Not allowed: an alias, a subquery, `*` (except `COUNT(*)`), comments, parameters (`?`, `:name`), window functions (`OVER`), and functions outside a short allowlist (aggregates, `COALESCE`, `NULLIF`, `ABS`, `ROUND`, `CAST`, `CASE`, text and date functions; no `CURRENT_DATE`). It must use a column, or be exactly `COUNT(*)` with at least one required filter.
- `required_filters`: up to 25 conditions (`=`, `<>`, `<`, `IN`, `BETWEEN`, `IS`, `LIKE`, joined by `AND`/`OR`/`NOT`). Each part must use a column; no aggregates or subqueries; `a = a` and `1 = 1` are refused; the same filter twice is refused. Text goes in single quotes: an unqualified `"delivered"` is refused because it names a column.
- `dimensions`: up to 50 columns, `column` or `table.column`.
- `invariants` (optional, up to 10): rules the metric's values must satisfy in every result, approved with the contract:
  - `{"kind": "range", "min"?: 0, "max"?: 1}`: the value is within the bounds.
  - `{"kind": "at_most", "other_metric": "total_orders"}`: the value is at most the other metric's, in the same row.
  - `{"kind": "sum_of", "parts": ["gross_revenue"], "minus"?: ["discounts"], "tolerance"?: 0.001}`: the value equals the parts minus the `minus` metrics, within a relative tolerance.
- Every column must exist in the database. A column that is in more than one table must be written as `table.column`.

Rules:

- An `analyst` (or higher) may save a draft. Only an `approver` or `owner` (or the provider) approves; API keys never do. When the org has more than one approver or owner, the person who drafted a contract cannot approve it (403). Approving a contract makes cached answers on that database stale.
- A contract is checked against the database's schema when it is saved and again when it is approved (422 with `{"detail": {"message", "problems": ["unknown column: orders.total", …]}}`).
- Approving something that is not a draft, or a draft older than the version already approved, is 409. Only one version per metric is ever `approved`.
- Imported contracts are always new drafts: version, status and approvals in the file are ignored. YAML anchors and aliases (`&a`, `*a`) are refused.

## Trust decisions: ALLOW, REVIEW, BLOCK

Every answer from the agent pipeline ends in one deterministic decision (`verdict/engine/trust.py`), made from checks:

- `BLOCK`: a hard policy or safety rule failed (a write, a table or column the caller may not read, a cross join, a function outside the allowlist). The SQL is not run and no result is released.
- `REVIEW`: anything else failed, or a required check did not run. The result is a draft until a person approves it (see [Receipts](#receipts)).
- `ALLOW`: every required check ran and passed.

Nothing is voted: one failed check decides. A check is `{name, category, status, severity, detail}`: `category` is `policy`, `permission`, `semantic`, `execution`, `invariant`, `agent` or `evidence`; `status` is `passed`, `failed` or `skipped`; `severity` (`block` or `review`) says what a failure means.

| Check | What it checks |
|---|---|
| `read_only_sql`, `allowed_functions` | one SELECT; no write or DDL; only allowlisted functions, no table functions |
| `authorized_tables`, `authorized_columns` | every table and column read (after `*`, aliases, CTEs and subqueries are resolved) is allowed by the org's data policy for the caller's role |
| `joins` | no cross join; every join is on an approved relationship |
| `query_bounds` | a LIMIT is a positive number within the row cap (results are capped in the database regardless) |
| `contract_expression`, `contract_filters`, `contract_dimensions` | for each approved metric used: the query returns its expression as is, applies every required filter to it, and groups only by approved dimensions |
| `tautologies` | no condition that is always true or always false |
| `execution_ok`, `non_empty_result`, `complete_result` | the run succeeded, returned rows, and was not cut at the row cap |
| `invariant:<metric>:<kind>` | the metric's approved invariants hold on the returned rows (`skipped` when the other metric is not in the result) |
| `analyst_plan`, `approved_metrics`, `challenger_view`, `challenger_review`, `verifier_supported` | the agents' outputs: a valid plan citing approved metrics, an independent reading and a review without critical findings, a verifier that finds the answer supported |
| `numbers_grounded`, `verifier_consistent` | every number the verifier states is in the rows; it does not call an answer supported while a check failed |

## Three-agent run (admin only)

`POST /api/agents/run` with `{"question": "...", "database_id"?: "...", "model"?: "..."}`. 403 for analysts. It does not charge credits or save an ask; Ask moves onto this pipeline later. Code: `verdict/agents/`, `verdict/trust/`, `verdict/api/routes/agents.py`. Tests: `tests/test_agents.py`.

1. Agent 1 (primary analyst) and Agent 2 (independent challenger) run at the same time. Agent 2 records its own reading before it sees Agent 1's plan, then compares the two.
2. The trust engine checks the plan's SQL (policy, permissions, semantics). Only if nothing blocks does the SQL run: isolated, read-only, with a time limit and the row cap; then the metrics' invariants are checked.
3. Agent 3 (evidence verifier) judges the answer against the query, the contracts, the review, the checks and the rows.
4. The decision, and a receipt.

The agents see only the org's **approved** contracts and what the org's data policy lets the caller read (restricted columns are not shown). Agent 2 uses the configured second model only if it is private. Another org's upload is 404.

Returns:

```json
{
  "decision": "REVIEW",
  "reasons": ["contract_filters: required filter missing or changed: net_revenue: orders.order_status = 'delivered'"],
  "receipt_id": "rcpt_…",
  "approval_status": "pending",
  "plan": {"interpretation", "metric_ids", "dimensions", "assumptions", "sql", "needs_clarification", "clarification_question"},
  "challenger_view": {"interpretation", "metric_ids", "alternative_interpretations", "expected_filters", "risks", "sql"},
  "challenger_view_sha256": "…",
  "challenger_review": {"same_question", "findings": [{"kind", "severity", "detail"}], "summary"},
  "checks": [{"name", "category", "status", "severity", "detail"}],
  "execution": {"status", "columns", "rows", "row_count", "truncated", "error", "elapsed_ms"},
  "verifier": {"supported", "answer_summary", "issues": [{"kind", "detail"}], "needs_human_review"},
  "calls": [{"agent", "prompt_version", "provider", "prompt_sha256", "attempts", "ok", "error", "started_at", "finished_at"}],
  "dropped_contracts": ["draft_metric: not approved"]
}
```

`execution` is `null` when the query was not run, and always `null` for `BLOCK`. Any agent part can be `null` when an earlier step failed (the agent is in `calls` with `ok: false` and its `error`).

## Receipts

Every trust decision stores an audit receipt for the org. It holds hashes instead of raw data where a hash is enough: the question, SQL and rows are hashed (rows are never stored); versions, checks and the decision are stored as they are. Receipts cannot be edited or deleted (the database refuses); a `REVIEW` receipt starts `pending` and is approved or rejected once. Code: `verdict/api/routes/receipts.py`, `verdict/trust/receipts.py`. Tests: `tests/test_receipts.py`.

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/receipts?approval_status=&limit=100` | | `[receipt]`, newest first. Approvers and owners (and the provider) see the org's; others see their own. `approval_status`: `pending`, `approved`, `rejected`, `not_required`. |
| `GET /api/receipts/{id}` | | One receipt. 404 for another org's, or (for a member) another person's. |
| `POST /api/receipts/{id}/resolve` | `{approve: true\|false, note?}` | The receipt, `approved` or `rejected`. Approver or owner (or the provider) only, never an API key (403); not the person who asked when the org has another approver or owner (403); 409 if it is not pending. |

A receipt: `{id, user_id, ask_id, decision, approval_status, approved_by, approved_at, approval_note, created_at, payload_sha256, payload}`. `payload_sha256` is SHA-256 of `payload` as compact JSON with sorted keys. `payload`:

```json
{
  "receipt_version": 1, "requester": {"org_id", "user_id"}, "database_id", "dialect",
  "question_sha256", "schema_sha256", "policy_sha256",
  "contracts": [{"metric_id", "version", "sha256"}],
  "agents": [{"agent", "provider", "prompt_version", "prompt_sha256", "attempts", "ok"}],
  "challenger_view_sha256", "sql_sha256",
  "result": {"status", "row_count", "truncated", "columns", "rows_sha256"},
  "checks": [{"name", "category", "status", "severity", "detail"}],
  "decision", "reasons", "rules_version"
}
```

## `POST /v1/verify` (external verification API)

For any agent or application: send a question and a candidate SQL, get the trust decision. Outside `/api`, same credentials (an API key or a login token); the org and role come only from the credential. Needs the `verify` permission (analyst and up).

```json
POST /v1/verify
{"question": "What was net revenue last quarter?", "database_id": "olist",
 "candidate": {"type": "sql", "content": "SELECT ...", "metric_ids": ["net_revenue"]},
 "mode": "full", "context": {"source": "internal_analytics_agent"}}
```

- Unknown fields are 422, so a body cannot name an org. `candidate.type` is `sql` (up to 20,000 characters); `metric_ids` are the approved metrics the candidate claims to compute (their contracts are then checked).
- `mode`: `full` (default: the independent challenger and the evidence verifier run too; needs a configured model, else 503) or `deterministic` (no model; the agent checks are then not required).
- `context`: up to 10 labels for your own records (keys up to 50, values up to 200 characters); stored in the receipt, never used for access.
- 404 for a database the caller's org may not use. 429 when the caller, or their org as a whole, sends too many in a minute. 503 when the server is busy.

```json
{"verification_id": "ver_...", "decision": "REVIEW",
 "summary": "Needs review: contract_filters: required filter missing or changed: ...",
 "reasons": ["contract_filters: ..."],
 "checks": [{"name": "read_only_sql", "category": "policy", "status": "passed", "severity": "review", "detail": ""}],
 "requires_human_review": true, "receipt_id": "rcpt_...", "mode": "full", "latency_ms": 840}
```

The response never holds the query's rows: failed invariant and execution details are summarized ("the result breaks this approved invariant"); the org's receipt keeps the full detail.

### Python client

[`clients/python/`](../clients/python/README.md) is a typed client for this endpoint (`verdict-client`, depends only on `httpx` and `pydantic`), with sync and async variants. It also covers `POST /api/ask`, `GET /api/asks/{id}`, `GET /api/receipts/{id}` and `GET /api/databases`.

```python
from verdict_client import VerdictClient

client = VerdictClient("http://localhost:8000", api_key=os.environ["VERDICT_API_KEY"])
v = client.verify(question="How many orders are there?", sql="SELECT COUNT(*) AS n FROM orders",
                  database_id="demo_shop", mode="deterministic")
v.decision, v.checks, v.receipt_id
```

Field names are the ones above. Each error status has its own exception (`AuthError` for 401/403, `NotFound`, `Conflict`, `ValidationError` for 422, `RateLimited`, `ServerError` for 5xx); only 429 and 503 are retried, honouring `Retry-After`. The key never appears in logs, exception messages or `repr`.

## Organization: members, API keys, data policies

| Method and path | Who | Body | Returns |
|---|---|---|---|
| `GET /api/org` | anyone | | `{org: {id, name}, role, permissions, roles}` |
| `GET /api/org/members` | owner | | `[{id, name, email, org_role, active, created_at}]` (API keys not listed) |
| `POST /api/org/members` | owner | `{name, email, password, role}` | the new member; 409 if the email has an account |
| `PUT /api/org/members/{id}` | owner | `{role?, active?}` | the member. 403 on your own account; 409 when it would leave the org without an active owner |
| `GET /api/org/api-keys` | owner | | `[{id, name, prefix, user_id, created_by, created_at, revoked_at, last_used_at}]` |
| `POST /api/org/api-keys` | owner | `{name, role: "analyst" \| "viewer"}` | the key row plus `key` (shown once; only its hash is stored) |
| `DELETE /api/org/api-keys/{id}` | owner | | the revoked key; its requests are 401 from then on |
| `GET /api/databases/{id}/policy` | owner | | `{database_id, custom, policy}` |
| `PUT /api/databases/{id}/policy` | owner | a policy | the saved policy; 422 `{message, problems}` for an unknown table, column, role or join |
| `GET /api/databases/{id}/access` | anyone | | `{database_id, role, max_rows, tables: {table: [columns]}}`: what the caller may read |

Single sign-on settings (owner; see docs/DEPLOYMENT.md, "Single sign-on"):

| Method and path | Who | Body | Returns |
|---|---|---|---|
| `GET /api/org/sso` | owner | | `{settings: {auto_join_role, require_sso, owner_password_fallback}, domains: [...], providers: [...]}` |
| `PUT /api/org/sso` | owner | `{auto_join_role: null \| "viewer" \| "analyst", require_sso, owner_password_fallback}` | the settings. 422 for any other role; 409 to require SSO when no provider is configured, or to turn off the owners' password before you have signed in with SSO |
| `POST /api/org/sso/domains` | owner | `{domain}` | `{id, domain, verified, verified_at, txt_name, txt_value, ...}`: publish the TXT record, then verify. 409 if the org added it already |
| `POST /api/org/sso/domains/{id}/verify` | owner | | the domain, verified. 409 if the TXT record is missing or another org verified the domain |
| `DELETE /api/org/sso/domains/{id}` | owner | | `{ok: true}` |
| `GET /api/org/invites` | owner | | `[{id, email, org_role, created_at, expires_at, accepted_at, accepted_by, revoked_at}]` |
| `POST /api/org/invites` | owner | `{email, role}` | the invite (7 days; a new one replaces an open one for the same email). 409 if the email has an account |
| `DELETE /api/org/invites/{id}` | owner | | `{ok: true}`; 404 if unknown, used or revoked |

A data policy (`verdict/trust/policy.py`):

```json
{"tables": {"customers": {"roles": [], "restricted_columns": {"email": ["owner"]}},
            "payroll": {"roles": ["owner", "approver"], "restricted_columns": {}}},
 "default_allow": true,
 "approved_joins": ["orders.customer_id = customers.customer_id"],
 "max_rows": 1000, "allow_cross_join": false}
```

`roles` empty means every member; `restricted_columns` lists who may read a column (an empty list: nobody). Table and column names are compared case-blind and may appear once. With no `approved_joins`, the database's known relationships are used. Saving a policy makes cached answers on that database stale.

## Agent roster (which model plays each role)

Every ask, verify and agents run resolves a model per role: the org's active profile, else the
deployment settings (`VERDICT_AGENT_*_MODEL`), else the requested model. The response's checks
include `agent_independence` (pass, fail → REVIEW, or off when the policy does not require it, naming
the shared model). The receipt's `payload.agent_roster` is `{source, independence, roles: {analyst,
challenger, verifier: {model, vendor, private}}}`, and each `payload.agents[]` entry has
`output_sha256` and `transient_retries`. A configuration that breaks the policy (disallowed vendor,
non-private verifier when rows must stay private, unknown model) is refused with **409** before any
model is called; nothing is charged.

## Tenant intelligence profiles

| Method and path | Who | Does |
|---|---|---|
| `GET /api/profiles` | members | `{profiles: [...], prompt_versions}`; each profile has `version, status (draft/approved/active/retired), config, config_sha256, evaluation_summary, gate: [reasons it may not be approved yet]` |
| `POST /api/profiles` | owner | `{config, notes?}` → a new draft. `config`: `{agents: {analyst?, challenger?, verifier?: model_id}, independence: off/challenger/all, allowed_vendors?: [..], rows_to_private_models_only?, retrieval?: {enabled, max_passages}, adapter?: {model_id, base_model, training_run, dataset_sha256, training_authorization: {authorized_by (an owner), authorized_at, scope}}}`. 422 with the reason when invalid |
| `POST /api/profiles/{id}/evaluate` | approver, owner | runs the benchmark with the profile's own roster; records the result on the draft |
| `POST /api/profiles/{id}/approve` | approver, owner | 409 unless the evaluation is of this exact config on today's prompt versions with 0 false ALLOW, 0 security violations and accuracy ≥ `VERDICT_PROFILE_MIN_ACCURACY`; 403 for the drafter when the org has two approvers |
| `POST /api/profiles/{id}/activate` | owner | makes an approved profile active (the previous active one goes back to approved) |
| `POST /api/profiles/rollback` | owner | activates the newest approved version older than the active one |

## Tenant connections

| Method and path | Who | Does |
|---|---|---|
| `GET /api/connections` | members | `[{id, name, engine, created_by, created_at, last_tested_at, last_test_ok}]`. Settings are never returned |
| `POST /api/connections` | owner | `{name, engine: postgres/snowflake/bigquery/databricks, settings}`; settings validated, then encrypted. 503 without `VERDICT_SECRET_KEY`; 422 for missing or unsafe settings (e.g. a remote PostgreSQL without TLS); 409 for a duplicate name |
| `POST /api/connections/{id}/test` | owner | connects, runs `SELECT 1`, discovers the schema: `{ok, tables, error}` (credentials removed from errors) |
| `DELETE /api/connections/{id}` | owner | removes it |

A connection appears in `GET /api/databases` for its org (`source: "connection"`) and works with
`/api/ask`, `/v1/verify`, schema, profile and data-policy routes like any database; queries run
read-only through its connector in its own dialect. Another org gets 404.

## Audit log

`GET /api/audit?limit=100&action=profile.` (approvers and owners; the org's own events, newest first):
`{events: [{id, actor, action, target, detail, request_id, at}]}`. Actions: `trust.run` (decision,
database, rows, elapsed, model per role), `profile.*`, `connection.*`, `contract.draft|import|approve`,
`receipt.approve|reject`, `member.add|change`, `apikey.create|revoke`, `policy.update`,
`sso.login|link|join|refused|settings`, `sso.password.refused`, `sso.domain.add|verify|remove`,
`sso.invite.create|revoke` (refusals with no account behind them are platform events). `detail` holds
ids, counts and outcomes only. `action` must be letters and dots (422 otherwise).

## Evaluations (Model Performance)

| Method and path | Who | Returns |
|---|---|---|
| `GET /api/evaluations/suites` | anyone | `[{id: "shop-v1", cases, categories}]` |
| `GET /api/evaluations` | anyone in the org | runs, newest first: `[{id, suite, created_at, user_id, summary}]` |
| `GET /api/evaluations/{id}` | anyone in the org | one run with `cases: [{id, category, expected, decision, correct, semantic_ok, restricted_released, latency_ms, reasons}]` |
| `POST /api/evaluations/run` | approver, owner | `{suite?: "shop-v1", agents?: "scripted" \| "live"}` -> the stored run |

`summary`: `{agents, cases, accuracy, false_allow_rate, false_block_rate, review_rate, semantic_accuracy, security_violations, latency_ms_mean, latency_ms_p95, tokens, cost, by_category, decisions}`. `scripted` runs Agents 2 and 3 from fixtures (repeatable, free: it measures the trust engine and how agent evidence is combined); `live` uses the configured model. Code: `verdict/eval/benchmark.py`.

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
| `GET /api/health` | `{ok, app_db, app_db_engine, databases: {id: available}, models: {id: reachable}, trust_rules, results_ready}`. `databases` lists only the preloaded ones. |
| `GET /health` | No login. `{status: "ok" \| "degraded", database: "ok" \| "down", trust_rules}`; 503 when the app database is down. For load balancers. |
| `GET /ready` | No login. `{ready, checks: {database, migrations, models, secrets}}`; 503 unless every check passes. For orchestrator readiness probes. |
| `GET /metrics` | Prometheus text format (no login unless `VERDICT_METRICS_TOKEN` is set, then `Authorization: Bearer <token>`; 404 when `VERDICT_METRICS=off`). Counters `verdict_http_requests_total{method,route,status}`, `verdict_trust_decisions_total{decision}`, `verdict_agent_calls_total{agent,outcome}`; histogram `verdict_http_request_duration_seconds{route}`; gauges `verdict_db_pool_*` (PostgreSQL). `route` is the route template, never a path with ids. |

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
