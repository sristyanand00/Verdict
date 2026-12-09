"""Turn an uploaded file into a SQLite database the verifier can query.

Accepted inputs:
  * CSV               -> one table, named after the file
  * Excel (.xlsx)     -> one table per non-empty sheet, named after the sheet
  * Parquet (.parquet)-> one table, named after the file
  * SQLite            -> copied as-is

Every upload becomes a new file in the uploads folder, so the original is never
touched and the verifier can open the copy read-only.

Limits. A 50 MB file can still expand to gigabytes: Excel and Parquet are
compressed, and a CSV can hold millions of rows. So the size is checked before
parsing where the format allows it (the unpacked size of an .xlsx, the row
count of a Parquet file), and rows, columns and tables are checked again after
parsing. ``ingest_isolated`` runs all of it in a separate process with a time
limit and, on Linux, a memory limit, so a bad file cannot take the server down.

Column names are cleaned because the AI writes SQL against them. A header like
"Order Date" forces the model to quote the name correctly every time, and a
column called "order" collides with the SQL keyword. Clean names remove both
failure modes. The mapping back to the original headers is returned so the UI
and the receipt can show users the names they recognise.
"""

from __future__ import annotations

import multiprocessing
import os
import re
import shutil
import sqlite3
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from verdict.config import uploads_root
from verdict.verifier.safety import attach_deadline, read_only_uri

#: Largest upload accepted. Big enough for a real business spreadsheet, small
#: enough that the free-tier backend does not run out of memory.
MAX_BYTES = 50 * 1024 * 1024

#: Limits on what a file may expand to. Generous for a business spreadsheet.
MAX_TABLE_ROWS = 1_000_000
MAX_COLUMNS = 500
MAX_TABLES = 50
MAX_CELLS = 20_000_000
#: Unpacked size of an .xlsx (a zip of XML files): a guard against zip bombs.
MAX_UNPACKED_BYTES = 300 * 1024 * 1024

#: ingest_isolated: seconds before the parsing process is killed, and its
#: address-space limit in MB (Linux only; VERDICT_INGEST_MEMORY_MB, 0 = none).
INGEST_TIMEOUT_S = 120.0
DEFAULT_INGEST_MEMORY_MB = 2048

CSV_EXTS = {".csv"}
EXCEL_EXTS = {".xlsx", ".xlsm"}
SQLITE_EXTS = {".sqlite", ".sqlite3", ".db"}
PARQUET_EXTS = {".parquet"}

#: Encodings tried in order. utf-8-sig drops the BOM Excel adds when it saves
#: CSV; cp1252 covers files saved by older Windows tools.
CSV_ENCODINGS = ("utf-8-sig", "cp1252")

#: Words that would have to be quoted if used as a name. A name in this set
#: gets a trailing underscore. Not exhaustive: these are the ones that occur
#: as spreadsheet headers in practice.
SQL_KEYWORDS = {
    "all", "and", "as", "asc", "between", "by", "case", "check", "column",
    "create", "default", "delete", "desc", "distinct", "drop", "else", "end",
    "exists", "from", "group", "having", "in", "index", "insert", "into",
    "is", "join", "key", "like", "limit", "not", "null", "offset", "on", "or",
    "order", "primary", "references", "select", "set", "table", "then",
    "to", "union", "update", "values", "when", "where",
}

_SQLITE_MAGIC = b"SQLite format 3\x00"


class IngestError(ValueError):
    """The upload cannot be turned into a database. The message is shown to the user."""


@dataclass(frozen=True)
class IngestResult:
    """What was built from one upload."""

    db_path: Path
    #: table name -> number of rows
    tables: dict[str, int]
    #: table name -> {clean column name: original header}
    columns: dict[str, dict[str, str]] = field(default_factory=dict)


def clean_name(raw: object, fallback: str) -> str:
    """Make a safe, lowercase SQL identifier from a header or sheet name.

    "Order Date" -> "order_date", "2024 Sales" -> "col_2024_sales",
    "order" -> "order_", "" -> fallback.
    """
    name = re.sub(r"[^0-9a-zA-Z]+", "_", str(raw)).strip("_").lower()
    if not name or name.startswith("unnamed"):
        # pandas names blank headers "Unnamed: 3".
        name = fallback
    if name[0].isdigit():
        name = "col_" + name
    if name in SQL_KEYWORDS:
        name += "_"
    return name


def _dedupe(names: list[str]) -> list[str]:
    """Make names unique: amount, amount -> amount, amount_2."""
    seen: dict[str, int] = {}
    out = []
    for n in names:
        if n in seen:
            seen[n] += 1
            candidate = f"{n}_{seen[n]}"
            while candidate in seen:
                seen[n] += 1
                candidate = f"{n}_{seen[n]}"
            n = candidate  # noqa: PLW2901  (the de-duplicated name replaces the original)
        seen[n] = 1
        out.append(n)
    return out


def _read_csv(path: Path) -> pd.DataFrame:
    for enc in CSV_ENCODINGS:
        try:
            df = pd.read_csv(path, encoding=enc, nrows=MAX_TABLE_ROWS + 1)
            _check_shape(path.stem, df)
            return df
        except UnicodeDecodeError:
            continue
        except pd.errors.EmptyDataError:
            raise IngestError(f"{path.name} is empty.") from None
        except pd.errors.ParserError as e:
            raise IngestError(f"{path.name} is not a valid CSV file: {e}") from None
    raise IngestError(f"Could not read {path.name}: unknown text encoding.")


def _check_shape(table: str, df: pd.DataFrame) -> None:
    """Refuse a table with more rows, columns or cells than the limits."""
    rows, cols = df.shape
    if rows > MAX_TABLE_ROWS:
        raise IngestError(f"'{table}' has more than {MAX_TABLE_ROWS:,} rows.")
    if cols > MAX_COLUMNS:
        raise IngestError(f"'{table}' has {cols:,} columns; the limit is {MAX_COLUMNS}.")
    if rows * cols > MAX_CELLS:
        raise IngestError(f"'{table}' has more than {MAX_CELLS:,} cells.")


def _check_xlsx_unpacked(path: Path) -> None:
    """An .xlsx is a zip. Refuse it if its parts unpack to more than the limit."""
    try:
        with zipfile.ZipFile(path) as z:
            unpacked = sum(i.file_size for i in z.infolist())
    except zipfile.BadZipFile:
        raise IngestError(f"Could not read {path.name} as an Excel file.") from None
    if unpacked > MAX_UNPACKED_BYTES:
        raise IngestError(
            f"{path.name} unpacks to more than {MAX_UNPACKED_BYTES // (1024 * 1024)} MB."
        )


def _read_excel(path: Path) -> dict[str, pd.DataFrame]:
    _check_xlsx_unpacked(path)
    try:
        frames = pd.read_excel(path, sheet_name=None)
    except Exception as e:  # noqa: BLE001  (pandas/openpyxl raise many types on untrusted files)
        raise IngestError(f"Could not read {path.name} as an Excel file: {e}") from None
    if len(frames) > MAX_TABLES:
        raise IngestError(f"{path.name} has more than {MAX_TABLES} sheets.")
    return frames


def _check_parquet_metadata(path: Path) -> None:
    """Rows and columns from the Parquet footer, before any data is read.

    Needs pyarrow. Without it the shape is checked after reading.
    """
    try:
        import pyarrow.parquet as pq
    except ImportError:
        return
    try:
        meta = pq.ParquetFile(path).metadata
    except Exception as e:  # noqa: BLE001  (pyarrow raises many types on untrusted files)
        raise IngestError(f"Could not read {path.name} as a Parquet file: {e}") from None
    if meta.num_rows > MAX_TABLE_ROWS:
        raise IngestError(f"{path.name} has more than {MAX_TABLE_ROWS:,} rows.")
    if meta.num_columns > MAX_COLUMNS:
        raise IngestError(f"{path.name} has {meta.num_columns:,} columns; the limit is {MAX_COLUMNS}.")


def _read_parquet(path: Path) -> pd.DataFrame:
    _check_parquet_metadata(path)
    try:
        return pd.read_parquet(path)
    except ImportError:
        try:
            import duckdb

            escaped = str(path.resolve()).replace("'", "''")
            con = duckdb.connect(database=":memory:")
            try:
                return con.execute(f"SELECT * FROM read_parquet('{escaped}')").df()
            finally:
                con.close()
        except Exception as e:  # noqa: BLE001  (duckdb raises many types on untrusted files)
            raise IngestError(
                f"Could not read {path.name} as a Parquet file (install pyarrow or duckdb): {e}"
            ) from None
    except Exception as e:  # noqa: BLE001  (pyarrow raises many types on untrusted files)
        raise IngestError(f"Could not read {path.name} as a Parquet file: {e}") from None


def _write_tables(frames: dict[str, pd.DataFrame], db_path: Path) -> IngestResult:
    """Clean the names and write each non-empty frame as a table."""
    frames = {k: v for k, v in frames.items() if not v.dropna(how="all").empty}
    if not frames:
        raise IngestError("The file has no data rows.")
    for name, df in frames.items():
        _check_shape(str(name), df)

    table_names = _dedupe([clean_name(k, f"table_{i + 1}") for i, k in enumerate(frames)])
    tables: dict[str, int] = {}
    columns: dict[str, dict[str, str]] = {}

    con = sqlite3.connect(db_path)
    try:
        for table, df in zip(table_names, frames.values(), strict=False):
            df = df.dropna(how="all")  # noqa: PLW2901  (the cleaned frame replaces the raw one)
            originals = [str(c) for c in df.columns]
            clean = _dedupe([clean_name(c, f"column_{i + 1}") for i, c in enumerate(originals)])
            df.columns = clean
            df.to_sql(table, con, index=False)
            tables[table] = len(df)
            columns[table] = dict(zip(clean, originals, strict=False))
        con.commit()
    finally:
        con.close()
    return IngestResult(db_path=db_path, tables=tables, columns=columns)


def _copy_sqlite(src: Path, db_path: Path) -> IngestResult:
    with open(src, "rb") as f:
        if f.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
            raise IngestError(f"{src.name} is not a SQLite database.")
    shutil.copyfile(src, db_path)

    con = sqlite3.connect(read_only_uri(db_path, immutable=False), uri=True)
    # The file is untrusted: stop any statement on it after a few seconds.
    attach_deadline(con, 10.0)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )]
        if len(names) > MAX_TABLES:
            raise IngestError(f"{src.name} has more than {MAX_TABLES} tables.")
        tables: dict[str, int] = {}
        columns: dict[str, dict[str, str]] = {}
        for n in names:
            quoted = '"' + n.replace('"', '""') + '"'
            tables[n] = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            columns[n] = {row[1]: row[1] for row in con.execute(f"PRAGMA table_info({quoted})")}
            if len(columns[n]) > MAX_COLUMNS:
                raise IngestError(f"Table '{n}' has more than {MAX_COLUMNS} columns.")
    except IngestError:
        con.close()
        db_path.unlink(missing_ok=True)
        raise
    except sqlite3.Error as e:
        con.close()
        db_path.unlink(missing_ok=True)
        raise IngestError(f"{src.name} could not be read as a SQLite database: {e}") from None
    finally:
        con.close()
    if not tables:
        db_path.unlink(missing_ok=True)
        raise IngestError(f"{src.name} has no tables.")
    return IngestResult(db_path=db_path, tables=tables, columns=columns)


def ingest(src: str | Path, out_dir: str | Path | None = None, db_name: str | None = None) -> IngestResult:
    """Build a new SQLite database from ``src`` and return what was created.

    The database is written to ``out_dir`` (default: the uploads folder) under a
    random name (or ``db_name``), so two uploads of the same file never collide.
    Raises IngestError with a user-facing message if the file cannot be used.
    This runs in the calling process; the API uses ``ingest_isolated``.
    """
    src = Path(src)
    if not src.is_file():
        raise IngestError(f"File not found: {src.name}")
    if src.stat().st_size > MAX_BYTES:
        raise IngestError(f"{src.name} is larger than {MAX_BYTES // (1024 * 1024)} MB.")

    out = Path(out_dir) if out_dir else uploads_root()
    out.mkdir(parents=True, exist_ok=True)
    db_path = out / (db_name or f"{uuid.uuid4().hex[:12]}.sqlite")

    ext = src.suffix.lower()
    try:
        if ext in CSV_EXTS:
            return _write_tables({src.stem: _read_csv(src)}, db_path)
        if ext in EXCEL_EXTS:
            return _write_tables(_read_excel(src), db_path)
        if ext in PARQUET_EXTS:
            return _write_tables({src.stem: _read_parquet(src)}, db_path)
        if ext in SQLITE_EXTS:
            return _copy_sqlite(src, db_path)
    except IngestError:
        db_path.unlink(missing_ok=True)
        raise
    if ext == ".xls":
        raise IngestError("Old .xls files are not supported. Save the file as .xlsx and upload again.")
    raise IngestError(f"Unsupported file type '{ext}'. Upload a CSV, Excel (.xlsx), Parquet or SQLite file.")


# -- parsing in a separate process ---------------------------------------------

def _ingest_memory_mb() -> int:
    try:
        return int(os.environ.get("VERDICT_INGEST_MEMORY_MB", DEFAULT_INGEST_MEMORY_MB))
    except ValueError:
        return DEFAULT_INGEST_MEMORY_MB


def _ingest_child(src: str, out_dir: str, db_name: str, memory_mb: int, conn) -> None:
    """Runs in the child process: limit memory (Linux), ingest, send the outcome back."""
    if memory_mb > 0:
        try:
            import resource

            limit = memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ImportError, ValueError, OSError):
            pass  # Windows has no rlimit; the time limit still applies
    try:
        conn.send(("ok", ingest(src, out_dir, db_name=db_name)))
    except IngestError as e:
        conn.send(("error", str(e)))
    except MemoryError:
        conn.send(("error", "The file needs more memory to read than this server allows."))
    except Exception as e:  # noqa: BLE001  (top of the ingest process: pandas and the readers raise many kinds)
        conn.send(("error", f"Could not read the file ({type(e).__name__})."))
    finally:
        conn.close()


def ingest_isolated(
    src: str | Path, out_dir: str | Path | None = None, timeout_s: float = INGEST_TIMEOUT_S,
) -> IngestResult:
    """``ingest`` in a separate process that is killed after ``timeout_s``.

    Parsing a hostile file (zip bomb, huge sheet) then costs that process, not
    the API. On Linux the process also gets an address-space limit
    (VERDICT_INGEST_MEMORY_MB, default 2048). Raises IngestError on any failure.
    """
    out = Path(out_dir) if out_dir else uploads_root()
    out.mkdir(parents=True, exist_ok=True)
    db_name = f"{uuid.uuid4().hex[:12]}.sqlite"
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_ingest_child, args=(str(src), str(out), db_name, _ingest_memory_mb(), child), daemon=True,
    )
    proc.start()
    child.close()
    try:
        if not parent.poll(timeout_s):
            raise IngestError(f"Reading the file took longer than {int(timeout_s)} s.")
        try:
            kind, value = parent.recv()
        except EOFError:
            raise IngestError("The file could not be read: the reader stopped (too large?).") from None
    except IngestError:
        (out / db_name).unlink(missing_ok=True)
        raise
    finally:
        parent.close()
        if proc.is_alive():
            proc.kill()
        proc.join(5)
    if kind != "ok":
        (out / db_name).unlink(missing_ok=True)
        raise IngestError(value)
    return value
