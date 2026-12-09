# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `1.x` | Yes |
| `< 1.0.0` | No |

## Security Architecture

Verdict runs AI-generated SQL and analytics code. The SQL side has real controls that act inside the database engine. The Python side lowers the risk but is not a security boundary (see its entry below).

- **SQL Sandbox (`verdict/verifier/`):** candidate SQL passes `sqlglot` AST inspection (`looks_dangerous()`), runs inside an isolated spawned subprocess, opens SQLite strictly read-only (`mode=ro`), and installs a SQLite authorizer restricting operations to `SELECT` and read-only scalar functions under strict timeouts. For SQLite the AST check is only a first sieve: it lets unparseable SQL through on purpose, because the read-only file and the authorizer are the real controls.
- **PostgreSQL connector (`verdict/connectors/postgres.py`):** off unless `VERDICT_POSTGRES_DSN` is set, and then visible to the provider (admin) only. Postgres has no SQLite authorizer, so its filter fails closed (`read_only_problem()`): SQL that cannot be parsed or translated is refused, as is more than one statement, anything that is not a plain query, and functions that read files, sleep, change settings or run text as a query. Queries then run in `SET TRANSACTION READ ONLY` with a statement timeout. The real control is the database role: connect with a role that can only `SELECT` (see `docs/DEPLOYMENT.md`).
- **DuckDB connector (`verdict/connectors/duckdb.py`):** experimental and not reachable from any API route. It uses the same fail-closed filter and blocks DuckDB's file and network reader functions.
- **Uploads (`verdict/engine/ingest.py`, `verdict/api/limits.py`):** request bodies are size-limited before they are read and before the login check (1 MB for JSON, 51 MB for an upload). Files are parsed in a separate process with a time limit (and a memory limit on Linux), with limits on rows, columns, sheets and the unpacked size of an `.xlsx`. Each user has an upload quota, uploads expire after a week by default, and deleting one removes the questions, answers, review items and knowledge made from it.
- **Shared knowledge (`verdict/api/routes/knowledge.py`, `review.py`):** meanings, approved examples and known numbers go into every user's prompt, so on a shared database only the provider may write them. An analyst may write them only on their own uploads.
- **Python Sandbox (`verdict/verifier/python_sandbox.py`):** used only by the retired engine's investigation mode (`verdict/eval/legacy/planner.py`), which runs in offline evaluation; no API route reaches it. Statistical analysis runs in an isolated `python -I` subprocess after strict AST validation (`validate_python_ast()`), allowing only approved mathematical/tabular modules (`math`, `statistics`, `pandas`, `numpy`, `scipy.stats`), rejecting `eval`/`query`/`exec`/`compile`, dunder/private attributes, network/subprocess modules, and file I/O (`builtins.open` and `io.open` disabled at runtime; disk readers/writers blocked in AST), while enforcing a 5,000-row cap and 4 MB serialized JSON output limit. **This is not a security boundary.** AST checks and disabled built-ins in the same interpreter can be bypassed by determined code, and apart from CPU and memory limits (set on Linux) the subprocess has no operating-system isolation (no container, seccomp, separate user or network block). Treat it as risk reduction for model mistakes, not as protection against hostile code. On a shared or public server, keep the multi-step Python analysis off or run it inside a real sandbox (a container or VM with no network and a read-only file system).
- **Privacy Boundary (`verdict/agents/context.py`, `verdict/agents/pipeline.py`):** the analyst and the challenger (Agents 1 and 2) receive table and column names only, limited to what the org's data policy lets the caller read, and never sample rows or distinct values. The evidence verifier (Agent 3) must check the answer against the result, so it receives the first rows the query returned (`EVIDENCE_ROWS`), only from columns the policy allowed; the challenger uses a second model only if that model is private. Approved knowledge (meanings, approved examples) is sent to the agents as delimited passages and can contain literal values from SQL.
- **Authentication & Isolation (`verdict/api/`):** bcrypt password hashing, hashed session tokens, per-user upload/ask/thread/monitor ownership checks, and non-root execution (`USER verdict`) in containers.

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately rather than opening a public GitHub issue:

1. Use **GitHub Security Advisories** ("Security" -> "Report a vulnerability") on [`sristyanand00/verdict`](https://github.com/sristyanand00/verdict/security).
2. Include reproduction steps, affected component/file paths, and potential impact.
3. Expect an acknowledgment and initial triage plan within 72 hours. Do not disclose details publicly until a patched release is available.
