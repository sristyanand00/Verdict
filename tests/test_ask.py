import pytest
from verdict.engine.llm import FixedWriter
from verdict.eval.legacy.ask import ask

from tests.fixtures import make_tiny_db

T = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}


def block(q):
    return f"```sql\n{q}\n```"


def test_end_to_end_green(tmp_path):
    db = make_tiny_db(tmp_path)
    w = FixedWriter([block("SELECT COUNT(*) FROM students")] * 7 + [block("SELECT 99")])
    a = ask(db, "How many students?", writer=w, thresholds=T)
    assert a.level == "green" and a.shown
    assert a.rows == ((3,),)
    assert a.sql == "SELECT COUNT(*) FROM students"
    assert "students(id INTEGER" in w.prompts[0]


def test_end_to_end_red_hides_answer(tmp_path):
    db = make_tiny_db(tmp_path)
    w = FixedWriter([block(f"SELECT {i}") for i in range(8)])
    a = ask(db, "q?", writer=w, thresholds=T)
    assert a.level == "red" and not a.shown and a.rows == () and a.sql == ""


def test_end_to_end_unanswerable(tmp_path):
    db = make_tiny_db(tmp_path)
    a = ask(db, "How happy are students?", writer=FixedWriter(["CANNOT_ANSWER"]), thresholds=T)
    assert a.level == "unanswerable"


def test_empty_question_rejected(tmp_path):
    with pytest.raises(ValueError):
        ask(make_tiny_db(tmp_path), "  ", writer=FixedWriter(["x"]))


def test_second_model_never_sees_sample_rows(tmp_path):
    """The main model may see rows (qwen_v1, private); the second model, usually Gemini, must not."""
    db = make_tiny_db(tmp_path)
    sql = block("SELECT COUNT(*) FROM students")
    main, second = FixedWriter([sql] * 8), FixedWriter([sql])
    ask(db, "How many students?", writer=main, second_writer=second, thresholds=T,
        prompt_style="qwen_v1", allow_sample_values=True)
    assert "Priya" in main.prompts[0]  # a sample row value from the fixture
    assert second.prompts, "the second model was not asked"
    assert "Priya" not in second.prompts[0] and "Rahul" not in second.prompts[0]
    assert "students" in second.prompts[0]  # it still gets the schema
