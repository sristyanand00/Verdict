"""Prompt parity: training, evaluation and the product build the same prompt.

If a test here fails after a prompt change, do not update the pinned values.
Add a new version (qwen_v2, ...) in verdict/engine/prompts.py, pin it here,
and re-run the evaluation before making it the default.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from verdict.data.loaders import BirdTask
from verdict.engine import prompts
from verdict.engine.generate import build_prompt as product_prompt
from verdict.engine.serving import PRODUCTION_PROMPT_VERSION, qwen_prompt_version
from verdict.eval import prompt_ab
from verdict.train import data_prep

#: Fingerprint of each version (PromptVersion.fingerprint). Never edit a value.
PINNED_FINGERPRINTS = {
    "standard_v1": "7f20b4bf20f9",
    "qwen_v1": "754980a656e5",
}

#: sha256 (first 16 chars) of the full prompt each version builds for the fixture
#: database below. Catches changes in the schema text as well as in the template.
PINNED_RENDERED = {
    "standard_v1": "8b9b0b590d6e386e",
    "qwen_v1": "8606c4479e526126",
    "qwen_v1_training": "b99e4bdb12f75d38",
}

SETUP = """
CREATE TABLE city (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE sales (
    id INTEGER PRIMARY KEY,
    city_id INTEGER REFERENCES city(id),
    amount REAL
);
INSERT INTO city VALUES (1, 'Pune'), (2, 'Delhi'), (3, 'Goa');
INSERT INTO sales VALUES (1, 1, 10.5), (2, 1, 4.0), (3, 2, 7.25);
"""

QUESTION = "Total sales in Pune?"
HINT = "Pune refers to name = 'Pune'"


@pytest.fixture
def db(tmp_path) -> Path:
    d = tmp_path / "shop"
    d.mkdir()
    path = d / "shop.sqlite"
    con = sqlite3.connect(path)
    con.executescript(SETUP)
    con.commit()
    con.close()
    return path


def task(db: Path, question=QUESTION, evidence=HINT) -> BirdTask:
    return BirdTask(question_id=1, db_id="shop", question=question, evidence=evidence,
                    gold_sql="SELECT 1", difficulty="simple", db_path=db)


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _rendered(db: Path) -> dict:
    out = {}
    for name in ("standard_v1", "qwen_v1"):
        v = prompts.get_version(name)
        user = prompts.user_prompt(v, prompts.schema_text(v, db), QUESTION, hint=HINT)
        out[name] = _h(prompts.messages(v, user))
    out["qwen_v1_training"] = _h(data_prep.build_prompt(task(db), data_prep.SchemaStore(db.parent.parent)("shop")))
    return out


# -- drift guard ----------------------------------------------------------------

def test_every_version_is_pinned():
    assert set(prompts.PROMPT_VERSIONS) == set(PINNED_FINGERPRINTS), (
        "a prompt version was added or removed: pin its fingerprint in PINNED_FINGERPRINTS"
    )


@pytest.mark.parametrize("name", sorted(PINNED_FINGERPRINTS))
def test_prompt_text_has_not_changed_without_a_new_version(name):
    assert prompts.get_version(name).fingerprint() == PINNED_FINGERPRINTS[name], (
        f"the text or settings of prompt {name} changed. Old results were measured with the old "
        f"text, so add a new version instead of editing {name}."
    )


def test_rendered_prompts_have_not_changed(db):
    assert _rendered(db) == PINNED_RENDERED, (
        "the prompt built for a fixed database changed (template or schema text). "
        "Add a new prompt version instead."
    )


# -- the three paths use one builder ---------------------------------------------

def test_training_prompt_is_qwen_v1_without_the_refusal_line(db):
    store = data_prep.SchemaStore(db.parent.parent)
    train = data_prep.build_prompt(task(db), store("shop"))
    v = prompts.get_version(data_prep.TRAINING_PROMPT_VERSION)
    assert v.name == "qwen_v1"
    served = prompts.messages(v, prompts.user_prompt(
        v, prompts.schema_text(v, db), QUESTION, hint=HINT, allow_cannot_answer=False))
    assert train == served


def test_training_schema_settings_come_from_the_version():
    v = prompts.get_version(data_prep.TRAINING_PROMPT_VERSION)
    store = data_prep.SchemaStore()
    assert (store.sample_rows, store.max_chars) == (v.sample_rows, v.max_schema_chars) == (2, 12000)


def test_sft_and_grpo_schema_settings_come_from_the_version():
    pytest.importorskip("torch")
    from verdict.train.grpo import GRPOTrainingConfig
    from verdict.train.sft import SFTConfig

    v = prompts.get_version(data_prep.TRAINING_PROMPT_VERSION)
    for cfg in (SFTConfig, GRPOTrainingConfig):
        assert cfg.max_schema_chars == v.max_schema_chars
        assert cfg.schema_sample_rows == v.sample_rows


def test_product_and_experiment_send_the_same_qwen_prompt(db):
    v = prompts.get_version("qwen_v1")
    system, user = prompt_ab.build_messages(prompt_ab.ARMS["qwen_v1"], task(db))
    product = product_prompt(prompts.schema_text(v, db), QUESTION, hint=HINT, style="qwen_v1")
    assert user == product
    assert system == v.system


def test_experiment_training_arm_is_byte_identical_to_training(db):
    system, user = prompt_ab.build_messages(prompt_ab.ARMS["qwen_v1_no_abstain"], task(db))
    store = data_prep.SchemaStore(db.parent.parent)
    assert [{"role": "system", "content": system}, {"role": "user", "content": user}] == \
        data_prep.build_prompt(task(db), store("shop"))


def test_product_writer_uses_the_version_system_message(monkeypatch):
    from verdict.api.state import default_models, make_writer

    monkeypatch.delenv("VERDICT_QWEN_PROMPT_STYLE", raising=False)
    monkeypatch.setenv("VERDICT_QWEN_PROMPT_VERSION", "qwen_v1")
    m = {x.id: x for x in default_models()}["qwen"]
    assert m.prompt_version == "qwen_v1"
    assert make_writer(m).system_prompt == prompts.QWEN_V1.system
    monkeypatch.setenv("VERDICT_QWEN_PROMPT_VERSION", "standard_v1")
    m = {x.id: x for x in default_models()}["qwen"]
    assert make_writer(m).system_prompt is None


# -- structure of each version -----------------------------------------------------

def test_versions_report_their_own_name():
    for name, v in prompts.PROMPT_VERSIONS.items():
        assert v.name == name
    assert prompts.get_version("qwen").name == "qwen_v1"
    assert prompts.get_version("standard").name == "standard_v1"
    with pytest.raises(ValueError):
        prompts.get_version("qwen_v9")


def test_production_default_is_a_registered_version(monkeypatch):
    assert prompts.get_version(PRODUCTION_PROMPT_VERSION).name == PRODUCTION_PROMPT_VERSION
    monkeypatch.delenv("VERDICT_QWEN_PROMPT_VERSION", raising=False)
    monkeypatch.delenv("VERDICT_QWEN_PROMPT_STYLE", raising=False)
    assert qwen_prompt_version() == PRODUCTION_PROMPT_VERSION
    monkeypatch.setenv("VERDICT_QWEN_PROMPT_STYLE", "standard")
    assert qwen_prompt_version() == "standard_v1"


def test_qwen_v1_has_keys_sample_rows_and_sections(db):
    v = prompts.get_version("qwen_v1")
    schema = prompts.schema_text(v, db)
    assert "CREATE TABLE city" in schema and "CREATE TABLE sales" in schema
    assert "PRIMARY KEY" in schema and "REFERENCES city(id)" in schema
    assert "-- Sample rows:" in schema
    assert "(1, 'Pune')" in schema and "(2, 'Delhi')" in schema
    assert "(3, 'Goa')" not in schema  # 2 rows per table, not 3
    user = prompts.user_prompt(v, schema, QUESTION, hint=HINT)
    assert user.startswith("### Database Schema\nCREATE TABLE")
    assert f"### Question\n{QUESTION}" in user
    assert f"### Hint\n{HINT}" in user
    assert user.endswith(prompts.QWEN_V1_ASK)
    assert prompts.QWEN_V1_ABSTAIN in user
    assert v.system and "SQLite SELECT query" in v.system


def test_qwen_v1_never_sends_rows_to_a_model_that_may_not_see_values(db):
    schema = prompts.schema_text("qwen_v1", db, allow_sample_values=False)
    assert "PRIMARY KEY" in schema
    assert "Sample rows" not in schema and "Pune" not in schema


def test_qwen_v1_long_schema_drops_rows_then_cuts(tmp_path):
    d = tmp_path / "wide"
    d.mkdir()
    path = d / "wide.sqlite"
    con = sqlite3.connect(path)
    cols = ", ".join(f"c{i} TEXT" for i in range(60))
    for t in range(12):
        con.execute(f"CREATE TABLE t{t} (id INTEGER PRIMARY KEY, {cols})")
        con.execute(f"INSERT INTO t{t} (id, c0) VALUES (1, '{'x' * 200}')")
    con.commit()
    con.close()
    schema = prompts.schema_text("qwen_v1", path)
    assert len(schema) <= prompts.QWEN_V1.max_schema_chars + len(prompts.SCHEMA_TRUNCATED)
    assert "Sample rows" not in schema


def test_standard_v1_is_one_line_per_table_without_rows_or_keys(db):
    v = prompts.get_version("standard_v1")
    schema = prompts.schema_text(v, db)
    assert schema.splitlines() == ["city(id INTEGER, name TEXT)", "sales(id INTEGER, city_id INTEGER, amount REAL)"]
    user = prompts.user_prompt(v, schema, QUESTION, hint=HINT)
    assert "Pune'" not in schema and "REFERENCES" not in user
    assert f"Question: {QUESTION}" in user and f"Hint: {HINT}" in user
    assert prompts.CANNOT_ANSWER in user
    assert v.system is None
    assert prompts.messages(v, user) == [{"role": "user", "content": user}]


def test_qwen_v1_keeps_question_and_hint_as_given():
    # Training did not strip them, and BIRD has questions and hints with edge spaces.
    user = prompts.user_prompt("qwen_v1", "S\n", " Q? ", hint="H ", allow_cannot_answer=False)
    assert user == "### Database Schema\nS\n\n\n### Question\n Q? \n\n### Hint\nH \n\n" + prompts.QWEN_V1_ASK


def test_run_metadata_has_every_field():
    from verdict.engine.serving import PRODUCTION_DECODING, run_metadata

    meta = run_metadata(model_name="m", checkpoint="c", prompt_version="qwen_v1",
                        decoding=PRODUCTION_DECODING, dataset="d", scorer_version="s")
    for key in ("model_name", "checkpoint", "prompt_version", "prompt_fingerprint", "temperature",
                "top_p", "max_tokens", "dataset", "scorer_version", "timestamp", "git_commit"):
        assert key in meta
    assert meta["prompt_fingerprint"] == PINNED_FINGERPRINTS["qwen_v1"]


# -- the agents' prompts (verdict/agents/prompts.py): v2 worked examples, v1 kept ---------------

def _agent_ctx():
    from tests.test_agents import ctx

    return ctx()


def _agent_prompts(ctx):
    from verdict.agents import prompts as ap
    from verdict.agents.schemas import AnalystPlan, ChallengerReview, ChallengerView

    view = ChallengerView.model_validate_json(json.dumps(ap._EX_VIEW))
    plan = AnalystPlan.model_validate_json(json.dumps(ap._EX_PLAN))
    review = ChallengerReview.model_validate_json(json.dumps(ap._EX_REVIEW))
    return [ap.analyst_prompt(ctx), ap.challenger_view_prompt(ctx), ap.challenger_review_prompt(ctx, view, plan),
            ap.verifier_prompt(ctx, plan, review, [], {"ok": True, "columns": ["n"], "rows": [[1]], "row_count": 1})]


def test_agent_prompts_are_v2_by_default_and_v1_stays_available():
    from verdict.agents import prompts as ap
    from verdict.intelligence.profiles import prompt_versions

    assert ap.DEFAULT_PROMPT_SET == "v2"
    assert {v for _, v in ap.PROMPT_SETS["v2"].values()} == {
        "analyst-v2", "challenger-view-v2", "challenger-review-v2", "verifier-v2"}
    assert {v for _, v in ap.PROMPT_SETS["v1"].values()} == {
        "analyst-v1", "challenger-view-v1", "challenger-review-v1", "verifier-v1"}
    assert set(prompt_versions().values()) == {v for _, v in ap.PROMPT_SETS[ap.PROMPT_SET].values()}


def test_prompt_set_is_chosen_by_environment(monkeypatch):
    from verdict.agents import prompts as ap

    monkeypatch.setenv("VERDICT_AGENT_PROMPTS", "v1")
    assert ap.prompt_set_from_env() == "v1"
    monkeypatch.setenv("VERDICT_AGENT_PROMPTS", "v9")
    with pytest.raises(ValueError, match="VERDICT_AGENT_PROMPTS"):
        ap.prompt_set_from_env()


def test_v2_prompts_carry_one_marked_example_from_another_database(monkeypatch):
    from verdict.agents import prompts as ap

    for name, pair in ap.PROMPT_SETS["v2"].items():
        monkeypatch.setattr(ap, name.upper(), pair)
    for p in _agent_prompts(_agent_ctx()):
        assert p.version.endswith("-v2")
        assert p.text.count(ap.EXAMPLE_START) == 1 and p.text.count(ap.EXAMPLE_END) == 1
        # the example comes before the real data block, and the reminder after it
        assert p.text.index(ap.EXAMPLE_END) < p.text.rindex(f"<<<DATA {p.nonce}>>>")
        assert p.text.rstrip().endswith("reply with one JSON object only.")
        example = p.text[p.text.index(ap.EXAMPLE_START):p.text.index(ap.EXAMPLE_END)]
        # an invented car rental company: none of the DemoShop's tables or metrics
        for word in ("orders", "customers", "order_items", "revenue", "demo"):
            assert word not in example.lower().replace("rental_income", ""), (p.version, word)


def test_v2_example_replies_are_valid_agent_outputs():
    from verdict.agents import prompts as ap
    from verdict.agents.schemas import AnalystPlan, ChallengerReview, ChallengerView, VerifierReport

    for reply, model in ((ap._EX_PLAN, AnalystPlan), (ap._EX_VIEW, ChallengerView),
                         (ap._EX_REVIEW, ChallengerReview), (ap._EX_REPORT, VerifierReport)):
        model.model_validate_json(json.dumps(reply))


def test_v1_prompts_are_unchanged_without_an_example(monkeypatch):
    from verdict.agents import prompts as ap

    for name, pair in ap.PROMPT_SETS["v1"].items():
        monkeypatch.setattr(ap, name.upper(), pair)
    for p in _agent_prompts(_agent_ctx()):
        assert p.version.endswith("-v1") and ap.EXAMPLE_START not in p.text
        assert p.text.endswith("Do the TASK and reply with the JSON object only.")
        assert f"<<<DATA {p.nonce}>>>\n{{\n" in p.text          # v1 kept the indented data block


def test_v2_carries_the_rules_found_on_live_runs_and_v1_does_not(monkeypatch):
    # Live DemoShop runs (docs/DEPLOYMENT.md, "Prompts"): the analyst swapped names in for the
    # email addresses asked for, added breakdowns nobody asked for, and challengers flagged the
    # plain calendar-year reading as critical.
    from verdict.agents import prompts as ap

    rules = {"analyst": ("your SELECT must include that column", "Add GROUP BY columns only when"),
             "challenger_review": ("not a finding, not even info", "the contract is the agreed definition")}
    for version in ("v2", "v1"):
        for name, pair in ap.PROMPT_SETS[version].items():
            monkeypatch.setattr(ap, name.upper(), pair)
        analyst, _, review, _ = _agent_prompts(_agent_ctx())
        for p, key in ((analyst, "analyst"), (review, "challenger_review")):
            for rule in rules[key]:
                assert (rule in p.text) == (version == "v2"), (version, key, rule)
