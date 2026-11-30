"""CLI runner for the curated 24-case Verdict v1 evaluation benchmark.

Examples:
    .venv/bin/python scripts/eval_v1.py --mode offline
    .venv/bin/python scripts/eval_v1.py --mode live --provider ollama --attempts 4
    .venv/bin/python scripts/eval_v1.py --mode live --provider gemini --attempts 8 --write-results
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verdict.config import REPO_ROOT, results_root  # noqa: E402
from verdict.engine.prompts import get_version  # noqa: E402
from verdict.engine.serving import PRODUCTION_DECODING, qwen_prompt_version  # noqa: E402
from verdict.engine.llm import GeminiWriter, LLMError, OpenAICompatWriter  # noqa: E402
from verdict.eval.v1_suite import run_v1_suite  # noqa: E402


def _make_live_writer_factory(
    provider: str, model_override: str | None
) -> tuple[callable, dict]:
    """Return ``(writer_factory, model_meta)`` for ``--mode live``."""
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")

    if provider == "ollama":
        url = os.environ.get("VERDICT_QWEN_URL", "http://127.0.0.1:11434/v1")
        model = model_override or os.environ.get("VERDICT_QWEN_MODEL", "verdict-qwen")
        # The same prompt version and decoding the product serves the model with.
        version = qwen_prompt_version()
        writer = OpenAICompatWriter(
            url,
            model,
            system_prompt=get_version(version).system,
            max_parallel=1,
            temperature=PRODUCTION_DECODING.temperature,
            top_p=PRODUCTION_DECODING.top_p,
            max_tokens=PRODUCTION_DECODING.max_tokens,
        )
        if not writer.reachable():
            raise LLMError(f"Ollama/Qwen server is not reachable at {url}.")
        meta = {
            "model_id": "qwen",
            "label": f"{model} (local)",
            "kind": "own",
            "prompt_style": version,
            "allow_sample_values": True,
        }
        return (lambda _case: writer), meta

    if provider == "openai":
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise LLMError("OPENAI_API_KEY is not set.")
        url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        model = model_override or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        writer = OpenAICompatWriter(url, model, api_key=api_key, max_parallel=4)
        meta = {
            "model_id": "chatgpt",
            "label": f"{model} (OpenAI)",
            "kind": "outside",
            "prompt_style": "standard",
            "allow_sample_values": False,
        }
        return (lambda _case: writer), meta

    if provider == "gemini":
        writer = GeminiWriter(model=model_override or os.environ.get("GEMINI_MODEL"))
        meta = {
            "model_id": "gemini",
            "label": f"{writer.model} (Gemini)",
            "kind": "outside",
            "prompt_style": "standard",
            "allow_sample_values": False,
        }
        return (lambda _case: writer), meta

    raise ValueError(f"Unsupported provider: {provider}")


def _write_results_json(report: dict, meta: dict) -> Path:
    """Persist live benchmark outputs into ``results/results.json`` without mock data."""
    out_file = results_root() / "results.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if out_file.is_file():
        try:
            existing = json.loads(out_file.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    tp = report["metrics"]["trusted_precision"]
    overall = report["overall"]
    existing["tested_trust"] = {
        "precision": round(float(tp["rate"]), 4),
        "low": round(float(tp["low"]), 4),
        "high": round(float(tp["high"]), 4),
        "on": f"v1_suite (N={overall['n']}, {meta['model_id']})",
    }
    row = {
        "model_id": meta["model_id"],
        "label": meta["label"],
        "kind": meta["kind"],
        "benchmark": f"verdict_v1_{overall['n']}",
        "n_questions": overall["n"],
        "accuracy": round(float(overall["rate"]), 4),
        "measured_at": date.today().isoformat(),
    }
    arena = [r for r in existing.get("arena_models", []) if isinstance(r, dict) and r.get("model_id") != meta["model_id"]]
    arena.insert(0, row)
    existing["arena_models"] = arena
    out_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return out_file


def _fmt_rate(r: dict) -> str:
    return f"{r['k']}/{r['n']} ({r['rate']:.1%}, 95% CI [{r['low']:.1%}, {r['high']:.1%}])"


def print_report(report: dict) -> None:
    print(f"Verdict v1 Evaluation Suite | mode={report['mode']} | attempts={report['attempts']} | n={report['n_cases']}")
    print(f"Overall pass rate: {_fmt_rate(report['overall'])}")
    print("By category:")
    for cat, stats in report["by_category"].items():
        print(f"  {cat:<24} {_fmt_rate(stats)}")
    m = report["metrics"]
    print("Key metrics:")
    print(f"  self_repair_recovery     {_fmt_rate(m['self_repair_recovery'])}")
    print(f"  unanswerable_recall      {_fmt_rate(m['unanswerable_recall'])}")
    print(f"  false_rejection_rate     {_fmt_rate(m['false_rejection_rate'])}")
    print(f"  trusted_precision        {_fmt_rate(m['trusted_precision'])}")
    print(f"  latency_ms               p50={m['latency_p50_ms']}ms  p95={m['latency_p95_ms']}ms")
    failed = [c for c in report["cases"] if not c["passed"]]
    if failed:
        print("Failed cases:")
        for c in failed:
            print(f"  - {c['case_id']} ({c['category']}): {c['detail']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--provider", choices=("ollama", "openai", "gemini"), default="ollama")
    parser.add_argument("--model", default=None)
    parser.add_argument("--attempts", type=int, default=4)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=str(results_root() / "v1_eval_report.json"))
    parser.add_argument("--write-results", action="store_true")
    args = parser.parse_args()

    writer_factory = None
    prompt_style = "standard"
    allow_values = False
    meta = {"model_id": "offline-mock", "label": "Offline mock", "kind": "fixed"}

    if args.mode == "live":
        try:
            writer_factory, meta = _make_live_writer_factory(args.provider, args.model)
        except Exception as e:
            print(f"Live provider error: {e}", file=sys.stderr)
            return 2
        prompt_style = meta["prompt_style"]
        allow_values = bool(meta["allow_sample_values"])

    report = run_v1_suite(
        writer_factory=writer_factory,
        mode=args.mode,
        attempts=args.attempts,
        limit=args.limit,
        prompt_style=prompt_style,
        allow_sample_values=allow_values,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print_report(report)
    print(f"Wrote report to {out_path}")

    if args.write_results:
        if args.mode != "live":
            print("Warning: --write-results is ignored in --mode offline (mock scores are never written to results.json).")
        else:
            r_path = _write_results_json(report, meta)
            print(f"Updated {r_path}")

    return 0 if report["overall"]["k"] == report["overall"]["n"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
