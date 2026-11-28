"""Step 2 of the trust engine: ask the AI for SQL and read its replies.

    build_prompt(schema, question) -> the text sent to the AI
    parse_reply(text)              -> Attempt("sql", "SELECT ...") or Attempt("cannot_answer")
    generate_attempts(writer, schema, question, n=8) -> list[Attempt]

The prompt gives the AI a way out: if the tables cannot answer the question,
it replies CANNOT_ANSWER instead of inventing a query. Without that option a
model asked "how happy are our customers?" about a sales table will still
write some SQL, and the SQL will return some number.

SQL is pulled out of the reply with the same rule used in training
(verdict.train.reward.extract_sql), so the product and the research read model
output the same way.
"""

from __future__ import annotations

import inspect
import re
import threading
from dataclasses import dataclass
from typing import Literal

from verdict.engine.llm import SQLWriter
from verdict.train.reward import extract_sql

CANNOT_ANSWER = "CANNOT_ANSWER"

#: Exact system instruction used in SFT and GRPO training (verdict/train/data_prep.py).
QWEN_SYSTEM_INSTRUCTION = """You are an expert SQL assistant. Given a database schema and a question, write a single SQLite SELECT query that answers the question.

Rules:
- Use ONLY the tables and columns shown in the schema
- Return ONLY the SQL query inside a ```sql code block
- Do not include explanations or comments
- Make sure the query is syntactically correct"""

PROMPT_TEMPLATE = """You write SQLite queries that answer questions about a database.

Database tables:
{schema}

{knowledge}Question: {question}
{hint}
Rules:
- Use only the tables and columns listed above.
- Write one SQLite SELECT query that answers the question.
- Put the query in a ```sql code block.
- If these tables cannot answer the question, reply with only the word {cannot}.
"""

_CANNOT_RE = re.compile(rf"\b{CANNOT_ANSWER}\b")


@dataclass(frozen=True)
class Attempt:
    """One reply from the AI, already read.

    kind:
      sql            - the reply contains a query (``sql`` is set)
      cannot_answer  - the AI said the data cannot answer the question
      empty          - the reply had nothing usable (or the API call failed)
    """

    kind: Literal["sql", "cannot_answer", "empty"]
    sql: str = ""
    raw: str = ""


_DIVERSE_FRAMINGS = (
    "",
    "Framing note: verify every JOIN condition matches foreign/primary key relationships before aggregating.",
    "Framing note: break complex filters or multi-step calculations cleanly using a WITH CTE before the final SELECT.",
)

# High-precision domain metrics that must not be fabricated when absent from schema & knowledge.
_EXPLICIT_EXTERNAL_CONCEPTS: dict[str, tuple[str, ...]] = {
    "satisfaction": ("satisfaction", "nps", "csat", "sentiment", "happiness", "rating", "review_score"),
    "nps": ("nps", "satisfaction", "score"),
    "advertising": ("advertising", "ad_spend", "campaign", "marketing", "roas", "ctr", "impression"),
    "roi": ("roi", "return", "ad_spend", "marketing", "advertising", "cost"),
    "salary": ("salary", "salaries", "wage", "wages", "compensation", "payroll", "base_pay"),
    "salaries": ("salary", "salaries", "wage", "wages", "compensation", "payroll", "base_pay"),
    "weather": ("weather", "temperature", "rainfall", "humidity", "climate"),
    "stock_price": ("stock", "share_price", "ticker", "equity"),
}


def build_prompt(
    schema: str,
    question: str,
    hint: str | None = None,
    knowledge: str | None = None,
    style: Literal["standard", "qwen"] = "standard",
    profile_context: str | None = None,
    conversation_context: str | None = None,
    allow_cannot_answer: bool = True,
) -> str:
    """Build the SQL generation prompt.

    ``style="standard"`` uses the evaluation prompt (compact schema, CANNOT_ANSWER).
    ``style="qwen"`` matches the SFT/GRPO training layout (``### Database Schema``,
    ``### Question``, optional ``### Hint``) so local ``verdict-qwen`` models
    receive the exact format they were trained on.
    """
    if style == "qwen":
        schema_block = schema.strip()
        if profile_context and profile_context.strip():
            schema_block += "\n\n" + profile_context.strip()
        hints = [p.strip() for p in (knowledge, conversation_context, hint) if p and p.strip()]
        if allow_cannot_answer:
            hints.append(
                f"If the schema lacks tables or columns required to answer this question, reply only {CANNOT_ANSWER}."
            )
        user = f"### Database Schema\n{schema_block}\n\n### Question\n{question.strip()}"
        if hints:
            user += "\n\n### Hint\n" + "\n\n".join(hints)
        user += "\n\nWrite a SQL query to answer this question."
        return user

    extra_blocks = [b.strip() for b in (profile_context, knowledge, conversation_context) if b and b.strip()]
    knowledge_block = ("\n\n".join(extra_blocks) + "\n\n") if extra_blocks else ""
    hint_line = f"Hint: {hint.strip()}\n" if hint and hint.strip() else ""
    return PROMPT_TEMPLATE.format(
        schema=schema, question=question.strip(), hint=hint_line, cannot=CANNOT_ANSWER,
        knowledge=knowledge_block,
    )


def missing_schema_concept(
    question: str,
    schema: str,
    knowledge_terms: list[str] | None = None,
    generated_sql: str = "",
) -> str | None:
    """Return a missing concept label if ``question`` asks for a known ungrounded metric."""
    q_low = (question or "").lower()
    schema_low = (schema or "").lower()
    terms_low = " ".join(knowledge_terms or ()).lower()
    sql_low = (generated_sql or "").lower()

    for concept, aliases in _EXPLICIT_EXTERNAL_CONCEPTS.items():
        if not re.search(rf"\b{re.escape(concept)}\b", q_low):
            continue
        if any(
            re.search(rf"\b{re.escape(a)}\b", text)
            for a in aliases
            for text in (schema_low, terms_low, sql_low)
        ):
            continue
        return concept
    return None


def parse_reply(text: str) -> Attempt:
    """Turn one AI reply into an Attempt.

    A reply that has a SQL block counts as SQL even if it also mentions
    CANNOT_ANSWER, because the query is what would actually run.
    """
    text = text or ""
    has_block = "```" in text
    if not has_block and _CANNOT_RE.search(text):
        return Attempt("cannot_answer", raw=text)

    sql = extract_sql(text)
    if not sql or sql == CANNOT_ANSWER:
        return Attempt("cannot_answer" if sql == CANNOT_ANSWER else "empty", raw=text)
    return Attempt("sql", sql=sql, raw=text)


def _call_writer(
    writer: SQLWriter,
    prompt: str,
    n: int,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Invoke ``writer.write`` passing cancel/deadline only if supported."""
    try:
        sig = inspect.signature(writer.write)
        params = sig.parameters
        accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw: dict = {}
        if accepts_kw or "cancel_event" in params:
            kw["cancel_event"] = cancel_event
        if accepts_kw or "deadline" in params:
            kw["deadline"] = deadline
        if kw:
            return writer.write(prompt, n, **kw)
    except (TypeError, ValueError):
        pass
    return writer.write(prompt, n)


def _call_writer_batch(
    writer: SQLWriter,
    prompts: list[str],
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> list[str]:
    fn = getattr(writer, "write_batch", None)
    if callable(fn):
        try:
            params = inspect.signature(fn).parameters
            kw: dict = {}
            if "cancel_event" in params:
                kw["cancel_event"] = cancel_event
            if "deadline" in params:
                kw["deadline"] = deadline
            return fn(prompts, **kw)
        except (TypeError, ValueError):
            return fn(prompts)
    return _call_writer(writer, prompts[0], len(prompts), cancel_event=cancel_event, deadline=deadline)


def generate_attempts(
    writer: SQLWriter,
    schema: str,
    question: str,
    n: int = 8,
    hint: str | None = None,
    knowledge: str | None = None,
    style: Literal["standard", "qwen"] = "standard",
    profile_context: str | None = None,
    conversation_context: str | None = None,
    allow_cannot_answer: bool = True,
    diverse_prompts: bool = False,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> list[Attempt]:
    """Ask ``writer`` for ``n`` independent replies and parse each one."""
    base_kwargs = dict(
        knowledge=knowledge,
        style=style,
        profile_context=profile_context,
        conversation_context=conversation_context,
        allow_cannot_answer=allow_cannot_answer,
    )
    if diverse_prompts and n >= 4 and callable(getattr(writer, "write_batch", None)):
        prompts: list[str] = []
        for i in range(n):
            framing = _DIVERSE_FRAMINGS[i % len(_DIVERSE_FRAMINGS)]
            combined_hint = "\n".join(p for p in (hint, framing) if p and p.strip()) or None
            prompts.append(build_prompt(schema, question, hint=combined_hint, **base_kwargs))
        replies = _call_writer_batch(writer, prompts, cancel_event=cancel_event, deadline=deadline)
        return [parse_reply(r) for r in replies]

    prompt = build_prompt(schema, question, hint=hint, **base_kwargs)
    replies = _call_writer(writer, prompt, n, cancel_event=cancel_event, deadline=deadline)
    return [parse_reply(r) for r in replies]
