"""Read checks on an app database, for backups and restores (scripts/restore_check.sh).

    VERDICT_APP_DB_URL=postgresql://verdict_app:...@host/verdict_restore uv run python scripts/restore_reads.py
    ... restore_reads.py --out counts.json                # save the counts (run on the source before a dump)
    ... restore_reads.py --expect counts.json             # the restored copy must have the same counts

Checks, as the platform scope (every org's rows, through row-level security):

* the database answers and no migration is pending;
* rows per table (users, orgs, asks, receipts, audit events, connections, ...);
* receipts are intact: each one's ``payload_sha256`` matches its payload (the newest 500);
* every stored connection's settings decrypt with VERDICT_SECRET_KEY (or one of
  VERDICT_SECRET_KEYS_OLD): proves the key backed up separately is the right one.
  Without connections there is nothing to decrypt and the check passes.

Prints a JSON report; exit 0 when every check passes, 1 otherwise. Never prints a
secret, a question or a payload.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: Tables whose row counts are compared between the source and the restored copy.
TABLES = ("orgs", "users", "asks", "receipts", "audit_events", "connections", "contracts", "data_policies",
          "tenant_profiles", "credit_ledger", "review_items", "api_keys", "evaluations", "knowledge_versions")
#: Receipts re-hashed, newest first.
RECEIPTS_CHECKED = 500


def read_checks(store) -> dict:
    from verdict.secretbox import SecretBoxError, secretbox_from_env

    out: dict = {"problems": []}
    if not store.ok():
        out["problems"].append("the database does not answer")
        return out
    pending = store.pending_migrations()
    out["pending_migrations"] = list(pending)
    if pending:
        out["problems"].append(f"migrations pending: {', '.join(pending)}")
    counts = {}
    for t in TABLES:
        row = store._one(f"SELECT COUNT(*) AS n FROM {t}")
        counts[t] = int(row["n"]) if row else 0
    out["counts"] = counts

    bad = []
    # payload_text: the stored text as written (the store would decode a column named "payload")
    rows = store._all("SELECT id, payload AS payload_text, payload_sha256 FROM receipts ORDER BY created_at DESC LIMIT ?",
                      (RECEIPTS_CHECKED,))
    for r in rows:
        if r["payload_sha256"] and hashlib.sha256(r["payload_text"].encode()).hexdigest() != r["payload_sha256"]:
            bad.append(r["id"])
    out["receipts_checked"] = len(rows)
    if bad:
        out["problems"].append(f"{len(bad)} receipt(s) do not match their payload_sha256: {', '.join(bad[:5])}")

    conns = store._all("SELECT id, secret FROM connections")
    out["connections_checked"] = len(conns)
    if conns:
        try:
            box = secretbox_from_env()
        except SecretBoxError as e:
            box = None
            out["problems"].append(f"VERDICT_SECRET_KEY is invalid: {e}")
        if box is None:
            if not out["problems"]:
                out["problems"].append("VERDICT_SECRET_KEY is not set: stored connection settings cannot be read")
        else:
            failed = []
            for c in conns:
                try:
                    box.decrypt(c["secret"])
                except Exception:  # noqa: BLE001  (any failure means this key cannot read it)
                    failed.append(c["id"])
            if failed:
                out["problems"].append(f"{len(failed)} connection(s) do not decrypt with the configured keys: "
                                       f"{', '.join(failed[:5])}")
    return out


def main(argv: list[str] | None = None) -> int:
    from verdict.store.db import open_store
    from verdict.store.scope import SYSTEM, use_scope

    ap = argparse.ArgumentParser(description="Read checks on an app database ($VERDICT_APP_DB_URL).")
    ap.add_argument("--out", type=Path, help="write the report (with the row counts) here")
    ap.add_argument("--expect", type=Path, help="a report of the source database: the counts must match")
    args = ap.parse_args(argv)

    store = open_store()
    try:
        with use_scope(SYSTEM):
            report = read_checks(store)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if args.expect is not None and "counts" in report:
        want = json.loads(args.expect.read_text(encoding="utf-8")).get("counts", {})
        diff = {t: {"source": want.get(t), "restored": n} for t, n in report["counts"].items() if want.get(t) != n}
        report["count_differences"] = diff
        if diff:
            report["problems"].append(f"row counts differ from the source in {len(diff)} table(s): {', '.join(diff)}")
    report["ok"] = not report["problems"]
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.out is not None:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
