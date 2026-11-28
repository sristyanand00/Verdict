"""Verified cell-bound executive narrative generator.

Every cited figure in ``Narrative.summary`` and ``Narrative.bullets`` is
programmatically bound to an exact verified result cell ``(step_id, row, col)``.
A final verification pass checks that no numeric value appears in prose unless
backed by a verified citation, preventing hallucinated figures.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VerifiedCitation:
    id: str
    text: str
    step_id: str
    row: int
    col: str
    value: Any

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "step_id": self.step_id,
            "row": self.row,
            "col": self.col,
            "value": self.value,
        }


@dataclass(frozen=True)
class Narrative:
    summary: str
    bullets: list[str] = field(default_factory=list)
    citations: list[VerifiedCitation] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "summary": self.summary,
            "bullets": list(self.bullets),
            "citations": [c.to_dict() for c in self.citations],
        }


def _fmt(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"
    return str(v)


def _is_num(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float))


class _Builder:
    def __init__(self, tables: dict[str, tuple[tuple[str, ...], tuple[tuple, ...]]]):
        self.tables = tables
        self.citations: list[VerifiedCitation] = []
        self._counter = 0

    def cite(self, step_id: str, row: int, col_idx: int) -> str:
        cols, rows = self.tables[step_id]
        val = rows[row][col_idx]
        text = _fmt(val)
        self._counter += 1
        self.citations.append(
            VerifiedCitation(
                id=f"c{self._counter}",
                text=text,
                step_id=step_id,
                row=row,
                col=str(cols[col_idx]),
                value=val,
            )
        )
        return text


_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![A-Za-z0-9_])")


def verify_narrative(narrative: Narrative, tables: dict[str, tuple[tuple[str, ...], tuple[tuple, ...]]]) -> bool:
    """Confirm every citation matches its cell and every numeric token in prose is cited."""
    cited_num_strs: set[str] = set()
    # Numbers embedded inside column headers (e.g. "2024 Revenue", "Q2 2024", "Top 5")
    # are schema labels rather than computed metric figures, so allow them cleanly.
    header_num_strs: set[str] = set()
    for cols, _ in tables.values():
        for col in cols:
            for tok in _NUM_TOKEN_RE.findall(str(col)):
                header_num_strs.add(tok)

    for c in narrative.citations:
        if c.step_id not in tables:
            return False
        cols, rows = tables[c.step_id]
        if c.row < 0 or c.row >= len(rows):
            return False
        if c.col not in cols:
            return False
        actual = rows[c.row][cols.index(c.col)]
        if actual != c.value:
            return False
        cited_num_strs.add(_fmt(actual))
        for tok in _NUM_TOKEN_RE.findall(c.text):
            cited_num_strs.add(tok)

    allowed_nums = cited_num_strs | header_num_strs
    all_prose = " ".join([narrative.summary, *narrative.bullets])
    for tok in _NUM_TOKEN_RE.findall(all_prose):
        if tok not in allowed_nums:
            return False
    return True


def build_narrative(
    question: str,
    columns: tuple[str, ...] | list[str],
    rows: tuple[tuple, ...] | list[list],
    steps: list[dict] | None = None,
    analysis_mode: str = "direct",
) -> Narrative | None:
    """Generate a concise executive narrative strictly bound to verified result cells."""
    tables: dict[str, tuple[tuple[str, ...], tuple[tuple, ...]]] = {}
    if columns and rows:
        tables["main"] = (tuple(str(c) for c in columns), tuple(tuple(r) for r in rows))
    for st in steps or []:
        sid = st.get("step_id")
        st_cols = tuple(str(c) for c in (st.get("columns") or ()))
        st_rows = tuple(tuple(r) for r in (st.get("rows") or ()))
        if sid and st.get("status") == "ok" and st_cols and st_rows:
            tables[sid] = (st_cols, st_rows)

    if not tables:
        return None

    b = _Builder(tables)
    bullets: list[str] = []

    if analysis_mode == "investigation" and "step_py" in tables:
        py_cols, py_rows = tables["step_py"]
        py_step_meta = next((s for s in (steps or []) if s.get("step_id") == "step_py"), {})
        py_summary = py_step_meta.get("summary") or {}

        if {"dimension", "segment", "metric_value"}.issubset(set(py_cols)):
            dim_idx = py_cols.index("dimension")
            seg_idx = py_cols.index("segment")
            val_idx = py_cols.index("metric_value")
            chg_idx = py_cols.index("change") if "change" in py_cols else None
            pct_idx = py_cols.index("pct_change") if "pct_change" in py_cols else None

            period_rows = [i for i, r in enumerate(py_rows) if str(r[dim_idx]) == "period"]
            driver_rows = [i for i, r in enumerate(py_rows) if str(r[dim_idx]) != "period"]

            if len(period_rows) >= 2:
                i_prev, i_curr = period_rows[-2], period_rows[-1]
                p_prev = b.cite("step_py", i_prev, seg_idx)
                v_prev = b.cite("step_py", i_prev, val_idx)
                p_curr = b.cite("step_py", i_curr, seg_idx)
                v_curr = b.cite("step_py", i_curr, val_idx)
                summary = f"Across periods, metric moved from {v_prev} in {p_prev} to {v_curr} in {p_curr}."
                if chg_idx is not None and py_rows[i_curr][chg_idx] is not None:
                    chg = b.cite("step_py", i_curr, chg_idx)
                    pct_part = ""
                    if pct_idx is not None and py_rows[i_curr][pct_idx] is not None:
                        pct_part = f" ({b.cite('step_py', i_curr, pct_idx)}%)"
                    bullets.append(f"Latest period change ({p_curr}): {chg}{pct_part}.")
            elif period_rows:
                i0 = period_rows[0]
                summary = f"Observed {b.cite('step_py', i0, val_idx)} in period {b.cite('step_py', i0, seg_idx)}."
            else:
                summary = "Completed multi-step statistical investigation."

            for di in driver_rows[:3]:
                seg = b.cite("step_py", di, seg_idx)
                val = b.cite("step_py", di, val_idx)
                dim_name = str(py_rows[di][dim_idx])
                if chg_idx is not None and py_rows[di][chg_idx] is not None:
                    delta = b.cite("step_py", di, chg_idx)
                    bullets.append(f"Driver {dim_name} = {seg}: current {val}, change {delta}.")
                else:
                    bullets.append(f"Segment {dim_name} = {seg}: value {val}.")

            # Surface z-score anomalies if backed by period rows
            anoms = py_summary.get("anomalies") or []
            for an in anoms[:2]:
                per = str(an.get("period", ""))
                row_idx = next((ri for ri in period_rows if str(py_rows[ri][seg_idx]) == per), None)
                if row_idx is not None:
                    bullets.append(
                        f"Anomaly flagged in period {b.cite('step_py', row_idx, seg_idx)}: {b.cite('step_py', row_idx, val_idx)}."
                    )

            nar = Narrative(summary=summary, bullets=bullets, citations=b.citations)
            if verify_narrative(nar, tables):
                return nar
            return None

        # Generic custom-column Python analysis output
        if py_rows:
            if len(py_rows) == 1:
                parts = [f"{py_cols[j]} is {b.cite('step_py', 0, j)}" for j in range(min(4, len(py_cols)))]
                summary = "Investigation result: " + "; ".join(parts) + "."
            else:
                num_idx = next((j for j in range(len(py_cols)) if any(_is_num(r[j]) for r in py_rows)), None)
                lbl_idx = next((j for j in range(len(py_cols)) if j != num_idx), 0)
                if num_idx is not None:
                    scored = [(i, py_rows[i][num_idx]) for i in range(len(py_rows)) if _is_num(py_rows[i][num_idx])]
                    hi_i, _ = max(scored, key=lambda p: p[1])
                    lo_i, _ = min(scored, key=lambda p: p[1])
                    summary = (
                        f"Top investigation finding: {py_cols[num_idx]} = {b.cite('step_py', hi_i, num_idx)} "
                        f"for {py_cols[lbl_idx]} {b.cite('step_py', hi_i, lbl_idx)}."
                    )
                    if lo_i != hi_i:
                        bullets.append(
                            f"Lowest {py_cols[num_idx]} = {b.cite('step_py', lo_i, num_idx)} "
                            f"for {py_cols[lbl_idx]} {b.cite('step_py', lo_i, lbl_idx)}."
                        )
                else:
                    summary = f"Investigation finding starts with {py_cols[0]} = {b.cite('step_py', 0, 0)}."
            nar = Narrative(summary=summary, bullets=bullets, citations=b.citations)
            return nar if verify_narrative(nar, tables) else None

    if "main" not in tables:
        return None

    mcols, mrows = tables["main"]
    if len(mrows) == 1 and len(mcols) == 1:
        val_txt = b.cite("main", 0, 0)
        summary = f"Verified result for {mcols[0]}: {val_txt}."
    elif len(mrows) == 1:
        parts = [f"{mcols[j]} is {b.cite('main', 0, j)}" for j in range(min(4, len(mcols)))]
        summary = "Verified result: " + "; ".join(parts) + "."
    else:
        num_idx = next(
            (j for j in range(len(mcols)) if any(_is_num(r[j]) for r in mrows)),
            None,
        )
        label_idx = next(
            (j for j in range(len(mcols)) if j != num_idx),
            0,
        )
        if num_idx is not None:
            scored = [(i, mrows[i][num_idx]) for i in range(len(mrows)) if _is_num(mrows[i][num_idx])]
            hi_i, _ = max(scored, key=lambda p: p[1])
            lo_i, _ = min(scored, key=lambda p: p[1])
            top_label = b.cite("main", hi_i, label_idx)
            top_val = b.cite("main", hi_i, num_idx)
            summary = f"Highest {mcols[num_idx]} is {top_val} for {mcols[label_idx]} {top_label}."
            if lo_i != hi_i:
                low_label = b.cite("main", lo_i, label_idx)
                low_val = b.cite("main", lo_i, num_idx)
                bullets.append(f"Lowest {mcols[num_idx]} is {low_val} for {mcols[label_idx]} {low_label}.")
        else:
            first_val = b.cite("main", 0, 0)
            summary = f"Query returned verified rows starting with {mcols[0]} = {first_val}."

    nar = Narrative(summary=summary, bullets=bullets, citations=b.citations)
    return nar if verify_narrative(nar, tables) else None
