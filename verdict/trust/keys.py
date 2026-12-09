"""Unique keys of a database's tables, for the grain check (verdict/trust/grain.py).

    keys = sqlite_unique_keys(con)          # {"orders": [["order_id"]], "order_items": []}

Only what the database guarantees counts: the primary key and UNIQUE
constraints / unique indexes. A partial unique index (``WHERE ...``) or an
index on an expression does not make a column set unique for every row, so it
is left out. A table listed with no keys declares none; the grain check
treats that, like a table that is not listed, as unknown.

PostgreSQL keys come from ``information_schema`` in the connector's profile
(verdict/connectors/postgres.py, ``POSTGRES_KEYS_SQL``). Warehouses
(Snowflake, Databricks, BigQuery) do not enforce declared keys and are not
collected: their keys stay unknown, and the grain check is skipped there.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence

#: (table, constraint, column, position) of every PRIMARY KEY / UNIQUE constraint
#: on a base table of the public schema
POSTGRES_KEYS_SQL = (
    "SELECT tc.table_name, tc.constraint_name, kcu.column_name, kcu.ordinal_position "
    "FROM information_schema.table_constraints tc "
    "JOIN information_schema.key_column_usage kcu "
    "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
    "  AND tc.table_name = kcu.table_name "
    "JOIN information_schema.tables t "
    "  ON t.table_schema = tc.table_schema AND t.table_name = tc.table_name "
    "WHERE tc.constraint_type IN ('PRIMARY KEY', 'UNIQUE') AND tc.table_schema = 'public' "
    "  AND t.table_type = 'BASE TABLE' "
    "ORDER BY tc.table_name, tc.constraint_name, kcu.ordinal_position"
)
#: base tables of the public schema (listed with no keys when they have none)
POSTGRES_BASE_TABLES_SQL = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def sqlite_unique_keys(con: sqlite3.Connection, tables: Iterable[str] | None = None) -> dict[str, list[list[str]]]:
    """Primary keys and full unique indexes of SQLite tables (every table when
    ``tables`` is None). A rowid alias (INTEGER PRIMARY KEY) is the primary key."""
    if tables is None:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()]
    out: dict[str, list[list[str]]] = {}
    for table in tables:
        q = _quote(table)
        info = con.execute(f"PRAGMA table_info({q})").fetchall()
        keys: list[list[str]] = []
        pk = [row[1] for row in sorted((r for r in info if r[5]), key=lambda r: r[5])]
        if pk:
            keys.append(pk)
        for idx in con.execute(f"PRAGMA index_list({q})").fetchall():
            # (seq, name, unique, origin, partial)
            unique, partial = idx[2], idx[4] if len(idx) > 4 else 0
            if not unique or partial:
                continue
            cols = [r[2] for r in con.execute(f"PRAGMA index_info({_quote(idx[1])})").fetchall()]
            if cols and all(c is not None for c in cols) and cols not in keys:   # None: an expression
                keys.append(cols)
        out[table] = keys
    return out


def postgres_unique_keys(key_rows: Iterable[Sequence], base_rows: Iterable[Sequence]) -> dict[str, list[list[str]]]:
    """Keys from the rows of POSTGRES_KEYS_SQL and POSTGRES_BASE_TABLES_SQL; every
    base table is listed. Rows of an unexpected shape make every key unknown ({})."""
    key_rows, base_rows = list(key_rows), list(base_rows)
    if any(len(r) != 4 for r in key_rows) or any(len(r) != 1 for r in base_rows):
        return {}
    by_constraint: dict[tuple[str, str], list[str]] = {}
    for table, constraint, column, _pos in key_rows:
        by_constraint.setdefault((str(table), str(constraint)), []).append(str(column))
    out: dict[str, list[list[str]]] = {str(r[0]): [] for r in base_rows}
    for (table, _c), cols in by_constraint.items():
        if cols not in out.setdefault(table, []):
            out[table].append(cols)
    return out


def keys_of_tables(tables: Iterable[Mapping]) -> dict[str, list[list[str]]] | None:
    """``unique_keys`` of each table dict (``database_tables``, a profile's
    tables) that carries them; None when none does (keys not collected)."""
    out = {t["name"]: [list(k) for k in t["unique_keys"]] for t in tables if t.get("unique_keys") is not None}
    return out or None
