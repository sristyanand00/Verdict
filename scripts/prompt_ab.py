#!/usr/bin/env python
"""Prompt A/B: the trained Qwen on the same BIRD dev questions with each prompt.

Run (resumes if stopped; answers already saved are skipped):
    python scripts/prompt_ab.py
    python scripts/prompt_ab.py --arms standard_v1,qwen_v1,qwen_v1_no_abstain --workers 2

Report only, from saved answers:
    python scripts/prompt_ab.py --report-only

Everything except the prompt is the same for every arm: model, checkpoint
(the Ollama digest is saved), questions (results/trust_run/questions.json),
decoding (greedy by default) and scorer. Writes to --out:
    answers.jsonl   one record per (arm, question)
    run.json        model, checkpoint, decoding, dataset, scorer, git commit
    report.json     accuracy, execution rate, invalid SQL, latency per arm,
                    paired comparison with an exact McNemar test, and a parity
                    check against the Kaggle evaluation of the same weights
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verdict.config import REPO_ROOT, results_root
from verdict.data.loaders import load_bird_dev
from verdict.engine.serving import (
    GREEDY_DECODING,
    PRODUCTION_CHECKPOINT,
    PRODUCTION_MODEL,
    Decoding,
    run_metadata,
)
from verdict.eval import prompt_ab
from verdict.verifier.compare import SCORER_VERSION

KAGGLE_EVAL = REPO_ROOT / "results" / "training" / "kaggle_sft_v2_gguf" / "eval" / "eval_sft_v2_gguf.jsonl"


def ollama_digest(base_url: str, model: str) -> str:
    """The served model's digest, so the exact checkpoint is on record."""
    root = base_url.rstrip("/").removesuffix("/v1")
    try:
        with urllib.request.urlopen(f"{root}/api/tags", timeout=5) as resp:
            tags = json.loads(resp.read().decode("utf-8")).get("models", [])
    except (OSError, ValueError, http.client.HTTPException) as e:
        return f"unknown ({type(e).__name__})"
    want = model if ":" in model else model + ":latest"
    for m in tags:
        if m.get("name") == want or m.get("model") == want:
            return m.get("digest", "unknown")
    return "unknown (model not listed)"


def parity_with_kaggle(records: list[dict], arm: str) -> dict | None:
    """Agreement of ``arm`` with the Kaggle evaluation of the same weights.

    The Kaggle run used the training prompt, greedy decoding, the same scorer
    and the unquantised model (GGUF converted back), so on the same questions
    the outcomes should mostly match. Large gaps would mean the served model
    or prompt differs from the measured one.
    """
    if not KAGGLE_EVAL.exists():
        return None
    kag = {}
    for line in KAGGLE_EVAL.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            kag[r["question_id"]] = r["outcome"] == "correct"
    ours = {r["question_id"]: r["correct"] for r in records if r["arm"] == arm and r["question_id"] in kag}
    if not ours:
        return None
    same = sum(ours[q] == kag[q] for q in ours)
    return {
        "arm": arm,
        "questions": len(ours),
        "kaggle_correct": sum(kag[q] for q in ours),
        "served_correct": sum(ours.values()),
        "same_outcome": same,
        "same_outcome_rate": round(same / len(ours), 4),
        "kaggle_file": str(KAGGLE_EVAL.relative_to(REPO_ROOT)),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--questions", type=Path, default=REPO_ROOT / "results" / "trust_run" / "questions.json")
    p.add_argument("--arms", default="standard_v1,qwen_v1",
                   help=f"comma-separated, from {sorted(prompt_ab.ARMS)}")
    p.add_argument("--url", default="http://127.0.0.1:11434/v1")
    p.add_argument("--model", default=PRODUCTION_MODEL)
    p.add_argument("--checkpoint", default=PRODUCTION_CHECKPOINT)
    p.add_argument("--temperature", type=float, default=GREEDY_DECODING.temperature)
    p.add_argument("--top-p", type=float, default=GREEDY_DECODING.top_p)
    p.add_argument("--max-tokens", type=int, default=GREEDY_DECODING.max_tokens)
    p.add_argument("--workers", type=int, default=1, help="requests in flight at once")
    p.add_argument("--limit", type=int, default=None, help="first N questions only (for a smoke test)")
    p.add_argument("--out", type=Path, default=results_root() / "prompt_ab")
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()

    arms = [prompt_ab.ARMS[a.strip()] for a in args.arms.split(",") if a.strip()]
    qset = json.loads(args.questions.read_text(encoding="utf-8"))
    ids = qset["question_ids"][: args.limit] if args.limit else qset["question_ids"]
    by_id = {t.question_id: t for t in load_bird_dev()}
    tasks = [by_id[q] for q in ids]
    decoding = Decoding(args.temperature, args.top_p, args.max_tokens)
    answers = args.out / "answers.jsonl"

    run_file = args.out / "run.json"
    if not args.report_only:
        args.out.mkdir(parents=True, exist_ok=True)
        meta = _metadata(args, arms, decoding, ids, qset)
        if run_file.exists():
            old = json.loads(run_file.read_text(encoding="utf-8"))
            for k in ("model_digest", "temperature", "top_p", "max_tokens", "dataset", "scorer_version"):
                if old.get(k) != meta.get(k):
                    print(f"Refusing to add to {answers}: {k} was {old.get(k)!r}, now {meta.get(k)!r}. "
                          f"Use another --out.", file=sys.stderr)
                    return 2
            meta["started"] = old.get("started", old.get("timestamp"))
            meta["resumed"] = [*old.get("resumed", []), meta["timestamp"]]
        else:
            meta["started"] = meta["timestamp"]
        run_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        prompt_ab.run(tasks, arms, answers, args.url, args.model, decoding, workers=args.workers,
                      log=lambda m: print(m, flush=True))

    records = [r for r in prompt_ab.load(answers) if r["question_id"] in set(ids)]
    rep = prompt_ab.report(records, [a.name for a in arms])
    rep["parity_with_kaggle_eval"] = [
        x for x in (parity_with_kaggle(records, a.name) for a in arms) if x is not None
    ]
    if run_file.exists():
        rep["run"] = json.loads(run_file.read_text(encoding="utf-8"))
    (args.out / "report.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    print_report(rep)
    print(f"\nSaved {args.out / 'report.json'}")
    return 0


def _metadata(args, arms, decoding, ids, qset) -> dict:
    meta = run_metadata(
        model_name=args.model,
        checkpoint=args.checkpoint,
        prompt_version=arms[0].prompt_version,
        decoding=decoding,
        dataset=f"BIRD dev, {len(ids)} questions from {args.questions.name} ({qset.get('method', '')})",
        scorer_version=SCORER_VERSION,
        model_digest=ollama_digest(args.url, args.model),
        server=args.url,
        arms={a.name: {"prompt_version": a.prompt_version, "allow_cannot_answer": a.allow_cannot_answer,
                       "prompt_fingerprint": prompt_ab.prompts.get_version(a.prompt_version).fingerprint()}
              for a in arms},
        exec_timeout_s=prompt_ab.EXEC_TIMEOUT_S,
        workers=args.workers,
    )
    # One run holds several prompt versions; each arm's is under "arms" and in every record.
    meta["prompt_version"] = sorted({a.prompt_version for a in arms})
    meta.pop("prompt_fingerprint", None)
    return meta


def print_report(rep: dict) -> None:
    print(f"\nQuestions answered by every arm: {rep['questions_compared']}")
    arms = rep["arms"]
    names = list(arms)
    rows = [
        ("Result accuracy", lambda s: f"{s['result_accuracy']:.1%} [{s['result_accuracy_ci95'][0]:.1%}, "
                                      f"{s['result_accuracy_ci95'][1]:.1%}]"),
        ("Correct", lambda s: str(s["correct"])),
        ("Execution rate", lambda s: f"{s['execution_rate']:.1%}"),
        ("Invalid SQL (did not run)", lambda s: str(s["invalid_sql"])),
        ("Replied CANNOT_ANSWER", lambda s: str(s["abstained"])),
        ("No SQL in reply", lambda s: str(s["no_sql"])),
        ("Average latency", lambda s: f"{s['avg_latency_ms'] / 1000:.1f} s"),
        ("Median latency", lambda s: f"{s['median_latency_ms'] / 1000:.1f} s"),
        ("Average prompt tokens", lambda s: str(s["avg_prompt_tokens"])),
    ]
    print(f"{'':28s}" + "".join(f"{n:>26s}" for n in names))
    for label, fn in rows:
        print(f"{label:28s}" + "".join(f"{fn(arms[n]):>26s}" for n in names))
    for d in ("simple", "moderate", "challenging"):
        cells = []
        for n in names:
            b = arms[n]["by_difficulty"].get(d)
            cells.append(f"{b['correct']}/{b['n']} ({b['accuracy']:.1%})" if b else "-")
        print(f"{'  ' + d:28s}" + "".join(f"{c:>26s}" for c in cells))
    for pair, v in rep["paired"].items():
        print(f"{pair}: {v}")
    for par in rep.get("parity_with_kaggle_eval", []):
        print(f"Parity {par['arm']} vs Kaggle eval: same outcome on {par['same_outcome']}/{par['questions']} "
              f"(served correct {par['served_correct']}, Kaggle correct {par['kaggle_correct']})")


if __name__ == "__main__":
    sys.exit(main())
