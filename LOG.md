# LOG

Build log. One entry per working day: what was built, what broke, how it was fixed, and why each decision was made.

## 2026-09-15 · Day 2
- Repo scaffold created (package layout, pyproject, pytest, docs skeleton).

## 2026-10-01 · Day 8
- Wrote `verifier/types.py`: `ExecutionResult` and `VerificationResult`, both frozen.
- Wrote `execute_query` v1 (`verifier/execute.py`). Not safe yet, no timeout yet (Day 9, Day 10).
- Wrote `tests/fixtures.py` (tiny 3-student DB with one deliberate NULL) and `tests/test_execute.py` (4 tests). `pytest -q`: 5 passed.
- Decided: failure is a returned value, never an exception. One bad query must not kill a long training run.
- Decided: empty result = `ok`. Zero rows can be the right answer ("who failed?" when nobody failed). Treating it as an error would punish the model for being right.
- Decided: `MAX_ROWS = 10,000`. A runaway join could return millions of rows and eat all the RAM. 10,000 is far above any real gold answer.
- Decided: five statuses, not just ok/fail. In Week 3 bad SQL, dangerous SQL, and never-ending SQL must be counted separately.
- Connection is closed in `finally`, so failed queries don't leak file handles.

## 2026-10-01 · Day 9
- Wrote `verifier/safety.py` with three layers: keyword filter, read-only URI, authorizer callback.
- `execute_query` now opens a safe connection and returns `blocked` when SQLite refuses. Added `use_first_pass_filter` flag and a `crashed` catch-all. Timeout left for Day 10.
- Wrote `tests/test_safety.py`: 10 attacks (incl. a DELETE hidden in a CTE). `pytest -q`: 27 passed.
- Decided: the keyword blacklist is layer 1 only, NOT the real control. Writes hide inside CTEs/subqueries, and it blocks innocent SQL (`WHERE name != 'drop'` is blocked; a test shows this).
- Real controls = read-only URI (`mode=ro`) + authorizer (only SELECT/READ/FUNCTION/RECURSIVE allowed). All 10 attacks still blocked with layer 1 switched off.
- Tested that the database is actually unchanged after an attack, not just that we said no.
- Found: SQLite uses two denial messages. 9 attacks say "not authorized", VACUUM says "authorization denied". Missing the second would log an attack as a plain syntax error and corrupt the Week 3 audit counts.

## 2026-10-01 · Setup note
- The plain `python` command on this machine is 3.14, but the project needs 3.11 or 3.12 (see `pyproject.toml`).
  Always use the project venv: `.venv\Scripts\python -m pytest -q`.
- Installed `sqlglot` (a SQL parser) into the venv and added it to `pyproject.toml`. Needed on Day 11.

## 2026-10-01 · Day 10: stop queries that never end
**Why:** the model will sometimes write a query that runs forever. Without a stopper,
one such query freezes the whole training run.

What I built: two stoppers, each covering the other's weak spot.
- **Stopper A, the timer** (`attach_deadline` in `safety.py`). SQLite calls a small function
  every 1,000 steps; once the time limit is passed, it says "stop". Fast, runs inside Python.
  Weak spot: it can't stop something stuck deep inside SQLite's C code.
- **Stopper B, a killable child process** (`pool.py`, `execute_isolated`). The query runs in a
  separate process. If it isn't done in time, we ask it to stop (`terminate`), then force it
  (`kill`). Nothing can refuse a kill. Weak spot: slower, about 0.1 to 0.3 s to start a process.
- `execute_query` now takes `timeout_s` (default 5 s) and returns status `timeout` when the timer fires.

Decisions and why:
- `check_every = 1000`: smaller = Python called too often (slow); larger = a tight loop runs longer before we notice.
- The database is opened **inside** the child process. SQLite connections can't be copied
  between processes; passing one in breaks, sometimes silently.
- `spawn`, not `fork`: the only option on Windows, and it means the same behaviour on the Linux GPU box.
- We wait on the answer queue, not on the process, so we don't wait for the child's shutdown when the answer is already there.
- `finally` always kills a leftover process, so no "zombie" processes pile up.
- **Which one to use where:** training uses `execute_query` (fast). The audit and evaluation use `execute_isolated` (sure).

Result: an infinite query stops in ~1.0 s in-process and ~1.4 s in a child process. 30 tests pass. No leftover python processes.

## 2026-10-01 · Day 11: decide right vs wrong (`compare.py`)
**Why:** this is the most important function. If it says "correct" when the answer is wrong,
the model is trained to give wrong answers.

The rules, and why:
- **Row order only matters if the gold query has `ORDER BY`.** Without `ORDER BY`, SQL promises no order,
  so punishing a different order punishes nothing real.
- **`ORDER BY` is found with a parser (sqlglot), not a text search.** `'order by'` inside a string, or
  an `ORDER BY` in a subquery/CTE, doesn't control the final order. Same lesson as Day 9:
  never text-search a structured language.
- **`94` = `94.0`.** Same number. Numbers are rounded to 4 decimals before comparing.
  Rounding (not "close enough") so values can go into a `Counter`.
- **`NULL` ≠ `''`.** NULL means "unknown", `''` means "known to be empty". Mixing them hides real bugs.
- **Duplicates count, so `Counter`, not `set`.** A set would say `[94, 94, 71]` = `[94, 71]`.
- **Column order doesn't matter.** `SELECT name, score` and `SELECT score, name` answer the same question.
- **Trailing spaces are ignored** (`"Priya "` = `"Priya"`): that's messy data, not a SQL mistake.
- `True` is checked before numbers, because in Python `True` counts as the integer 1.
- Values get a tag (`("null",)`, `("num", 94.0)`, `("str", "Priya")`) so NULL can never accidentally equal "null", 0 or False.
- If the **gold** query fails, the verdict is `invalid` with reason `GOLD FAILED`, not blamed on the model.
  Counting these is the Week 3 benchmark audit.

## 2026-10-01 · Day 12: try to break my own verifier
**Why:** "I built a verifier" means little. "I attacked it, and here's what broke" shows real skill.

- Wrote the adversarial suite in `tests/test_compare.py`: 30 comparison cases (formatting, NULL/empty,
  duplicates, shape and types, ORDER BY edge cases, gold failures), plus 6 ORDER BY detection cases.
  Together with Day 9's 10 attacks and Day 10's runaway queries: 69 tests, all passing.
- The guide's cases all passed first time, so I added my own cases. Those found real bugs:

**REAL BUGS FOUND:**
1. **(Day 9) SQLite has two refusal messages.** 9 attacks say "not authorized", VACUUM says
   "authorization denied". Missing the second would count an attack as a plain syntax error.
2. **Values swapped between rows were judged correct.** To ignore column order, the first version
   sorted the values inside each row separately. So `[(1,2), (2,1)]` turned into `[(1,2), (1,2)]`
   and matched a gold answer that is clearly different.
   Fix: try each possible column order, applied **the same way to every row**.
3. **That fix made wrong answers very slow.** A wrong 6-column, 10,000-row answer took **22 seconds**
   (it tried all 720 column orders). Wrong answers are the most common case in training, so this
   would have crushed training speed. Fix: a quick pre-check. A column can only match a column
   that holds exactly the same values. Now **0.1 seconds**.

**Known gaps, written as tests on purpose (so they're visible, not hidden):**
- `SELECT 'Priya', 94` (just printing the answer) is marked correct. That's reward hacking.
  Fix is in **Week 6**: re-run the query on a changed copy of the database.
- Rounding edge: 0.00005 vs 0.00004 disagree after rounding. Accepted.
- With more than 6 columns, other column orders are not tried (too slow). Accepted, BIRD answers are rarely that wide.

## 2026-10-01 · Day 13: turn the verdict into a training score (`train/reward.py`)
**Why:** in Week 4 the training library (TRL/GRPO) hands over a batch of model answers and expects
one number for each. Building that shape now means Week 4 just plugs in.

The scale, and why:
- **1.0** = ran and the answer matched gold.
- **0.1** = ran but the answer was wrong.
- **0.0** = didn't run (error, blocked, timeout).
- **The 0.1 is the important part.** At the start almost every answer is wrong. If everything scored 0,
  GRPO would have nothing to compare, the model would learn nothing, and the loss curve would still
  look normal. 0.1 vs 0.0 gives a difference from day one.

Decisions and why:
- `extract_sql` takes the **last** ```sql block: models often try something, then give the final answer at the end.
- A **module-level class**, not a nested function: nested functions can't be pickled, and training sends
  this object to other processes. A test checks it pickles.
- **Threads, not processes**, for scoring a batch: SQLite lets threads run truly in parallel, and threads are much cheaper.
- The gold query skips the keyword doormat: gold is trusted, and our own filter must not refuse it.

Result: the reward test returns exactly `[1.0, 0.1, 0.0, 0.0]` for right / wrong / broken / attack. 74 tests pass.

## 2026-10-01 · Day 14: write-up
- Wrote `verdict/verifier/README.md`: what each file does, plus plain answers to the 7 "why" questions
  (blacklist vs real controls, row vs column order, why open the DB inside the child, Counter vs set,
  the 0.1 reward, known gaps, and the bugs the tests found).
- Final state: **74 tests passing**, no leftover processes, ₹0 spent, no GPU used.
- Week 2 verifier is done. Next is Week 3: run it on BIRD and audit the gold answers.

## 2026-10-01 · Prepared the verifier for GitHub
- Rewrote code comments and docstrings in a neutral technical style. Removed course-plan references
  ("Day 12", "Week 6") from the code, since a reader of the repo doesn't have the plan. The plan lives in this log.
- Rewrote `verdict/verifier/README.md` as reference documentation: modules, usage, design rules, defects found, known limits.
  Checked the usage example on a real BIRD database (`california_schools`, 17,686 rows, verdict `correct`).
- Updated the project README status table: the verifier and reward are done; the rest is still stubs.
- No logic changed. `pytest -q`: 74 passed.

## 2026-10-03 · Tested the verifier by hand
- Added `scripts/play_verifier.py`: rebuilds the test database at `scratch/tiny/tiny.sqlite`, prints both
  tables, then lets me type SQL and see status, rows, verdict and score. `--demo` runs six fixed examples.
- Tested the verifier by hand on the mock database with it, predicting each result on paper first.
- Example: a typo (`ORDER BY name DES`) came back as status `error`, verdict `invalid`, score 0.0.
  The message `near "DES": syntax error` is written by SQLite itself; `execute.py` only reads the message
  and sorts it into a status (interrupted = timeout, not authorized / readonly = blocked, anything else = error).
- Understood: the verifier needs a gold query to say "correct". With a real user there is no gold, which is
  why the project later estimates confidence from several attempts agreeing.

## 2026-10-03 · First look at real BIRD gold queries
- Ran 60 random BIRD dev gold queries through `execute_query` (gold mode, 30 s limit): all 60 `ok`, none empty.
- 4 of the 60 took 2 to 4 seconds (slowest: question 530, 3.9 s). The default limit is 5 s.
- Consequence for Day 15: gold queries need a bigger time limit, or slow but valid gold answers will be
  wrongly counted as GOLD FAILED. Gold results should be run once and cached, not re-run in every training step.

## 2026-10-03 · BIRD loader (left over from Day 6)
**Why:** every later step (caching gold results, the audit, training, evaluation) reads BIRD. One loader
means they all read it the same way, with the same paths and the same checks.

- `verdict/data/loaders.py`: `load_bird_dev()` returns a list of `BirdTask`
  (question_id, db_id, question, evidence, gold_sql, difficulty, db_path).
- Paths come from `verdict/config.py` (`dev_json()`, `db_path()`), never hard-coded, so the data can move
  with `VERDICT_DATA_ROOT`.
- `data_root` can be changed, so the same questions can later point at perturbed database copies (Week 6).
- Decided: the loader **raises** on bad data, unlike the verifier. A missing field, unknown difficulty,
  duplicate id or missing database file should stop a run at the start, not show up later as thousands of
  failed queries. All missing databases are reported in one message.
- Text is trimmed of surrounding whitespace. 148 questions have an empty `evidence` hint; kept as `""`.
- `tests/test_loaders.py`: 6 tests on a fake `dev.json` (run in CI, no BIRD needed) + 1 test on the real
  data that checks 1,534 questions, 11 databases, 925 / 464 / 145 by difficulty (skipped if BIRD is absent).
- `pytest -q`: 81 passed.

## 2026-11-18 · Frontend
- Set up the frontend in `frontend/`: React + Vite + TypeScript + Tailwind, with react-router. `npm run build` passes.
- Decided: colours are black `#030407`, cobalt `#1558C9`, acid lime `#D4FF24`. Cobalt is for buttons and the active tab. Lime is for small highlights only, so it is never confused with the Green level.
- Built the intro page (`/`): what Verdict does, three original robots (base, SFT, GRPO), and the four outcomes. No numbers on it.
- Added the top bar for the working pages (manager/analyst switch hides Inbox and Knowledge). Other pages are placeholders for now.
- Colour test pages kept in `frontend/design-lab/`.
- 2026-11-19: Switched the frontend to the trust-layer brief. Analyst is the only user (no manager view). Three levels: Trusted, Review, Reject; "two meanings" and "not in the data" are reasons. Intro page now has the headline, one checked example (marked as an example), the flow diagram, and empty tested-number slots. Robots moved to the Model Arena page. Inbox renamed Review queue.
- 2026-11-19: Intro page: animated hero text, handshake picture (analyst and Verdict), animated "how a verdict is made" story. Model Arena: three distinct robots (grey boxy base, cobalt SFT, lime Verdict robot for SFT+GRPO); "Run all three" makes them think, type SQL, answer, then the checker stamps CORRECT or WRONG and they react. Uses mock answers in src/lib/arenaMock.ts until GET /api/arena exists.
- 2026-11-19: Built the Ask page and the Evidence panel (Trusted / Review / Reject, reasons first, answer and SQL below, two-meanings picker, not-in-the-data view, flag a Trusted answer as wrong, recent questions). All API calls go through frontend/src/lib/api.ts; mock mode is on until the backend exists (set VITE_USE_MOCK=false to use /api). Removed the old empty screen stubs from the first plan.

## 2026-11-19 · Backend
- Built the API server (verdict/api/): every endpoint in docs/API.md, the new contract. Plan section 8 now points there. Levels are trusted / review / reject with a list of reasons, matching frontend/src/lib/types.ts.
- New engine parts: ambiguity.py (two-meanings split and plain labels from the SQL difference), knowledge.py (meanings, TF-IDF similar examples, conflict with near-identical approved answers), checks.py (the 7 checks; a check that did not run shows "off"), final_verdict in trust.py, OpenAICompatWriter in llm.py (vLLM and Ollama).
- App database verdict/store/db.py writes data/app.db (asks, review queue, knowledge, settings). Ignored by git.
- Decided: the agreement levels in trust.py (green/yellow/red) stay unchanged for calibration; the prompt is byte-identical to before when there is no saved knowledge, so evaluation numbers and caches stay valid.
- docs/DEPLOYMENT.md: the three setups (building, demo day on the laptop offline, shareable link).
- Waiting on: Olist file at datasets/olist/olist.sqlite (Data chat), a Qwen server address (Training chat), measured thresholds and results.json with tested_trust (Evaluation chat).
- pytest -q: 258 passed, 3 skipped.
- 2026-11-19 (Frontend): Types now follow docs/API.md. Built the Trust Receipt (lineage, checks, export CSV/SQL/receipt, save, event log), Review queue and Review detail (edit and run SQL, approve/fix/reject, save meaning and known number), History and Saved. Top bar uses the plan's page groups and a live review count. Mock now runs the learning loop: 'orders delivered late in 2018' is Review, after approval a similar question is Trusted.
- 2026-11-25 (Backend): Accounts and credits (bcrypt passwords, hashed login tokens, credit ledger, provider panel, 402 on no credits, failed asks not charged, two asks at once cannot go below 0); asks, review items and saved answers belong to their user (404 for others); /api/saved, /asks/{id}/events, /api/arena/models, own or outside models; receipt checks honest (status info; Safe never a tick; no Matches pass without a comparison). Verifier note for its owner: the keyword filter blocks REPLACE() and strings like 'delete'. pytest: 282 passed, 4 skipped.
- 2026-11-25 (Training): Added docs/TRAINING_STATUS_FOR_BOOK.md (training facts for the study book, each with date and source; not-run and unclear items marked) and updated the runbook status table (section 10).
- 2026-11-26 (Backend): First real asks through Ollama (base qwen2.5-coder:1.5b Q4_K_M, laptop i5-1135G7, 7.7 GB RAM, CPU only) on BIRD financial: 8 attempts take 11-25 s per question (model 8-21 s, SQL 3-5 s); 4 attempts 13-25 s before the localhost fix. Using 127.0.0.1 instead of localhost saves about 2 s per call on Windows; now the default. Answer cache (cache_hit, invalidated by any knowledge change), provider asks free, scripts/warm_cache.py for demo questions. CI fixed (verifier pool close race). pytest 294 passed.
- 2026-11-26 (Backend): Live Model Arena run (own model free, outside models behind VERDICT_ARENA_OUTSIDE, charged only when called, cached). Databases offered come from VERDICT_DATABASES: default olist plus four hard BIRD dev databases (financial, formula_1, european_football_2, card_games), each with a description. Real asks with base Qwen: formula_1 trusted in 34 s, european_football_2 review in 63 s; card_games queries timed out on a cold file (4.2 s first read, 0.15 s after), so the server now reads the database files once at start. Limits for a public server (private uploads, ask time limit, ask rate and concurrency limits, plain errors, provider-only settings and knowledge deletion).
- 2026-11-26 (Training): Training docs cleaned: no more mentions of deleted files or of AI helpers; runbook laptop step now uses `ollama run verdict-qwen "SELECT 1"` and VERDICT_QWEN_MODEL=verdict-qwen, with the q8_0 reason. GGUF export and copy of college PC results still to be done on the college PC.
- 2026-11-26 (Data and demo): Built datasets/olist/olist.sqlite (8 tables, clean names, types, declared foreign keys, 0 key problems; demos/olist/build_olist.py and README). Demo questions for the 5 databases with hand-checked SQL (demos/questions/, EXPECTED.md, datasets/olist/demo_questions.txt), demo-day script (demos/07-demo-day.md). Trial with base Qwen on olist: 5 of 6 simple questions right and Trusted, 'canceled' Trusted but wrong (0, wrote 'CANCELED'), learning loop did not turn Reject into Trusted (demos/questions/TRIAL-BASE-26NOV.md). Cache not filled yet: waits for verdict-qwen on the laptop.
- 2026-11-26 (Frontend): Mock mode removed (mock.ts, accountMock.ts, arenaMock.ts deleted); every call goes to /api, optional VITE_API_BASE for a separate API host, vercel.json for the single-page fallback. Database picker from /api/databases (kept in localStorage, unavailable ones greyed out), sent as database_id on ask, SQL run, knowledge and arena. Server error text shown as is with a short title for 401/402/403/429/503/504. New pages from the real API: Data (databases, tables, upload, provider-only server defaults), Metrics (meanings), Knowledge (examples and known numbers; delete only for the provider), Trust Report (404 shows Results not ready yet); Arena live run, saved runs and scoreboard; receipt shows info as neutral, NOT RUN for off, cache line, lineage and event log. Landing: unmeasured Trusted claim and wrong database names removed. Walked through on the real backend at localhost:8000 with base qwen2.5-coder:1.5b: signup, asks on olist and financial, fix and approve, similar question, save, provider adds credits, Arena run. Notes for Backend: GET /api/databases takes about 15 s; /api/health says qwen reachable when the Ollama model name is missing.
- 2026-11-29 (Port): Took the useful parts of the akash/verdict fork (cut from 3520a73) without changing how an answer is judged. New: live stages while a question is checked (POST /api/ask/stream, stops the model calls when the page closes), follow-up questions in one thread (/api/threads), suggested follow-ups, charts (AutoChart), summaries whose numbers point at result cells, a sanity check (join fan-out, out-of-range values, SQL that reads no table) that moves Trusted to Review, a "not in the data" check for a short list of outside metrics, sqlglot-based SQL safety, Parquet upload and upload delete, read-only SQL workbench and schema profile on Data, answer cache panel on Admin, health dot in the sidebar, saved-question monitors (run on "Check due"), optional DuckDB and PostgreSQL connectors, a 24-case offline benchmark (scripts/eval_v1.py), Dockerfile and CI jobs for frontend and Docker. Kept as before (opt-in only): Qwen training prompt (VERDICT_QWEN_PROMPT_STYLE=qwen), 8 parallel requests to Ollama (VERDICT_QWEN_MAX_PARALLEL), self-repair after a failed or empty answer (VERDICT_AUTO_REPAIR=on), the monitor loop (VERDICT_MONITOR_LOOP=on), schema profile in the prompt, varied prompts per attempt. Multi-step investigation runs only when picked (Investigate) and is never Trusted, because no attempts are compared. Not taken: the new landing copy and README, the free Arena for analysts, the 30 s GRPO reward timeout default, the time-relative skip in the conflict check. A 0 from a filtered COUNT stays the zero-answer rule; it does not change the agreement level. pytest: 372 passed, 6 skipped. eval_v1 offline: 24/24. Frontend lint: 0 warnings.
- 2026-11-29 (Frontend): The landing page animation (FlowStory) and the "Try:" example questions on Ask and Model Arena are back. Switching pages no longer loses work: Ask, Model Arena, review SQL, saved re-runs and monitor checks, uploads and "Check again" now run from one workspace above the router (frontend/src/lib/workspace.tsx), each with a Cancel button, a timer counted from its start and the database it was started on. Drafts and finished results survive a page refresh (sessionStorage per user); work that was running when the page reloaded shows as stopped. The sidebar shows a pulsing dot while a page's work runs and a solid dot when it finished while another page was open. Logout or a 401 stops everything and clears the stored state. Cancel stops the work on the server only for Ask (the stream closes); Arena, SQL runs, re-runs and checks finish on the server and the page says so. Checked in a browser with the trained Qwen on olist: a question kept its stages and timer across History and Data and its answer was there on return; an Arena run survived a page change and Cancel stopped it; a review draft survived a page change; a refresh and a logout both stopped the running question, which the server then did not save. Frontend lint: 1 warning, in the restored FlowStory.tsx.
- 2026-11-30 (Audit fixes): Five problems from the 29 Nov audit, checked against the current code first.
  - Shared knowledge: meanings, approved examples and known numbers go into every user's prompt, and any account could write them on the shared databases, which could make all 8 attempts agree on a wrong answer. Now only the provider writes knowledge on a shared database; an analyst writes it only on their own uploads. An analyst's approve/fix still closes their own review item, but is not added to the knowledge (`knowledge_saved: false`), and asking to save a meaning or known number there is a 403 before anything changes. `/api/databases` says `knowledge_editable`, and the Review, Ask and Knowledge screens hide the save controls when it is false. The tests that expected analysts to write shared knowledge were changed; 8 new tests.
  - Scorers: BIRD's official rule now lives in `verdict/eval/bird_official.py` (`bird_set_v1`), next to the project's `compare_results_v1`; the trust run uses the same function. `scripts/rescore.py` re-ran every saved dev answer: project scorer SFT 666, GRPO v1 679, GRPO v2 686 (all three reproduce the saved counts exactly); BIRD's rule 710 (46.3%), 727 (47.4%), 731 (47.7%). About 50 answers per model are right under BIRD's rule and wrong under ours (duplicate rows), and 5-6 the other way (column order). Results in `results/rescore/`. Fixture tests pin each kind of disagreement.
  - SQL safety: for Postgres and DuckDB, which have no SQLite authorizer, the filter now fails closed (`read_only_problem`): SQL that cannot be parsed or translated is refused, so is more than one statement, anything but a plain query, and functions that read files, sleep, change settings or run text as a query. The traced `COMMIT; ...` path is refused before a connection opens. Postgres is visible to the provider only. SQLite keeps its fail-open first pass on purpose (mode=ro and the authorizer stand behind it).
  - Uploads: bodies are size-limited before they are read and before the login check (1 MB JSON, 51 MB upload; 413), and the upload route is refused before reading when uploads are off. Files are parsed in a separate process stopped after 120 s (memory limit on Linux), with limits on rows (1M), columns (500), sheets/tables (50), cells (20M) and the unpacked size of an .xlsx (300 MB). Per-user quota (20 files, 500 MB; not the provider). Uploads expire after a week by default (was never). Deleting an upload now removes its asks, review items, events, saved entries, cached answers and knowledge; the credit ledger keeps its amounts without the question text. CSV exports put a ' before text starting with = + - @.
  - Investigation mode (SQL plus model-written Python) is off unless VERDICT_INVESTIGATION=on, and the Ask screen no longer offers it; monitors skip saved investigations while it is off.
