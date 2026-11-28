"""Scheduled query monitoring and statistical shift / anomaly detection."""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

CADENCES_SECONDS: dict[str, int | None] = {
    "manual": None,
    "hourly": 3600,
    "daily": 86400,
    "weekly": 7 * 86400,
}

MAX_HISTORY_POINTS = 30


def compute_next_run(cadence: str, from_dt: datetime | None = None) -> str | None:
    """Return the ISO UTC timestamp for the next scheduled check, or None for manual."""
    if cadence not in CADENCES_SECONDS:
        raise ValueError(f"Unsupported cadence: {cadence}")
    secs = CADENCES_SECONDS[cadence]
    if secs is None:
        return None
    base = from_dt or datetime.now(timezone.utc)
    return (base + timedelta(seconds=secs)).isoformat(timespec="seconds")


def extract_scalar_number(rows: list | tuple, columns: list | tuple) -> float | None:
    """Return float when result is a single scalar numeric cell, else None."""
    if len(rows) != 1 or len(columns) != 1:
        return None
    v = rows[0][0]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def parse_numeric_text(text: str | None) -> float | None:
    """Parse formatted scalar strings like '150,000' or '82.50' into float."""
    if not text:
        return None
    cleaned = text.replace(",", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def evaluate_anomaly(
    history: list[dict[str, Any]],
    new_value: str | None,
    new_num: float | None,
    old_level: str,
    new_level: str,
    changed: bool,
) -> tuple[bool, str | None, float | None, float | None]:
    """Compare a new run against prior history and flag significant shifts."""
    prior_nums = [
        float(h["numeric_value"])
        for h in history
        if h.get("numeric_value") is not None
    ]
    mean = statistics.fmean(prior_nums) if prior_nums else None
    std = statistics.pstdev(prior_nums) if len(prior_nums) >= 2 else None

    if old_level == "trusted" and new_level != "trusted":
        return True, f"Verdict level dropped from {old_level} to {new_level}.", mean, std

    if new_num is not None and mean is not None:
        denom = abs(mean) if abs(mean) > 1e-9 else 1.0
        rel_pct = (new_num - mean) / denom * 100.0
        if len(prior_nums) >= 3 and std is not None and std > 1e-9:
            z = (new_num - mean) / std
            if abs(z) >= 2.5 or abs(rel_pct) >= 25.0:
                sign = "+" if rel_pct >= 0 else ""
                return (
                    True,
                    f"Shifted {sign}{rel_pct:.1f}% vs baseline {mean:,.2f} (z = {z:.2f}).",
                    round(mean, 4),
                    round(std, 4),
                )
        elif abs(rel_pct) >= 25.0:
            sign = "+" if rel_pct >= 0 else ""
            return (
                True,
                f"Shifted {sign}{rel_pct:.1f}% vs baseline {mean:,.2f}.",
                round(mean, 4),
                round(std, 4) if std is not None else None,
            )
    elif changed and history:
        return True, f"Value changed to {new_value or 'empty'}.", mean, std

    return False, None, round(mean, 4) if mean is not None else None, round(std, 4) if std is not None else None
