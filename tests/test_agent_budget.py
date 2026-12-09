"""The ask's time budget by pipeline stage (verdict/agents/budget.py)."""

from __future__ import annotations

import time

import pytest
from verdict.agents.budget import MIN_STAGE_S, Budget, StageShares, ask_budget

from tests.test_agents import DEFAULT, ctx, run, scripted, tiny, verdict  # noqa: F401  (tiny: fixture)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# -- shares ------------------------------------------------------------------------------------

def test_default_shares_give_the_analyst_the_largest_share():
    s = StageShares()
    assert (s.stage1, s.review, s.verifier) == (0.55, 0.20, 0.25)
    assert s.stage1 > s.review and s.stage1 > s.verifier


@pytest.mark.parametrize("shares", [(0.5, 0.2, 0.2), (0.6, 0.3, 0.25), (1.0, 0.0, 0.0), (0.8, 0.4, -0.2)])
def test_shares_must_be_positive_and_sum_to_one(shares):
    with pytest.raises(ValueError):
        StageShares(*shares)


def test_shares_tolerate_rounding():
    StageShares(0.3334, 0.3333, 0.3333)      # sums to 1.0000 within 0.001
    StageShares(0.5505, 0.2, 0.25)           # 1.0005


def test_shares_from_env_refuse_bad_values():
    env = {"VERDICT_AGENT_SHARE_STAGE1": "0.6", "VERDICT_AGENT_SHARE_REVIEW": "0.15",
           "VERDICT_AGENT_SHARE_VERIFIER": "0.25"}
    assert StageShares.from_env(env) == StageShares(0.6, 0.15, 0.25)
    assert StageShares.from_env({}) == StageShares()
    with pytest.raises(ValueError, match="sum to 1"):
        StageShares.from_env({**env, "VERDICT_AGENT_SHARE_STAGE1": "0.9"})
    with pytest.raises(ValueError, match="number"):
        StageShares.from_env({**env, "VERDICT_AGENT_SHARE_REVIEW": "a fifth"})


def test_server_refuses_to_start_with_bad_shares(monkeypatch):
    """AppState.from_env reads the shares; a bad value stops the server."""
    import verdict.api.state as state_mod

    monkeypatch.setenv("VERDICT_AGENT_SHARE_STAGE1", "0.7")       # 0.7 + 0.2 + 0.25 = 1.15
    monkeypatch.setattr(state_mod, "open_store", lambda: None)   # no app database for this check
    monkeypatch.setattr(state_mod, "load_models", list)
    monkeypatch.setattr(state_mod, "preloaded_databases", lambda **_: [])
    with pytest.raises(ValueError, match="sum to 1"):
        state_mod.AppState.from_env()


# -- time flows to later stages -----------------------------------------------------------------

def test_each_stage_gets_its_share_of_the_time_left():
    clock = Clock()
    b = Budget(100, StageShares(), clock=clock)
    assert b.stage("stage1") == pytest.approx(55)
    clock.t += 5                                   # stage 1 was fast
    assert b.stage("review") == pytest.approx(95 * 0.20 / 0.45)
    clock.t += 5
    assert b.stage("verifier") == pytest.approx(90)     # everything left: far more than 25
    clock.t += 200
    assert b.stage("verifier") == MIN_STAGE_S          # spent: still a (short) positive limit


def test_reserve_is_kept_back_for_the_sql_run():
    clock = Clock()
    b = Budget(100, StageShares(), reserve_s=2.0, clock=clock)
    assert b.stage("stage1") == pytest.approx(98 * 0.55)
    assert b.stage("verifier") == pytest.approx(100)    # the verifier comes after the SQL run
    assert ask_budget(60).reserve_s == 2.0 and ask_budget(10).reserve_s == pytest.approx(0.5)
    assert ask_budget(0).total_s == 1.0


def test_unknown_stage_and_empty_budget_are_refused():
    with pytest.raises(ValueError):
        Budget(0)
    with pytest.raises(ValueError):
        Budget(10).stage("sql")  # type: ignore[arg-type]


# -- the pipeline uses the budget ----------------------------------------------------------------

def test_a_fast_stage1_gives_the_verifier_more_than_its_share(tiny):  # noqa: F811
    """Total 4 s: the verifier's fixed share would be 1 s, and a third 1.33 s. It needs 1.6 s,
    and gets it because stages 1 and 2 answered at once."""
    def slow_verifier(prompt):
        time.sleep(1.6)
        return verdict()

    res = run(ctx(), scripted({**DEFAULT, "evidence_verifier": slow_verifier}), tiny,
              budget=Budget(4.0, StageShares()))
    call = res.call("evidence_verifier")
    assert call is not None and call.ok, call
    assert res.verifier is not None


def test_a_stalled_analyst_times_out_at_its_share(tiny):  # noqa: F811
    """Deterministic: the analyst waits on its *own* call's cancel event (the challenger runs at
    the same time, so "the last event recorded" may be the challenger's, which is never set,
    and the run would then wait for the stalled thread), and the budget's clock is frozen
    while the shares are computed, so stage 1 is exactly 55% of 2 s whatever the load."""
    provider = None

    def stalled(prompt):
        event = provider.cancel_events[provider.prompts.index(prompt)]    # this call's own event
        event.wait(5)                             # until the pipeline cancels it
        return "{}"

    provider = scripted({**DEFAULT, "primary_analyst": stalled})
    frozen = time.monotonic()
    t = time.monotonic()
    res = run(ctx(), provider, tiny, budget=Budget(2.0, StageShares(), clock=lambda: frozen))
    took = time.monotonic() - t
    a = res.call("primary_analyst")
    assert a is not None and not a.ok and a.error == "timed out after 1.1s", a
    assert res.plan is None and res.final_decision().decision != "ALLOW"
    assert took < 1.9           # stopped at its share (55% of 2 s), not the whole budget


def test_agent_timeout_s_still_works_without_a_budget(tiny):  # noqa: F811
    provider = None

    def stalled(prompt):
        provider.cancel_events[provider.prompts.index(prompt)].wait(5)
        return "{}"

    provider = scripted({**DEFAULT, "primary_analyst": stalled})
    res = run(ctx(), provider, tiny, agent_timeout_s=0.3)
    assert res.call("primary_analyst").error == "timed out after 0.3s"
