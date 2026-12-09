# The trust run

**Question:** when Verdict labels an answer Trusted, how often is it actually right, on the model and prompt the app serves?

This page explains how the experiment is built, how to run it, and how to read its files. The code is `verdict/eval/trust_run.py` (the logic) and `scripts/trust_run.py` (the command). Tests: `tests/test_trust_run.py`.

## Run it

1. Start the model server the app uses. On the laptop that is Ollama with `verdict-qwen`. The experiment reads the same settings as the API: `VERDICT_QWEN_URL`, `VERDICT_QWEN_MODEL`, `VERDICT_QWEN_PROMPT_VERSION`, and the rest of `verdict/api/state.py`. A GPU server works too: point `VERDICT_QWEN_URL` at it.
2. Run:

   ```
   python scripts/trust_run.py all
   ```

   On Kaggle (GPU, internet on, the dataset with `verdict-qwen.gguf` added as input), the former `scripts/kaggle_trust_run.py` (in git history) did everything:
   - it checks the GGUF's sha256 against the laptop's served file;
   - it installs Ollama on the GPU and builds `verdict-qwen` with the export Modelfile;
   - it gets BIRD dev and checks that `dev.json` is the laptop's copy;
   - it runs `trust_run.py all` and zips the results.

   This runs the 300 questions (calibration half first), fits the thresholds on the calibration half, freezes them, and scores the test half. It can be stopped at any time. Run the same command again to continue.

Step by step: `run`, then `fit`, then `test`. `apply` copies the frozen thresholds into `verdict/eval/legacy/thresholds.json`. It only works after `test`, so the applied numbers always have a tested result.

Measured speed on the laptop (CPU only, Ollama, 30 Nov 2026): about 85 to 140 s per question for 8 candidates, so roughly 9 hours for all 300.

## What is held fixed

Everything that decides a candidate is written to `results/trust_eval/manifest.json` before the first question:

| Field | Where it comes from |
|---|---|
| model name, Ollama digest, quantization, Modelfile parameters | the server entry `qwen` in `verdict.api.state`, Ollama's `/api/tags` and `/api/show` |
| checkpoint | `verdict.engine.serving.PRODUCTION_CHECKPOINT` (or `--checkpoint`) |
| prompt version and fingerprint | `verdict.engine.prompts` |
| temperature, top_p, max_tokens | read from the writer the API builds (`make_writer`), not typed in again |
| scorer version | `verdict.verifier.compare.SCORER_VERSION` |
| dataset | sha256 of `datasets/dev.json` and of `results/trust_run/questions.json` |
| split seed, live thresholds, git commit | |

If a resumed run finds any of these changed, it stops rather than mix two configurations in one result.

**Which checkpoint is served.** Ollama does not record where a GGUF came from. On 30 Nov 2026 the served `verdict-qwen` (digest `6225e8b19087...`) was given 12 BIRD dev questions on which SFT v2, GRPO v1 and GRPO v2 had written different SQL, with the training prompt and greedy decoding. Its SQL matched SFT v2 exactly on 6 of 12, GRPO v1 on 1 and GRPO v2 on 0. So the served model is SFT v2, which matches `PRODUCTION_CHECKPOINT`.

## One pipeline, not two

Candidates come from the agreement engine's `verdict.eval.legacy.ask.ask()` (the product before Phase 4), called with the writer the API builds. The experiment never writes a prompt and never calls the model itself. The settings match the API's defaults:

- empty knowledge store;
- no second model;
- `mode="auto"`, which is the 8-attempt flow;
- auto-repair off;
- the product's 5 s query limit.

There is one addition. BIRD's evidence goes into the prompt's existing hint line through `ask(hint=...)`. The API never passes a hint. Without the evidence, many BIRD questions cannot be answered at all. `--no-evidence` runs without it, and the manifest says which was used.

The verdict is computed by `verdict.engine.trust.product_verdict`. `ask()` calls the same function, and it holds all of the product's rules:

- agreement levels;
- two meanings;
- empty and zero answers;
- the schema concept gap;
- the sanity downgrade.

## Correctness

Each candidate's result is compared with the result of BIRD's gold query by `verdict.verifier.compare.compare_results` (`compare_results_v1`). These are the project's rules:

- row order counts only when the gold query's outer query has ORDER BY;
- column order does not count, as long as the same reordering applies to every row;
- numbers are rounded to 4 decimal places, so 94 equals 94.0;
- surrounding spaces in text are dropped;
- NULL is its own value;
- duplicate rows count (multiset).

"It ran" is recorded on its own as `execution_success`. A candidate that did not run is never correct. A candidate that ran is correct only if its result matches gold.

BIRD's official script uses a different rule: the set of raw rows must be equal, so duplicates are ignored and 94 differs from 94.0. It is recorded next to ours as `bird_set_match`, and the report counts where the two disagree. Trust numbers use the project's scorer. They are never called "BIRD accuracy".

## What is saved

`results/trust_eval/`:

| File | Content |
|---|---|
| `questions.json`, `calibration_questions.json`, `test_questions.json` (in `results/trust_eval/`, committed) | 300 dev questions never used for any earlier decision. The first 300-question sample is excluded, because 213 of its questions chose the production prompt in the prompt A/B. Proportional by database and difficulty, then split 150/150 stratified, `random.Random(0)`. Made once by `make-split`, then only read. Run outputs go to `results/trust_eval/run/` (or `--out`). |
| `candidates.jsonl` | one line per candidate: SQL, raw reply, executed or not, error, time, raw result (up to 1000 rows; counts cover all rows), normalized result, result hash, correct, `bird_set_match`, model, checkpoint, prompt version, decoding |
| `questions.jsonl` | one line per question: gold result and shape, answer groups (members, size, empty, zero, correct), the agreement counts below, sanity warning, concept gap, the verdict `ask()` returned, time, tokens |
| `frozen_thresholds.json` | the chosen thresholds, the rule, the targets, the full calibration sweep, the hash of the calibration id file |
| `calibration_report.json`, `test_report.json`, `REPORT.md` | the results |

The agreement counts per question:

- `unique_sql_count`, `largest_sql_agreement`: SQL text agreement. Spaces are collapsed and trailing `;` removed. Case is kept, so string literals are not changed.
- `unique_result_count`, `largest_result_agreement`: result agreement, using the engine's own grouping. Different SQL that returns the same result counts as agreeing.
- `majority_agreement`: largest result group divided by n. This is the signal the thresholds act on.

The normalized result is each value with compare.py's tag, for example `["num", 94.0]` or `["str", "Pune"]`. The result hash ignores row order and keeps column order, and is only a key for reading the records. Grouping and scoring use `compare_results`, which also accepts a different column order.

## Choosing and freezing thresholds

The rule is fixed in code (`SELECTION_RULE`) and copied into the frozen file:

- **green** (Trusted): the smallest value in 0.50, 0.55, ..., 1.00 whose Trusted answers on the calibration half are right at least 85% of the time, with at least 10 Trusted answers. Smaller means more questions get Trusted. If no value qualifies, green is 1.01 and Trusted is off. This is the honest result when agreement cannot reach the target.
- **yellow** (Review versus Reject): the smallest value, at most green, whose shown answers (Trusted + Review) are right at least 60% of the time, with at least 10 of them.
- **cannot_answer**: kept from the current file, because this run has no unanswerable questions.

The targets can be set with `--green-target`, `--yellow-target` and `--min-trusted`. Set them before the run and say so.

`fit` uses only the calibration half and refuses to overwrite a frozen file. `--refit` is refused once the test half has been scored. `test` reads the frozen file and changes nothing.

Before fitting or testing, every question is re-scored with the thresholds that were live during the run. The result must equal the verdict `ask()` returned. If any question differs, the step stops.

## The report

For the test half, with the frozen thresholds:

- **Trusted:** count, coverage, right, wrong, precision with its 95% Wilson range, false-trust rate (wrong among Trusted, and wrong Trusted per question).
- **Review:** count, and how often the draft answer was right.
- **Reject:** count, and right answers held back.
- **Baselines on the same questions:** one attempt, majority vote, any attempt right.
- All of the above **split by gold answer shape** (single-cell, multi-cell) and by difficulty. About 59% of BIRD dev gold answers are one cell, and one number is easier to match by luck, so the single-cell rows are reported, not hidden.
- AUROC of result agreement and of SQL agreement for "top answer right".
- Accuracy at each agreement level (8 of 8 down to 1).
- The risk-coverage table.
- How many candidates ran versus how many were right.
- The old placeholder thresholds on the same test half, for comparison.
- `sweep_on_test_for_reading_only`: the threshold sweep on the test half, for reading only. It must not be used to pick thresholds.

## Limits

- 150 test questions give wide ranges. With 30 Trusted answers, a precision of 90% has a 95% range of roughly 74% to 97%.
- Agreement is one model agreeing with itself, so shared mistakes look like agreement. A second model family is the next experiment.
- No unanswerable questions are included, so the refusal threshold is not tested here.
- The result holds for this model, prompt version and decoding. A new checkpoint or prompt version needs a new run in a new folder (`--out`).
