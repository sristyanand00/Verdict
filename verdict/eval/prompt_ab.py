"""Prompt A/B experiment: same model, same questions, same decoding, same scorer.

Only the prompt changes between arms, so a difference in accuracy is caused by
the prompt. Each arm is one prompt version plus whether the model is told it
may reply CANNOT_ANSWER:

    standard_v1          the product's prompt before versions existed
    qwen_v1              the training prompt as the product sends it
                         (adds the CANNOT_ANSWER line to the hint)
    qwen_v1_no_abstain   the training prompt byte for byte (no such line)

One record per (arm, question), appended to a JSONL file, so a stopped run
continues where it stopped:

    arm, question_id, db_id, difficulty, prompt_version, prompt_fingerprint,
    allow_cannot_answer, reply_kind, generated_sql, execution_success,
    execution_status, execution_error, n_rows, result_preview, correct,
    outcome, latency_ms, prompt_tokens, completion_tokens

``outcome`` is "correct", "wrong" (ran, different result), "failed" (did not
run), "abstained" (replied CANNOT_ANSWER) or "empty" (no SQL in the reply).
Scoring uses verdict.verifier.compare.compare_results, the same rule as the
training reward and the Kaggle evaluations.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from verdict.data.loaders import BirdTask
from verdict.engine import prompts
from verdict.engine.generate import parse_reply
from verdict.engine.llm import OpenAICompatWriter
from verdict.engine.serving import Decoding
from verdict.eval.metrics import wilson
from verdict.verifier.compare import compare_results
from verdict.verifier.execute import execute_query

#: Same limit as the Kaggle evaluations (scripts/evaluate.py --timeout 30).
EXEC_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Arm:
    name: str
    prompt_version: str
    allow_cannot_answer: bool


ARMS: dict[str, Arm] = {
    a.name: a
    for a in (
        Arm("standard_v1", "standard_v1", True),
        Arm("qwen_v1", "qwen_v1", True),
        Arm("qwen_v1_no_abstain", "qwen_v1", False),
    )
}


def build_messages(arm: Arm, task: BirdTask) -> tuple[str | None, str]:
    """(system message or None, user message) for one question."""
    v = prompts.get_version(arm.prompt_version)
    user = prompts.user_prompt(
        v, prompts.schema_text(v, task.db_path), task.question,
        hint=task.evidence, allow_cannot_answer=arm.allow_cannot_answer,
    )
    return v.system, user


class _Gold:
    """Gold results, run once per question."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict[int, object] = {}

    def get(self, task: BirdTask):
        with self._lock:
            hit = self._cache.get(task.question_id)
        if hit is not None:
            return hit
        res = execute_query(task.gold_sql, task.db_path, timeout_s=EXEC_TIMEOUT_S, use_first_pass_filter=False)
        with self._lock:
            self._cache[task.question_id] = res
        return res


def run_one(arm: Arm, task: BirdTask, base_url: str, model: str, decoding: Decoding, gold: _Gold) -> dict:
    system, user = build_messages(arm, task)
    writer = OpenAICompatWriter(
        base_url, model, temperature=decoding.temperature, top_p=decoding.top_p,
        max_tokens=decoding.max_tokens, system_prompt=system, max_parallel=1, timeout_s=600,
    )
    t0 = time.perf_counter()
    reply = writer.write(user, 1)[0]
    latency_ms = int((time.perf_counter() - t0) * 1000)
    attempt = parse_reply(reply)

    rec = {
        "arm": arm.name,
        "question_id": task.question_id,
        "db_id": task.db_id,
        "difficulty": task.difficulty,
        "prompt_version": arm.prompt_version,
        "prompt_fingerprint": prompts.get_version(arm.prompt_version).fingerprint(),
        "allow_cannot_answer": arm.allow_cannot_answer,
        "reply_kind": attempt.kind,
        "generated_sql": attempt.sql,
        "reply": reply[:1500],
        "latency_ms": latency_ms,
        **writer.last_usage,
    }
    if attempt.kind != "sql":
        rec.update(execution_success=False, execution_status=None, execution_error=None, n_rows=None,
                   result_preview=None, correct=False,
                   outcome="abstained" if attempt.kind == "cannot_answer" else "empty")
        return rec

    cand = execute_query(attempt.sql, task.db_path, timeout_s=EXEC_TIMEOUT_S)
    rec.update(
        execution_success=cand.ok,
        execution_status=cand.status,
        execution_error=(cand.error or "")[:300] or None,
        n_rows=len(cand.rows) if cand.ok else None,
        result_preview=[list(map(str, r)) for r in cand.rows[:5]] if cand.ok else None,
    )
    if not cand.ok:
        rec.update(correct=False, outcome="failed")
        return rec
    g = gold.get(task)
    verdict = compare_results(cand, g, task.gold_sql)
    rec.update(correct=verdict.verdict == "correct", outcome="correct" if verdict.verdict == "correct" else "wrong",
               gold_ok=g.ok)
    return rec


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def run(
    tasks: list[BirdTask], arms: list[Arm], out_path: Path, base_url: str, model: str,
    decoding: Decoding, workers: int = 1, log=print,
) -> list[dict]:
    """Run every (arm, question) not already in ``out_path``.

    Jobs go question by question, every arm of a question next to each other,
    so a run stopped half way still holds a fair paired comparison.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = {(r["arm"], r["question_id"]) for r in load(out_path)}
    jobs = [(a, t) for t in tasks for a in arms if (a.name, t.question_id) not in done]
    log(f"{len(done)} done, {len(jobs)} to run -> {out_path}")
    gold = _Gold()
    lock = threading.Lock()
    counter = {"n": 0}

    def job(a: Arm, t: BirdTask):
        rec = run_one(a, t, base_url, model, decoding, gold)
        with lock, out_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            counter["n"] += 1
            log(f"  [{counter['n']}/{len(jobs)}] {a.name:<19} q{t.question_id:<5} {rec['outcome']:<9} "
                f"{rec['latency_ms'] / 1000:.1f}s")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for fut in [pool.submit(job, a, t) for a, t in jobs]:
            fut.result()
    return load(out_path)


# -- report --------------------------------------------------------------------

def _mcnemar_p(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value for b vs c discordant pairs."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def arm_summary(recs: list[dict]) -> dict:
    n = len(recs)
    out = Counter(r["outcome"] for r in recs)
    k = out["correct"]
    lo, hi = wilson(k, n)
    lat = [r["latency_ms"] for r in recs]
    by_diff = {}
    for d in ("simple", "moderate", "challenging"):
        sub = [r for r in recs if r["difficulty"] == d]
        if sub:
            kd = sum(r["correct"] for r in sub)
            by_diff[d] = {"n": len(sub), "correct": kd, "accuracy": round(kd / len(sub), 4)}
    return {
        "n": n,
        "correct": k,
        "result_accuracy": round(k / n, 4) if n else 0.0,
        "result_accuracy_ci95": [round(lo, 4), round(hi, 4)],
        "execution_rate": round(sum(r["execution_success"] for r in recs) / n, 4) if n else 0.0,
        "invalid_sql": out["failed"],
        "abstained": out["abstained"],
        "no_sql": out["empty"],
        "ran_wrong": out["wrong"],
        "avg_latency_ms": round(sum(lat) / n) if n else 0,
        "median_latency_ms": round(median(lat)) if n else 0,
        "avg_prompt_tokens": round(sum(r.get("prompt_tokens", 0) for r in recs) / n) if n else 0,
        "avg_completion_tokens": round(sum(r.get("completion_tokens", 0) for r in recs) / n) if n else 0,
        "failures": dict(Counter(
            (r.get("execution_error") or r.get("execution_status") or "")[:40]
            for r in recs if r["outcome"] == "failed"
        ).most_common(6)),
        "by_difficulty": by_diff,
    }


def report(records: list[dict], arm_names: list[str]) -> dict:
    """Summary per arm on the questions every arm has answered, plus paired tests."""
    by_arm = {a: {r["question_id"]: r for r in records if r["arm"] == a} for a in arm_names}
    common = set.intersection(*(set(v) for v in by_arm.values())) if by_arm else set()
    summary = {a: arm_summary([by_arm[a][q] for q in sorted(common)]) for a in arm_names}
    pairs = {}
    for i, a in enumerate(arm_names):
        for b in arm_names[i + 1:]:
            only_a = sum(by_arm[a][q]["correct"] and not by_arm[b][q]["correct"] for q in common)
            only_b = sum(by_arm[b][q]["correct"] and not by_arm[a][q]["correct"] for q in common)
            both = sum(by_arm[a][q]["correct"] and by_arm[b][q]["correct"] for q in common)
            pairs[f"{a} vs {b}"] = {
                "both_correct": both, f"only_{a}": only_a, f"only_{b}": only_b,
                "mcnemar_exact_p": round(_mcnemar_p(only_a, only_b), 4),
            }
    return {"questions_compared": len(common), "arms": summary, "paired": pairs}
