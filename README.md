# Verdict

**The trust layer for AI-generated analytics.** An analyst asks a data question in plain English.
Verdict's own model writes the SQL 8 times, runs every attempt read-only in a sandbox, groups the
attempts that return the same result, and labels the answer **Trusted**, **Review** or **Reject**,
with the reasons and a receipt of the checks that ran.

The short, current picture of the whole project is in [docs/PROJECT-CONTEXT.md](docs/PROJECT-CONTEXT.md).

## The problem

A wrong SQL answer does not look wrong. A query that misses a join or filters on the wrong value
returns a plausible number with no error and no warning. Verdict tries to say, for each answer,
how far it can be trusted, and to send the doubtful ones to a person instead of guessing.

## What exists

| Part | State |
|---|---|
| SQL sandbox (`verdict/verifier`): read-only SQLite, authorizer, process kill on timeout, result comparison | Done, tested |
| Trust engine (`verdict/engine`): 8 attempts, grouping by result, two-meanings split, sanity checks, Trusted / Review / Reject | Done, tested |
| API (`verdict/api`) and web app (`frontend/`): Ask, receipt, review queue, knowledge, Model Arena, accounts and credits, admin page | Done |
| Model: Qwen2.5-Coder-1.5B fine-tuned on BIRD (LoRA SFT, then GRPO), served by Ollama on a laptop | Done |
| Trust run: does Trusted predict correctness on the served model? | First run done (30 Nov 2026); see below |

## Measured results

All on BIRD dev with the project's scorer (`compare_results_v1`: rows compared as a multiset, so
duplicate rows count). BIRD's official scorer compares sets and gives about 3 points more.

**Model accuracy**, one greedy answer per question, all 1,534 dev questions
([details](docs/TRAINING_STATUS_FOR_BOOK.md)):

| Model | Correct |
|---|---|
| Qwen2.5-Coder-1.5B, not trained | 24.6% |
| After SFT (SFT v2, the model the app serves) | 43.5% |
| After GRPO v1 / v2 | 44.3% / 44.7%: no significant gain over SFT (paired test, p = 0.13 for v2) |

**Trust label** on 300 dev questions not used for any earlier decision, with the deployed model,
the production prompt and 8 attempts each ([method](docs/TRUST-RUN.md),
results in `results/trust_eval/kaggle_2026-11-30/`):

- With the app's current rule (Trusted when at least 6 of 8 attempts agree, a hand-picked
  threshold), Trusted answers were right **88 of 105 times: 84% (95% range 76% to 90%)**.
- Our target for automatic trust is 85%. Fitted on one half and tested on the other, no agreement
  threshold reached it, so the honest reading is: agreement is a useful signal, but not yet strong
  enough to trust answers without a check.
- Voting over the 8 attempts raised accuracy from 39% (one attempt) to 51% on the held-out half.

**Benchmark audit:** 1,531 of 1,534 BIRD dev gold queries run (99.8%). This checks that they run,
not that their answers are right.

Negative and surprising results are reported alongside positive ones.

## Known limits

- Agreement is one model agreeing with itself. When the model makes the same mistake 8 times,
  agreement cannot catch it. Next steps: re-checking candidates on modified copies of the database,
  and a second, different model.
- Trust was measured on a public benchmark. On a company's own data it needs to be measured again.
- The Python analysis sandbox is risk reduction, not a security boundary ([SECURITY.md](SECURITY.md)).

## Repository layout

```
verdict/          Python package
  verifier/         sandboxed execution, comparison, safety
  engine/           the trust pipeline (prompt, attempts, grouping, checks, verdict)
  api/              FastAPI server
  store/            the app's own SQLite (data/app.db)
  train/            SFT and GRPO (hand-written loops on transformers and PEFT)
  eval/             evaluation: trust run, calibration, suites
  audit/            benchmark gold-query audit
  data/             BIRD loaders, schema
  connectors/       DuckDB and PostgreSQL (read-only)
frontend/         React + Tailwind web app
scripts/          training, evaluation, trust run, utilities
docs/             project context, training runbook and protocol, trust run, API, deployment
tests/            pytest suite
results/          run outputs
datasets/         BIRD corpora (not committed)
```

## Getting started

Requires Python 3.11 or 3.12 (Kaggle's 3.13 works by installing the packages directly; see
`scripts/kaggle_trust_run.py`).

```bash
git clone https://github.com/sristyanand00/verdict.git
cd verdict
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1    macOS / Linux: source .venv/bin/activate
pip install -e ".[app]"
pip install pytest
pytest -q
```

Run the app (details in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)):

```bash
ollama serve                                    # with the verdict-qwen model created
uvicorn verdict.api.main:app --port 8000        # backend
cd frontend && npm install && npm run dev       # web app
```

| Variable | Meaning | Default |
|---|---|---|
| `VERDICT_DATA_ROOT` | Where the BIRD corpora live | `<repo>/datasets` |
| `VERDICT_RESULTS_ROOT` | Where run outputs are written | `<repo>/results` |
| `VERDICT_QWEN_URL`, `VERDICT_QWEN_MODEL` | The model server and model name | `http://127.0.0.1:11434/v1`, `verdict-qwen` |

Reproduce the trust run: `python scripts/trust_run.py all` (or `scripts/kaggle_trust_run.py` on a
Kaggle GPU).

## Licence

See [`LICENSE`](LICENSE).

## Important disclaimer

Verdict is a student research and decision-support prototype. It generates read-only queries
for human inspection. It must not be connected to a production database or used to produce
figures for real decisions without independent validation, governance and human oversight.
