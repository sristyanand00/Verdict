# Contributing to Verdict

Thank you for contributing to Verdict.

## Local Setup

Requires Python 3.11 or 3.12 and Node.js 22 (or 20+).

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[app,dev]"

cd frontend
npm ci
cd ..
```

## Development Workflow

1. Fork the repository and create a topic branch from `main`.
2. Keep `docs/API.md`, FastAPI routes/schemas (`verdict/api/`), and TypeScript types (`frontend/src/lib/types.ts`) synchronized whenever API payloads change.
3. Add or update unit/integration tests for every bug fix, security control, or feature.
4. Open a pull request against `main` using the PR template.

## Required Verification Gates

Every pull request must pass all local checks and CI gates before merge:

```bash
# Backend unit, security, and API E2E tests
.venv/bin/pytest -q

# Curated 24-case offline regression benchmark
.venv/bin/python scripts/eval_v1.py --mode offline --attempts 4 --out /tmp/v1_eval_report.json

# Frontend lint (0 errors, 0 warnings), unit tests, and production build
cd frontend && npm run lint && npm test && npm run build && cd ..

# Headless browser SPA smoke check
.venv/bin/python scripts/e2e_browser_check.py
```

## Style & Hygiene Rules

- **Zero emojis or decorative symbols:** do not use emojis in source code, comments, logs, docs, or commit messages.
- **No secrets or local paths:** never commit `.env`, API keys, passwords, database dumps (`.sqlite`/`.db`), model weights (`.gguf`), or user-specific home paths.
- **Clean commit messages:** keep commit messages descriptive without AI attribution trailers.
