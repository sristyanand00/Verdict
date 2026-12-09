"""Prompt help of the retired voting engine: knowledge picked for one question.

Meanings whose term appears in the question, and the 3 most similar approved
examples, were added to the legacy engine's prompt. It never made an answer
trusted by itself. The live agents get approved knowledge as delimited passages
instead (verdict.api.trustflow.knowledge_passages).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from verdict.engine.knowledge import _normalize_with_synonyms, normalize, similarities

#: Similar enough to show as a prompt example.
EXAMPLE_MIN_SIMILARITY = 0.2


TOP_EXAMPLES = 3


def similar_examples(
    question: str, examples: list[dict], top_k: int = TOP_EXAMPLES,
    min_similarity: float = EXAMPLE_MIN_SIMILARITY,
) -> list[tuple[dict, float]]:
    """The approved examples most like ``question``, most similar first."""
    sims = similarities(question, [e["question"] for e in examples], use_synonyms=True)
    ranked = sorted(zip(examples, sims, strict=False), key=lambda p: -p[1])
    return [(e, s) for e, s in ranked if s >= min_similarity][:top_k]


def matching_meanings(question: str, meanings: list[dict]) -> list[dict]:
    """Meanings whose term appears in the question (plural or domain synonym allowed)."""
    q = normalize(question)
    q_syn = _normalize_with_synonyms(question)
    out = []
    for m in meanings:
        term = normalize(m["term"])
        term_syn = _normalize_with_synonyms(m["term"])
        if not term:
            continue
        if re.search(rf"\b{re.escape(term)}(s|es)?\b", q) or (
            term_syn and re.search(rf"\b{re.escape(term_syn)}(s|es)?\b", q_syn)
        ):
            out.append(m)
    return out


def meaning_text(m: dict) -> str:
    return f"{m['term']} = {m['definition']}"


@dataclass
class PromptKnowledge:
    """Knowledge picked for one question."""

    meanings: list[dict]
    examples: list[tuple[dict, float]]

    @property
    def used(self) -> list[str]:
        """Plain lines for the evidence view: what was added to the prompt."""
        lines = [meaning_text(m) for m in self.meanings]
        lines += [f'Approved example: "{e["question"]}"' for e, _ in self.examples]
        return lines

    def prompt_block(self) -> str:
        """Text added to the prompt; "" when there is nothing to add."""
        parts = []
        if self.meanings:
            parts.append("Meanings agreed with the analyst:\n" + "\n".join(
                f"- {meaning_text(m)}" + (f" (SQL hint: {m['sql_hint']})" if m.get("sql_hint") else "")
                for m in self.meanings
            ))
        if self.examples:
            parts.append("Approved examples for this database:\n" + "\n".join(
                f"Q: {e['question']}\nSQL: {e['sql']}" for e, _ in self.examples
            ))
        return "\n\n".join(parts)


def pick_knowledge(question: str, meanings: list[dict], examples: list[dict]) -> PromptKnowledge:
    return PromptKnowledge(matching_meanings(question, meanings), similar_examples(question, examples))
