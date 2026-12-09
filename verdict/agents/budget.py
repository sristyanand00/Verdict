"""The ask's time budget, split by pipeline stage.

The pipeline runs in stages, not three equal calls:

    stage1    Agent 1 (analyst) and Agent 2 step 1 (challenger view), in parallel
    review    Agent 2 step 2 (challenger review)
    (the SQL runs here, under its own query timeout)
    verifier  Agent 3 (evidence verifier)

Each stage gets its share **of the time still left**, among the stages still to
run, so time an earlier stage did not use flows to the later ones:

    budget = Budget(60, StageShares(0.55, 0.20, 0.25))
    budget.stage("stage1")      # 33 s at the start
    ...                         # stage 1 took 5 s
    budget.stage("review")      # (60 - 5) * 0.20 / 0.45 = 24.4 s
    budget.stage("verifier")    # everything still left

The shares come from VERDICT_AGENT_SHARE_STAGE1 / _REVIEW / _VERIFIER; they
must each be above 0 and sum to 1 (see ``StageShares.validate``), or the server
refuses to start.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

Stage = Literal["stage1", "review", "verifier"]
STAGES: tuple[Stage, ...] = ("stage1", "review", "verifier")

#: How far the shares may be from summing to 1.
SHARE_TOLERANCE = 0.001
#: Seconds of an ask's budget kept back from the agents for the SQL run, at most (5% of the budget below).
SQL_RESERVE_S = 2.0
#: A stage is never given less than this, so a nearly spent budget still fails
#: as a timeout of that stage rather than as a zero-length call.
MIN_STAGE_S = 0.5


@dataclass(frozen=True)
class StageShares:
    stage1: float = 0.55
    review: float = 0.20
    verifier: float = 0.25

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        for name in STAGES:
            v = getattr(self, name)
            if not v > 0:
                raise ValueError(f"the {name} time share must be above 0, not {v}")
        total = sum(getattr(self, n) for n in STAGES)
        if abs(total - 1.0) > SHARE_TOLERANCE:
            raise ValueError(f"the agent time shares must sum to 1, not {total:g} "
                             "(VERDICT_AGENT_SHARE_STAGE1, _REVIEW, _VERIFIER)")

    @classmethod
    def from_env(cls, env: Callable[[str, str], str] | Mapping[str, str]) -> StageShares:
        get = env.get if isinstance(env, Mapping) else env

        def num(key: str, default: float) -> float:
            raw = str(get(key, str(default))).strip()
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f"{key} must be a number, not {raw!r}") from None

        return cls(num("VERDICT_AGENT_SHARE_STAGE1", 0.55), num("VERDICT_AGENT_SHARE_REVIEW", 0.20),
                   num("VERDICT_AGENT_SHARE_VERIFIER", 0.25))


@dataclass
class Budget:
    """``total_s`` seconds from now, shared out by stage. ``reserve_s`` is kept back
    from every stage before the verifier, for the SQL run between them."""

    total_s: float
    shares: StageShares = field(default_factory=StageShares)
    reserve_s: float = 0.0
    clock: Callable[[], float] = time.monotonic
    started_at: float = field(init=False)

    def __post_init__(self) -> None:
        if not self.total_s > 0:
            raise ValueError(f"the time budget must be above 0 seconds, not {self.total_s}")
        self.started_at = self.clock()

    @property
    def deadline(self) -> float:
        return self.started_at + self.total_s

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def stage(self, name: Stage) -> float:
        """Seconds for stage ``name``: its share of the time left among the stages from
        ``name`` on. The verifier, the last stage, gets everything left."""
        if name not in STAGES:
            raise ValueError(f"unknown stage {name!r}")
        later = STAGES[STAGES.index(name):]
        left = self.remaining()
        if name != "verifier":
            left = max(0.0, left - self.reserve_s)
        share = getattr(self.shares, name) / sum(getattr(self.shares, n) for n in later)
        return max(MIN_STAGE_S, left * share)


def ask_budget(seconds: float, shares: StageShares | None = None) -> Budget:
    """The budget for one ask or verification of ``seconds`` (at least 1), keeping
    ``min(SQL_RESERVE_S, 5%)`` back from stages 1 and 2 for the SQL run."""
    seconds = max(1.0, seconds)
    return Budget(seconds, shares or StageShares(), reserve_s=min(SQL_RESERVE_S, 0.05 * seconds))
