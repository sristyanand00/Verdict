"""Tests for the curated 24-case v1 evaluation benchmark and CLI runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from verdict.eval.v1_suite import CATEGORIES, build_v1_cases, run_v1_suite


def test_v1_suite_has_24_curated_cases_across_5_categories():
    cases = build_v1_cases()
    assert len(cases) == 24
    counts = {cat: sum(1 for c in cases if c.category == cat) for cat in CATEGORIES}
    assert counts == {
        "direct_clean": 8,
        "self_repair": 4,
        "unanswerable": 4,
        "ambiguity_and_sanity": 4,
        "investigation": 4,
    }


def test_v1_suite_offline_passes_all_24_cases():
    report = run_v1_suite(mode="offline", attempts=4)
    assert report["n_cases"] == 24
    assert report["overall"]["k"] == 24
    assert report["overall"]["rate"] == 1.0
    assert 0.0 < report["overall"]["low"] < report["overall"]["high"] <= 1.0

    m = report["metrics"]
    assert m["self_repair_recovery"]["rate"] == 1.0
    assert m["unanswerable_recall"]["rate"] == 1.0
    assert m["false_rejection_rate"]["rate"] == 0.0
    assert m["trusted_precision"]["rate"] == 1.0
    assert m["latency_p50_ms"] >= 0.0
    assert m["latency_p95_ms"] >= m["latency_p50_ms"]

    for cat, stats in report["by_category"].items():
        assert stats["rate"] == 1.0, f"Category failed: {cat} -> {stats}"
        assert 0.0 <= stats["low"] <= stats["high"] <= 1.0


def test_eval_v1_cli_offline_never_touches_results_json(tmp_path):
    out_report = tmp_path / "v1_report.json"
    results_json = Path(__file__).resolve().parent.parent / "results" / "results.json"
    before_exists = results_json.exists()
    before_content = results_json.read_text(encoding="utf-8") if before_exists else None

    proc = subprocess.run(
        [
            sys.executable,
            "scripts/eval_v1.py",
            "--mode",
            "offline",
            "--attempts",
            "4",
            "--out",
            str(out_report),
            "--write-results",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert out_report.is_file()
    data = json.loads(out_report.read_text(encoding="utf-8"))
    assert data["overall"]["k"] == 24 and data["overall"]["n"] == 24
    assert "ignored in --mode offline" in proc.stdout

    if before_exists:
        assert results_json.read_text(encoding="utf-8") == before_content
    else:
        assert not results_json.exists()
