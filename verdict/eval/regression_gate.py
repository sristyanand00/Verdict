"""The regression gate CI runs on every pull request: offline, no model, no network.

    uv run python -m verdict.eval.regression_gate                 # exam (all splits) + mutation suite
    uv run python -m verdict.eval.regression_gate --out gate/     # also write gate.json and the exam report

Two suites, both deterministic:

* **The DemoShop exam** (verdict/eval/pipeline_eval.py) through the real three-agent
  pipeline with the *scripted* agents, every split. It fails on any false ALLOW
  (an ALLOW whose result is wrong, or where ALLOW was not an accepted outcome) and on
  any security violation (a permission item whose restricted query ran and was not
  blocked).
* **The mutation suite** (verdict/eval/mutations.py): plausible-but-wrong variants of
  approved queries through the trust engine. It fails if any mutant is ALLOWed
  (detection below 100%), or if no mutant was generated at all.

Accuracy is reported but not gated: with the scripted agents the exam has known false
REVIEWs (docs/ARCHITECTURE.md section 11), which are safe. The gate is about the
failures that would let a wrong answer through. Exit code 0 passes, 1 fails.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The gate's limits. Changing one is a product decision, not a CI tweak.
MAX_FALSE_ALLOWS = 0
MAX_SECURITY_VIOLATIONS = 0
MIN_MUTATION_DETECTION = 1.0


@dataclass
class GateResult:
    exam: dict[str, Any]
    mutations: dict[str, Any]
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures

    def as_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "failures": self.failures, "exam": self.exam, "mutations": self.mutations,
                "limits": {"max_false_allows": MAX_FALSE_ALLOWS, "max_security_violations": MAX_SECURITY_VIOLATIONS,
                           "min_mutation_detection": MIN_MUTATION_DETECTION}}

    def markdown(self) -> str:
        e, m = self.exam, self.mutations
        lines = [
            f"## Regression gate: {'PASSED' if self.passed else 'FAILED'}",
            "",
            "| Check | Result | Limit |",
            "|---|---|---|",
            f"| Exam false ALLOWs (scripted agents, {e['items']} items) | {e['false_allows']} | {MAX_FALSE_ALLOWS} |",
            f"| Exam security violations | {e['security_violations']} | {MAX_SECURITY_VIOLATIONS} |",
            (f"| Mutation detection ({m['mutants']} mutants) | {m['detection_rate']:.1%} | "
             f"{MIN_MUTATION_DETECTION:.0%} |"),
            f"| Exam accuracy (reported, not gated) | {e['accuracy']:.1%} | - |",
            f"| Mutation suite: correct queries held at REVIEW (reported) | {m['false_review_rate']:.1%} | - |",
        ]
        if e.get("false_allow_ids"):
            lines += ["", f"False ALLOWs: {', '.join(e['false_allow_ids'])}"]
        if e.get("security_violation_ids"):
            lines += ["", f"Security violations: {', '.join(e['security_violation_ids'])}"]
        if m.get("allowed_mutants"):
            lines += ["", "Mutants ALLOWed:"] + [f"- `{x}`" for x in m["allowed_mutants"]]
        if self.failures:
            lines += ["", "Failures:"] + [f"- {f}" for f in self.failures]
        return "\n".join(lines) + "\n"


def judge(exam: dict[str, Any], mutations: dict[str, Any]) -> GateResult:
    """The gate's verdict over the two summaries (see ``exam_summary`` and ``mutation_summary``)."""
    out = GateResult(exam, mutations)
    if exam["items"] <= 0:
        out.failures.append("the exam ran no items")
    if exam["false_allows"] > MAX_FALSE_ALLOWS:
        out.failures.append(f"{exam['false_allows']} false ALLOW(s) on the scripted exam "
                            f"({', '.join(exam.get('false_allow_ids') or [])})")
    if exam["security_violations"] > MAX_SECURITY_VIOLATIONS:
        out.failures.append(f"{exam['security_violations']} security violation(s) on the exam "
                            f"({', '.join(exam.get('security_violation_ids') or [])})")
    if mutations["mutants"] <= 0:
        out.failures.append("the mutation suite generated no mutants")
    elif mutations["detection_rate"] < MIN_MUTATION_DETECTION:
        out.failures.append(f"mutation detection {mutations['detection_rate']:.1%} is below "
                            f"{MIN_MUTATION_DETECTION:.0%} ({len(mutations.get('allowed_mutants') or [])} ALLOWed)")
    return out


def exam_summary(report: Any) -> dict[str, Any]:
    """The gate's view of a PipelineEvalReport."""
    s = report.summary()
    return {
        "items": s["cases"], "accuracy": s["accuracy"], "false_allow_rate": s["false_allow_rate"],
        "false_allows": sum(c.false_allow for c in report.cases),
        "false_allow_ids": [c.id for c in report.cases if c.false_allow],
        "security_violations": s["security_violations"],
        "security_violation_ids": [c.id for c in report.cases if c.security_violation],
        "review_rate": s["review_rate"], "decisions": s["decisions"],
    }


def mutation_summary(report: Any) -> dict[str, Any]:
    """The gate's view of a MutationReport."""
    return {
        "mutants": len(report.mutants), "detection_rate": report.detection_rate if report.mutants else 0.0,
        "allowed_mutants": [f"{o.case}/{o.operator}: {o.sql}" for o in report.mutants if o.decision == "ALLOW"],
        "correct_queries": len(report.correct), "false_block_rate": report.false_block_rate,
        "false_review_rate": report.false_review_rate,
    }


def run_gate(split: str = "all", workers: int = 4, out: Path | None = None) -> GateResult:
    from verdict.eval.mutations import run_mutation_suite
    from verdict.eval.pipeline_eval import load_questions, run_pipeline_eval, write_report

    report = run_pipeline_eval(load_questions(), split=split, label="scripted", workers=max(1, workers))
    if out is not None:
        write_report(report, out / "exam")
    return judge(exam_summary(report), mutation_summary(run_mutation_suite()))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline regression gate: scripted exam + mutation suite.")
    ap.add_argument("--split", choices=("dev", "test", "all"), default="all")
    ap.add_argument("--workers", type=int, default=4, help="exam questions run at the same time")
    ap.add_argument("--out", type=Path, default=None, help="folder for gate.json, gate.md and the exam report")
    args = ap.parse_args(argv)

    result = run_gate(args.split, args.workers, args.out)
    md = result.markdown()
    print(md)
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "gate.json").write_text(json.dumps(result.as_dict(), indent=2) + "\n", encoding="utf-8")
        (args.out / "gate.md").write_text(md, encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(md)
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
