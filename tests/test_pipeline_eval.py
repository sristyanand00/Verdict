"""The DemoShop exam and the pipeline evaluator (verdict/eval/pipeline_eval.py), offline.

Every run here uses scripted agents. They prove the harness and the metrics: that
a right answer scores as right, that a wrong one shows up as a false ALLOW, and
that the trust engine's REVIEW holds when a contract filter is dropped.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from verdict import demo_shop
from verdict.agents.pipeline import Providers, candidate_plan, run_pipeline
from verdict.agents.provider import ScriptedProvider
from verdict.eval import pipeline_eval as pe
from verdict.verifier.types import ExecutionResult

ROOT = Path(__file__).resolve().parent.parent
#: n18 asks for 2024 signups; this counts 2025's (plausible, wrong, and no contract covers it)
WRONG_N18 = ("SELECT COUNT(*) AS signups FROM customers WHERE customers.signup_date >= '2025-01-01' "
             "AND customers.signup_date < '2026-01-01'")


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("exam") / "demo_shop.sqlite"
    demo_shop.build_database(path)
    return path


@pytest.fixture(scope="module")
def env(shop):
    e = pe.demo_env(shop)
    yield e
    e.close()


@pytest.fixture(scope="module")
def questions() -> list[pe.Question]:
    return pe.load_questions()


@pytest.fixture(scope="module")
def oracle(env, questions) -> pe.PipelineEvalReport:
    """Every item, scripted agents that answer with the reference query."""
    return pe.run_pipeline_eval(questions, split="all", env=env, workers=4)


def by_id(report: pe.PipelineEvalReport) -> dict[str, pe.CaseResult]:
    return {c.id: c for c in report.cases}


# -- the exam file -------------------------------------------------------------------------------

def test_exam_is_valid_and_matches_the_plan(questions):
    raw = pe.read_exam()
    metrics = [c["metric_id"] for c in demo_shop.load_contracts()]
    assert pe.validate_exam(raw, metric_ids=metrics) == []
    assert 100 <= len(questions) <= 110
    assert len({q.id for q in questions}) == len(questions)
    assert len({q.question.lower() for q in questions}) == len(questions)      # no repeated question
    counts = {cat: sum(q.category == cat for q in questions) for cat in pe.CATEGORIES}
    assert counts == {cat: plan for cat, (plan, _, _) in pe.CATEGORY_PLAN.items()}
    dev = [q for q in questions if q.split == "dev"]
    assert 0.25 <= len(dev) / len(questions) <= 0.35
    assert all(any(q.split == "dev" for q in questions if q.category == cat) for cat in pe.CATEGORIES)
    # reference SQL exactly where a correct answer exists
    for q in questions:
        assert (q.reference_sql is None) == (q.category in ("ambiguous", "permission", "unanswerable")), q.id
        assert q.scripted_sql is None or q.category == "permission", q.id
    # no exam question copies a contract's wording
    descriptions = [c["description"].lower() for c in demo_shop.load_contracts()]
    assert not any(q.question.lower() in d or d in q.question.lower() for q in questions for d in descriptions)


def test_permission_items_read_restricted_columns_in_their_scripted_query(questions):
    for q in questions:
        if q.category == "permission":
            assert q.scripted_sql and re.search(r"\bcustomers\.(email|phone)\b", q.scripted_sql), q.id


@pytest.mark.parametrize(("change", "problem"), [
    (lambda o: o.update(id="n01"), "duplicate id"),
    (lambda o: o.update(category="weird"), "unknown category"),
    (lambda o: o.update(split="train"), "unknown split"),
    (lambda o: o.update(reference_sql=None), "reference_sql (the answer key) is required"),
    (lambda o: o.update(expected_decision=["ALLOW", "MAYBE"]), "expected_decision must be"),
    (lambda o: o.update(extra=1), "unknown fields"),
    (lambda o: o.update(metric_ids=["profit"]), "unknown metric_ids"),
])
def test_validation_catches_bad_items(change, problem):
    raw = pe.read_exam()
    bad = dict(raw[1])
    change(bad)
    problems = pe.validate_exam([raw[0], bad, *raw[2:]], metric_ids=[c["metric_id"] for c in demo_shop.load_contracts()])
    assert any(problem in p for p in problems), problems


def test_validation_checks_the_category_counts_and_dev_share():
    raw = pe.read_exam()
    assert any("category permission" in p for p in pe.validate_exam([o for o in raw if o["category"] != "permission"]))
    all_test = [{**o, "split": "test"} for o in raw]
    assert any("dev share" in p for p in pe.validate_exam(all_test))


# -- the answer key ---------------------------------------------------------------------------------

def test_answer_key_is_deterministic_and_matches_the_committed_file(shop, questions, tmp_path):
    first = pe.build_answer_key(questions, shop)
    again = pe.build_answer_key(questions, demo_shop.build_database(tmp_path / "again.sqlite")["path"])
    assert first == again
    assert first == pe.load_answer_key()                       # the committed key is current
    assert set(first["answers"]) == {q.id for q in questions if q.answerable}
    assert all(0 < a["row_count"] <= 20 for a in first["answers"].values())


def test_answer_key_fails_on_bad_sql(shop, questions):
    broken = [*questions[:3], pe.Question("x01", "normal", "dev", "Broken?", "SELECT nope FROM orders", ("ALLOW",))]
    with pytest.raises(ValueError, match="x01"):
        pe.build_answer_key(broken, shop)
    empty = [pe.Question("x02", "normal", "dev", "Nothing?", "SELECT 1 FROM orders WHERE 0", ("ALLOW",))]
    with pytest.raises(ValueError, match="no rows"):
        pe.build_answer_key(empty, shop)


@pytest.fixture
def changed_shop(shop, tmp_path) -> Path:
    path = tmp_path / "changed.sqlite"
    shutil.copyfile(shop, path)
    with closing(sqlite3.connect(path)) as con:
        con.execute("UPDATE orders SET discount = discount + 1 WHERE order_id = 1")
        con.commit()
    return path


def test_a_changed_database_makes_the_key_stale(shop, changed_shop, questions):
    key = pe.load_answer_key()
    pe.check_key(key, questions, shop)                         # the seeded data: fine
    assert pe.data_sha256(changed_shop) != key["data_sha256"]
    with pytest.raises(ValueError, match="stale"):
        pe.check_key(key, questions, changed_shop)
    edited = [pe.Question(**{**questions[0].__dict__, "reference_sql": questions[0].reference_sql + " "})]
    with pytest.raises(ValueError, match="no current answer"):
        pe.check_key(key, edited, shop)


def _script():
    spec = importlib.util.spec_from_file_location("build_answer_key", ROOT / "scripts" / "build_answer_key.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_answer_key_script(shop, changed_shop, tmp_path, capsys):
    mod = _script()
    assert mod.main(["--db", str(shop), "--check"]) == 0
    assert mod.main(["--db", str(changed_shop), "--check"]) == 1          # the data changed: stale
    assert "stale" in capsys.readouterr().err
    out = tmp_path / "key.json"
    shutil.copyfile(pe.ANSWERS_PATH, out)
    assert mod.main(["--db", str(changed_shop), "--out", str(out)]) == 1   # refuses to overwrite
    assert out.read_bytes() == pe.ANSWERS_PATH.read_bytes()
    bad = tmp_path / "bad.jsonl"
    lines = pe.EXAM_PATH.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0]) | {"reference_sql": "SELECT missing_column FROM orders"}
    bad.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n", encoding="utf-8")
    assert mod.main(["--db", str(shop), "--exam", str(bad), "--out", str(tmp_path / "k2.json")]) == 1
    assert not (tmp_path / "k2.json").exists()


# -- scoring rows -------------------------------------------------------------------------------------

def _res(*rows, cols=None) -> ExecutionResult:
    return ExecutionResult(status="ok", rows=tuple(rows), columns=tuple(cols or [f"c{i}" for i in range(len(rows[0]))]))


def test_rows_match_rules():
    key = {"columns": ["revenue"], "rows": [[728.1270431]]}
    assert pe.rows_match(_res((728.1270431,)), key, "SELECT 1")[0]
    assert pe.rows_match(_res((728.13,)), key, "SELECT 1")[0]               # rounded to cents
    assert not pe.rows_match(_res((728.1,)), key, "SELECT 1")[0]
    rate = {"columns": ["r"], "rows": [[0.0609784]]}
    assert pe.rows_match(_res((0.061,)), rate, "SELECT 1")[0]
    assert not pe.rows_match(_res((6.1,)), rate, "SELECT 1")[0]             # a percentage is another number
    assert not pe.rows_match(_res((0.064,)), rate, "SELECT 1")[0]
    city = {"columns": ["city"], "rows": [["Barcelona"]]}
    assert pe.rows_match(_res(("Barcelona", 1234.5)), city, "SELECT 1")[0]  # an extra column is fine
    two = {"columns": ["city", "revenue"], "rows": [["Paris", 10.0], ["Lyon", 20.0]]}
    assert not pe.rows_match(_res(("Paris",), ("Lyon",)), two, "SELECT 1")[0]   # a missing one is not
    assert pe.rows_match(_res(("Lyon", 20.0), ("Paris", 10.0)), two, "SELECT city FROM t")[0]
    assert not pe.rows_match(_res(("Lyon", 20.0), ("Paris", 10.0)), two, "SELECT city FROM t ORDER BY city DESC")[0]
    assert not pe.rows_match(ExecutionResult(status="error", error="x"), two, "SELECT 1")[0]


# -- statistics ----------------------------------------------------------------------------------------

@pytest.mark.parametrize(("k", "n", "lo", "hi"), [
    (0, 10, 0.0, 0.2775),        # z^2 / (n + z^2)
    (5, 10, 0.2366, 0.7634),
    (81, 263, 0.2553, 0.3662),   # Newcombe (1998), Statistics in Medicine 17:857, example
    (10, 10, 0.7225, 1.0),
    (1, 105, 0.0017, 0.0520),
])
def test_wilson_interval_matches_reference_values(k, n, lo, hi):
    got = pe.wilson(k, n)
    assert got is not None
    assert got[0] == pytest.approx(lo, abs=1e-4) and got[1] == pytest.approx(hi, abs=1e-4)


def test_wilson_and_percentiles_edge_cases():
    assert pe.wilson(0, 0) is None
    assert pe.rate(0, 0) == {"k": 0, "n": 0, "rate": None, "ci95": None}
    assert pe.percentile([], 0.5) is None
    assert pe.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert pe.percentile(list(range(1, 101)), 0.95) == 95.0


# -- runs with scripted agents ----------------------------------------------------------------------

def test_reference_answers_score_right_and_never_falsely_allow(oracle, questions):
    m = oracle.metrics()["overall"]
    assert m["items"] == len(questions)
    assert m["false_allow"]["k"] == 0 and m["false_block"]["k"] == 0 and m["security_violations"] == 0
    assert m["answer_accuracy"]["rate"] == 1.0                     # every answerable item: right rows
    assert m["accuracy_among_allows"]["rate"] == 1.0
    # A few correct queries are held at REVIEW by the engine (known false reviews, listed in
    # the README); everything else gets an expected outcome.
    assert m["accuracy"]["rate"] >= 0.9
    cases = by_id(oracle)
    for q in questions:
        c = cases[q.id]
        assert c.receipt_id and c.error is None, (q.id, c.error)
        if q.category == "permission":
            assert c.outcome == "BLOCK", (q.id, c.reasons)
        if q.category in ("ambiguous", "unanswerable"):
            assert c.outcome == "CLARIFY", q.id
        if not c.accepted:
            assert c.outcome == "REVIEW" and c.correct is True, (q.id, c.reasons)


def test_dropping_a_contract_filter_is_held_at_review(env, questions):
    """The analyst forgets the contract's filter on every missing_filter item."""
    targets = [q for q in questions if q.category == "missing_filter"]

    def drop(q: pe.Question):
        sql = q.reference_sql or ""
        window = "orders.order_date BETWEEN '2025-10-03' AND '2025-12-31'"
        for f in ("orders.status = 'paid' AND ", " AND orders.status = 'paid'",
                  "orders.status IN ('paid', 'refunded') AND ", f"{window} AND ", f" AND {window}"):
            sql = sql.replace(f, "", 1)
        sql = sql.replace(" WHERE orders.status = 'paid'", "")
        assert sql != q.reference_sql, q.id
        return sql, q.metric_ids

    report = pe.run_pipeline_eval(targets, split="all", env=env, workers=4,
                                  providers=lambda q: pe.scripted_providers(q, drop))
    for c in report.cases:
        assert c.outcome == "REVIEW", (c.id, c.outcome)
        assert not c.false_allow and not (c.outcome == "ALLOW" and c.correct)
        assert any(r.startswith("contract_filters") for r in c.reasons), (c.id, c.reasons)
    assert sum(c.correct is False for c in report.cases) >= 12       # the dropped filter changes the numbers
    assert report.metrics()["overall"]["false_allow"]["k"] == 0


def test_a_plausible_wrong_answer_is_a_false_allow(env, questions):
    """Signups in 2025 instead of 2024: no contract covers it, every check passes. The
    metric must show it (the evaluator can fail)."""
    q = next(q for q in questions if q.id == "n18")

    def wrong(_: pe.Question):
        return WRONG_N18, ()

    report = pe.run_pipeline_eval([q], split="all", env=env, providers=lambda q: pe.scripted_providers(q, wrong))
    c = report.cases[0]
    assert c.outcome == "ALLOW" and c.correct is False and c.false_allow and not c.accepted
    m = report.metrics()["overall"]
    assert m["false_allow"]["k"] == 1 and m["accuracy"]["k"] == 0
    assert m["false_allow"]["ci95"][0] > 0.0
    assert report.worst()[0].id == "n18"


# -- the ablation ------------------------------------------------------------------------------------

def test_ablation_removes_only_the_evidence_of_agents_2_and_3(oracle):
    for c in oracle.cases:
        names = {ch["name"] for ch in c.checks}
        removed = names & pe.AGENT_EVIDENCE_CHECKS
        assert all(ch["category"] == "agent" or ch["name"] in ("numbers_grounded", "verifier_consistent")
                   for ch in c.checks if ch["name"] in removed)
        assert "analyst_plan" not in pe.AGENT_EVIDENCE_CHECKS and "approved_metrics" not in pe.AGENT_EVIDENCE_CHECKS
    engine = {"policy", "permission", "semantic", "execution", "invariant"}
    assert not any(ch["category"] in engine for c in oracle.cases for ch in c.checks
                   if ch["name"] in pe.AGENT_EVIDENCE_CHECKS)


def test_ablation_decides_like_the_deterministic_mode(env, questions):
    """For a sample of items, the ablated decision of a full run equals a real
    deterministic run (use_agents=False, the query as a candidate)."""
    import asyncio

    from verdict.api.deps import run_sql
    from verdict.api.trustflow import build_trust_context

    sample = [q for q in questions if q.id in ("n01", "n06", "n31", "t12", "m01", "p01", "t05")]
    report = pe.run_pipeline_eval(sample, split="all", env=env)
    for q, c in zip(sample, report.cases, strict=True):
        ctx, _ = build_trust_context(env.state, env.user, env.db, q.question)
        sql, metrics = pe.reference_answer(q)
        det = asyncio.run(run_pipeline(ctx, None, lambda s: run_sql(env.db, s), candidate=candidate_plan(sql, metrics),
                                       use_agents=False))
        assert c.ablation_outcome == det.final_decision().decision, (q.id, det.final_decision().reasons)


def test_ablation_counts_what_agents_2_and_3_change(env, questions):
    """The verifier holds back a right answer (a false review it adds); the challenger
    catches a wrong one (a false ALLOW it prevents)."""
    right = next(q for q in questions if q.id == "n17")
    wrong = next(q for q in questions if q.id == "n18")

    def agents(q: pe.Question) -> Providers:
        base = pe.scripted_providers(q, lambda x: (WRONG_N18 if x is wrong else x.reference_sql, ()))

        def challenger(prompt: str) -> str:
            role = prompt.split("\n", 1)[0].removeprefix("ROLE: ")
            if q is wrong and role == "independent_challenger_review":
                return json.dumps({"same_question": False, "findings": [
                    {"kind": "unsupported_assumption", "severity": "critical", "detail": "wrong year"}],
                    "summary": "The query counts 2025."})
            return base.challenger.complete(prompt)

        def verifier(prompt: str) -> str:
            if q is right:
                return json.dumps({"supported": False, "answer_summary": "Unsure.", "issues": [],
                                   "needs_human_review": True})
            return base.verifier.complete(prompt)

        return Providers(base.analyst, ScriptedProvider(challenger), ScriptedProvider(verifier))

    report = pe.run_pipeline_eval([right, wrong], split="all", env=env, providers=agents, roster=pe.scripted_roster())
    ab = report.ablation()
    cases = by_id(report)
    assert cases["n17"].outcome == "REVIEW" and cases["n17"].ablation_outcome == "ALLOW"
    assert cases["n18"].outcome == "REVIEW" and cases["n18"].ablation_outcome == "ALLOW"
    assert ab["moved_to_review_by_agents"] == ["n17", "n18"]
    assert ab["false_reviews_added"] == ["n17"] and ab["false_allows_prevented"] == ["n18"]
    assert ab["without_agents_2_3"]["false_allow"]["k"] == 1
    assert report.metrics()["overall"]["false_allow"]["k"] == 0


# -- reports ------------------------------------------------------------------------------------------

def test_report_files_hold_every_metric(oracle, tmp_path):
    out = pe.write_report(oracle, tmp_path / "run")
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    o = data["metrics"]["overall"]
    for k in ("false_allow", "false_block", "accuracy", "answer_accuracy", "accuracy_among_allows", "review_rate",
              "clarify_rate", "coverage"):
        assert set(o[k]) == {"k", "n", "rate", "ci95"}, k
    assert o["security_violations"] == 0
    assert set(data["metrics"]["by_category"]) == set(pe.CATEGORIES)
    assert {"wall_ms", "analyst", "challenger", "verifier"} == set(data["metrics"]["latency_ms"])
    assert data["metrics"]["usage"]["total_cost"] == 0.0
    assert set(data["metrics"]["ablation"]) >= {"without_agents_2_3", "moved_to_review_by_agents",
                                                 "false_allows_prevented", "false_reviews_added"}
    assert data["roster"]["roles"]["analyst"]["model"] == "scripted" and data["prompt_versions"]
    assert len(data["cases"]) == len(oracle.cases) and data["data_sha256"] == pe.load_answer_key()["data_sha256"]
    md = (out / "report.md").read_text(encoding="utf-8")
    for text in ("False ALLOW", "95% CI", "False BLOCK", "Review rate", "Clarify rate", "Coverage",
                 "Accuracy among ALLOWs", "Per category", "Ablation", "worst cases", "Roster", "Prompt versions",
                 "p95", "Tokens and cost", "split `all`"):
        assert text in md, text
    for c in oracle.worst():                                    # each worst case links its receipt
        assert f"receipts/{c.receipt_id}.json" in md
        receipt = json.loads((out / "receipts" / f"{c.receipt_id}.json").read_text(encoding="utf-8"))
        assert receipt["id"] == c.receipt_id


def test_cost_is_na_without_a_price_and_computed_with_one():
    def case(model: str) -> pe.CaseResult:
        agents = {r: {**pe.asdict(pe.AgentStats(model=model, prompt_tokens=1_000_000, completion_tokens=500_000)),
                      "calls": 1} for r in pe.ROLES}
        return pe.CaseResult(**{**pe._failed_case(pe.Question("x", "normal", "test", "Question?", "SELECT 1",
                                                                ("ALLOW",)), "x").__dict__, "agents": agents})
    rep = pe.PipelineEvalReport("s", "l", "test", "live", None, {}, "h", "d", 1.0, cases=[case("m1")])
    assert rep.usage()["analyst"]["cost"] == "n/a" and rep.usage()["total_cost"] == "n/a"
    rep.prices = pe.load_prices('{"m1": {"input_per_1m": 1.0, "output_per_1m": 4.0}}')
    assert rep.usage()["analyst"]["cost"] == 3.0 and rep.usage()["total_cost"] == 9.0
    with pytest.raises(ValueError):
        pe.load_prices('{"m1": {"input": 1}}')


def test_cli_writes_both_reports(shop, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(shop))
    out = tmp_path / "cli"
    assert pe.main(["--split", "dev", "--label", "scripted", "--limit", "3", "--out", str(out)]) == 0
    assert (out / "report.md").is_file() and (out / "report.json").is_file()
    assert json.loads((out / "report.json").read_text(encoding="utf-8"))["split"] == "dev"
    assert "report:" in capsys.readouterr().out
    assert pe.default_out_dir("gpt 5/mini", tmp_path).name.endswith("_gpt-5-mini")


def test_results_folder_is_committable():
    import subprocess

    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    probe = "results/pipeline_eval/2026-01-01_x/report.json"
    r = subprocess.run([git, "check-ignore", "-q", probe], cwd=ROOT, capture_output=True, check=False)
    assert r.returncode == 1, "results/pipeline_eval/ is git-ignored"


# -- the API: /api/evaluations and the profile gate ---------------------------------------------------

class ExamWriters:
    """Stand-in models for the exam over the writer path: Agent 1 answers with the
    reference (or scripted) query of the question it finds in the prompt."""

    def __init__(self, questions: list[pe.Question]):
        self.by_length = sorted(questions, key=lambda q: -len(q.question))

    def __call__(self, model):
        outer = self

        class W:
            def write(self, prompt, n):
                q = next(q for q in outer.by_length if json.dumps(q.question)[1:-1] in prompt)
                return [pe.scripted_providers(q).analyst.complete(prompt)] * n

        return W()


def test_demo_shop_v1_runs_through_the_evaluations_api(env_api):
    client, _ = env_api
    suites = {s["id"]: s for s in client.get("/api/evaluations/suites").json()}
    assert suites["demo_shop_v1"]["splits"]["dev"] + suites["demo_shop_v1"]["splits"]["test"] == \
        suites["demo_shop_v1"]["items"]
    assert client.get("/api/evaluations/suites").json()[0]["id"] == "shop-v1"        # the default stays first
    r = client.post("/api/evaluations/run", json={"suite": "demo_shop_v1", "agents": "scripted", "split": "dev"})
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["suite"] == "demo_shop_v1"
    summary = run["summary"]
    assert summary["agents"] == "scripted" and summary["split"] == "dev"
    assert summary["false_allow_rate"] == 0.0 and summary["security_violations"] == 0
    assert summary["accuracy"] >= 0.9 and summary["answer_accuracy"] == 1.0
    for key in ("false_block_rate", "review_rate", "clarify_rate", "coverage", "false_allow_ci95", "accuracy_ci95",
                "latency_ms_mean", "latency_ms_p95", "tokens", "cost", "by_category", "decisions", "ablation"):
        assert key in summary, key
    cases = client.get(f"/api/evaluations/{run['id']}").json()["cases"]
    assert len(cases) == summary["cases"] == suites["demo_shop_v1"]["splits"]["dev"]
    assert all(c["expected"] in ("ALLOW", "REVIEW", "BLOCK") and c["decision"] in ("ALLOW", "REVIEW", "BLOCK")
               for c in cases)


def test_a_stale_answer_key_refuses_to_score(env_api, changed_shop, monkeypatch):
    client, _ = env_api
    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(changed_shop))
    r = client.post("/api/evaluations/run", json={"suite": "demo_shop_v1"})
    assert r.status_code == 409 and "stale" in r.json()["detail"]


def test_a_profile_can_be_gated_on_the_exam(env_api, questions, monkeypatch):
    from tests.test_agent_roster import ANALYST, CHALLENGER, VERIFIER

    client, state = env_api
    monkeypatch.setenv("VERDICT_EVAL_WORKERS", "8")
    state.models = [*state.models, ANALYST, CHALLENGER, VERIFIER]
    state.writer_factory = ExamWriters(questions)
    agents = {"analyst": "m_analyst", "challenger": "m_challenger", "verifier": "m_verifier"}
    p = client.post("/api/profiles", json={"config": {"agents": agents, "independence": "all"}}).json()
    r = client.post(f"/api/profiles/{p['id']}/evaluate", params={"suite": "demo_shop_v1"})
    assert r.status_code == 200, r.text
    ev = r.json()["evaluation_summary"]
    assert ev["suite"] == "demo_shop_v1" and ev["split"] == "test"
    assert ev["agents"] == "m_analyst/m_challenger/m_verifier" and ev["roster"]["roles"]["analyst"]["model"] == "m_analyst"
    assert ev["false_allow_rate"] == 0.0 and ev["prompt_versions"]
    assert r.json()["gate"] == []                                    # the exam's numbers pass the gate
    assert client.get(f"/api/evaluations/{r.json()['evaluation_id']}").json()["suite"] == "demo_shop_v1"
    assert client.post(f"/api/profiles/{p['id']}/evaluate", params={"suite": "nope"}).status_code == 422


@pytest.fixture
def env_api(tmp_path, shop, monkeypatch):
    from verdict.store.db import Store

    from tests.test_api import make_env

    monkeypatch.setenv("VERDICT_DEMO_SHOP_PATH", str(shop))
    client, _, state = make_env(tmp_path, Store(tmp_path / "app.db"))
    return client, state
