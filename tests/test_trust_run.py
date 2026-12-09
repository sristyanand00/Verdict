"""The trust run scores the product's own verdicts and picks thresholds on calibration only."""

from verdict.data.loaders import BirdTask
from verdict.engine.llm import FixedWriter
from verdict.eval import trust_run as tr

from tests.fixtures import make_tiny_db

GOLD = "SELECT name FROM students WHERE year = 2"
RIGHT = f"```sql\n{GOLD}\n```"
WRONG = "```sql\nSELECT name FROM students WHERE year = 3\n```"
BROKEN = "```sql\nSELECT nope FROM students\n```"
PLACEHOLDER = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}


def task(db, qid=1, gold=GOLD, db_id="tiny", difficulty="simple"):
    return BirdTask(question_id=qid, db_id=db_id, question="Which students are in year 2?", evidence="",
                    gold_sql=gold, difficulty=difficulty, db_path=db)


def setup(replies, thresholds=PLACEHOLDER):
    return tr.Setup(writer=FixedWriter(replies), prompt_style="standard_v1", allow_sample_values=True, n=8,
                    thresholds=dict(thresholds), metadata={"model_name": "fixed", "checkpoint": "test"})


def test_candidates_separate_running_from_being_right(tmp_path):
    db = make_tiny_db(tmp_path)
    rec, cands = tr.run_question(task(db), setup([RIGHT] * 5 + [WRONG] * 2 + [BROKEN]), "calibration")

    assert len(cands) == 8
    assert [c["candidate_id"] for c in cands] == list(range(8))
    assert sum(c["execution_success"] for c in cands) == 7
    assert sum(c["correct"] for c in cands) == 5
    broken = cands[7]
    assert broken["execution_success"] is False and broken["correct"] is False
    assert "nope" in broken["execution_error"]
    wrong = cands[5]
    assert wrong["execution_success"] is True and wrong["correct"] is False
    assert cands[0]["result_hash"] == cands[4]["result_hash"] != wrong["result_hash"]
    assert cands[0]["normalized_result"] == [[["str", "Priya"]], [["str", "Rahul"]]]

    assert rec["largest_result_agreement"] == 5 and rec["largest_sql_agreement"] == 5
    assert rec["unique_result_count"] == 2 and rec["unique_sql_count"] == 3
    assert rec["majority_agreement"] == 5 / 8
    assert rec["top_correct"] is True
    assert rec["gold_shape"] == "multi-cell"
    assert rec["n_ran"] == 7 and rec["n_correct"] == 5


def test_sql_agreement_and_result_agreement_differ(tmp_path):
    db = make_tiny_db(tmp_path)
    same_result = "```sql\nSELECT name FROM students WHERE year < 3\n```"
    rec, _ = tr.run_question(task(db), setup([RIGHT] * 4 + [same_result] * 4), "test")
    assert rec["largest_result_agreement"] == 8
    assert rec["largest_sql_agreement"] == 4
    assert rec["unique_sql_count"] == 2 and rec["unique_result_count"] == 1


def test_rescoring_reproduces_the_live_verdict_and_follows_thresholds(tmp_path):
    db = make_tiny_db(tmp_path)
    rec, cands = tr.run_question(task(db), setup([RIGHT] * 6 + [WRONG] * 2), "calibration")
    assert rec["live_verdict"] == "trusted"  # 6 of 8 at green 0.75
    assert tr.verdict_at(rec, cands, PLACEHOLDER) == "trusted"
    assert tr.verdict_at(rec, cands, {**PLACEHOLDER, "green": 0.9}) == "review"
    assert tr.verdict_at(rec, cands, {**PLACEHOLDER, "green": 0.9, "yellow": 0.9}) == "reject"
    assert tr.check_live_verdicts([rec], {rec["question_id"]: cands}) == []


def test_single_cell_answers_are_labelled(tmp_path):
    db = make_tiny_db(tmp_path)
    count = "SELECT COUNT(*) FROM students WHERE year = 2"
    rec, cands = tr.run_question(task(db, gold=count), setup([f"```sql\n{count}\n```"] * 8), "test")
    assert rec["gold_shape"] == "single-cell"
    assert cands[0]["answer_shape"] == "single-cell"


def test_split_is_deterministic_balanced_and_disjoint(tmp_path):
    db = make_tiny_db(tmp_path)
    tasks = [task(db, qid=i, db_id=f"db{i % 3}", difficulty=("simple", "moderate")[i % 2]) for i in range(40)]
    a = tr.stratified_split(tasks, seed=0)
    assert a == tr.stratified_split(tasks, seed=0)
    calib, test = a
    assert len(calib) == len(test) == 20
    assert not set(calib) & set(test)
    assert sorted(calib + test) == list(range(40))
    assert tr.stratified_split(tasks, seed=1) != a


def test_fresh_sample_skips_used_questions_and_keeps_proportions(tmp_path):
    db = make_tiny_db(tmp_path)
    tasks = [task(db, qid=i, db_id=("a", "b")[i % 2], difficulty="simple") for i in range(100)]
    used = set(range(0, 100, 5))  # 20 already used
    picked = tr.fresh_sample(tasks, used, 40, seed=0)
    assert len(picked) == 40 and not set(picked) & used
    assert picked == tr.fresh_sample(tasks, used, 40, seed=0)
    assert sum(q % 2 == 0 for q in picked) == 20  # both databases had 40 left, so 20 each


def _rec(qid, top, correct, n=8):
    """A saved question with one answer group of ``top`` agreeing attempts."""
    groups = [{"members": list(range(top)), "size": top, "representative": 0, "is_empty": False,
               "is_zero": False, "correct": correct, "bird_set_match": correct, "shape": "single-cell"}]
    rest = n - top
    rec = {"question_id": qid, "database_id": "x", "difficulty": "simple", "split": "calibration",
           "gold_status": "ok", "gold_shape": "single-cell", "top_shape": "single-cell", "n": n,
           "n_cannot_answer": 0, "n_failed": rest, "n_ran": top, "n_correct": top if correct else 0,
           "groups": groups, "largest_result_agreement": top, "largest_sql_agreement": top,
           "majority_agreement": top / n, "top_correct": correct, "single_attempt_correct": correct,
           "sanity_warning": None, "concept_gap": None, "early_reject": False}
    cands = [{"candidate_id": i, "generated_sql": "SELECT 1",
              "raw_result": {"rows": [[1]], "columns": ["x"]}} for i in range(n)]
    return rec, cands


def test_choose_thresholds_takes_the_most_coverage_that_meets_the_target():
    recs, cands = [], {}
    q = 0
    # 8/8 agree: 20 questions, all right. 6/8: 20 questions, 10 right. 4/8: 10 questions, 2 right.
    for top, total, right in ((8, 20, 20), (6, 20, 10), (4, 10, 2)):
        for i in range(total):
            r, c = _rec(q, top, i < right)
            recs.append(r)
            cands[q] = c
            q += 1
    choice = tr.choose_thresholds(recs, cands, PLACEHOLDER, green_target=0.85, min_trusted=10)
    # green 0.75 (6/8) gives 30/40 = 75% < 85%; green 0.80 needs 7/8, so only the 8/8 ones: 100%.
    assert choice["green"] == 0.8
    assert choice["green_target_met"] is True
    by_green = {row["green"]: row for row in choice["sweep"]}
    assert by_green[0.75]["trusted_count"] == 40 and by_green[0.75]["trusted_correct"] == 30
    assert by_green[0.5]["trusted_count"] == 50

    none = tr.choose_thresholds(recs, cands, PLACEHOLDER, green_target=1.01)
    assert none["green"] == tr.NEVER and none["green_target_met"] is False


def test_report_counts_false_trust_and_shapes():
    recs, cands = [], {}
    for q, (top, right) in enumerate([(8, True), (8, False), (5, True), (2, True)]):
        r, c = _rec(q, top, right)
        recs.append(r)
        cands[q] = c
    rep = tr.report(recs, cands, PLACEHOLDER)
    tr_ = rep["overall"]["trusted"]
    assert tr_["count"] == 2 and tr_["correct"] == 1 and tr_["incorrect"] == 1
    assert rep["overall"]["review"]["count"] == 1
    assert rep["overall"]["reject"]["count"] == 1 and rep["overall"]["reject"]["withheld_but_right"] == 1
    assert "single-cell" in rep["by_gold_shape"]


def test_auroc():
    assert tr.auroc([0.9, 0.8, 0.2, 0.1], [True, True, False, False]) == 1.0
    assert tr.auroc([0.5, 0.5], [True, False]) == 0.5
    assert tr.auroc([0.5], [True]) is None
