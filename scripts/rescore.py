"""Score saved BIRD dev answers under both scorers: the project's and BIRD's official one.

    python scripts/rescore.py results/training/kaggle_sft_v2_gguf/eval/eval_sft_v2_gguf.jsonl \
        results/training/kaggle_grpo_v1/eval/eval_grpo_v1.jsonl \
        results/training/kaggle_grpo_v2/eval/eval_grpo_v2.jsonl

Each input is an evaluation file from scripts/evaluate.py (one JSON line per
question with ``question_id``, ``db_id``, ``sql`` and ``outcome``). Every saved
SQL query is run again on the BIRD dev database, the gold query too, the same
way the evaluation ran them (in-process, read-only, 30 s limit, the
first-pass filter on the candidate only). Then each answer is scored twice:

    compare_results_v1  the project's scorer (verdict.verifier.compare)
    bird_set_v1         BIRD's official set rule (verdict.eval.bird_official)

The project-scorer count must equal the count saved in the file; a difference
is reported as ``reproduced: false`` (for example a query that timed out this
time but not then). Output, one file per input plus a summary:

    results/rescore/<label>.json   both accuracies, disagreements by question
    results/rescore/summary.json   all models side by side, with the metadata

Nothing here is used for training or trust decisions. It only says which
scorer made which number.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verdict.config import data_root, db_path, results_root  # noqa: E402
from verdict.engine.serving import git_commit  # noqa: E402
from verdict.eval.bird_official import BIRD_SCORER_VERSION, bird_correct  # noqa: E402
from verdict.eval.metrics import wilson  # noqa: E402
from verdict.verifier.compare import SCORER_VERSION, compare_results  # noqa: E402
from verdict.verifier.execute import execute_query  # noqa: E402

PROJECT_CORRECT = "correct"  # the "outcome" value scripts/evaluate.py saves for a right answer


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="+", type=Path, help="evaluation JSONL files from scripts/evaluate.py")
    p.add_argument("--dev-json", type=Path, default=None, help="BIRD dev.json (default: <data root>/dev.json)")
    p.add_argument("--out", type=Path, default=None, help="output folder (default: results/rescore)")
    p.add_argument("--timeout", type=float, default=30.0, help="seconds per query; reports use 30")
    p.add_argument("--workers", type=int, default=4)
    return p.parse_args()


def label_of(path: Path) -> str:
    stem = path.stem
    return stem[len("eval_"):] if stem.startswith("eval_") else stem


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rate(k: int, n: int) -> dict:
    low, high = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else 0.0, "low": round(low, 4), "high": round(high, 4)}


class Gold:
    """Gold results, run once per question and shared by every model."""

    def __init__(self, dev: dict[int, dict], timeout: float):
        self.dev, self.timeout, self.cache = dev, timeout, {}

    def __call__(self, qid: int):
        if qid not in self.cache:
            q = self.dev[qid]
            self.cache[qid] = execute_query(
                q["SQL"], db_path(q["db_id"]), timeout_s=self.timeout, use_first_pass_filter=False
            )
        return self.cache[qid]


def score_one(rec: dict, gold: Gold, dev: dict[int, dict], timeout: float) -> dict:
    qid = rec["question_id"]
    g = gold(qid)
    cand = execute_query(rec.get("sql") or "", db_path(rec["db_id"]), timeout_s=timeout)
    project = bool(cand.ok and compare_results(cand, g, dev[qid]["SQL"]).verdict == "correct")
    return {
        "question_id": qid,
        "saved_correct": rec.get("outcome") == PROJECT_CORRECT,
        "project": project,
        "bird": bird_correct(cand, g),
        "ran": cand.ok,
        "gold_ok": g.ok,
        # results over the 10,000-row cap are compared on their first rows only
        "truncated": bool(cand.truncated or g.truncated),
    }


def score_file(path: Path, gold: Gold, dev: dict[int, dict], args) -> dict:
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(lambda r: score_one(r, gold, dev, args.timeout), recs))
    n = len(rows)
    saved = sum(r["saved_correct"] for r in rows)
    project = sum(r["project"] for r in rows)
    bird = sum(r["bird"] for r in rows)
    return {
        "label": label_of(path),
        "file": path.as_posix(),
        "file_sha256": sha256(path),
        "questions": n,
        "saved_project_correct": saved,
        "reproduced": project == saved,
        "changed_since_saved": [r["question_id"] for r in rows if r["project"] != r["saved_correct"]],
        SCORER_VERSION: rate(project, n),
        BIRD_SCORER_VERSION: rate(bird, n),
        "disagreements": {
            "project_correct_bird_wrong": [r["question_id"] for r in rows if r["project"] and not r["bird"]],
            "project_wrong_bird_correct": [r["question_id"] for r in rows if r["bird"] and not r["project"]],
        },
        "gold_failed": sum(not r["gold_ok"] for r in rows),
        "truncated_results": sum(r["truncated"] for r in rows),
    }


def main() -> int:
    args = parse_args()
    dev_json = args.dev_json or data_root() / "dev.json"
    out = args.out or results_root() / "rescore"
    out.mkdir(parents=True, exist_ok=True)
    dev = {i: q for i, q in enumerate(json.loads(dev_json.read_text(encoding="utf-8")))}
    gold = Gold(dev, args.timeout)

    reports = []
    for path in args.files:
        print(f"scoring {path} ...", flush=True)
        rep = score_file(path, gold, dev, args)
        (out / f"{rep['label']}.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
        reports.append(rep)
        print(f"  {SCORER_VERSION}: {rep[SCORER_VERSION]['k']}/{rep['questions']}   "
              f"{BIRD_SCORER_VERSION}: {rep[BIRD_SCORER_VERSION]['k']}/{rep['questions']}   "
              f"reproduced: {rep['reproduced']}", flush=True)

    summary = {
        "what": "BIRD dev accuracy of saved answers under two scorers. Name the scorer with every number.",
        "scorers": {
            SCORER_VERSION: "project scorer: multiset (duplicates count), 4-decimal rounding, column order free",
            BIRD_SCORER_VERSION: "BIRD official: set(pred rows) == set(gold rows), raw values",
        },
        "dataset": {"file": dev_json.name, "sha256": sha256(dev_json), "questions": len(dev)},
        "execution": {"timeout_s": args.timeout, "candidate_filter": "first-pass filter on", "gold_filter": "off"},
        "git_commit": git_commit(),
        "models": [
            {k: r[k] for k in ("label", "questions", "saved_project_correct", "reproduced",
                               SCORER_VERSION, BIRD_SCORER_VERSION, "gold_failed", "truncated_results")}
            | {"disagree_project_only": len(r["disagreements"]["project_correct_bird_wrong"]),
               "disagree_bird_only": len(r["disagreements"]["project_wrong_bird_correct"])}
            for r in reports
        ],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"wrote {out / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
