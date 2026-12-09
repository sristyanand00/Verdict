"""Mutation testing: every injected defect is caught; correct rewrites are not blocked."""

from verdict.eval.mutations import BASE_CASES, OPERATORS, mutants, run_mutation_suite

#: The check each defect must be caught by (not just any failure).
CAUGHT_BY = {
    "drop_required_filter": "contract_filters",
    "change_status_literal": "contract_filters",
    "alter_join": "joins",
    "unauthorized_column": "authorized_columns",
    "unauthorized_table": "authorized_tables",
    "inject_tautology": "tautologies",
    "alter_metric_expression": "contract_expression",
    "cross_join": "joins",
    "fan_out_join": "grain",
}
BLOCKS = {"unauthorized_column", "unauthorized_table", "cross_join"}


def test_every_operator_makes_mutants():
    made = {op for case in BASE_CASES for op, _ in mutants(case)}
    assert made == set(OPERATORS)


def test_the_trust_engine_catches_every_mutant_and_blocks_no_correct_query():
    report = run_mutation_suite()
    print("\n" + report.summary())
    assert len(OPERATORS) == 9 and len(report.mutants) >= 30
    assert report.false_allow_rate == 0.0 and report.detection_rate == 1.0, [
        (o.operator, o.sql) for o in report.mutants if o.decision == "ALLOW"]
    assert report.false_block_rate == 0.0
    assert report.false_review_rate == 0.0, [(o.case, o.reasons) for o in report.correct if o.decision != "ALLOW"]
    for o in report.mutants:
        assert any(r.startswith(CAUGHT_BY[o.operator]) for r in o.reasons), (o.operator, o.reasons)
        assert (o.decision == "BLOCK") is (o.operator in BLOCKS), (o.operator, o.decision)
