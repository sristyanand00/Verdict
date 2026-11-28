"""Automated metric & KPI catalog discovery from profiled schemas."""

from __future__ import annotations

import re

from verdict.engine.profiler import DatabaseProfile

_ID_COL_RE = re.compile(r"(^id$|_id$|^code$|_code$|zip|postal|year|month|day)", re.IGNORECASE)
_NUM_TYPE_RE = re.compile(r"(INT|REAL|FLOA|DOUB|NUM|DEC)", re.IGNORECASE)
_ADDITIVE_PREF_RE = re.compile(
    r"(amount|revenue|sales|total|price|payment|value|profit|cost|qty|quantity|units)",
    re.IGNORECASE,
)


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _human(name: str) -> str:
    return name.replace("_", " ").strip()


def discover_metrics(
    profile: DatabaseProfile,
    existing_meanings: list[dict] | None = None,
    limit: int = 12,
) -> list[dict]:
    """Propose canonical business metrics & join hints not yet saved in catalog."""
    existing_terms = {
        str(m.get("term") or "").strip().lower()
        for m in (existing_meanings or ())
        if m.get("term")
    }
    suggestions: list[dict] = []
    seen_terms: set[str] = set()

    def add_suggestion(term: str, definition: str, sql_hint: str, table: str, confidence: str) -> None:
        low = term.strip().lower()
        if not low or low in existing_terms or low in seen_terms:
            return
        seen_terms.add(low)
        suggestions.append({
            "term": term,
            "definition": definition,
            "sql_hint": sql_hint,
            "table": table,
            "confidence": confidence,
        })

    for t in profile.tables:
        qt = _quote(t.name)
        t_human = _human(t.name)
        for col in t.columns:
            if _ID_COL_RE.search(col.name):
                continue
            is_num = bool(_NUM_TYPE_RE.search(col.col_type or "")) or isinstance(col.min_value, (int, float))
            if not is_num:
                continue
            qc = _quote(col.name)
            c_human = _human(col.name)
            if _ADDITIVE_PREF_RE.search(col.name):
                add_suggestion(
                    f"total {c_human}",
                    f"Total sum of {c_human} across {t_human} records.",
                    f"SELECT SUM({qc}) FROM {qt}",
                    t.name,
                    "high",
                )
            add_suggestion(
                f"average {c_human}",
                f"Mean {c_human} per row in {t_human}.",
                f"SELECT AVG({qc}) FROM {qt}",
                t.name,
                "medium",
            )

        # Row-count KPI for every non-empty table
        add_suggestion(
            f"{t_human} count",
            f"Total number of rows in {t_human}.",
            f"SELECT COUNT(*) FROM {qt}",
            t.name,
            "high",
        )

    # Propose FK join hints across related tables
    for rel in profile.relationships:
        ft, fc, tt, tc = rel.from_table, rel.from_column, rel.to_table, rel.to_column
        add_suggestion(
            f"{_human(ft)} with {_human(tt)}",
            f"Join {ft} to {tt} via {ft}.{fc} = {tt}.{tc}.",
            f"FROM {_quote(ft)} JOIN {_quote(tt)} ON {_quote(ft)}.{_quote(fc)} = {_quote(tt)}.{_quote(tc)}",
            ft,
            "high" if rel.source == "fk" else "medium",
        )

    # Sort high confidence first while preserving readable table order
    suggestions.sort(key=lambda s: (0 if s["confidence"] == "high" else 1))
    return suggestions[:limit]
