"""Step 5 of the trust engine: one function that runs the whole pipeline.

    answer = ask("uploads/ab12cd.sqlite", "Total sales in Pune?")
    answer.verdict -> "trusted"
    answer.rows    -> ((150000.0,),)
    answer.sql     -> "SELECT SUM(amount) FROM sales WHERE city = 'Pune'"

The pipeline:

    describe_schema  ->  generate_attempts (n replies)  ->  run_and_group  ->  decide
       schema.py            generate.py + llm.py            group.py          trust.py

The writer is a parameter so the same pipeline can run Gemini today and Qwen
later, and so tests can pass a FixedWriter with known replies.

On top of agreement the product runs extra checks and gives one of three
levels (Trusted / Review / Reject):

    knowledge.py   saved meanings and similar approved examples go into the
                   prompt; near-identical approved answers are compared
    ambiguity.py   two big groups with different answers = two meanings
    second model   optional: one answer from another model must match
    checks.py      the check list for the evidence view
    trust.py       final_verdict combines all of it

``Answer.level`` keeps the agreement-only level (green / yellow / red /
unanswerable) for evaluation and scripts. ``Answer.verdict`` is the product
level.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from verdict.engine.ambiguity import label_meanings
from verdict.engine.generate import (
    CANNOT_ANSWER,
    Attempt,
    generate_attempts,
    missing_schema_concept,
)
from verdict.engine.knowledge import find_conflict, same_answer
from verdict.engine.llm import SQLWriter
from verdict.engine.profiler import format_profile_for_prompt, profile_database
from verdict.engine.prompts import is_create_table, schema_text
from verdict.eval.legacy.agreement import (
    Level,
    Reason,
    Verdict,
    decide,
    final_verdict,
    load_thresholds,
    product_verdict,
    sanity_warning_of,
)
from verdict.eval.legacy.checks import Check, build_checks
from verdict.eval.legacy.checks import Status as CheckStatus
from verdict.eval.legacy.group import AnswerGroup, Grouping, run_and_group
from verdict.eval.legacy.narrative import Narrative, build_narrative
from verdict.eval.legacy.planner import (
    AnalysisMode,
    AnalysisStep,
    classify_intent,
    run_investigation,
)
from verdict.eval.legacy.prompt_knowledge import PromptKnowledge, pick_knowledge
from verdict.eval.legacy.repair import repair_if_needed
from verdict.eval.legacy.sanity import SanityReport, check_sanity
from verdict.eval.legacy.split import find_split

log = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 8

#: Attempts asked of the second model. One is enough to catch a disagreement
#: and keeps a cloud second model cheap.
SECOND_MODEL_ATTEMPTS = 1


@dataclass(frozen=True)
class MeaningOption:
    """One reading of a two-meaning question."""

    label: str
    sql: str
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]
    size: int


@dataclass(frozen=True)
class Answer:
    question: str
    level: Level
    score: float
    reason: str
    #: the answer rows and column names; empty when nothing is shown
    rows: tuple[tuple, ...]
    columns: tuple[str, ...]
    #: one SQL from the winning group; "" when there is no answer
    sql: str
    #: everything underneath, kept for the evidence view and for evaluation
    schema: str
    attempts: list[Attempt]
    grouping: Grouping
    #: the product level and its reasons
    verdict: Verdict = "reject"
    reasons: list[Reason] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    #: the two readings when the question has two meanings, else None
    options: list[MeaningOption] | None = None
    #: what seems to be missing, when the data cannot answer
    missing: str | None = None
    tables: list[str] = field(default_factory=list)
    knowledge_used: list[str] = field(default_factory=list)
    analysis_mode: AnalysisMode = "direct"
    repair_attempts: int = 0
    repair_notes: list[str] = field(default_factory=list)
    sanity: SanityReport | None = None
    steps: list[AnalysisStep] = field(default_factory=list)
    narrative: Narrative | None = None
    answer_text_override: str | None = None
    thread_id: str | None = None
    parent_ask_id: str | None = None
    profile: Any = None

    @property
    def shown(self) -> bool:
        """Whether the agreement level alone would show an answer."""
        return self.level in ("green", "yellow")


def table_names(schema: str) -> list[str]:
    """Table names from either compact ``table(col TYPE, ...)`` or ``CREATE TABLE`` DDL."""
    names: list[str] = []
    for line in schema.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        m = re.match(r'^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"([^"]+)"|([A-Za-z_][\w]*))', s, re.IGNORECASE)
        if m:
            names.append(m.group(1) or m.group(2))
        elif "(" in s and not s.upper().startswith(("PRIMARY ", "FOREIGN ", "UNIQUE ", "CHECK ", "CONSTRAINT ")):
            names.append(s.split("(", 1)[0].strip().strip('"'))
    return names


def _missing_from_errors(grouping: Grouping) -> str | None:
    """Extract missing column or table names from SQLite execution errors."""
    found: list[str] = []
    for r in grouping.results:
        if r is None or r.ok or not r.error:
            continue
        m = re.search(r"no such (?:column|table):\s*([A-Za-z0-9_.`\"']+)", r.error, re.IGNORECASE)
        if m:
            found.append(m.group(1).strip("`\"'"))
    return Counter(found).most_common(1)[0][0] if found else None


def missing_from_replies(attempts: list[Attempt]) -> str | None:
    """What the model said is missing, if it wrote anything after CANNOT_ANSWER.

    The prompt asks for the bare word, so this is often None. When a model
    does explain ("CANNOT_ANSWER: there is no advertising spend column"), the
    most common explanation is shown.
    """
    notes = []
    for a in attempts:
        if a.kind != "cannot_answer" or CANNOT_ANSWER not in a.raw:
            continue
        after = re.sub(r"^[\s:.\-]+", "", a.raw.split(CANNOT_ANSWER, 1)[1]).strip()
        if after:
            notes.append(after[:200])
    return Counter(notes).most_common(1)[0][0] if notes else None


def _second_opinion(
    second_writer: SQLWriter, schema: str, question: str, knowledge_block: str,
    db_path: str | Path, top: AnswerGroup | None,
) -> tuple[bool | None, tuple[CheckStatus, str]]:
    """Run the second model once and compare with the top answer.

    Returns (agrees, or None if it gave no usable answer; (check status, detail)).
    """
    if top is None:
        return None, ("off", "There is no answer to compare.")
    try:
        attempts = generate_attempts(
            second_writer, schema, question, SECOND_MODEL_ATTEMPTS, knowledge=knowledge_block
        )
    except Exception as e:  # noqa: BLE001  (the second model is optional; its outage must not stop the answer)
        return None, ("off", f"Second model unavailable ({type(e).__name__}).")
    second = run_and_group(attempts, db_path).top
    if second is None:
        return None, ("off", "Second model gave no usable answer.")
    agrees = same_answer(
        second.result, list(top.result.columns), [list(r) for r in top.result.rows], top.sqls[0]
    )
    if agrees:
        return True, ("pass", "The second model gives the same answer.")
    return False, ("fail", "The second model gives a different answer.")


def ask(
    db_path: str | Path,
    question: str,
    writer: SQLWriter | None = None,
    n: int = DEFAULT_ATTEMPTS,
    thresholds: dict[str, float] | None = None,
    knowledge: dict[str, list[dict]] | None = None,
    second_writer: SQLWriter | None = None,
    prompt_style: str = "standard_v1",  # a version from verdict.engine.prompts
    allow_sample_values: bool = False,
    mode: Literal["auto", "direct", "investigation"] = "auto",
    conversation_context: str | None = None,
    thread_id: str | None = None,
    parent_ask_id: str | None = None,
    auto_repair: bool = False,
    diverse_prompts: bool = False,
    profile_in_prompt: bool = False,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    hint: str | None = None,
) -> Answer:
    """Answer ``question`` from the database at ``db_path``, with a trust level.

    ``knowledge``: {"meanings": [...], "examples": [...], "known_numbers": [...]}
    as saved by the store. ``second_writer``: optional second model.
    ``hint``: extra text for the prompt's hint line. The API never sets it;
    the trust run passes BIRD's evidence here (eval/trust_run.py).
    """
    def _emit(stage: str, detail: str) -> None:
        if on_stage is not None:
            try:
                on_stage(stage, detail)
            except Exception as e:  # noqa: BLE001  (a progress callback must not stop the answer)
                log.debug("stage callback failed: %s", type(e).__name__)

    if not question or not question.strip():
        raise ValueError("question is empty")
    if writer is None:
        from verdict.engine.llm import GeminiWriter

        writer = GeminiWriter()
    t = thresholds or load_thresholds()
    kn = knowledge or {}

    _emit("profiling", "Profiling database schema, bounds, and foreign keys")
    profile = profile_database(db_path)
    picked: PromptKnowledge = pick_knowledge(question, kn.get("meanings", []), kn.get("examples", []))
    block = picked.prompt_block()

    # The schema text comes from the prompt version (verdict.engine.prompts),
    # the same code training and evaluation use.
    schema = schema_text(prompt_style, db_path, allow_sample_values=allow_sample_values)
    if is_create_table(prompt_style):
        profile_ctx = None
    else:
        # Off by default so the prompt stays byte-identical to standard_v1.
        profile_ctx = (
            format_profile_for_prompt(profile, include_values=allow_sample_values)
            if profile_in_prompt else None
        )

    concept_gap = missing_schema_concept(
        question,
        schema,
        knowledge_terms=[str(m.get("term", "")) for m in kn.get("meanings", [])],
    )
    if concept_gap is not None:
        empty_grp = Grouping(n_attempts=1, groups=[], n_cannot_answer=1, n_failed=0, results=[])
        reasons = [Reason("not_in_data", f"Schema does not include '{concept_gap}' required to answer this question.")]
        checks = build_checks(
            empty_grp,
            t,
            None,
            None,
            0,
            ("off", "Not checked because the schema lacks required concepts."),
            force_not_in_data=concept_gap,
        )
        return Answer(
            question=question,
            level="red",
            score=0.0,
            reason=reasons[0].text,
            rows=(),
            columns=(),
            sql="",
            schema=schema,
            attempts=[],
            grouping=empty_grp,
            verdict="reject",
            reasons=reasons,
            checks=checks,
            missing=concept_gap,
            tables=table_names(schema),
            knowledge_used=picked.used,
            analysis_mode="direct",
            thread_id=thread_id,
            parent_ask_id=parent_ask_id,
            profile=profile,
        )

    # The multi-step planner runs only when asked for. "auto" stays on the
    # 8-attempt agreement flow, so Trusted keeps meaning "attempts agreed".
    analysis_mode = classify_intent(question, mode) if mode == "investigation" else "direct"
    if analysis_mode == "investigation":
        _emit("investigating", "Planning and executing SQL + Python analytical steps")
        inv = run_investigation(
            db_path,
            question,
            profile,
            writer=writer,
            schema=schema,
            knowledge_block=block,
            conversation_context=conversation_context,
            prompt_style=prompt_style,
            allow_sample_values=allow_sample_values,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        if inv.cannot_answer:
            missing_concept = inv.missing or "required column or table"
            empty_grp = Grouping(n_attempts=1, groups=[], n_cannot_answer=1, n_failed=0, results=[])
            reasons = [Reason("not_in_data", f"Schema does not include '{missing_concept}' required to answer this question.")]
            checks = build_checks(
                empty_grp,
                t,
                None,
                None,
                0,
                ("off", "Not checked because the planner abstained."),
                force_not_in_data=missing_concept,
            )
            return Answer(
                question=question,
                level="red",
                score=0.0,
                reason=reasons[0].text,
                rows=(),
                columns=(),
                sql="",
                schema=schema,
                attempts=[],
                grouping=empty_grp,
                verdict="reject",
                reasons=reasons,
                checks=checks,
                missing=missing_concept,
                tables=table_names(schema),
                knowledge_used=picked.used,
                analysis_mode="investigation",
                thread_id=thread_id,
                parent_ask_id=parent_ask_id,
                profile=profile,
            )
        if inv.steps and inv.rows:
            _emit("narrating", "Writing the summary; every number cites a result cell")
            step_dicts = [st.to_dict() for st in inv.steps]
            nar = build_narrative(question, inv.columns, inv.rows, steps=step_dicts, analysis_mode="investigation")
            sql_steps = [st for st in inv.steps if st.kind == "sql" and st.status == "ok"]
            rep_res = sql_steps[0] if sql_steps else inv.steps[0]
            sanity = check_sanity(inv.primary_sql, execution_result_from_step(rep_res), db_path) if inv.primary_sql else None
            total_steps = len(inv.steps)
            ok_steps = [st for st in inv.steps if st.status == "ok"]
            failed_steps = [st for st in inv.steps if st.status != "ok"]
            has_sanity_failure = sanity is not None and (
                sanity.should_repair or any(c.status == "fail" for c in sanity.checks)
            )
            if failed_steps or has_sanity_failure:
                inv_verdict: Literal["trusted", "review", "reject"] = "review"
                inv_level: Literal["green", "yellow", "red"] = "yellow"
                inv_score = 0.5
                fail_msgs = [
                    f"Step '{st.step_id}' failed ({st.error or st.status})."
                    for st in failed_steps
                ]
                if has_sanity_failure and sanity is not None and sanity.warnings:
                    fail_msgs.append(sanity.warnings[0])
                inv_reason = fail_msgs[0] if fail_msgs else "One or more analytical steps failed."
                inv_reasons = [
                    Reason("sanity" if has_sanity_failure and not failed_steps else "not_empty", msg)
                    for msg in fail_msgs[:3]
                ]
            else:
                # Every step ran, but no independent attempts were compared,
                # so this is never Trusted: a person checks it first.
                inv_verdict = "review"
                inv_level = "yellow"
                inv_score = 0.5
                inv_reason = (
                    f"All {total_steps} analysis steps ran. A multi-step investigation is not "
                    "checked by agreement, so a person should check it."
                )
                inv_reasons = [
                    Reason("investigation", inv_reason),
                    Reason("not_empty", "The investigation produced findings."),
                ]
            sanity_row = (
                Check(
                    "sanity",
                    "Sanity",
                    "fail" if has_sanity_failure else "pass",
                    sanity.warnings[0] if has_sanity_failure and sanity and sanity.warnings else "Primary extraction passed sanity checks.",
                )
                if sanity is not None
                else Check("sanity", "Sanity", "off", "No primary SQL sanity check applicable.")
            )
            checks = [
                Check("safe", "Safe", "info", "Read-only SQL extraction and AST-guarded Python sandbox."),
                Check(
                    "ran",
                    "Ran",
                    "fail" if failed_steps else "pass",
                    f"Executed {len(ok_steps)} of {total_steps} analytical step(s) successfully.",
                ),
                Check("agreement", "Agreement", "info", "Multi-step investigation plan executed deterministically."),
                Check("not_empty", "Not empty", "pass", f"Produced {len(inv.rows)} analytical finding(s)."),
                Check("no_split", "No split", "info", "Single structured investigation plan."),
                Check("known_numbers", "Matches approved answers", "off", "Multi-step investigation; not compared with scalar history."),
                Check("second_model", "Second model", "off", "Off for multi-step investigation."),
                sanity_row,
            ]
            empty_grp = Grouping(n_attempts=1, groups=[], n_cannot_answer=0, n_failed=len(failed_steps), results=[])
            return Answer(
                question=question,
                level=inv_level,
                score=inv_score,
                reason=inv_reason,
                rows=inv.rows,
                columns=inv.columns,
                sql=inv.primary_sql,
                schema=schema,
                attempts=[Attempt("sql", sql=inv.primary_sql, raw=inv.primary_sql)],
                grouping=empty_grp,
                verdict=inv_verdict,
                reasons=inv_reasons,
                checks=checks,
                tables=table_names(schema),
                knowledge_used=picked.used,
                analysis_mode="investigation",
                sanity=sanity,
                steps=inv.steps,
                narrative=nar,
                answer_text_override=inv.answer_text,
                thread_id=thread_id,
                parent_ask_id=parent_ask_id,
                profile=profile,
            )
        analysis_mode = "direct"

    _emit("generating", f"Generating {n} SQL candidate(s)")
    use_diverse = diverse_prompts and (len(profile.tables) > 1 or not is_create_table(prompt_style))
    attempts = generate_attempts(
        writer, schema, question, n, hint=hint, knowledge=block, style=prompt_style,
        profile_context=profile_ctx, conversation_context=conversation_context,
        diverse_prompts=use_diverse,
        cancel_event=cancel_event, deadline=deadline,
    )
    _emit("executing", "Executing SQL queries in isolated read-only sandbox")
    grouping = run_and_group(attempts, db_path)
    repair_attempts = 0
    repair_notes: list[str] = []
    sanity = None

    if auto_repair:
        if grouping.top is None or grouping.top.is_empty_answer or grouping.top.is_zero_filtered_count:
            _emit("repairing", "Probing filter literals and repairing failed or empty SQL")
        repaired = repair_if_needed(
            db_path=db_path,
            question=question,
            writer=writer,
            schema=schema,
            attempts=attempts,
            grouping=grouping,
            knowledge_block=block,
            profile=profile,
            prompt_style=prompt_style,
            allow_sample_values=allow_sample_values,
            profile_context=profile_ctx,
            conversation_context=conversation_context,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        attempts = repaired.attempts
        grouping = repaired.grouping
        sanity = repaired.sanity
        repair_attempts = repaired.repair_attempts
        repair_notes = repaired.repair_notes

    _emit("verifying", "Running sanity checks, sensitivity probe, and agreement scoring")
    decision = decide(grouping, t)
    top = grouping.top
    if sanity is None and top is not None:
        sanity = check_sanity(top.sqls[0], top.result, db_path)

    split = find_split(grouping)
    conflict, n_compared = find_conflict(
        question, top.result if top and not split else None,
        kn.get("examples", []), kn.get("known_numbers", []),
    )
    conflict_text = conflict.text if conflict else None

    second_agrees: bool | None = None
    second_check: tuple[CheckStatus, str] = ("off", "Off.")
    if second_writer is not None and not split:
        # The second model is usually a cloud model (Gemini by default), so it
        # never sees sample rows, whatever the main model is allowed to see.
        second_schema = (
            schema_text(prompt_style, db_path, allow_sample_values=False) if allow_sample_values else schema
        )
        second_agrees, second_check = _second_opinion(
            second_writer, second_schema, question, block, db_path, top
        )

    # Deterministic schema-coverage guard for explicit ungrounded domain concepts (e.g. "satisfaction").
    concept_gap = missing_schema_concept(
        question,
        schema,
        knowledge_terms=[str(m.get("term", "")) for m in kn.get("meanings", [])],
        generated_sql=top.sqls[0] if top is not None else "",
    )
    # Trusted -> review when the deterministic sanity check flagged the top answer.
    sanity_warning = sanity_warning_of(sanity)
    if concept_gap is not None and not any(
        r.code == "not_in_data" for r in final_verdict(grouping, t, split, conflict_text, second_agrees).reasons
    ):
        options = None
        split_for_verdict, split = split, None
    else:
        split_for_verdict = split
    final = product_verdict(
        grouping, t, split_for_verdict, conflict_text, second_agrees, concept_gap, sanity_warning
    )

    checks = build_checks(
        grouping,
        t,
        split,
        conflict_text,
        n_compared,
        second_check,
        sanity=sanity,
        force_not_in_data=concept_gap,
    )

    options = None
    if split:
        labels = label_meanings(split[0].sqls[0], split[1].sqls[0])
        options = [
            MeaningOption(label, g.sqls[0], g.result.columns, g.result.rows, g.size)
            for label, g in zip(labels, split, strict=False)
        ]

    # Show the top answer unless the verdict is reject. A review answer is a
    # draft for the analyst to check. With two meanings the options carry the
    # answers instead, so neither is shown as "the" answer.
    show = final.level != "reject" and top is not None and not split
    not_in_data = any(r.code == "not_in_data" for r in final.reasons)
    missing_val = (
        (concept_gap or missing_from_replies(attempts)) if not_in_data
        else (_missing_from_errors(grouping) if final.level == "reject" else None)
    )

    steps: list[AnalysisStep] = []
    narrative: Narrative | None = None
    if show and top is not None:
        _emit("narrating", "Writing the summary and chart; every number cites a result cell")
        main_step = AnalysisStep(
            step_id="main",
            title="Primary SQL query",
            kind="sql",
            sql=top.sqls[0],
            status=top.result.status,
            columns=top.result.columns,
            rows=top.result.rows,
            row_count=len(top.result.rows),
            elapsed_ms=top.result.elapsed_ms,
        )
        steps = [main_step]
        narrative = build_narrative(
            question, top.result.columns, top.result.rows,
            steps=[main_step.to_dict()], analysis_mode="direct",
        )

    return Answer(
        question=question,
        level=decision.level,
        score=decision.score,
        reason=decision.reason,
        rows=top.result.rows if show and top is not None else (),
        columns=top.result.columns if show and top is not None else (),
        sql=top.sqls[0] if show and top is not None else "",
        schema=schema,
        attempts=attempts,
        grouping=grouping,
        verdict=final.level,
        reasons=final.reasons,
        checks=checks,
        options=options,
        missing=missing_val,
        tables=table_names(schema),
        knowledge_used=picked.used,
        analysis_mode="direct",
        repair_attempts=repair_attempts,
        repair_notes=repair_notes,
        sanity=sanity,
        steps=steps,
        narrative=narrative,
        thread_id=thread_id,
        parent_ask_id=parent_ask_id,
        profile=profile,
    )


def execution_result_from_step(st: AnalysisStep):
    from verdict.verifier.types import ExecutionResult, Status

    return ExecutionResult(
        status=cast(Status, st.status),
        rows=st.rows,
        columns=st.columns,
        error=st.error,
        elapsed_ms=st.elapsed_ms,
    )
