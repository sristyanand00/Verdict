"""Build the answer key of the DemoShop exam.

    uv run python scripts/build_answer_key.py              # check, then write if needed
    uv run python scripts/build_answer_key.py --check      # verify only (exit 1 if stale)

Runs every ``reference_sql`` of verdict/eval/questions/demo_shop_v1.jsonl on the
seeded DemoShop database (built with the fixed seed if missing) and writes
verdict/eval/questions/demo_shop_v1.answers.json: per item the columns, rows and
row count, plus the SHA-256 of the database's data.

Fails (exit 1) when a reference query errors or returns no rows, or when the
data's hash differs from the one recorded in the existing key: the data changed,
so the key and every result scored with it are stale. A published exam is never
edited (see verdict/eval/questions/README.md): make demo_shop_v2 instead.
``--allow-new-data`` accepts a new hash, only for an exam no result has been
published for.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main(argv: list[str] | None = None) -> int:
    from verdict import demo_shop
    from verdict.eval.pipeline_eval import ANSWERS_PATH, EXAM_PATH, build_answer_key, load_questions

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--exam", type=Path, default=EXAM_PATH)
    ap.add_argument("--out", type=Path, default=ANSWERS_PATH)
    ap.add_argument("--db", type=Path, default=None, help="the DemoShop file (default: VERDICT_DEMO_SHOP_PATH or data/)")
    ap.add_argument("--check", action="store_true", help="verify the existing key; write nothing")
    ap.add_argument("--allow-new-data", action="store_true",
                    help="accept a changed data hash (only before any result is published)")
    args = ap.parse_args(argv)

    try:
        questions = load_questions(args.exam)
    except ValueError as e:
        print(f"invalid exam: {e}", file=sys.stderr)
        return 1
    db = Path(demo_shop.build_database(args.db)["path"])
    try:
        key = build_answer_key(questions, db)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    old = json.loads(args.out.read_text(encoding="utf-8")) if args.out.is_file() else None
    if old is not None and old.get("data_sha256") != key["data_sha256"] and not args.allow_new_data:
        print(f"the database's data changed ({old.get('data_sha256', '')[:12]} recorded, "
              f"{key['data_sha256'][:12]} now): the answer key is stale. Do not edit a published exam; "
              "make a new version (README.md).", file=sys.stderr)
        return 1
    text = json.dumps(key, indent=1, sort_keys=True) + "\n"
    if args.check:
        if old is None or args.out.read_text(encoding="utf-8") != text:
            print(f"{args.out.name} is missing or out of date: run scripts/build_answer_key.py", file=sys.stderr)
            return 1
        print(f"{args.out.name} is current ({len(key['answers'])} answers, data {key['data_sha256'][:12]})")
        return 0
    args.out.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {args.out} ({len(key['answers'])} answers, data {key['data_sha256'][:12]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
