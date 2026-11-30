# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `1.x` | Yes |
| `< 1.0.0` | No |

## Security Architecture

Verdict runs AI-generated SQL and analytics code. The SQL side has real controls that act inside the database engine. The Python side lowers the risk but is not a security boundary (see its entry below).

- **SQL Sandbox (`verdict/verifier/`):** candidate SQL passes `sqlglot` AST inspection (`looks_dangerous()`), runs inside an isolated spawned subprocess, opens SQLite strictly read-only (`mode=ro`), and installs a SQLite authorizer restricting operations to `SELECT` and read-only scalar functions under strict timeouts. External DuckDB and PostgreSQL connectors enforce read-only modes (`read_only=True` / `SET TRANSACTION READ ONLY`).
- **Python Sandbox (`verdict/verifier/python_sandbox.py`):** statistical analysis runs in an isolated `python -I` subprocess after strict AST validation (`validate_python_ast()`), allowing only approved mathematical/tabular modules (`math`, `statistics`, `pandas`, `numpy`, `scipy.stats`), rejecting `eval`/`query`/`exec`/`compile`, dunder/private attributes, network/subprocess modules, and file I/O (`builtins.open` and `io.open` disabled at runtime; disk readers/writers blocked in AST), while enforcing a 5,000-row cap and 4 MB serialized JSON output limit. **This is not a security boundary.** AST checks and disabled built-ins in the same interpreter can be bypassed by determined code, and apart from CPU and memory limits (set on Linux) the subprocess has no operating-system isolation (no container, seccomp, separate user or network block). Treat it as risk reduction for model mistakes, not as protection against hostile code. On a shared or public server, keep the multi-step Python analysis off or run it inside a real sandbox (a container or VM with no network and a read-only file system).
- **Privacy Boundary (`verdict/engine/profiler.py`, `verdict/engine/ask.py`):** cloud LLM prompts receive schema metadata only (`include_values=False`) and never receive raw rows or sampled distinct values. The local trained model may see 2 sample rows per table (prompt version `qwen_v1`); the optional second-model check builds its own schema without rows, so a cloud second model (Gemini by default) never receives them. Approved answers saved as knowledge can contain literal values from SQL and are sent to whichever model answers.
- **Authentication & Isolation (`verdict/api/`):** bcrypt password hashing, hashed session tokens, per-user upload/ask/thread/monitor ownership checks, and non-root execution (`USER verdict`) in containers.

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately rather than opening a public GitHub issue:

1. Use **GitHub Security Advisories** ("Security" -> "Report a vulnerability") on [`sristyanand00/verdict`](https://github.com/sristyanand00/verdict/security).
2. Include reproduction steps, affected component/file paths, and potential impact.
3. Expect an acknowledgment and initial triage plan within 72 hours. Do not disclose details publicly until a patched release is available.
