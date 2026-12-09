"""Sandboxed Python execution for analytical statistics (pandas/numpy/scipy).

Security boundary:
  1. AST validator rejects disallowed imports, dunder attribute access, and
     filesystem/network/process calls before any subprocess starts.
  2. Executes inside an isolated child subprocess (``python -I``) in an empty
     temporary directory with stripped environment variables (no API keys/secrets).
  3. Builtins are restricted inside the child to a safe compute-only whitelist
     with no file open, exec, eval, or unrestricted import.
  4. Hard wall-clock timeout kills runaway scripts.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PYTHON_TIMEOUT_S = 10.0

ALLOWED_IMPORTS = frozenset({
    "math",
    "statistics",
    "json",
    "collections",
    "itertools",
    "functools",
    "datetime",
    "decimal",
    "numpy",
    "pandas",
    "scipy",
    "scipy.stats",
})

_FORBIDDEN_NAMES = frozenset({
    "open",
    "exec",
    "eval",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "dir",
    "breakpoint",
    "input",
    "exit",
    "quit",
    "memoryview",
    "type",
})

_FORBIDDEN_ATTRS = frozenset({
    "system",
    "popen",
    "spawn",
    "fork",
    "read_csv",
    "read_excel",
    "read_sql",
    "read_json",
    "read_parquet",
    "read_pickle",
    "read_table",
    "read_fwf",
    "read_html",
    "read_xml",
    "read_feather",
    "read_orc",
    "read_stata",
    "read_clipboard",
    "read_gbq",
    "read_sas",
    "read_spss",
    "to_csv",
    "to_excel",
    "to_sql",
    "to_pickle",
    "to_parquet",
    "to_json",
    "to_html",
    "to_xml",
    "to_markdown",
    "to_latex",
    "to_feather",
    "to_hdf",
    "to_stata",
    "to_string",
    "to_clipboard",
    "to_gbq",
    "to_orc",
    "loadtxt",
    "genfromtxt",
    "fromfile",
    "tofile",
    "savetxt",
    "load",
    "save",
    "savez",
    "savez_compressed",
    "memmap",
    "eval",
    "query",
    "exec",
    "compile",
    "ExcelFile",
    "ExcelWriter",
    "HDFStore",
    "DataSource",
    "io",
    "pickle",
    "compat",
    "testing",
})

_SAFE_TO_ATTRS = frozenset({
    "to_dict",
    "to_list",
    "tolist",
    "to_numpy",
    "to_frame",
    "to_numeric",
    "to_datetime",
    "to_timedelta",
    "to_period",
    "to_timestamp",
    "to_series",
    "to_records",
    "to_pydatetime",
    "to_pytimedelta",
    "to_pyint",
    "to_float",
    "to_int",
})

_BLOCKED_ATTR_PREFIXES = ("read_", "load", "save", "fromfile", "tofile", "memmap")


def _is_forbidden_attr(attr: str) -> bool:
    if attr.startswith("_") or attr in _FORBIDDEN_ATTRS:
        return True
    if attr.startswith("to_") and attr not in _SAFE_TO_ATTRS:
        return True
    return bool(any(attr.startswith(p) for p in _BLOCKED_ATTR_PREFIXES))


class SandboxSecurityError(ValueError):
    """Raised when Python code violates the sandbox AST policy."""


@dataclass(frozen=True)
class PythonSandboxResult:
    ok: bool
    columns: tuple[str, ...] = ()
    rows: tuple[tuple, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    elapsed_ms: float = 0.0


def validate_python_ast(code: str) -> None:
    """Validate ``code`` against the sandbox AST policy. Raises SandboxSecurityError."""
    if not code or not code.strip():
        raise SandboxSecurityError("Python code is empty.")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as e:
        raise SandboxSecurityError(f"Syntax error in Python analysis code: {e}") from None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if mod not in ALLOWED_IMPORTS:
                    raise SandboxSecurityError(f"Import of '{mod}' is not allowed in the analytics sandbox.")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level != 0 or mod not in ALLOWED_IMPORTS:
                raise SandboxSecurityError(f"Import from '{mod}' is not allowed in the analytics sandbox.")
        elif isinstance(node, ast.Attribute):
            if _is_forbidden_attr(node.attr):
                raise SandboxSecurityError(f"Attribute '{node.attr}' is not allowed in the analytics sandbox.")
        elif isinstance(node, ast.Name) and (node.id.startswith("__") or node.id in _FORBIDDEN_NAMES):
            raise SandboxSecurityError(f"Name '{node.id}' is not allowed in the analytics sandbox.")


_RUNNER_SCRIPT = '''
import collections
import datetime
import decimal
import functools
import itertools
import json
import math
import statistics
import sys

try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
except Exception:
    pass

with open("input.json", "r", encoding="utf-8") as _f:
    _PAYLOAD = json.load(_f)

_ALLOWED = {
    "math": math,
    "statistics": statistics,
    "json": json,
    "collections": collections,
    "itertools": itertools,
    "functools": functools,
    "datetime": datetime,
    "decimal": decimal,
}

try:
    import numpy as _np
    _ALLOWED["numpy"] = _np
except Exception:
    _np = None

try:
    import pandas as _pd
    _ALLOWED["pandas"] = _pd
except Exception:
    _pd = None

try:
    import scipy as _scipy
    import scipy.stats as _scipy_stats
    _ALLOWED["scipy"] = _scipy
    _ALLOWED["scipy.stats"] = _scipy_stats
except Exception:
    _scipy = None
    _scipy_stats = None

# Block network sockets inside the child process.
try:
    import socket as _sock
    def _blocked_socket(*a, **kw):
        raise PermissionError("Network access is disabled in the analytics sandbox.")
    _sock.socket = _blocked_socket
    _sock.create_connection = _blocked_socket
except Exception:
    pass

# Cap address space where supported by the OS (graceful no-op on macOS when unsupported).
try:
    import resource as _res_mod
    for _lim_name in ("RLIMIT_AS", "RLIMIT_DATA"):
        _lim = getattr(_res_mod, _lim_name, None)
        if _lim is not None:
            try:
                _res_mod.setrlimit(_lim, (768 * 1024 * 1024, 768 * 1024 * 1024))
            except (ValueError, OSError):
                pass
except Exception:
    pass

# Disable builtins.open and io.open after loading input.json and importing allowed libs.
def _blocked_open(*a, **kw):
    raise PermissionError("File I/O is disabled in the analytics sandbox.")

try:
    import builtins as _builtins
    _builtins.open = _blocked_open
except Exception:
    pass
try:
    import io as _io
    _io.open = _blocked_open
except Exception:
    pass

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or name not in _ALLOWED:
        raise ImportError(f"Import of {name!r} is disabled in the analytics sandbox.")
    return _ALLOWED[name]

_SAFE_BUILTINS = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "Exception": Exception,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
    "__import__": _safe_import,
}

def _sanitize(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, str)):
        return v
    if isinstance(v, float):
        return None if (math.isnan(v) or math.isinf(v)) else v
    if _np is not None:
        if isinstance(v, _np.integer):
            return int(v)
        if isinstance(v, _np.floating):
            fv = float(v)
            return None if (math.isnan(fv) or math.isinf(fv)) else fv
        if isinstance(v, _np.bool_):
            return bool(v)
        if isinstance(v, _np.ndarray):
            return [_sanitize(x) for x in v.tolist()]
    if isinstance(v, dict):
        return {str(k): _sanitize(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_sanitize(x) for x in v]
    return str(v)

_ns = {
    "__builtins__": _SAFE_BUILTINS,
    "DATASETS": _PAYLOAD.get("datasets", {}),
    "pd": _pd,
    "np": _np,
    "scipy": _scipy,
    "stats": _scipy_stats,
    "math": math,
    "statistics": statistics,
    "result": {},
}

_MAX_SANDBOX_ROWS = 5000
_MAX_SANDBOX_BYTES = 4 * 1024 * 1024

_code = _PAYLOAD["code"]
exec(compile(_code, "<verdict-sandbox>", "exec"), _ns, _ns)

_res = _ns.get("result") or {}
_cols = [str(c) for c in _res.get("columns", [])]
_raw_rows = list(_res.get("rows", []))[:_MAX_SANDBOX_ROWS]
_rows = [[_sanitize(c) for c in r] for r in _raw_rows]
_summary = _sanitize(_res.get("summary", {}))
_encoded = json.dumps({"columns": _cols, "rows": _rows, "summary": _summary})
if len(_encoded.encode("utf-8")) > _MAX_SANDBOX_BYTES:
    raise ValueError(f"Sandbox output exceeded {_MAX_SANDBOX_BYTES} byte limit.")
sys.stdout.write(_encoded)
'''


def _timeout_from_env() -> float:
    try:
        return max(1.0, float(os.environ.get("VERDICT_PYTHON_TIMEOUT_S", DEFAULT_PYTHON_TIMEOUT_S)))
    except ValueError:
        return DEFAULT_PYTHON_TIMEOUT_S


def run_python_sandbox(
    code: str,
    datasets: dict[str, dict[str, Any]],
    timeout_s: float | None = None,
) -> PythonSandboxResult:
    """Validate and execute ``code`` in an isolated subprocess with ``datasets``."""
    start = time.perf_counter()

    def ms() -> float:
        return round((time.perf_counter() - start) * 1000, 1)

    try:
        validate_python_ast(code)
    except SandboxSecurityError as e:
        return PythonSandboxResult(ok=False, error=str(e), elapsed_ms=ms())

    limit_s = _timeout_from_env() if timeout_s is None else timeout_s
    payload = {"code": code, "datasets": datasets}

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "input.json").write_text(json.dumps(payload, default=str), encoding="utf-8")
        runner = tmp_path / "runner.py"
        runner.write_text(_RUNNER_SCRIPT, encoding="utf-8")

        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONNOUSERSITE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
        }
        try:
            proc = subprocess.run(  # noqa: S603  (fixed argv: this interpreter in isolated mode, our runner file)
                [sys.executable, "-I", str(runner)],
                cwd=tmp_path,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=limit_s,
                check=False,   # a failing analysis is reported from its output, not raised
            )
        except subprocess.TimeoutExpired:
            return PythonSandboxResult(
                ok=False, error=f"Python analysis exceeded {limit_s:.1f}s timeout.", elapsed_ms=ms()
            )
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return PythonSandboxResult(
                ok=False, error=f"Sandbox launch error: {e}", elapsed_ms=ms()
            )

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = err_text[-1] if err_text else f"Exited with status {proc.returncode}"
        return PythonSandboxResult(ok=False, error=msg[:400], elapsed_ms=ms())

    if len(proc.stdout.encode("utf-8")) > 4 * 1024 * 1024:
        return PythonSandboxResult(
            ok=False, error="Sandbox output exceeded 4 MB size limit.", elapsed_ms=ms()
        )

    try:
        out = json.loads(proc.stdout)
    except (ValueError, TypeError) as e:
        return PythonSandboxResult(ok=False, error=f"Invalid sandbox output: {e}", elapsed_ms=ms())

    cols = tuple(str(c) for c in out.get("columns", []))
    rows = tuple(tuple(r) for r in out.get("rows", []))
    summary = out.get("summary") or {}
    return PythonSandboxResult(ok=True, columns=cols, rows=rows, summary=summary, elapsed_ms=ms())
