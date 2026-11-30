"""The trust run: does Trusted / Review / Reject predict correctness on the served model?

    run_question(task, setup)          one BIRD dev question through the product's ask()
    rebuild_grouping(record)           the engine's Grouping, from a saved record
    verdict_at(record, thresholds)     the product verdict under other thresholds
    threshold_sweep(records, grid)     Trusted coverage and precision per green threshold
    choose_thresholds(records, rule)   thresholds picked on the calibration half only
    report(records, thresholds)        the numbers for one half

Design (docs/TRUST-RUN.md has the long version):

* Generation is the product's own ``verdict.engine.ask.ask`` with the writer the
  API builds (``verdict.api.state.load_models`` + ``make_writer``). Nothing here
  writes prompts or calls the model directly, so the experiment cannot drift
  from what users get. The only addition is BIRD's evidence as the prompt's
  hint line (``--no-evidence`` turns it off); the API sends no hint.
* Correctness uses gold answers: every candidate's result is compared with the
  gold query's result by ``verdict.verifier.compare.compare_results`` (the
  project's scorer, ``SCORER_VERSION``). "It ran" is recorded separately and is
  never counted as correct. BIRD's official rule (set equality of raw rows) is
  recorded next to it under its own name, ``bird_set_match``.
* Trust levels are never decided at run time for the analysis. Each record
  keeps the raw ingredients (groups, sizes, flags, the sanity warning, the
  concept gap), and ``verdict_at`` re-applies ``verdict.engine.trust.product_verdict``,
  the same function ``ask()`` calls. A run-time check confirms that re-scoring
  with the run's thresholds gives the verdict ``ask()`` returned.
* Thresholds are chosen on the calibration half with a rule fixed in code
  before any data was seen, frozen to a file, and only then scored on the test
  half.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from verdict.data.loaders import BirdTask
from verdict.engine.ambiguity import find_split
from verdict.engine.generate import missing_schema_concept
from verdict.engine.group import AnswerGroup, Grouping
from verdict.engine.trust import NEVER, needed_for_green, product_verdict, sanity_warning_of
from verdict.eval.metrics import rate
from verdict.verifier.compare import SCORER_VERSION, _norm_row, compare_results, gold_has_order_by
from verdict.verifier.pool import execute_isolated
from verdict.verifier.types import ExecutionResult

#: Same limit as eval/harness.py: some BIRD gold queries need more than 5 s.
GOLD_TIMEOUT_S = 60.0

#: Raw rows kept per candidate. Hashes and counts always cover every row.
STORED_ROWS = 1000

#: The threshold values tried on the calibration half.
GRID = tuple(round(0.50 + 0.05 * i, 2) for i in range(11))  # 0.50 ... 1.00

#: How thresholds are chosen. Fixed before the run; recorded in the frozen file.
SELECTION_RULE = {
    "green": "smallest green in GRID whose Trusted precision on the calibration half is >= "
             "green_target with at least min_trusted Trusted answers (most coverage at that precision); "
             "if none qualifies, green = 1.01 (Trusted is turned off)",
    "yellow": "smallest yellow in GRID, at most green, whose shown answers (Trusted + Review) on the "
              "calibration half are right >= yellow_target of the time with at least min_trusted answers; "
              "if none qualifies, yellow = green",
    "cannot_answer": "kept from the current thresholds file: this run has no unanswerable questions",
}
DEFAULT_GREEN_TARGET = 0.85
DEFAULT_YELLOW_TARGET = 0.60
DEFAULT_MIN_TRUSTED = 10


# -- the question set -------------------------------------------------------------

def fresh_sample(tasks: list[BirdTask], exclude: set[int], n: int, seed: int = 0) -> list[int]:
    """``n`` question ids not in ``exclude``, proportional to (database, difficulty).

    Each stratum gets its share of ``n`` rounded down; the leftover places go
    to the strata with the largest remainders (ties by name), so the sample
    mirrors the pool and is the same every time for the same inputs.
    """
    pool: dict[tuple[str, str], list[int]] = defaultdict(list)
    for t in tasks:
        if t.question_id not in exclude:
            pool[(t.db_id, t.difficulty)].append(t.question_id)
    total = sum(len(v) for v in pool.values())
    if n > total:
        raise ValueError(f"asked for {n} questions, only {total} are left after the exclusions")
    exact = {k: n * len(v) / total for k, v in pool.items()}
    take = {k: int(x) for k, x in exact.items()}
    for k in sorted(exact, key=lambda k: (-(exact[k] - take[k]), k))[: n - sum(take.values())]:
        take[k] += 1
    rng = random.Random(seed)
    picked: list[int] = []
    for k in sorted(pool):
        ids = sorted(pool[k])
        rng.shuffle(ids)
        picked.extend(ids[: take[k]])
    return sorted(picked)


def stratified_split(tasks: list[BirdTask], seed: int = 0) -> tuple[list[int], list[int]]:
    """Deterministic 50/50 split of question ids into (calibration, test).

    Within each (database, difficulty) stratum the ids are sorted, shuffled with
    ``random.Random(seed)`` and dealt alternately, so both halves cover the
    same databases and difficulties. Odd strata alternate which half gets the
    extra question, keeping the halves the same size.
    """
    strata: dict[tuple[str, str], list[int]] = defaultdict(list)
    for t in tasks:
        strata[(t.db_id, t.difficulty)].append(t.question_id)
    rng = random.Random(seed)
    calib: list[int] = []
    test: list[int] = []
    extra_to_calib = True
    for key in sorted(strata):
        ids = sorted(strata[key])
        rng.shuffle(ids)
        first, second = (calib, test) if extra_to_calib else (test, calib)
        for i, q in enumerate(ids):
            (first if i % 2 == 0 else second).append(q)
        if len(ids) % 2:
            extra_to_calib = not extra_to_calib
    return sorted(calib), sorted(test)


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# -- one question -----------------------------------------------------------------

@dataclass
class Setup:
    """Everything that decides a candidate, fixed for the whole run."""

    writer: object
    prompt_style: str
    allow_sample_values: bool
    n: int
    thresholds: dict[str, float]
    use_evidence: bool = True
    auto_repair: bool = False
    metadata: dict = field(default_factory=dict)


def sql_key(sql: str) -> str:
    """SQL text for SQL agreement: whitespace collapsed, trailing semicolons dropped.

    Case is kept, because lowering would also change string literals.
    """
    return re.sub(r"\s+", " ", sql or "").strip().rstrip(";").strip()


def _jsonable(v):
    if isinstance(v, (bytes, bytearray)):
        return {"bytes_hex": bytes(v).hex()}
    if isinstance(v, float) and v != v:
        return "NaN"
    return v


def normalized_rows(result: ExecutionResult) -> list[list]:
    """Rows after compare.py's value rules, as JSON lists.

    Values are tagged ("num", 94.0), ("str", "Pune"), ("null",) exactly as the
    scorer sees them. Row order is kept as returned; ``result_hash`` sorts.
    """
    return [[list(map(_jsonable, cell)) for cell in _norm_row(row)] for row in result.rows]


def result_hash(result: ExecutionResult) -> str:
    """Hash of the normalized result, ignoring row order, keeping column order.

    A key for reading the records. Grouping and correctness do not use it:
    they use compare_results, which also accepts a different column order.
    """
    rows = sorted(json.dumps(r, sort_keys=True) for r in normalized_rows(result))
    blob = json.dumps({"columns": len(result.columns), "rows": rows})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def answer_shape(result: ExecutionResult | None) -> str | None:
    """"single-cell" (one row, one column), "empty" (no rows) or "multi-cell"."""
    if result is None or not result.ok:
        return None
    if not result.rows:
        return "empty"
    if len(result.rows) == 1 and len(result.rows[0]) == 1:
        return "single-cell"
    return "multi-cell"


def bird_set_match(cand: ExecutionResult, gold: ExecutionResult) -> bool:
    """BIRD's official rule: set(predicted rows) == set(gold rows), raw values.

    Ignores duplicates and row order, but not column order or 94 vs 94.0 in
    text. Recorded for comparison with the leaderboard; not used for trust.
    """
    try:
        return set(map(tuple, cand.rows)) == set(map(tuple, gold.rows))
    except TypeError:  # an unhashable value; BIRD's script would fail too
        return False


def _exec_dict(r: ExecutionResult) -> dict:
    return {
        "status": r.status,
        "columns": list(r.columns),
        "rows": [list(map(_jsonable, row)) for row in r.rows[:STORED_ROWS]],
        "row_count": len(r.rows),
        "rows_stored": min(len(r.rows), STORED_ROWS),
        "truncated_by_executor": r.truncated,
        "error": r.error,
        "elapsed_ms": r.elapsed_ms,
    }


def run_question(task: BirdTask, setup: Setup, split: str) -> tuple[dict, list[dict]]:
    """Ask the product one question, score every candidate against gold.

    Returns (question record, candidate records).
    """
    from verdict.engine.ask import ask

    start = time.monotonic()
    answer = ask(
        task.db_path, task.question, writer=setup.writer, n=setup.n, thresholds=setup.thresholds,
        knowledge={}, second_writer=None, prompt_style=setup.prompt_style,
        allow_sample_values=setup.allow_sample_values, mode="auto", auto_repair=setup.auto_repair,
        hint=task.evidence if setup.use_evidence and task.evidence else None,
    )
    ask_seconds = time.monotonic() - start
    usage = getattr(setup.writer, "last_usage", None) or {}

    gold = execute_isolated(task.gold_sql, task.db_path, timeout_s=GOLD_TIMEOUT_S)
    grouping = answer.grouping
    meta = setup.metadata

    def correct_of(r: ExecutionResult | None) -> bool:
        return bool(gold.ok and r is not None and r.ok
                    and compare_results(r, gold, task.gold_sql).verdict == "correct")

    candidates = []
    for i, a in enumerate(answer.attempts):
        r = grouping.results[i] if i < len(grouping.results) else None
        ran = r is not None and r.ok
        candidates.append({
            "question_id": task.question_id,
            "database_id": task.db_id,
            "question": task.question,
            "split": split,
            "candidate_id": i,
            "kind": a.kind,
            "generated_sql": a.sql,
            "raw_reply": a.raw,
            "execution_success": ran,
            "execution_error": None if ran else (r.error if r is not None else
                                                 ("model replied CANNOT_ANSWER" if a.kind == "cannot_answer"
                                                  else "no SQL in the reply")),
            "execution_time_ms": r.elapsed_ms if r is not None else None,
            "raw_result": _exec_dict(r) if ran else None,
            "normalized_result": normalized_rows(r)[:STORED_ROWS] if ran else None,
            "result_hash": result_hash(r) if ran else None,
            "answer_shape": answer_shape(r),
            "correct": correct_of(r),
            "bird_set_match": bool(ran and gold.ok and bird_set_match(r, gold)),
            "model_name": meta.get("model_name"),
            "model_version": meta.get("model_digest"),
            "checkpoint": meta.get("checkpoint"),
            "prompt_version": meta.get("prompt_version"),
            "decoding_config": meta.get("decoding"),
        })

    sql_counts = Counter(sql_key(c["generated_sql"]) for c in candidates if c["kind"] == "sql")
    groups = []
    for g in grouping.groups:
        groups.append({
            "members": list(g.members),
            "size": g.size,
            "representative": g.members[0],
            "is_empty": g.is_empty_answer,
            "is_zero": g.is_zero_answer,
            "correct": correct_of(g.result),
            "bird_set_match": bool(gold.ok and bird_set_match(g.result, gold)),
            "shape": answer_shape(g.result),
        })
    n = grouping.n_attempts
    top = groups[0] if groups else None
    early = not answer.attempts
    # Both late rules are saved whatever the run's verdict was, because under
    # other thresholds the same question can reach them. Same calls as ask().
    sanity_warning = sanity_warning_of(answer.sanity)
    concept_gap = None if early else missing_schema_concept(
        task.question, answer.schema, knowledge_terms=[],
        generated_sql=grouping.top.sqls[0] if grouping.top is not None else "",
    )
    record = {
        "question_id": task.question_id,
        "database_id": task.db_id,
        "difficulty": task.difficulty,
        "question": task.question,
        "evidence": task.evidence,
        "split": split,
        "gold_sql": task.gold_sql,
        "gold_status": gold.status,
        "gold_error": gold.error,
        "gold_result": _exec_dict(gold) if gold.ok else None,
        "gold_shape": answer_shape(gold),
        "gold_ordered": gold_has_order_by(task.gold_sql),
        "n": n,
        "n_cannot_answer": grouping.n_cannot_answer,
        "n_failed": grouping.n_failed,
        "n_ran": sum(c["execution_success"] for c in candidates),
        "n_correct": sum(c["correct"] for c in candidates),
        "groups": groups,
        "unique_sql_count": len(sql_counts),
        "unique_result_count": len(groups),
        "largest_sql_agreement": max(sql_counts.values(), default=0),
        "largest_result_agreement": top["size"] if top else 0,
        "majority_agreement": (top["size"] / n) if top and n else 0.0,
        "top_correct": bool(top and top["correct"]),
        "top_shape": top["shape"] if top else None,
        "single_attempt_correct": bool(candidates and candidates[0]["correct"]),
        "sanity_warning": sanity_warning,
        "concept_gap": answer.missing if early else concept_gap,
        "early_reject": early,
        "live_verdict": answer.verdict,
        "live_reasons": [{"code": r.code, "text": r.text} for r in answer.reasons],
        "live_agreement_level": answer.level,
        "live_thresholds": dict(setup.thresholds),
        "ask_seconds": round(ask_seconds, 3),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
    }
    return record, candidates


# -- re-scoring ---------------------------------------------------------------------

def rebuild_grouping(rec: dict, candidates: list[dict]) -> Grouping:
    """The engine's Grouping for a saved question, without running SQL again.

    Groups come from the saved membership; each group's result is its
    representative candidate's stored rows. The emptiness and zero flags are
    checked against the saved ones, so a stored-row cap can never change a
    verdict silently.
    """
    by_id = {c["candidate_id"]: c for c in candidates}
    groups = []
    for g in rec["groups"]:
        raw = by_id[g["representative"]]["raw_result"]
        result = ExecutionResult(status="ok", rows=tuple(tuple(r) for r in raw["rows"]),
                                 columns=tuple(raw["columns"]))
        grp = AnswerGroup(result=result, members=list(g["members"]),
                          sqls=[by_id[m]["generated_sql"] for m in g["members"]])
        if grp.is_empty_answer != g["is_empty"] or grp.is_zero_answer != g["is_zero"]:
            raise ValueError(f"question {rec['question_id']}: stored rows do not reproduce the group flags")
        groups.append(grp)
    return Grouping(n_attempts=rec["n"], groups=groups, n_cannot_answer=rec["n_cannot_answer"],
                    n_failed=rec["n_failed"], results=[None] * rec["n"])


def verdict_at(rec: dict, candidates: list[dict], thresholds: dict[str, float]) -> str:
    """The product verdict this question would get under ``thresholds``."""
    if rec["early_reject"]:
        return "reject"
    grouping = rebuild_grouping(rec, candidates)
    split = find_split(grouping)
    return product_verdict(grouping, thresholds, split, None, None,
                           rec["concept_gap"], rec["sanity_warning"]).level


# -- metrics ------------------------------------------------------------------------

@dataclass
class Scored:
    """One question with its verdict under some thresholds."""

    rec: dict
    verdict: str


def usable(records: list[dict]) -> list[dict]:
    """Questions whose gold query ran. A failed gold cannot score anything."""
    return [r for r in records if r["gold_status"] == "ok"]


def score(records: list[dict], cands: dict[int, list[dict]], t: dict[str, float]) -> list[Scored]:
    return [Scored(r, verdict_at(r, cands[r["question_id"]], t)) for r in usable(records)]


def _level_block(rows: list[Scored], total: int) -> dict:
    right = sum(s.rec["top_correct"] for s in rows)
    return {
        "count": len(rows),
        "share_of_questions": rate(len(rows), total),
        "top_answer_correct": rate(right, len(rows)),
        "top_answer_wrong": len(rows) - right,
    }


def summarize(scored: list[Scored]) -> dict:
    """Trusted / Review / Reject numbers for one set of scored questions."""
    total = len(scored)
    by = {lv: [s for s in scored if s.verdict == lv] for lv in ("trusted", "review", "reject")}
    tr = by["trusted"]
    tr_right = sum(s.rec["top_correct"] for s in tr)
    return {
        "questions": total,
        "trusted": {
            "count": len(tr),
            "coverage": rate(len(tr), total),
            "correct": tr_right,
            "incorrect": len(tr) - tr_right,
            "precision": rate(tr_right, len(tr)),
            # Wrong answers labelled Trusted, among Trusted and among all questions.
            "false_trust_rate": rate(len(tr) - tr_right, len(tr)),
            "false_trust_per_question": rate(len(tr) - tr_right, total),
        },
        "review": _level_block(by["review"], total),
        "reject": {**_level_block(by["reject"], total),
                   "withheld_but_right": sum(s.rec["top_correct"] for s in by["reject"])},
        "baselines": {
            "single_attempt": rate(sum(s.rec["single_attempt_correct"] for s in scored), total),
            "majority_vote": rate(sum(s.rec["top_correct"] for s in scored), total),
            "any_attempt_correct": rate(sum(s.rec["n_correct"] > 0 for s in scored), total),
        },
    }


def by_group(scored: list[Scored], key) -> dict:
    out: dict = {}
    for name in sorted({key(s) for s in scored}, key=str):
        out[str(name)] = summarize([s for s in scored if key(s) == name])
    return out


def threshold_sweep(records: list[dict], cands: dict[int, list[dict]], base: dict[str, float],
                    grid: tuple[float, ...] = GRID) -> list[dict]:
    """For each green value: what Trusted would cover and how often it would be right.

    Yellow is set to min(base yellow, green) so it never blocks Trusted.
    """
    rows = []
    for g in grid:
        t = {**base, "green": g, "yellow": min(base["yellow"], g)}
        s = summarize(score(records, cands, t))
        tr = s["trusted"]
        rows.append({
            "green": g,
            "needs_agreeing": needed_for_green(max((r["n"] for r in records), default=8), t),
            "trusted_count": tr["count"],
            "coverage": tr["coverage"],
            "trusted_correct": tr["correct"],
            "trusted_wrong": tr["incorrect"],
            "precision": tr["precision"],
            "false_trust_rate": tr["false_trust_rate"],
        })
    return rows


def yellow_sweep(records: list[dict], cands: dict[int, list[dict]], base: dict[str, float],
                 green: float, grid: tuple[float, ...] = GRID) -> list[dict]:
    """For each yellow value at most ``green``: how many answers are shown and how often right."""
    rows = []
    for y in grid:
        if y > green:
            continue
        t = {**base, "green": green, "yellow": y}
        scored = score(records, cands, t)
        shown = [s for s in scored if s.verdict in ("trusted", "review")]
        rows.append({"yellow": y, "shown": len(shown),
                     "shown_correct": rate(sum(s.rec["top_correct"] for s in shown), len(shown)),
                     "rejected": len(scored) - len(shown)})
    return rows


def choose_thresholds(records: list[dict], cands: dict[int, list[dict]], base: dict[str, float],
                      green_target: float = DEFAULT_GREEN_TARGET,
                      yellow_target: float = DEFAULT_YELLOW_TARGET,
                      min_trusted: int = DEFAULT_MIN_TRUSTED) -> dict:
    """Apply SELECTION_RULE to the calibration records."""
    sweep = threshold_sweep(records, cands, base)
    ok = [row for row in sweep
          if row["trusted_count"] >= min_trusted and row["precision"]["rate"] >= green_target]
    green = ok[0]["green"] if ok else NEVER
    ysweep = yellow_sweep(records, cands, base, min(green, 1.0))
    yok = [row for row in ysweep
           if row["shown"] >= min_trusted and row["shown_correct"]["rate"] >= yellow_target]
    yellow = yok[0]["yellow"] if yok else min(green, 1.0)
    return {
        "green": green,
        "yellow": min(yellow, green),
        "cannot_answer": base["cannot_answer"],
        "green_target": green_target,
        "yellow_target": yellow_target,
        "min_trusted": min_trusted,
        "green_target_met": bool(ok),
        "rule": SELECTION_RULE,
        "sweep": sweep,
        "yellow_sweep": ysweep,
    }


def auroc(scores: list[float], labels: list[bool]) -> float | None:
    """Chance that a random right answer has a higher score than a random wrong one (ties count half)."""
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return None
    wins = sum((p > q) + 0.5 * (p == q) for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


def agreement_table(records: list[dict], field_name: str) -> list[dict]:
    """Accuracy of the top answer at each value of an agreement count (8, 7, ... 0)."""
    recs = usable(records)
    out = []
    for k in sorted({r[field_name] for r in recs}, reverse=True):
        at = [r for r in recs if r[field_name] == k]
        out.append({field_name: k, **rate(sum(r["top_correct"] for r in at), len(at))})
    return out


def risk_coverage(records: list[dict]) -> list[dict]:
    """Answer only when at least k of n agree: coverage and accuracy for each k."""
    recs = usable(records)
    n = max((r["n"] for r in recs), default=8)
    out = []
    for k in range(n, 0, -1):
        shown = [r for r in recs if r["largest_result_agreement"] >= k]
        out.append({"min_agreeing": k, "coverage": rate(len(shown), len(recs)),
                    "accuracy": rate(sum(r["top_correct"] for r in shown), len(shown))})
    return out


def report(records: list[dict], cands: dict[int, list[dict]], t: dict[str, float]) -> dict:
    """Everything reported for one half under thresholds ``t``."""
    scored = score(records, cands, t)
    recs = usable(records)
    shares = [r["majority_agreement"] for r in recs]
    return {
        "thresholds": {k: t[k] for k in ("green", "yellow", "cannot_answer")},
        "questions_total": len(records),
        "questions_scored": len(recs),
        "gold_failed": [r["question_id"] for r in records if r["gold_status"] != "ok"],
        "overall": summarize(scored),
        "by_gold_shape": by_group(scored, lambda s: s.rec["gold_shape"]),
        "by_top_answer_shape": by_group(scored, lambda s: s.rec["top_shape"]),
        "by_difficulty": by_group(scored, lambda s: s.rec["difficulty"]),
        "auroc_result_agreement": auroc(shares, [r["top_correct"] for r in recs]),
        "auroc_sql_agreement": auroc([r["largest_sql_agreement"] / r["n"] if r["n"] else 0.0 for r in recs],
                                     [r["top_correct"] for r in recs]),
        "result_agreement_table": agreement_table(records, "largest_result_agreement"),
        "sql_agreement_table": agreement_table(records, "largest_sql_agreement"),
        "risk_coverage": risk_coverage(records),
        "executability_vs_correctness": {
            "candidates": sum(r["n"] for r in recs),
            "ran": sum(r["n_ran"] for r in recs),
            "correct": sum(r["n_correct"] for r in recs),
        },
        "scorer_disagreements": scorer_disagreements(recs),
    }


def scorer_disagreements(recs: list[dict]) -> dict:
    """Top answers where the project's scorer and BIRD's set rule disagree."""
    a = sum(1 for r in recs if r["groups"] and r["groups"][0]["correct"] and not r["groups"][0]["bird_set_match"])
    b = sum(1 for r in recs if r["groups"] and not r["groups"][0]["correct"] and r["groups"][0]["bird_set_match"])
    return {"project_correct_bird_wrong": a, "project_wrong_bird_correct": b}


def check_live_verdicts(records: list[dict], cands: dict[int, list[dict]]) -> list[int]:
    """Question ids where re-scoring with the run's own thresholds does not give ask()'s verdict."""
    bad = []
    for r in records:
        if verdict_at(r, cands[r["question_id"]], r["live_thresholds"]) != r["live_verdict"]:
            bad.append(r["question_id"])
    return bad


def wilson_text(x: dict) -> str:
    if not x["n"]:
        return "-"
    return f"{x['rate']:.1%} ({x['k']}/{x['n']}, 95% range {x['low']:.1%}-{x['high']:.1%})"
