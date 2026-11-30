"""The two scorers side by side: where they agree, and each way they disagree.

compare_results_v1 (the project's scorer) decides training rewards and trust
results. bird_set_v1 (BIRD's official set rule) is what leaderboards use. Any
change that moves a case below from one column to the other changes reported
numbers, so it needs a new scorer version.
"""

import pytest

from verdict.eval import bird_official, trust_run
from verdict.eval.bird_official import BIRD_SCORER_VERSION, bird_correct, bird_set_equal
from verdict.verifier.compare import SCORER_VERSION, compare_results
from verdict.verifier.types import ExecutionResult


def ok(*rows):
    return ExecutionResult(status="ok", rows=tuple(tuple(r) for r in rows))


def project(cand, gold, gold_sql="SELECT x FROM t"):
    return cand.ok and compare_results(cand, gold, gold_sql).verdict == "correct"


# (name, candidate, gold, gold SQL, project scorer says, BIRD says)
CASES = [
    ("same rows", ok((1, "a"), (2, "b")), ok((1, "a"), (2, "b")), "SELECT x, y FROM t", True, True),
    ("row order without ORDER BY", ok((2,), (1,)), ok((1,), (2,)), "SELECT x FROM t", True, True),
    ("int vs float of the same number", ok((94,)), ok((94.0,)), "SELECT x FROM t", True, True),
    ("text vs number", ok(("94",)), ok((94,)), "SELECT x FROM t", False, False),
    ("NULL vs 0", ok((None,)), ok((0,)), "SELECT x FROM t", False, False),
    # the common disagreement: duplicates
    ("extra duplicate row", ok((1,), (1,)), ok((1,),), "SELECT x FROM t", False, True),
    ("missing duplicate row", ok((7,),), ok((7,), (7,)), "SELECT x FROM t", False, True),
    # column order: the project allows a consistent reordering, BIRD does not
    ("columns swapped", ok(("a", 1)), ok((1, "a")), "SELECT x, y FROM t", True, False),
    # rounding: the project rounds to 4 places, BIRD compares raw values
    ("differs after 4th decimal", ok((0.333331,)), ok((0.333333,)), "SELECT x FROM t", True, False),
    # row order with ORDER BY: the project checks it, BIRD's set does not
    ("wrong order with ORDER BY", ok((2,), (1,)), ok((1,), (2,)), "SELECT x FROM t ORDER BY x", False, True),
]


@pytest.mark.parametrize("name,cand,gold,gold_sql,want_project,want_bird", CASES, ids=[c[0] for c in CASES])
def test_both_scorers(name, cand, gold, gold_sql, want_project, want_bird):
    assert project(cand, gold, gold_sql) is want_project
    assert bird_correct(cand, gold) is want_bird


def test_a_failed_query_is_wrong_under_both():
    gold = ok((1,))
    for status in ("error", "timeout", "blocked"):
        cand = ExecutionResult(status=status, error="x")
        assert not project(cand, gold) and not bird_correct(cand, gold)


def test_a_failed_gold_query_makes_bird_wrong():
    assert not bird_correct(ok((1,)), ExecutionResult(status="timeout"))


def test_unhashable_values_do_not_crash():
    assert bird_set_equal([([1],)], [([1],)]) is False


def test_scorer_versions_are_named():
    # Renaming either is a deliberate act: results carry these names.
    assert SCORER_VERSION == "compare_results_v1"
    assert BIRD_SCORER_VERSION == "bird_set_v1"


def test_trust_run_uses_the_same_bird_rule():
    assert trust_run.bird_set_match is bird_official.bird_set_match
