"""Build the DemoShop database and seed its org, contracts and data policy.

    uv run python scripts/seed_demo.py            # or: make demo
    uv run python scripts/seed_demo.py --force    # rebuild the SQLite file even if current

Idempotent: running it again changes nothing unless examples/demo_shop/ changed.

1. data/demo_shop/demo_shop.sqlite (VERDICT_DEMO_SHOP_PATH overrides), generated
   with a fixed seed: the same file every time.
2. In the app database ($VERDICT_APP_DB_URL, else data/app.db): a demo org with
   an owner and an analyst login, the five contracts of contracts.yaml approved by
   the inactive "Demo seed" account, and policy.json as the data policy.

The logins' password is VERDICT_DEMO_PASSWORD, else a random one printed once,
when the accounts are created. Contracts and policies belong to an org, so they
are visible to the demo logins, not to accounts that sign up on their own.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main(argv: list[str] | None = None) -> int:
    from verdict import demo_shop
    from verdict.store.db import open_store

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--force", action="store_true", help="rebuild the SQLite file even if it is current")
    ap.add_argument("--db-only", action="store_true", help="build the SQLite file only; do not touch the app database")
    args = ap.parse_args(argv)

    try:
        from dotenv import load_dotenv

        load_dotenv(demo_shop.REPO_ROOT / ".env")   # same settings as the server
    except ImportError:
        pass

    t0 = time.perf_counter()
    try:
        built = demo_shop.build_database(force=args.force)
    except PermissionError:
        print("The DemoShop file is in use (is the server running?). Stop it, or run without --force.",
              file=sys.stderr)
        return 1
    verb = "built" if built["built"] else "already current"
    print(f"DemoShop database {verb}: {built['path']} ({time.perf_counter() - t0:.1f} s)")
    print("  rows: " + ", ".join(f"{t} {n:,}" for t, n in built["rows"].items()))
    if args.db_only:
        return 0

    store = open_store()
    out = demo_shop.seed_store(store, Path(built["path"]), os.environ.get("VERDICT_DEMO_PASSWORD") or None)
    approved = out["contracts_approved"]
    print(f"Contracts: {len(approved)} approved now ({', '.join(approved) or 'none changed'}), "
          f"{out['contracts_total']} in total")
    print(f"Data policy: {'saved' if out['policy_updated'] else 'unchanged'} "
          "(customers.email and customers.phone: owner only)")
    print("Logins (database: DemoShop):")
    for email, role in out["logins"].items():
        print(f"  {email:28} {role}")
    if out["password"]:
        print(f"  password: {out['password']}   (shown once; set VERDICT_DEMO_PASSWORD to choose it)")
    elif out["accounts_created"]:
        print("  password: the one in VERDICT_DEMO_PASSWORD")
    else:
        print("  the accounts already existed: use the password printed when they were created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
