"""Spot a voting split: the attempts fell into two big groups with different answers.

    find_split(grouping) -> [group_a, group_b] or None

"What was our revenue in 2017?" can mean product price only, or price plus
freight. When the attempts split into two big groups with different answers,
that is usually the question being read two ways, not the model being random.

The rule (plan section 7): the two largest groups each hold at least 3 of 8
attempts. With a different number of attempts the same share is used.
The labels for the two readings come from verdict.engine.ambiguity.label_meanings.
"""

from __future__ import annotations

import math

from verdict.eval.legacy.group import AnswerGroup, Grouping

#: Share of attempts each of the two groups must hold to count as a split.
SPLIT_MIN_SHARE = 3 / 8


def split_min_size(n: int) -> int:
    """Smallest group size that counts towards a split, for n attempts."""
    return max(2, math.ceil(SPLIT_MIN_SHARE * n - 1e-9))


def find_split(grouping: Grouping) -> list[AnswerGroup] | None:
    """Return the two big groups if the attempts split into two meanings."""
    groups = [g for g in grouping.groups if not g.is_empty_answer]
    if len(groups) < 2 or grouping.n_attempts == 0:
        return None
    need = split_min_size(grouping.n_attempts)
    a, b = groups[0], groups[1]
    if a.size >= need and b.size >= need:
        return [a, b]
    return None
