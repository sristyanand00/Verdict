# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `1.x` | Yes |
| `< 1.0.0` | No |

## Security Architecture

Verdict is designed to execute untrusted AI-generated queries and analytics code without exposing underlying databases or the host system:

- **SQL Sandbox (`verdict/verifier/`):** candidate SQL passes `sqlglot` AST inspection (`looks_dangerous()`), runs inside an isolated spawned subprocess, opens SQLite strictly read-only (`mode=ro`), and installs a SQLite authorizer restricting operations to `SELECT` and read-only scalar functions under strict timeouts. External DuckDB and PostgreSQL connectors enforce read-only modes (`read_only=True` / `SET TRANSACTION READ ONLY`).
- **Python Sandbox (`verdict/verifier/python_sandbox.py`):** statistical analysis runs in an isolated `python -I` subprocess after strict AST validation (`validate_python_ast()`), allowing only approved mathematical/tabular modules (`math`, `statistics`, `pandas`, `numpy`, `scipy.stats`), rejecting `eval`/`query`/`exec`/`compile`, dunder/private attributes, network/subprocess modules, and file I/O (`builtins.open` and `io.open` disabled at runtime; disk readers/writers blocked in AST), while enforcing a 5,000-row cap and 4 MB serialized JSON output limit.
- **Privacy Boundary (`verdict/engine/profiler.py`):** cloud LLM prompts receive schema metadata only (`include_values=False`) and never receive raw rows or sampled distinct values.
- **Authentication & Isolation (`verdict/api/`):** bcrypt password hashing, hashed session tokens, per-user upload/ask/thread/monitor ownership checks, and non-root execution (`USER verdict`) in containers.

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately rather than opening a public GitHub issue:

1. Use **GitHub Security Advisories** ("Security" -> "Report a vulnerability") on [`sristyanand00/verdict`](https://github.com/sristyanand00/verdict/security).
2. Include reproduction steps, affected component/file paths, and potential impact.
3. Expect an acknowledgment and initial triage plan within 72 hours. Do not disclose details publicly until a patched release is available.
