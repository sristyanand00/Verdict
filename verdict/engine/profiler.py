"""Local read-only SQLite data profiler, cached by database file SHA-256 hash.

Profiles each table strictly read-only:
  - row counts
  - NULL percentages per column
  - min / max ranges (dates and numbers)
  - top distinct values for low-cardinality columns (<= 30 distinct values)
  - explicit and inferred foreign-key join relationships

Privacy boundary: ``format_profile_for_prompt(..., include_values=False)`` and
``profile_comments_by_table(..., include_values=False)`` omit all row values,
distinct literals, and min/max values so external cloud models never see raw data.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from verdict.verifier.safety import attach_deadline, read_only_uri

MAX_DISTINCT_VALUES = 30
MAX_CACHE_ENTRIES = 64
_DATE_COL_RE = re.compile(r"date|time|year|month|day|_at$|_on$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}(-\d{2})?")

_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, str], "DatabaseProfile"] = OrderedDict()


@dataclass(frozen=True)
class ColumnProfile:
    name: str
    col_type: str
    null_pct: float
    distinct_count: int
    min_value: str | int | float | None = None
    max_value: str | int | float | None = None
    top_values: tuple[tuple[str, int], ...] = ()
    is_pk: bool = False


@dataclass(frozen=True)
class TableProfile:
    name: str
    row_count: int
    columns: tuple[ColumnProfile, ...] = ()


@dataclass(frozen=True)
class Relationship:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    source: Literal["fk", "inferred"] = "inferred"


@dataclass(frozen=True)
class DatabaseProfile:
    db_path: str
    db_hash: str
    tables: tuple[TableProfile, ...] = ()
    relationships: tuple[Relationship, ...] = ()


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_text_like(col_type: str, min_v, max_v) -> bool:
    t = (col_type or "").upper()
    if any(k in t for k in ("CHAR", "TEXT", "CLOB", "STR", "BOOL")):
        return True
    if any(k in t for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return False
    return isinstance(min_v, str) or isinstance(max_v, str)


def _scalar_json(v):
    if v is None:
        return None
    if isinstance(v, bytes):
        return f"<{len(v)} bytes>"
    if isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def _infer_relationships(
    table_cols: dict[str, list[tuple[str, str, bool]]],
    explicit_fks: list[Relationship],
) -> list[Relationship]:
    rels = list(explicit_fks)
    seen = {(r.from_table.lower(), r.from_column.lower(), r.to_table.lower(), r.to_column.lower()) for r in rels}

    pk_by_table: dict[str, str] = {}
    for tname, cols in table_cols.items():
        pks = [c[0] for c in cols if c[2]]
        if len(pks) == 1:
            pk_by_table[tname] = pks[0]
        elif any(c[0].lower() == "id" for c in cols):
            pk_by_table[tname] = next(c[0] for c in cols if c[0].lower() == "id")

    by_lower = {t.lower(): t for t in table_cols}

    def add_rel(ft: str, fc: str, tt: str, tc: str) -> None:
        if ft == tt:
            return
        key = (ft.lower(), fc.lower(), tt.lower(), tc.lower())
        if key not in seen:
            seen.add(key)
            rels.append(Relationship(ft, fc, tt, tc, "inferred"))

    for tname, cols in table_cols.items():
        for cname, _, is_pk in cols:
            low = cname.lower()
            if low.endswith("_id"):
                stem = low[:-3]
                for cand_t in (stem, stem + "s", stem + "es"):
                    if cand_t in by_lower:
                        target_t = by_lower[cand_t]
                        target_cols = {c[0].lower(): c[0] for c in table_cols[target_t]}
                        target_col = target_cols.get(low) or target_cols.get("id") or pk_by_table.get(target_t)
                        if target_col:
                            add_rel(tname, cname, target_t, target_col)
                # Shared *_id column across tables where the other table owns it as PK
                for other_t, pk_col in pk_by_table.items():
                    if other_t != tname and pk_col.lower() == low:
                        add_rel(tname, cname, other_t, pk_col)
            elif not is_pk:
                for other_t, pk_col in pk_by_table.items():
                    if other_t != tname and pk_col.lower() != "id" and pk_col.lower() == low:
                        add_rel(tname, cname, other_t, pk_col)
    return rels


def profile_database(
    db_path: str | Path,
    use_cache: bool = True,
    timeout_s: float = 8.0,
) -> DatabaseProfile:
    """Profile every table of SQLite ``db_path`` read-only, cached by file hash."""
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")

    db_hash = file_sha256(path)
    cache_key = (str(path), db_hash)
    if use_cache:
        with _LOCK:
            cached = _CACHE.get(cache_key)
            if cached is not None:
                _CACHE.move_to_end(cache_key)
                return cached

    tables_out: list[TableProfile] = []
    table_cols: dict[str, list[tuple[str, str, bool]]] = {}
    explicit_fks: list[Relationship] = []

    with closing(sqlite3.connect(read_only_uri(path, immutable=False), uri=True)) as con:
        attach_deadline(con, timeout_s)
        table_names = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        for tname in table_names:
            qt = _quote(tname)
            try:
                row_count = int(con.execute(f"SELECT COUNT(*) FROM {qt}").fetchone()[0])
            except sqlite3.Error:
                row_count = 0

            pragma_cols = con.execute(f"PRAGMA table_info({qt})").fetchall()
            table_cols[tname] = [(c[1], c[2] or "TEXT", bool(c[5])) for c in pragma_cols]

            for fk in con.execute(f"PRAGMA foreign_key_list({qt})").fetchall():
                if fk[2] and fk[3] and fk[4]:
                    explicit_fks.append(Relationship(tname, fk[3], fk[2], fk[4], "fk"))

            col_profiles: list[ColumnProfile] = []
            for cname, ctype, is_pk in table_cols[tname]:
                qc = _quote(cname)
                null_pct = 0.0
                distinct_count = 0
                min_val = None
                max_val = None
                top_values: tuple[tuple[str, int], ...] = ()

                if row_count > 0:
                    try:
                        agg = con.execute(
                            f"SELECT SUM(CASE WHEN {qc} IS NULL THEN 1 ELSE 0 END), "
                            f"COUNT(DISTINCT {qc}), MIN({qc}), MAX({qc}) FROM {qt}"
                        ).fetchone()
                        nulls = int(agg[0] or 0)
                        null_pct = round(100.0 * nulls / row_count, 2)
                        distinct_count = int(agg[1] or 0)
                        min_val = _scalar_json(agg[2])
                        max_val = _scalar_json(agg[3])
                    except sqlite3.Error:
                        pass

                    is_text = _is_text_like(ctype, min_val, max_val)
                    looks_like_date = bool(_DATE_COL_RE.search(cname)) or (
                        isinstance(min_val, str) and bool(_ISO_DATE_RE.match(min_val))
                    )
                    if (
                        0 < distinct_count <= MAX_DISTINCT_VALUES
                        and is_text
                        and not looks_like_date
                    ):
                        try:
                            top_rows = con.execute(
                                f"SELECT CAST({qc} AS TEXT) AS v, COUNT(*) AS n "
                                f"FROM {qt} WHERE {qc} IS NOT NULL "
                                f"GROUP BY {qc} ORDER BY n DESC, v ASC LIMIT ?",
                                (MAX_DISTINCT_VALUES,),
                            ).fetchall()
                            top_values = tuple((str(r[0]), int(r[1])) for r in top_rows)
                        except sqlite3.Error:
                            top_values = ()

                col_profiles.append(
                    ColumnProfile(
                        name=cname,
                        col_type=ctype,
                        null_pct=null_pct,
                        distinct_count=distinct_count,
                        min_value=min_val,
                        max_value=max_val,
                        top_values=top_values,
                        is_pk=is_pk,
                    )
                )

            tables_out.append(TableProfile(name=tname, row_count=row_count, columns=tuple(col_profiles)))

    relationships = _infer_relationships(table_cols, explicit_fks)
    prof = DatabaseProfile(
        db_path=str(path),
        db_hash=db_hash,
        tables=tuple(tables_out),
        relationships=tuple(relationships),
    )

    if use_cache:
        with _LOCK:
            _CACHE[cache_key] = prof
            _CACHE.move_to_end(cache_key)
            while len(_CACHE) > MAX_CACHE_ENTRIES:
                _CACHE.popitem(last=False)

    return prof


def profile_comments_by_table(
    profile: DatabaseProfile,
    include_values: bool = False,
) -> dict[str, list[str]]:
    """Build compact SQL comment lines per table for prompts."""
    out: dict[str, list[str]] = {}
    rels_by_table: dict[str, list[str]] = {}
    for rel in profile.relationships:
        rels_by_table.setdefault(rel.from_table, []).append(
            f"{rel.from_column} -> {rel.to_table}.{rel.to_column}"
        )

    for t in profile.tables:
        lines = [f"-- Rows: {t.row_count}"]
        if t.name in rels_by_table:
            lines.append("-- Joins: " + ", ".join(rels_by_table[t.name]))
        if include_values:
            for c in t.columns:
                bits: list[str] = []
                if c.null_pct > 0:
                    bits.append(f"null={c.null_pct:.1f}%")
                if c.top_values:
                    vals = ", ".join(repr(v) for v, _ in c.top_values[:12])
                    bits.append(f"values=[{vals}]")
                elif c.min_value is not None and c.max_value is not None and (
                    _DATE_COL_RE.search(c.name) or isinstance(c.min_value, (int, float))
                ):
                    bits.append(f"range={c.min_value}..{c.max_value}")
                if bits:
                    lines.append(f"-- {c.name}: " + "; ".join(bits))
        out[t.name] = lines
    return out


def format_profile_for_prompt(profile: DatabaseProfile, include_values: bool = False) -> str:
    """Compact summary of database profile for SQL generation prompts."""
    lines: list[str] = []
    if profile.relationships:
        joins = ", ".join(
            f"{r.from_table}.{r.from_column} = {r.to_table}.{r.to_column}"
            for r in profile.relationships
        )
        lines.append(f"Join keys: {joins}")

    for t in profile.tables:
        col_notes: list[str] = []
        if include_values:
            for c in t.columns:
                if c.top_values:
                    vals = ", ".join(repr(v) for v, _ in c.top_values[:12])
                    col_notes.append(f"{c.name} in [{vals}]")
                elif c.min_value is not None and c.max_value is not None and _DATE_COL_RE.search(c.name):
                    col_notes.append(f"{c.name} from {c.min_value} to {c.max_value}")
        row_info = f"{t.name} ({t.row_count} rows)"
        if col_notes:
            lines.append(f"- {row_info}: " + "; ".join(col_notes))
        else:
            lines.append(f"- {row_info}")
    return "\n".join(lines)


def profile_to_dict(profile: DatabaseProfile, database_id: str | None = None) -> dict:
    """JSON-serializable view of ``DatabaseProfile`` for GET /api/databases/{id}/profile."""
    return {
        "database_id": database_id or Path(profile.db_path).stem,
        "hash": profile.db_hash,
        "tables": [
            {
                "name": t.name,
                "row_count": t.row_count,
                "columns": [
                    {
                        "name": c.name,
                        "type": c.col_type,
                        "null_pct": c.null_pct,
                        "distinct_count": c.distinct_count,
                        "min": c.min_value,
                        "max": c.max_value,
                        "top_values": [{"value": v, "count": n} for v, n in c.top_values],
                    }
                    for c in t.columns
                ],
            }
            for t in profile.tables
        ],
        "relationships": [asdict(r) for r in profile.relationships],
    }
