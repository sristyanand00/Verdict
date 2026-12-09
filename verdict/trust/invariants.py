"""Approved result invariants, checked on the rows a permitted query returned.

Invariants are part of an approved semantic contract (``invariants``), so they
are approved with it and scoped to its metric; a historical pattern never
becomes a rule by itself. Kinds (verdict/engine/contracts.py):

    range     the metric is within [min, max]                    rate in [0, 1]
    at_most   the metric <= another metric in the same row       delivered <= total
    sum_of    the metric == sum(parts) - sum(minus), within a
              relative tolerance                                 net = gross - discounts

The semantic validator says which result column holds which metric
(``SemanticReport.metric_columns``). An invariant whose metric, or a metric it
refers to, is not in the result is reported as skipped: it does not apply to
this result (``at_most total_orders`` says nothing when only delivered orders
were asked for). Skipped is visible in the receipt and is not a pass; it does
not hold the decision, or every such invariant would force a review of every
question that does not also ask for the other metric. NULL values are skipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from verdict.engine.contracts import AtMost, Range, SemanticContract, SumOf
from verdict.engine.trust import Check, failed, passed, skipped
from verdict.verifier.types import ExecutionResult

#: Rows reported per failed invariant.
MAX_EXAMPLES = 3


def _num(v: object) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def check_invariants(
    contracts: Sequence[SemanticContract], metric_columns: Mapping[str, int], result: ExecutionResult,
) -> list[Check]:
    """One check per invariant of each contract whose metric is in the result."""
    out: list[Check] = []
    if not result.ok:
        return out
    for c in contracts:
        if c.metric_id not in metric_columns:
            continue
        col = metric_columns[c.metric_id]
        for n, inv in enumerate(c.invariants, 1):
            # unique per invariant: two ranges on one metric are two checks
            name = f"invariant:{c.metric_id}:{inv.kind}" + (f":{n}" if len(c.invariants) > 1 else "")
            refs = [inv.other_metric] if isinstance(inv, AtMost) else \
                [*inv.parts, *inv.minus] if isinstance(inv, SumOf) else []
            absent = [r for r in refs if r not in metric_columns]
            if absent:
                out.append(skipped(name, "invariant", f"not in the result: {', '.join(absent)}"))
                continue
            bad = []
            for i, row in enumerate(result.rows):
                v = _num(row[col])
                if v is None:
                    continue
                if isinstance(inv, Range):
                    ok = (inv.min is None or v >= inv.min) and (inv.max is None or v <= inv.max)
                    if not ok:
                        bad.append(f"row {i + 1}: {v} outside [{inv.min}, {inv.max}]")
                elif isinstance(inv, AtMost):
                    other = _num(row[metric_columns[inv.other_metric]])
                    if other is not None and v > other:
                        bad.append(f"row {i + 1}: {v} > {inv.other_metric} {other}")
                elif isinstance(inv, SumOf):
                    vals = [_num(row[metric_columns[r]]) for r in refs]
                    if any(x is None for x in vals):
                        continue
                    total = sum(vals[: len(inv.parts)]) - sum(vals[len(inv.parts):])  # type: ignore[arg-type]
                    if abs(v - total) > inv.tolerance * max(abs(v), abs(total), 1e-12):
                        bad.append(f"row {i + 1}: {v} != {total:g}")
            out.append(failed(name, "invariant", "; ".join(bad[:MAX_EXAMPLES])
                              + (f" (+{len(bad) - MAX_EXAMPLES} more)" if len(bad) > MAX_EXAMPLES else ""))
                       if bad else passed(name, "invariant"))
    return out
