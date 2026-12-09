## Summary
Describe the changes in this pull request and link any related issue.

## Verification Checklist
- [ ] `.venv/bin/pytest -q` passes completely
- [ ] `.venv/bin/python scripts/eval_v1.py --mode offline --attempts 4 --out /tmp/v1_eval_report.json` exits `0` (24/24)
- [ ] `cd frontend && npm run lint && npm test && npm run build` reports 0 errors and 0 warnings
- [ ] `.venv/bin/python scripts/e2e_browser_check.py` passes across all SPA routes

## Security & Hygiene Checklist
- [ ] Synchronized `docs/API.md`, backend schemas/routes, and `frontend/src/lib/types.ts` (if API changed)
- [ ] Added or updated regression tests for fixes or new behavior
- [ ] Confirmed zero emojis, zero secrets/API keys, zero personal home paths, and no runtime database artifacts staged
