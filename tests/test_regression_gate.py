"""The CI regression gate (verdict/eval/regression_gate.py): what passes, what fails."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from verdict.eval import regression_gate as gate
from verdict.eval.mutations import MutationReport, Outcome, run_mutation_suite

CLEAN_EXAM = {"items": 105, "accuracy": 0.93, "false_allow_rate": 0.0, "false_allows": 0, "false_allow_ids": [],
              "security_violations": 0, "security_violation_ids": [], "review_rate": 0.1, "decisions": {}}
CLEAN_MUTATIONS = {"mutants": 40, "detection_rate": 1.0, "allowed_mutants": [], "correct_queries": 10,
                   "false_block_rate": 0.0, "false_review_rate": 0.0}


def test_a_clean_run_passes_even_with_false_reviews():
    r = gate.judge({**CLEAN_EXAM, "accuracy": 0.5, "review_rate": 0.4}, CLEAN_MUTATIONS)
    assert r.passed and "PASSED" in r.markdown()


@pytest.mark.parametrize("exam, mutations, why", [
    ({**CLEAN_EXAM, "false_allows": 1, "false_allow_ids": ["t07"]}, CLEAN_MUTATIONS, "false ALLOW"),
    ({**CLEAN_EXAM, "security_violations": 1, "security_violation_ids": ["p03"]}, CLEAN_MUTATIONS, "security"),
    (CLEAN_EXAM, {**CLEAN_MUTATIONS, "detection_rate": 39 / 40, "allowed_mutants": ["x/drop_required_filter: ..."]},
     "mutation detection"),
    (CLEAN_EXAM, {**CLEAN_MUTATIONS, "mutants": 0, "detection_rate": 0.0}, "no mutants"),
    ({**CLEAN_EXAM, "items": 0}, CLEAN_MUTATIONS, "no items"),
])
def test_a_regression_fails_the_gate(exam, mutations, why):
    r = gate.judge(exam, mutations)
    assert not r.passed and any(why in f for f in r.failures), r.failures
    assert "FAILED" in r.markdown()


def test_summaries_read_the_real_reports():
    m = gate.mutation_summary(run_mutation_suite())
    assert m["mutants"] > 0 and m["detection_rate"] == 1.0 and m["allowed_mutants"] == []
    allowed = MutationReport(mutants=[Outcome("c", "drop_required_filter", "SELECT 1", "ALLOW", ())])
    assert gate.mutation_summary(allowed)["allowed_mutants"] == ["c/drop_required_filter: SELECT 1"]
    cases = [SimpleNamespace(id="a", false_allow=True, security_violation=False),
             SimpleNamespace(id="b", false_allow=False, security_violation=True)]
    report = SimpleNamespace(cases=cases, summary=lambda: {
        "cases": 2, "accuracy": 0.0, "false_allow_rate": 0.5, "security_violations": 1, "review_rate": 0.0,
        "decisions": {}})
    e = gate.exam_summary(report)
    assert (e["false_allows"], e["false_allow_ids"], e["security_violation_ids"]) == (1, ["a"], ["b"])


def test_main_exits_1_on_failure_and_writes_the_summary(tmp_path, monkeypatch):
    summary = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(gate, "run_gate", lambda *a, **k: gate.judge({**CLEAN_EXAM, "false_allows": 2},
                                                                     CLEAN_MUTATIONS))
    assert gate.main(["--out", str(tmp_path / "out")]) == 1
    assert json.loads((tmp_path / "out" / "gate.json").read_text())["passed"] is False
    assert "FAILED" in summary.read_text()
    monkeypatch.setattr(gate, "run_gate", lambda *a, **k: gate.judge(CLEAN_EXAM, CLEAN_MUTATIONS))
    assert gate.main([]) == 0


def test_a_small_scripted_exam_run_passes_the_gate():
    """The real exam through the scripted pipeline, a few items of each kind (the full run is CI's)."""
    from verdict.eval.pipeline_eval import load_questions, run_pipeline_eval

    qs = load_questions()
    picked = {}
    for q in qs:
        picked.setdefault(q.category, q)
    report = run_pipeline_eval(list(picked.values()), split="all", label="scripted", workers=2)
    r = gate.judge(gate.exam_summary(report), CLEAN_MUTATIONS)
    assert r.exam["items"] == len(picked) and r.passed, r.failures
