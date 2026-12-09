from verdict.engine.generate import CANNOT_ANSWER, build_prompt, generate_attempts, parse_reply
from verdict.engine.llm import FixedWriter


def test_prompt_contains_schema_question_and_way_out():
    p = build_prompt("sales(amount REAL)", "  Total sales?  ")
    assert "sales(amount REAL)" in p
    assert "Question: Total sales?" in p
    assert CANNOT_ANSWER in p


def test_reads_sql_from_code_block():
    a = parse_reply("Here you go:\n```sql\nSELECT 1\n```")
    assert (a.kind, a.sql) == ("sql", "SELECT 1")


def test_uses_last_block_when_model_drafts_first():
    a = parse_reply("```sql\nSELECT 1\n```\nBetter:\n```sql\nSELECT 2\n```")
    assert a.sql == "SELECT 2"


def test_cannot_answer_reply():
    assert parse_reply("CANNOT_ANSWER").kind == "cannot_answer"
    assert parse_reply("Sorry, CANNOT_ANSWER: no such column.").kind == "cannot_answer"
    assert parse_reply("```\nCANNOT_ANSWER\n```").kind == "cannot_answer"


def test_sql_wins_over_a_mention_of_cannot_answer():
    a = parse_reply("Not CANNOT_ANSWER, here:\n```sql\nSELECT 3\n```")
    assert (a.kind, a.sql) == ("sql", "SELECT 3")


def test_empty_reply():
    assert parse_reply("").kind == "empty"
    assert parse_reply(None).kind == "empty"


def test_generate_asks_writer_n_times():
    w = FixedWriter(["```sql\nSELECT 1\n```"])
    attempts = generate_attempts(w, "t(a INT)", "q?", n=5)
    assert len(attempts) == 5 and all(a.kind == "sql" for a in attempts)
    assert len(w.prompts) == 1


def test_hint_is_added_only_when_given():
    assert "Hint:" not in build_prompt("t(a INT)", "q?")
    assert "Hint: Virtual = 'F'" in build_prompt("t(a INT)", "q?", hint=" Virtual = 'F' ")


def test_qwen_prompt_style_matches_training_format():
    from verdict.engine.prompts import QWEN_V1_SYSTEM as QWEN_SYSTEM_INSTRUCTION

    assert "SQLite SELECT query" in QWEN_SYSTEM_INSTRUCTION
    p = build_prompt(
        "CREATE TABLE sales (city TEXT, amount REAL);",
        "Total sales in Pune?",
        hint="Use SUM(amount)",
        knowledge="sales = amount",
        style="qwen",
    )
    assert p.startswith("### Database Schema\nCREATE TABLE sales")
    assert "### Question\nTotal sales in Pune?" in p
    assert "### Hint\n" in p
    assert "sales = amount" in p
    assert CANNOT_ANSWER in p
    assert "Write a SQL query to answer this question." in p


def test_missing_schema_concept_catches_ungrounded_question():
    from verdict.engine.generate import missing_schema_concept

    assert missing_schema_concept("Customer satisfaction in Pune?", "sales(city TEXT, amount REAL)") == "satisfaction"
    assert missing_schema_concept("Customer satisfaction?", "reviews(rating INT, score REAL)") is None
    assert missing_schema_concept("Total revenue by city", "sales(city TEXT, amount REAL)") is None


def test_diverse_prompts_uses_write_batch():
    class BatchWriter:
        def __init__(self):
            self.batches = []

        def write(self, prompt, n):
            raise AssertionError("expected write_batch to be called")

        def write_batch(self, prompts, cancel_event=None, deadline=None):
            self.batches.append(list(prompts))
            return ["```sql\nSELECT 1\n```" for _ in prompts]

    w = BatchWriter()
    atts = generate_attempts(w, "t(a INT)", "q?", n=4, diverse_prompts=True)
    assert len(atts) == 4
    assert len(w.batches) == 1 and len(w.batches[0]) == 4
    assert len(set(w.batches[0])) >= 2
