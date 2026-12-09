"""Statistics helpers used by the evaluation reports."""

from verdict.eval.metrics import wilson


def test_wilson_interval():
    lo, hi = wilson(85, 100)
    assert 0.76 < lo < 0.78 and 0.90 < hi < 0.92
    assert wilson(0, 0) == (0.0, 0.0)

