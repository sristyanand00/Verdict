"""BIRD's official execution-accuracy rule, kept apart from the project's scorer.

Two scorers exist in this repo, and every reported number must name which one
made it:

    compare_results_v1  (verdict.verifier.compare, SCORER_VERSION)
        The project's rule. Decides the GRPO reward, the agreement groups and
        "correct" in every training and trust result. Duplicate rows count
        (multiset), numbers are rounded to 4 places (94 equals 94.0), column
        order does not matter, row order matters only when the gold query's
        outer query has ORDER BY.

    bird_set_v1  (this module, BIRD_SCORER_VERSION)
        The rule in BIRD's own evaluation script:
        ``set(predicted_rows) == set(gold_rows)`` on the raw rows. Duplicates and
        row order are ignored. Column order and value types are not: 94 and 94.0
        are equal (Python compares them equal), but '94' and 94 are not, and a
        swapped column order is wrong. This is the rule behind leaderboard
        numbers.

Where they disagree (both were measured on rescored runs; the files are in git history):
    * duplicate rows:     project wrong, BIRD right   (the common case)
    * columns swapped:    project right, BIRD wrong
    * values that differ only after the 4th decimal: project right, BIRD wrong

A query that did not run is wrong under both rules.
"""

from __future__ import annotations

from verdict.verifier.types import ExecutionResult

BIRD_SCORER_VERSION = "bird_set_v1"


def bird_set_equal(pred_rows, gold_rows) -> bool:
    """BIRD's rule on two row lists: equal as sets of tuples."""
    try:
        return set(map(tuple, pred_rows)) == set(map(tuple, gold_rows))
    except TypeError:  # an unhashable value; BIRD's script would fail too
        return False


def bird_set_match(cand: ExecutionResult, gold: ExecutionResult) -> bool:
    """BIRD's rule on two execution results.

    Only the rows are compared, as BIRD does. Callers decide what a failed run
    means; ``bird_correct`` applies BIRD's convention (failed means wrong).
    """
    return bird_set_equal(cand.rows, gold.rows)


def bird_correct(cand: ExecutionResult, gold: ExecutionResult) -> bool:
    """Correct under BIRD's rule: both queries ran and their row sets are equal."""
    return cand.ok and gold.ok and bird_set_match(cand, gold)
