"""The one place that defines what the SQL model is shown.

Training, evaluation and the product all build their prompts here, so the
model is evaluated on the same input it was trained on and is served with.

    v = get_version("qwen_v1")
    schema = schema_text(v, db_path)
    user = user_prompt(v, schema, question, hint=evidence)
    messages(v, user)        -> [{"role": "system", ...}, {"role": "user", ...}]

Two versions exist:

    standard_v1  the product's first prompt: one line per table (names and
                 types only, no keys, no rows), no system message, and a
                 CANNOT_ANSWER rule. Kept so old results stay reproducible.
    qwen_v1      the prompt SFT v2 was trained on: a system instruction, the
                 full CREATE TABLE statements (keys included), 2 sample rows
                 per table, the schema cut to 12000 characters, then
                 "### Question" and "### Hint".

Changing a prompt means adding a new version (qwen_v2, ...), never editing an
old one. tests/test_prompts.py pins each version's fingerprint, so editing the
text of a version without renaming it fails the tests.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

CANNOT_ANSWER = "CANNOT_ANSWER"

# -- the texts -----------------------------------------------------------------

#: System instruction of qwen_v1, used in SFT and GRPO training.
QWEN_V1_SYSTEM = """You are an expert SQL assistant. Given a database schema and a question, write a single SQLite SELECT query that answers the question.

Rules:
- Use ONLY the tables and columns shown in the schema
- Return ONLY the SQL query inside a ```sql code block
- Do not include explanations or comments
- Make sure the query is syntactically correct"""

#: Last line of the qwen_v1 user message.
QWEN_V1_ASK = "Write a SQL query to answer this question."

#: Added to the qwen_v1 hint when the model may refuse. Not in the training
#: data (BIRD has no unanswerable questions), so training leaves it out.
QWEN_V1_ABSTAIN = (
    f"If the schema lacks tables or columns required to answer this question, reply only {CANNOT_ANSWER}."
)

STANDARD_V1_TEMPLATE = """You write SQLite queries that answer questions about a database.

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

SCHEMA_TRUNCATED = "\n-- (schema truncated)"


# -- the versions --------------------------------------------------------------

@dataclass(frozen=True)
class PromptVersion:
    """Everything that decides the model's input, except the question itself."""

    name: str
    #: system message, or None to send only a user message
    system: str | None
    #: "one_line_per_table": ``table(col TYPE, ...)`` (verdict.engine.schema)
    #: "create_table": CREATE TABLE statements plus sample rows (verdict.data.schema)
    schema_format: Literal["one_line_per_table", "create_table"]
    #: sample rows per table; only sent when the model may see values
    sample_rows: int = 0
    #: schema longer than this is shortened (rows dropped first, then cut)
    max_schema_chars: int | None = None

    def fingerprint(self) -> str:
        """Short hash of the version's settings and of a fixed example prompt.

        Saved with every result. If two results share a version name but not a
        fingerprint, the prompt changed without a new version.
        """
        schema, question = "CREATE TABLE t (id INTEGER PRIMARY KEY, city TEXT);", "How many rows?"
        rendered = [
            user_prompt(self, schema=schema, question=question),
            user_prompt(self, schema=schema, question=question, hint="h", knowledge="k",
                        conversation_context="c", profile_context="p"),
            user_prompt(self, schema=schema, question=question, allow_cannot_answer=False),
        ]
        blob = json.dumps(
            [self.name, self.system, self.schema_format, self.sample_rows, self.max_schema_chars, rendered],
            ensure_ascii=False,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


STANDARD_V1 = PromptVersion("standard_v1", system=None, schema_format="one_line_per_table")
QWEN_V1 = PromptVersion(
    "qwen_v1", system=QWEN_V1_SYSTEM, schema_format="create_table", sample_rows=2, max_schema_chars=12000,
)

PROMPT_VERSIONS: dict[str, PromptVersion] = {v.name: v for v in (STANDARD_V1, QWEN_V1)}

#: Old names from VERDICT_QWEN_PROMPT_STYLE and models files.
LEGACY_NAMES = {"standard": "standard_v1", "qwen": "qwen_v1"}


def get_version(version: str | PromptVersion) -> PromptVersion:
    """The registered version for a name (old names "standard" and "qwen" work too)."""
    if isinstance(version, PromptVersion):
        return version
    key = (version or "").strip().lower()
    key = LEGACY_NAMES.get(key, key)
    if key not in PROMPT_VERSIONS:
        raise ValueError(f"unknown prompt version {version!r}; choose from {sorted(PROMPT_VERSIONS)}")
    return PROMPT_VERSIONS[key]


def is_create_table(version: str | PromptVersion) -> bool:
    return get_version(version).schema_format == "create_table"


# -- schema text ---------------------------------------------------------------

def shorten_schema(with_rows: str, without_rows: str | Callable[[], str], limit: int) -> str:
    """Fit a schema into ``limit`` characters.

    Sample rows are dropped first. If the schema is still too long it is cut
    at a line break and marked. The prompt itself is never cut, because the
    question sits at its end.
    """
    schema = with_rows
    if len(schema) > limit:
        schema = without_rows() if callable(without_rows) else without_rows
    if len(schema) > limit:
        cut = schema.rfind("\n", 0, limit)
        schema = schema[: cut if cut > 0 else limit] + SCHEMA_TRUNCATED
    return schema


def create_table_schema(db_path: str | Path, sample_rows: int, max_chars: int | None) -> str:
    """CREATE TABLE statements plus ``sample_rows`` rows, shortened to ``max_chars``.

    The same text training used (verdict.train.data_prep.SchemaStore).
    """
    from verdict.data.schema import get_schema

    full = get_schema(Path(db_path), num_samples=sample_rows)
    if max_chars is None:
        return full
    return shorten_schema(full, lambda: get_schema(Path(db_path), num_samples=0), max_chars)


def schema_text(version: str | PromptVersion, db_path: str | Path, allow_sample_values: bool = True) -> str:
    """The schema part of the prompt for ``db_path``.

    ``allow_sample_values=False`` (outside cloud models) never sends rows,
    whatever the version says.
    """
    v = get_version(version)
    if v.schema_format == "one_line_per_table":
        from verdict.engine.schema import describe_schema

        return describe_schema(db_path)
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"database not found: {db_path}")
    rows = v.sample_rows if allow_sample_values else 0
    text = create_table_schema(db_path, rows, v.max_schema_chars)
    if text.startswith("-- Empty database"):
        raise ValueError(f"database has no tables: {Path(db_path).name}")
    return text


# -- the prompt ----------------------------------------------------------------

def user_prompt(
    version: str | PromptVersion,
    schema: str,
    question: str,
    hint: str | None = None,
    knowledge: str | None = None,
    profile_context: str | None = None,
    conversation_context: str | None = None,
    allow_cannot_answer: bool = True,
) -> str:
    """The user message for one question.

    ``hint`` is BIRD's evidence or any other hint. ``knowledge`` holds the
    meanings and examples saved for the database. With
    ``allow_cannot_answer`` the model is told it may reply CANNOT_ANSWER.
    """
    v = get_version(version)
    if v.schema_format == "create_table":
        # Schema, question and hint are used as given, not stripped: training
        # did the same, and BIRD has questions and hints with edge spaces.
        schema_block = schema
        if profile_context and profile_context.strip():
            schema_block = schema.rstrip() + "\n\n" + profile_context.strip()
        hints = [p.strip() for p in (knowledge, conversation_context) if p and p.strip()]
        if hint:
            hints.append(hint)
        if allow_cannot_answer:
            hints.append(QWEN_V1_ABSTAIN)
        user = f"### Database Schema\n{schema_block}\n\n### Question\n{question}"
        if hints:
            user += "\n\n### Hint\n" + "\n\n".join(hints)
        return user + "\n\n" + QWEN_V1_ASK

    # standard_v1 always offers CANNOT_ANSWER; that rule is part of its text.
    extra_blocks = [b.strip() for b in (profile_context, knowledge, conversation_context) if b and b.strip()]
    knowledge_block = ("\n\n".join(extra_blocks) + "\n\n") if extra_blocks else ""
    hint_line = f"Hint: {hint.strip()}\n" if hint and hint.strip() else ""
    return STANDARD_V1_TEMPLATE.format(
        schema=schema, question=question.strip(), hint=hint_line, cannot=CANNOT_ANSWER,
        knowledge=knowledge_block,
    )


def messages(version: str | PromptVersion, user: str) -> list[dict]:
    """Chat messages: the version's system message (if any), then ``user``."""
    v = get_version(version)
    out = [{"role": "system", "content": v.system}] if v.system else []
    out.append({"role": "user", "content": user})
    return out
