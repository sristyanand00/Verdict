"""Turn BIRD tasks into chat-format training examples.

Each example holds the prompt (system instruction, schema, question, optional
hint) and the metadata the reward function needs (gold SQL, db_id).

The prompt is prompt version TRAINING_PROMPT_VERSION from
verdict.engine.prompts, the same code the product and the evaluation use.
"""

import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from verdict.data.loaders import BirdTask
from verdict.data.schema import get_schema_cached
from verdict.engine import prompts
from verdict.engine.prompts import create_table_schema, shorten_schema

logger = logging.getLogger(__name__)

#: The prompt version SFT v2 and the GRPO runs were trained on.
TRAINING_PROMPT_VERSION = "qwen_v1"
_TRAINING = prompts.get_version(TRAINING_PROMPT_VERSION)

SYSTEM_INSTRUCTION = _TRAINING.system


@dataclass
class TrainingExample:
    """One prompt plus the metadata the reward function needs."""

    prompt: list[dict]  # chat messages: [{"role": "system", ...}, {"role": "user", ...}]
    gold_sql: str
    db_id: str
    question_id: int
    difficulty: str


def build_prompt(task: BirdTask, schema: str, include_evidence: bool = True) -> list[dict]:
    """Chat messages for one task: system instruction, then schema + question (+ hint).

    No CANNOT_ANSWER line: BIRD training questions all have an answer.
    """
    user = prompts.user_prompt(
        _TRAINING, schema, task.question,
        hint=task.evidence if include_evidence else None, allow_cannot_answer=False,
    )
    return prompts.messages(_TRAINING, user)


class SchemaStore:
    """Schema text per database, shortened to ``max_chars``.

    Reads the database when ``<db_root>/<db_id>/<db_id>.sqlite`` exists.
    Otherwise uses ``schemas_file``: a JSON object written on Kaggle when
    BIRD train was prepared, ``{db_id: {"with_rows": ..., "no_rows": ...}}``,
    made with ``get_schema(num_samples=2)`` and ``num_samples=0``. This lets
    supervised fine-tuning use questions whose (very large) database was not
    kept. Both sources give the same text when ``sample_rows`` is 2.
    """

    def __init__(
        self,
        db_root: Path | str | None = None,
        schemas_file: Path | str | None = None,
        sample_rows: int = _TRAINING.sample_rows,
        max_chars: int | None = _TRAINING.max_schema_chars,
    ):
        self.db_root = Path(db_root) if db_root else None
        self.sample_rows = sample_rows
        self.max_chars = max_chars
        self._saved: dict = {}
        if schemas_file:
            with open(schemas_file, encoding="utf-8") as f:
                self._saved = json.load(f)
        self._cache: dict[str, str] = {}

    def __call__(self, db_id: str) -> str:
        if db_id not in self._cache:
            self._cache[db_id] = self._build(db_id)
        return self._cache[db_id]

    def _build(self, db_id: str) -> str:
        db = self.db_root / db_id / f"{db_id}.sqlite" if self.db_root else None
        if db is not None and db.exists():
            return create_table_schema(db, self.sample_rows, self.max_chars)
        if db_id in self._saved:
            saved = self._saved[db_id]
            first = saved["with_rows"] if self.sample_rows > 0 else saved["no_rows"]
            if self.max_chars is None:
                return first
            return shorten_schema(first, saved["no_rows"], self.max_chars)
        raise FileNotFoundError(f"no database and no saved schema for {db_id!r} (looked in {db})")


def render_prompt(tokenizer, task: BirdTask, schema: str, include_evidence: bool = True) -> str:
    """The exact prompt text the model sees: chat template plus generation marker."""
    messages = build_prompt(task, schema, include_evidence)
    if getattr(tokenizer, "chat_template", None):
        return tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    return "\n\n".join(m["content"] for m in messages) + "\n\n```sql\n"


def sql_answer(gold_sql: str) -> str:
    """The answer format the system instruction asks for: one fenced SQL block."""
    return f"```sql\n{gold_sql.strip()}\n```"


def prepare_training_data(
    tasks: list[BirdTask],
    db_root: Path,
    cache_dir: Path | None = None,
    include_evidence: bool = True,
) -> list[TrainingExample]:
    """Build one example per task. ``db_root`` is the folder holding ``<db_id>/<db_id>.sqlite``.

    Tasks whose database is missing or unreadable are skipped with a warning.
    """
    examples = []
    for task in tasks:
        db_path = Path(db_root) / task.db_id / f"{task.db_id}.sqlite"
        try:
            schema = get_schema_cached(db_path, cache_dir=cache_dir)
        except (FileNotFoundError, sqlite3.Error) as e:
            logger.warning("skipping task %s: %s", task.question_id, e)
            continue
        examples.append(
            TrainingExample(
                prompt=build_prompt(task, schema, include_evidence),
                gold_sql=task.gold_sql,
                db_id=task.db_id,
                question_id=task.question_id,
                difficulty=task.difficulty,
            )
        )
    return examples


def save_examples(examples: list[TrainingExample], output_path: Path) -> None:
    """Write examples as a JSON list, ready for ``datasets.Dataset.from_list``."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump([asdict(ex) for ex in examples], f, indent=2, ensure_ascii=False)


def load_examples(input_path: Path) -> list[dict]:
    with open(input_path, encoding="utf-8") as f:
        return json.load(f)
