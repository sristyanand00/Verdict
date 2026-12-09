"""What the analyst has taught Verdict, and how it is used on new questions.

Three kinds of knowledge, all saved per database in data/app.db:

    meanings       "revenue = SUM(payment_value), delivered orders only"
    examples       an approved question with its SQL and answer
    known numbers  an approved answer that later answers must not contradict

Used as a check: if a near-identical question was approved before and the new
answer is different, the new answer goes to review (find_conflict). "This
quarter" and "last quarter" look similar but must not share an answer, so only
near-identical questions count, and a difference can only lower trust.

The live agents receive meanings and approved examples as delimited passages
(verdict.api.trustflow.knowledge_passages). The retired engine's prompt help
lives in verdict.eval.legacy.prompt_knowledge.

Similarity is TF-IDF over words and word pairs. It needs no model and works
offline. Word pairs make "last quarter" and "this quarter" differ more.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from verdict.verifier.compare import compare_results, gold_has_order_by
from verdict.verifier.types import ExecutionResult

#: Similar enough that the approved answer should be the same answer.
NEAR_IDENTICAL = 0.9


def normalize(question: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", question.lower())).strip()


_SYNONYM_MAP: dict[str, str] = {
    "sales": "revenue",
    "income": "revenue",
    "earnings": "revenue",
    "turnover": "revenue",
    "client": "customer",
    "clients": "customer",
    "buyer": "customer",
    "buyers": "customer",
    "customers": "customer",
    "purchase": "order",
    "purchases": "order",
    "transaction": "order",
    "transactions": "order",
    "orders": "order",
    "margin": "profit",
    "profits": "profit",
    "cost": "expense",
    "costs": "expense",
    "expenses": "expense",
    "vendor": "seller",
    "vendors": "seller",
    "merchant": "seller",
    "merchants": "seller",
    "item": "product",
    "items": "product",
    "products": "product",
    "merchandise": "product",
}


def _normalize_with_synonyms(text: str) -> str:
    tokens = normalize(text).split()
    return " ".join(_SYNONYM_MAP.get(tok, tok) for tok in tokens)


def similarities(question: str, others: list[str], *, use_synonyms: bool = False) -> list[float]:
    """Cosine similarity of ``question`` to each of ``others``, 0.0 to 1.0."""
    if not others:
        return []
    norm_fn = _normalize_with_synonyms if use_synonyms else normalize
    q = norm_fn(question)
    docs = [norm_fn(o) for o in others]
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity

        vec = TfidfVectorizer(ngram_range=(1, 2), token_pattern=r"(?u)\b\w+\b", sublinear_tf=True)  # noqa: S106  (a regex, not a password)
        m = vec.fit_transform([*docs, q])
        sims = cosine_similarity(m[-1], m[:-1])[0]
    except ValueError:  # every text was empty
        sims = [0.0] * len(docs)
    # An exact match is 1.0 even if rounding says 0.9999.
    return [1.0 if d == q else float(s) for d, s in zip(docs, sims, strict=False)]


def _as_result(columns: list, rows: list) -> ExecutionResult:
    return ExecutionResult(
        status="ok", columns=tuple(columns or ()), rows=tuple(tuple(r) for r in rows or ())
    )


def same_answer(result: ExecutionResult, columns: list, rows: list, sql: str) -> bool:
    """Is ``result`` the same answer as a saved one? Same rules as grouping."""
    order_sql = sql if gold_has_order_by(sql) else "SELECT 1"
    return compare_results(result, _as_result(columns, rows), order_sql).verdict == "correct"


@dataclass
class Conflict:
    """A near-identical approved question whose answer differs."""

    kind: str          # "example" or "known_number"
    item: dict
    similarity: float

    @property
    def text(self) -> str:
        what = "approved answer" if self.kind == "example" else f'known number "{self.item["name"]}"'
        return f'Differs from the {what} for "{self.item["question"]}".'


def find_conflict(
    question: str, result: ExecutionResult | None, examples: list[dict], known_numbers: list[dict],
    near: float = NEAR_IDENTICAL,
) -> tuple[Conflict | None, int]:
    """Check the answer against approved answers to near-identical questions.

    Returns (the first conflict or None, how many approved answers were compared).
    Every near-identical approved answer is compared, also for time-relative
    wording: skipping them could turn a Review into a Trusted.
    """
    if result is None:
        return None, 0
    items = [("example", e, e["columns"], e["rows"]) for e in examples]
    items += [("known_number", k, k["columns"], k["value"]) for k in known_numbers]
    sims = similarities(question, [it[1]["question"] for it in items])
    compared = 0
    for (kind, item, cols, rows), s in sorted(zip(items, sims, strict=False), key=lambda p: -p[1]):
        if s < near:
            break
        compared += 1
        if not same_answer(result, cols, rows, item["sql"]):
            return Conflict(kind, item, s), compared
    return None, compared
