#!/usr/bin/env python
"""The trust run: measure whether Trusted / Review / Reject predicts correctness.

One command does everything (resumable; run it again after a stop):

    python scripts/trust_run.py all

The question set is drawn once ("make-split", already done and committed in
results/trust_eval/) and only read afterwards. Step by step:

    python scripts/trust_run.py run      # 8 candidates for each of the 300 questions (calibration half first)
    python scripts/trust_run.py fit      # choose thresholds on the 150 calibration questions, freeze them
    python scripts/trust_run.py test     # score the frozen thresholds on the 150 held-out questions
    python scripts/trust_run.py apply    # optional: copy the frozen thresholds into verdict/engine/thresholds.json

The model is whatever the API serves: the "qwen" entry of verdict.api.state
(VERDICT_QWEN_URL, VERDICT_QWEN_MODEL, VERDICT_QWEN_PROMPT_VERSION, ...). Start
Ollama (or vLLM) with that model first. Everything lands in results/trust_eval/;
docs/TRUST-RUN.md explains the files and the rules.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verdict.config import REPO_ROOT, dev_json  # noqa: E402
from verdict.data.loaders import load_bird_dev  # noqa: E402
from verdict.engine.llm import LLMError  # noqa: E402
from verdict.engine.serving import PRODUCTION_CHECKPOINT, Decoding, run_metadata  # noqa: E402
from verdict.engine.trust import THRESHOLDS_FILE, load_thresholds  # noqa: E402
from verdict.eval import trust_run as tr  # noqa: E402
from verdict.verifier.compare import SCORER_VERSION  # noqa: E402

#: The frozen question set: made once by "make-split", committed, then only read.
SPLIT_DIR = REPO_ROOT / "results" / "trust_eval"
QUESTIONS_FILE = SPLIT_DIR / "questions.json"
CALIB_FILE = SPLIT_DIR / "calibration_questions.json"
TEST_FILE = SPLIT_DIR / "test_questions.json"
#: Questions already used for a decision, so they cannot be the held-out set:
#: the first 300-question sample (213 of them chose the production prompt in the A/B).
USED_BEFORE = (REPO_ROOT / "results" / "trust_run" / "questions.json",)
SAMPLE_SIZE = 300
#: Where a run writes; one folder per configuration.
OUT = SPLIT_DIR / "run"

#: Manifest fields that must not change between a stop and a resume.
IDENTITY_KEYS = (
    "model_name", "model_digest", "checkpoint", "prompt_version", "prompt_fingerprint",
    "temperature", "top_p", "max_tokens", "n", "use_evidence", "auto_repair", "scorer_version",
    "dev_json_sha256", "questions_sha256", "calibration_sha256", "test_sha256",
)


def jdump(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def jload(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


# -- set-up -----------------------------------------------------------------------------

def served_model(model_id: str):
    """The model entry and writer the API would use for ``model_id``."""
    from verdict.api.state import load_models, make_writer

    models = load_models()
    entry = next((m for m in models if m.id == model_id), None)
    if entry is None:
        raise SystemExit(f"no model {model_id!r} in the server's model list: {[m.id for m in models]}")
    return entry, make_writer(entry)


def ollama_info(base_url: str, model: str) -> dict:
    """Digest, quantization and Modelfile parameters from Ollama, or {} for another server."""
    root = base_url.rstrip("/")
    root = root[:-3] if root.endswith("/v1") else root
    info: dict = {}
    try:
        with urllib.request.urlopen(f"{root}/api/tags", timeout=5) as r:
            tags = json.loads(r.read())
        name = model if ":" in model else f"{model}:latest"
        hit = next((m for m in tags.get("models", []) if m.get("name") in (model, name)), None)
        if hit:
            info["digest"] = hit.get("digest")
            info["size_bytes"] = hit.get("size")
            info["modified_at"] = hit.get("modified_at")
        req = urllib.request.Request(f"{root}/api/show", data=json.dumps({"model": model}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            show = json.loads(r.read())
        info["details"] = show.get("details")
        info["modelfile_parameters"] = show.get("parameters")
    except Exception as e:  # not Ollama, or not running: recorded, the run stops later if unreachable
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def question_split() -> tuple[list[int], list[int]]:
    """The frozen split, read from the committed files."""
    if not (QUESTIONS_FILE.exists() and CALIB_FILE.exists() and TEST_FILE.exists()):
        raise SystemExit(f"no frozen question set in {SPLIT_DIR}; run 'python scripts/trust_run.py make-split' once")
    ids = jload(QUESTIONS_FILE)["question_ids"]
    calib, test = jload(CALIB_FILE)["question_ids"], jload(TEST_FILE)["question_ids"]
    if sorted(calib + test) != sorted(ids) or set(calib) & set(test):
        raise SystemExit(f"{CALIB_FILE.name} + {TEST_FILE.name} do not split {QUESTIONS_FILE.name}; refusing to continue")
    return calib, test


def step_make_split(args) -> int:
    """Draw the question set once: fresh questions, then a 150/150 split. Never overwrites."""
    if QUESTIONS_FILE.exists() or CALIB_FILE.exists() or TEST_FILE.exists():
        raise SystemExit(f"{SPLIT_DIR} already holds a frozen question set; it is never redrawn")
    tasks = load_bird_dev()
    used: set[int] = set()
    for f in USED_BEFORE:
        used |= set(jload(f)["question_ids"])
    ids = tr.fresh_sample(tasks, used, SAMPLE_SIZE, seed=args.seed)
    by_id = {t.question_id: t for t in tasks}
    calib, test = tr.stratified_split([by_id[q] for q in ids], seed=args.seed)
    made = datetime.now(timezone.utc).isoformat(timespec="seconds")
    jdump(QUESTIONS_FILE, {
        "what": "BIRD dev questions for the trust run, never used for any earlier decision",
        "method": f"verdict.eval.trust_run.fresh_sample: proportional by (db_id, difficulty), "
                  f"random.Random({args.seed}), from the dev questions not in the files below",
        "excluded": {str(f.relative_to(REPO_ROOT)): tr.file_sha256(f) for f in USED_BEFORE},
        "excluded_count": len(used),
        "dev_json_sha256": tr.file_sha256(dev_json()),
        "made": made, "n": len(ids), "question_ids": ids,
    })
    common = {"source": str(QUESTIONS_FILE.relative_to(REPO_ROOT)), "source_sha256": tr.file_sha256(QUESTIONS_FILE),
              "method": "stratified by (db_id, difficulty), random.Random(seed), dealt alternately "
                        "(verdict.eval.trust_run.stratified_split)", "seed": args.seed, "made": made}
    jdump(CALIB_FILE, {"half": "calibration", "use": "threshold selection only", **common,
                       "n": len(calib), "question_ids": calib})
    jdump(TEST_FILE, {"half": "test", "use": "held out: scored once with frozen thresholds", **common,
                      "n": len(test), "question_ids": test})
    print(f"{len(ids)} fresh questions ({len(used)} excluded) -> {len(calib)} calibration, {len(test)} test")
    return 0


def build_manifest(entry, writer, args) -> dict:
    info = ollama_info(entry.base_url, entry.model) if entry.kind == "openai" else {}
    decoding = Decoding(temperature=getattr(writer, "temperature", None),
                        top_p=getattr(writer, "top_p", None),
                        max_tokens=getattr(writer, "max_tokens", None))
    meta = run_metadata(
        model_name=entry.model, checkpoint=args.checkpoint, prompt_version=entry.prompt_style,
        decoding=decoding, dataset="BIRD dev", scorer_version=SCORER_VERSION,
    )
    return {
        **meta,
        "model_entry": {k: v for k, v in asdict(entry).items() if k not in ("replies",)},
        "model_digest": info.get("digest"),
        "ollama": info,
        "top_p_note": "None means the request leaves top_p out and the server's default applies",
        "decoding": asdict(decoding),
        "n": args.n,
        "use_evidence": not args.no_evidence,
        "auto_repair": False,
        "knowledge": "none (empty store)",
        "second_model": "off",
        "mode": "auto (direct 8-attempt flow)",
        "query_timeout_s": "product default (verdict.engine.group.QUERY_TIMEOUT_S)",
        "gold_timeout_s": tr.GOLD_TIMEOUT_S,
        "dev_json": str(dev_json()),
        "dev_json_sha256": tr.file_sha256(dev_json()),
        "questions_file": str(QUESTIONS_FILE.relative_to(REPO_ROOT)),
        "questions_sha256": tr.file_sha256(QUESTIONS_FILE),
        "calibration_sha256": tr.file_sha256(CALIB_FILE),
        "test_sha256": tr.file_sha256(TEST_FILE),
        "split_seed": jload(CALIB_FILE).get("seed"),
        "model_file_sha256": args.model_file_sha256,
        "machine": args.machine,
        "live_thresholds": load_thresholds(),
        "live_thresholds_file_sha256": tr.file_sha256(THRESHOLDS_FILE),
    }


def check_identity(new: dict) -> None:
    path = OUT / "manifest.json"
    if not path.exists():
        jdump(path, new)
        return
    old = jload(path)
    diff = {k: (old.get(k), new.get(k)) for k in IDENTITY_KEYS if old.get(k) != new.get(k)}
    if diff:
        lines = "\n".join(f"  {k}: saved {a!r}, now {b!r}" for k, (a, b) in diff.items())
        raise SystemExit(
            "This folder holds a run made with a different configuration:\n" + lines +
            f"\nMove {OUT} away to start a new run, or restore the old configuration to resume."
        )


# -- steps ------------------------------------------------------------------------------

def step_run(args) -> int:
    tasks = {t.question_id: t for t in load_bird_dev()}
    calib, test = question_split()
    entry, writer = served_model(args.model_id)
    manifest = build_manifest(entry, writer, args)
    if entry.kind == "openai" and not writer.reachable():
        raise SystemExit(f"model server not reachable at {entry.base_url}; start it first")
    check_identity(manifest)

    qfile, cfile = OUT / "questions.jsonl", OUT / "candidates.jsonl"
    done = {r["question_id"] for r in read_jsonl(qfile)}
    order = [("calibration", q) for q in calib] + [("test", q) for q in test]
    todo = [(s, q) for s, q in order if q not in done]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(done)} done, {len(todo)} to run -> {OUT}", flush=True)
    print(f"model {manifest['model_name']} ({manifest['checkpoint']}, digest {str(manifest['model_digest'])[:12]}), "
          f"prompt {manifest['prompt_version']} [{manifest['prompt_fingerprint']}], "
          f"temperature {manifest['decoding']['temperature']}, n={args.n}, evidence={not args.no_evidence}",
          flush=True)

    setup = tr.Setup(writer=writer, prompt_style=entry.prompt_style, allow_sample_values=bool(entry.private),
                     n=args.n, thresholds=manifest["live_thresholds"], use_evidence=not args.no_evidence,
                     metadata={**manifest, "decoding": manifest["decoding"]})
    start = time.monotonic()
    for i, (split, q) in enumerate(todo, 1):
        try:
            rec, cands = tr.run_question(tasks[q], setup, split)
        except LLMError as e:
            print(f"\nStopped: the model server failed ({e}). Saved progress is kept; run again to resume.")
            return 2
        with cfile.open("a", encoding="utf-8") as f:
            for c in cands:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
        with qfile.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        per = (time.monotonic() - start) / i
        print(f"  [{i}/{len(todo)}] {split:<11} q{q:<5} {rec['database_id'][:20]:<20} "
              f"top {rec['largest_result_agreement']}/{rec['n']} ran {rec['n_ran']} correct {rec['n_correct']} "
              f"top_correct={rec['top_correct']} verdict={rec['live_verdict']:<7} "
              f"{rec['ask_seconds']:.0f}s  (about {per * (len(todo) - i) / 60:.0f} min left)", flush=True)
    return 0


def load_run() -> tuple[list[dict], dict[int, list[dict]]]:
    recs = read_jsonl(OUT / "questions.jsonl")
    done = {r["question_id"] for r in recs}
    cands: dict[int, list[dict]] = defaultdict(list)
    seen: set[tuple[int, int]] = set()
    for c in read_jsonl(OUT / "candidates.jsonl"):
        key = (c["question_id"], c["candidate_id"])
        if c["question_id"] in done and key not in seen:  # a crash between the two writes leaves extras
            seen.add(key)
            cands[c["question_id"]].append(c)
    return recs, cands


def need_complete(recs: list[dict], ids: list[int], half: str, allow_partial: bool) -> list[dict]:
    have = {r["question_id"]: r for r in recs}
    missing = [q for q in ids if q not in have]
    if missing and not allow_partial:
        raise SystemExit(f"{len(missing)} of {len(ids)} {half} questions are not run yet; "
                         "run 'python scripts/trust_run.py run' first (or pass --allow-partial)")
    return [have[q] for q in ids if q in have]


def step_fit(args) -> int:
    recs, cands = load_run()
    calib_ids = jload(CALIB_FILE)["question_ids"]
    calib = need_complete(recs, calib_ids, "calibration", args.allow_partial)
    frozen_path = OUT / "frozen_thresholds.json"
    if frozen_path.exists() and not args.refit:
        print(f"{frozen_path} exists: thresholds are frozen. Pass --refit only if the test half was never scored.")
        return 0
    if args.refit and (OUT / "test_report.json").exists():
        raise SystemExit("the test half has been scored with the frozen thresholds; refitting now would tune "
                         "on the test results. Start a new run folder instead.")
    bad = tr.check_live_verdicts(calib, cands)
    if bad:
        raise SystemExit(f"re-scoring does not reproduce ask()'s verdict for questions {bad}; fix before fitting")
    base = load_thresholds()
    choice = tr.choose_thresholds(calib, cands, base, args.green_target, args.yellow_target, args.min_trusted)
    manifest = jload(OUT / "manifest.json")
    frozen = {
        "green": choice["green"], "yellow": choice["yellow"], "cannot_answer": choice["cannot_answer"],
        "source": (f"trust run: fitted on {len(calib)} BIRD dev calibration questions "
                   f"(results/trust_eval/calibration_questions.json), model {manifest['model_name']} "
                   f"{manifest['checkpoint']}, prompt {manifest['prompt_version']}, "
                   f"{datetime.now(timezone.utc).date()}"),
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fitted_on": "calibration",
        "calibration_questions": len(calib),
        "calibration_questions_sha256": tr.file_sha256(CALIB_FILE),
        "green_target_met": choice["green_target_met"],
        "targets": {"green": args.green_target, "yellow": args.yellow_target, "min_trusted": args.min_trusted},
        "rule": choice["rule"],
        "refit": bool(args.refit),
        "model": {k: manifest.get(k) for k in IDENTITY_KEYS},
        "calibration_sweep": choice["sweep"],
        "calibration_yellow_sweep": choice["yellow_sweep"],
    }
    jdump(frozen_path, frozen)
    jdump(OUT / "calibration_report.json", tr.report(calib, cands, frozen))
    print(f"Frozen: green {frozen['green']}, yellow {frozen['yellow']}, cannot_answer {frozen['cannot_answer']} "
          f"(green target met: {frozen['green_target_met']}) -> {frozen_path}")
    for row in choice["sweep"]:
        print(f"  green {row['green']:.2f} (needs {row['needs_agreeing']}/8): Trusted {row['trusted_count']:>3}  "
              f"precision {tr.wilson_text(row['precision'])}")
    return 0


def step_test(args) -> int:
    recs, cands = load_run()
    test_ids = jload(TEST_FILE)["question_ids"]
    test = need_complete(recs, test_ids, "test", args.allow_partial)
    frozen_path = OUT / "frozen_thresholds.json"
    if not frozen_path.exists():
        raise SystemExit("no frozen thresholds; run 'python scripts/trust_run.py fit' first")
    frozen = jload(frozen_path)
    bad = tr.check_live_verdicts(test, cands)
    if bad:
        raise SystemExit(f"re-scoring does not reproduce ask()'s verdict for questions {bad}")
    out = {
        "frozen_thresholds_file_sha256": tr.file_sha256(frozen_path),
        "frozen": tr.report(test, cands, frozen),
        "placeholder_thresholds_for_comparison": tr.report(test, cands, jload(OUT / "manifest.json")["live_thresholds"]),
        "sweep_on_test_for_reading_only": tr.threshold_sweep(test, cands, frozen),
    }
    jdump(OUT / "test_report.json", out)
    write_markdown(frozen, jload(OUT / "calibration_report.json"), out)
    s = out["frozen"]["overall"]["trusted"]
    print(f"Test half ({out['frozen']['questions_scored']} questions), frozen green {frozen['green']}:")
    print(f"  Trusted {s['count']} (coverage {tr.wilson_text(s['coverage'])})")
    print(f"  Trusted precision {tr.wilson_text(s['precision'])}; wrong but Trusted {s['incorrect']}")
    print(f"Saved {OUT / 'test_report.json'} and {OUT / 'REPORT.md'}")
    return 0


def step_publish(args) -> int:
    """Write the tested number for the app's CURRENT rule to results/results.json ("tested_trust").

    The receipt and the Trust Report show it. It describes the thresholds that
    were live during the run. Those were set by hand before the run, not fitted
    on it, so every question of the run is a fair test of them. If the app's
    thresholds file changed since, the number no longer describes the app and
    nothing is written.
    """
    from verdict.config import results_root

    recs, cands = load_run()
    manifest = jload(OUT / "manifest.json")
    live = manifest["live_thresholds"]
    # Values, not the file hash: a checkout on another OS changes line ends, not the rule.
    if load_thresholds() != live:
        raise SystemExit(f"the app's thresholds {load_thresholds()} differ from the run's {live}; its number "
                         "would not describe the app's rule. Not publishing.")
    if (OUT / "frozen_thresholds.json").exists() and jload(OUT / "frozen_thresholds.json").get("source", "") \
            in jload(THRESHOLDS_FILE).get("source", ""):
        raise SystemExit("the app uses the thresholds fitted on the calibration half; publish the test-half "
                         "number from test_report.json instead")
    s = tr.summarize(tr.score(recs, cands, live))
    trusted = s["trusted"]
    if not trusted["count"]:
        raise SystemExit("no answer was Trusted under the app's rule; nothing to publish")
    p = trusted["precision"]
    out_file = results_root() / "results.json"
    existing = jload(out_file) if out_file.exists() else {}
    existing["tested_trust"] = {
        "precision": round(p["rate"], 4), "low": round(p["low"], 4), "high": round(p["high"], 4),
        "trusted": trusted["count"], "trusted_correct": trusted["correct"],
        "on": (f"{s['questions']} BIRD dev questions not used before, deployed model "
               f"{manifest['model_name']} ({manifest['prompt_version']}), "
               f"{manifest['timestamp'][:10]}"
               + ("; the prompt included BIRD's hints, which real users do not give, so real use may be lower"
                  if manifest.get("use_evidence") else "")),
        "rule": f"Trusted when at least {tr.needed_for_green(manifest['n'], live)} of {manifest['n']} attempts "
                f"agree (hand-picked threshold {live['green']}, not fitted on this data)",
        "source": OUT.relative_to(REPO_ROOT).as_posix() if OUT.is_relative_to(REPO_ROOT) else OUT.as_posix(),
    }
    jdump(out_file, existing)
    print(f"Wrote tested_trust to {out_file}: {trusted['correct']} of {trusted['count']} Trusted right "
          f"({tr.wilson_text(p)})")
    return 0


def step_apply(args) -> int:
    frozen = jload(OUT / "frozen_thresholds.json")
    if not (OUT / "test_report.json").exists():
        raise SystemExit("score the test half first ('test'), so the applied thresholds have a tested result")
    data = {k: frozen[k] for k in ("green", "yellow", "cannot_answer")}
    data = {"source": frozen["source"] + "; tested on the held-out half, see results/trust_eval/REPORT.md",
            **data}
    jdump(THRESHOLDS_FILE, data)
    print(f"Wrote {THRESHOLDS_FILE}: {data}")
    return 0


# -- the readable report ---------------------------------------------------------------

def write_markdown(frozen: dict, calib: dict, test: dict) -> None:
    m = jload(OUT / "manifest.json")
    w = tr.wilson_text
    t = test["frozen"]
    o = t["overall"]
    lines = [
        "# Trust run report",
        "",
        "Generated by `python scripts/trust_run.py test`. Numbers come from `test_report.json` and",
        "`calibration_report.json` in this folder; the method is in `docs/TRUST-RUN.md`.",
        "",
        "## Configuration",
        "",
        f"- Model: `{m['model_name']}`, checkpoint `{m['checkpoint']}`, digest `{m.get('model_digest')}`",
        f"- Prompt: `{m['prompt_version']}` (fingerprint `{m['prompt_fingerprint']}`), BIRD evidence as hint: {m['use_evidence']}",
        f"- Decoding: {m['decoding']} ({m['top_p_note']})",
        f"- Candidates per question: {m['n']}; scorer `{m['scorer_version']}`; git `{m['git_commit']}`",
        f"- Questions: {calib['questions_total']} calibration, {t['questions_total']} test "
        f"(gold failed: {calib['gold_failed'] + t['gold_failed']})",
        "",
        "## Thresholds (chosen on the calibration half, then frozen)",
        "",
        f"- green {frozen['green']}, yellow {frozen['yellow']}, cannot_answer {frozen['cannot_answer']}",
        f"- target: Trusted precision >= {frozen['targets']['green']} with >= {frozen['targets']['min_trusted']} "
        f"Trusted; met: {frozen['green_target_met']}",
        "",
        "| green | needs | Trusted | precision (calibration) |",
        "|---|---|---|---|",
    ]
    for row in frozen["calibration_sweep"]:
        lines.append(f"| {row['green']:.2f} | {row['needs_agreeing']}/8 | {row['trusted_count']} | {w(row['precision'])} |")
    lines += [
        "",
        "## Held-out test half, frozen thresholds",
        "",
        f"- Trusted: {o['trusted']['count']} of {o['questions']} (coverage {w(o['trusted']['coverage'])})",
        f"- Trusted and right: {o['trusted']['correct']}; Trusted and wrong: {o['trusted']['incorrect']}",
        f"- Trusted precision: {w(o['trusted']['precision'])}",
        f"- False-trust rate (wrong among Trusted): {w(o['trusted']['false_trust_rate'])}",
        f"- Review: {o['review']['count']} (top answer right {w(o['review']['top_answer_correct'])})",
        f"- Reject: {o['reject']['count']} (right answers held back: {o['reject']['withheld_but_right']})",
        f"- Baselines on the same questions: one attempt {w(o['baselines']['single_attempt'])}; "
        f"majority vote {w(o['baselines']['majority_vote'])}",
        f"- AUROC of result agreement for 'top answer right': {t['auroc_result_agreement']}",
        f"- AUROC of SQL agreement: {t['auroc_sql_agreement']}",
        f"- Candidates that ran: {t['executability_vs_correctness']['ran']} of "
        f"{t['executability_vs_correctness']['candidates']}; right: {t['executability_vs_correctness']['correct']}",
        "",
        "### By gold answer shape",
        "",
        "| shape | questions | Trusted | Trusted precision | majority vote |",
        "|---|---|---|---|---|",
    ]
    for shape, s in t["by_gold_shape"].items():
        lines.append(f"| {shape} | {s['questions']} | {s['trusted']['count']} | {w(s['trusted']['precision'])} | "
                     f"{w(s['baselines']['majority_vote'])} |")
    p = test["placeholder_thresholds_for_comparison"]["overall"]["trusted"]
    lines += [
        "",
        "### For comparison: the old placeholder thresholds on the same test half",
        "",
        f"- Trusted {p['count']}, precision {w(p['precision'])}, wrong but Trusted {p['incorrect']}",
        "",
    ]
    (OUT / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=("make-split", "run", "fit", "test", "publish", "apply", "all"))
    p.add_argument("--model-id", default="qwen", help="model id from the server's model list (default qwen)")
    p.add_argument("--checkpoint", default=PRODUCTION_CHECKPOINT,
                   help="checkpoint the served model was built from (recorded, not checked)")
    p.add_argument("-n", type=int, default=8, help="candidates per question (the product uses 8)")
    p.add_argument("--no-evidence", action="store_true", help="leave BIRD's evidence out of the prompt")
    p.add_argument("--seed", type=int, default=0, help="seed of the calibration/test split")
    p.add_argument("--limit", type=int, default=None, help="run only this many more questions")
    p.add_argument("--green-target", type=float, default=tr.DEFAULT_GREEN_TARGET)
    p.add_argument("--yellow-target", type=float, default=tr.DEFAULT_YELLOW_TARGET)
    p.add_argument("--min-trusted", type=int, default=tr.DEFAULT_MIN_TRUSTED)
    p.add_argument("--allow-partial", action="store_true", help="fit or test on the questions run so far")
    p.add_argument("--refit", action="store_true", help="replace frozen thresholds (only before any test)")
    p.add_argument("--out", type=Path, default=OUT, help=f"run folder (default {OUT.relative_to(REPO_ROOT)})")
    p.add_argument("--model-file-sha256", default=None, help="sha256 of the GGUF file served (recorded)")
    p.add_argument("--machine", default=None, help="where the run happened, e.g. 'Kaggle T4' (recorded)")
    args = p.parse_args()
    globals()["OUT"] = args.out.resolve()

    if args.step == "all":
        code = step_run(args)
        if code:
            return code
        step_fit(args)
        return step_test(args)
    return {"make-split": step_make_split, "run": step_run, "fit": step_fit, "test": step_test, "publish": step_publish,
            "apply": step_apply}[args.step](args)


if __name__ == "__main__":
    sys.exit(main())
