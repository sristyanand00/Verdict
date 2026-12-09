"""DemoShop: a deterministic demo database with approved contracts and a data policy.

    build_database(path)          # data/demo_shop/demo_shop.sqlite, ~1 s, no network
    seed_store(store, path)       # demo org + logins, approved contracts, the policy

The files that define it are in ``examples/demo_shop/`` (schema.sql,
contracts.yaml, policy.json, smoke_questions.json, README.md). The rows are
generated here with ``random.Random(SEED)``: the same seed and generator
version always give a byte-identical file. ``scripts/seed_demo.py`` runs both
steps; the API builds only the database on startup when the file is missing
(``ensure_database``), because contracts and policy belong to an org.

Planted traps (README.md says why each exists):
* cancelled orders are 2-4x larger, so revenue without ``status = 'paid'`` is visibly wrong;
* orders have 1-5 items, so summing ``orders.total`` through ``order_items`` double-counts;
* ``customers.email`` / ``phone`` are owner-only in the policy;
* there are no stores or regions, only customer cities.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from verdict.config import REPO_ROOT

SEED = 42
#: Bump when the generated rows change, so existing files are rebuilt.
GENERATOR_VERSION = 1
DATABASE_ID = "demo_shop"
AS_OF = date(2025, 12, 31)
START = date(2024, 1, 1)

EXAMPLE_DIR = REPO_ROOT / "examples" / "demo_shop"
N_CUSTOMERS, N_PRODUCTS, N_ORDERS = 2000, 300, 10_000

#: Demo org logins. ``.example`` and ``.invalid`` are reserved names: no real mailbox.
OWNER_EMAIL = "owner@demoshop.example"
ANALYST_EMAIL = "analyst@demoshop.example"
#: Records the contract approvals and the policy. Inactive, no password: it never logs in.
SEED_EMAIL = "seed@demoshop.invalid"
SEED_NAME = "Demo seed (scripts/seed_demo.py)"

CITIES = ("Amsterdam", "Rotterdam", "Utrecht", "Berlin", "Hamburg", "Munich", "Paris", "Lyon",
          "Madrid", "Barcelona")
SEGMENTS = (("consumer", 70), ("small_business", 22), ("corporate", 8))
#: category -> (price low, price high) in euros
CATEGORIES = {
    "Electronics": (40, 900), "Home": (10, 250), "Garden": (8, 180),
    "Books": (6, 45), "Toys": (5, 120), "Sports": (12, 300),
}
STATUSES = (("paid", 80), ("cancelled", 8), ("refunded", 5), ("pending", 7))
FIRST = ("Anna", "Ben", "Clara", "Daan", "Eva", "Finn", "Greta", "Hugo", "Ines", "Jonas", "Lena", "Luca",
         "Mila", "Noah", "Olga", "Pablo", "Rosa", "Sam", "Tess", "Victor", "Yara", "Zoe")
LAST = ("de Vries", "Jansen", "Muller", "Schmidt", "Martin", "Bernard", "Garcia", "Lopez", "Rossi",
        "Bakker", "Visser", "Weber", "Dubois", "Moreau", "Fernandez", "Smit", "Fischer", "Meyer")
ADJECTIVES = ("Classic", "Compact", "Deluxe", "Eco", "Pro", "Smart", "Travel", "Mini", "Ultra", "Basic")
NOUNS = {
    "Electronics": ("Headphones", "Speaker", "Tablet", "Camera", "Monitor", "Charger"),
    "Home": ("Lamp", "Kettle", "Blanket", "Vase", "Mirror", "Pan Set"),
    "Garden": ("Hose", "Planter", "Shears", "Bird Feeder", "Rake", "Seed Kit"),
    "Books": ("Cookbook", "Novel", "Atlas", "Guide", "Poetry Book", "Comic"),
    "Toys": ("Puzzle", "Robot Kit", "Board Game", "Plush Bear", "Kite", "Blocks"),
    "Sports": ("Yoga Mat", "Racket", "Bottle", "Backpack", "Helmet", "Dumbbells"),
}


def default_path() -> Path:
    """VERDICT_DEMO_SHOP_PATH, else <repo>/data/demo_shop/demo_shop.sqlite."""
    env = os.environ.get("VERDICT_DEMO_SHOP_PATH", "").strip()
    return Path(env) if env else REPO_ROOT / "data" / "demo_shop" / "demo_shop.sqlite"


# -- the rows -----------------------------------------------------------------------

def _pick(rng: random.Random, weighted: tuple[tuple[str, int], ...]) -> str:
    return rng.choices([v for v, _ in weighted], weights=[w for _, w in weighted])[0]


def _day(rng: random.Random, lo: date, hi: date) -> date:
    return lo + timedelta(days=rng.randint(0, (hi - lo).days))


def generate(seed: int = SEED) -> dict[str, list[tuple]]:
    """Every table's rows, in insert order. Money is computed in cents, then stored as euros."""
    rng = random.Random(seed)  # noqa: S311  (made-up demo data, reproducible on purpose; not for secrets)

    customers, signup = [], {}
    for cid in range(1, N_CUSTOMERS + 1):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        joined = _day(rng, date(2023, 1, 1), date(2025, 9, 30))
        signup[cid] = joined
        handle = f"{first}.{last}".lower().replace(" ", "")
        customers.append((cid, f"{first} {last}", f"{handle}{cid}@example.com",
                          f"+31-6-{rng.randint(10_000_000, 99_999_999)}", rng.choice(CITIES),
                          _pick(rng, SEGMENTS), joined.isoformat()))

    products, price_cents = [], {}
    categories = list(CATEGORIES)
    for pid in range(1, N_PRODUCTS + 1):
        cat = categories[(pid - 1) % len(categories)]          # 50 per category
        p_lo, p_hi = CATEGORIES[cat]
        cents = rng.randint(p_lo * 100, p_hi * 100) // 5 * 5 - 1   # prices end in 4 or 9 cents
        price_cents[pid] = cents
        products.append((pid, f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS[cat])} {pid:03d}", cat, cents / 100))

    # A few customers buy a lot (a long tail), so "best customers" has several fair readings.
    weights = [rng.paretovariate(1.6) for _ in range(N_CUSTOMERS)]
    customer_ids = list(range(1, N_CUSTOMERS + 1))
    orders: list[tuple] = []
    items: list[tuple] = []
    refunds: list[tuple] = []
    for oid in range(1, N_ORDERS + 1):
        status = _pick(rng, STATUSES)
        cid = rng.choices(customer_ids, weights=weights)[0]
        lo = max(START, signup[cid])
        if status == "pending":                    # not settled yet: the last few weeks only
            lo = max(lo, AS_OF - timedelta(days=30))
        day = _day(rng, lo, AS_OF)
        n_lines = rng.choice((1, 1, 2, 2, 3, 3, 4, 5))
        boost = (2, 4) if status == "cancelled" else (1, 1)   # cancelled baskets are much larger
        total = 0
        for pid in rng.sample(range(1, N_PRODUCTS + 1), n_lines):
            qty = rng.randint(1, 3) * rng.randint(*boost)
            items.append((oid, pid, qty, price_cents[pid] / 100))
            total += qty * price_cents[pid]
        discount = 0 if rng.random() < 0.6 else total * rng.choice((5, 10, 15, 20)) // 100
        freight = 0 if total >= 15_000 else rng.choice((495, 695, 995))
        orders.append((oid, cid, day.isoformat(), status, total / 100, discount / 100, freight / 100))
        if status == "refunded":
            when = min(AS_OF, day + timedelta(days=rng.randint(2, 30)))
            refunds.append((len(refunds) + 1, oid, (total - discount) / 100, when.isoformat()))
    return {"customers": customers, "products": products, "orders": orders,
            "order_items": items, "refunds": refunds}


# -- the database file ----------------------------------------------------------------

def _current(path: Path) -> bool:
    """The file exists and was made by this generator version."""
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as con:
            return con.execute("PRAGMA user_version").fetchone()[0] == GENERATOR_VERSION
    except sqlite3.Error:
        return False


def build_database(path: Path | None = None, *, force: bool = False) -> dict[str, Any]:
    """Write the DemoShop SQLite file. Skipped when it is already current (unless ``force``).

    Written to a temporary file and moved into place, so a reader never sees a
    half-built database. Returns {"path", "built", "rows": {table: count}}.
    """
    path = Path(path or default_path())
    if not force and _current(path):
        return {"path": str(path), "built": False, "rows": row_counts(path)}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    rows = generate()
    with closing(sqlite3.connect(tmp)) as con:
        con.executescript((EXAMPLE_DIR / "schema.sql").read_text(encoding="utf-8"))
        for table, data in rows.items():
            marks = ",".join("?" * len(data[0]))
            con.executemany(f"INSERT INTO {table} VALUES ({marks})", data)
        con.execute(f"PRAGMA user_version = {GENERATOR_VERSION}")
        con.commit()
        con.execute("VACUUM")
    os.replace(tmp, path)
    return {"path": str(path), "built": True, "rows": {t: len(r) for t, r in rows.items()}}


def ensure_database(path: Path | None = None) -> Path:
    """Build the file if it is missing or out of date (the API calls this on startup)."""
    path = Path(path or default_path())
    build_database(path)
    return path


def row_counts(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)) as con:
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("customers", "products", "orders", "order_items", "refunds")}


#: Aggregates whose values fingerprint the data (tests and README numbers).
FINGERPRINT_QUERIES = {
    "revenue_paid": "SELECT ROUND(SUM(total - discount), 2) FROM orders WHERE status = 'paid'",
    "revenue_all": "SELECT ROUND(SUM(total - discount), 2) FROM orders",
    "orders_by_status": "SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY status",
    "items": "SELECT COUNT(*), SUM(quantity), ROUND(SUM(quantity * unit_price), 2) FROM order_items",
    "refunds": "SELECT COUNT(*), ROUND(SUM(amount), 2) FROM refunds",
    "customers": "SELECT COUNT(*), COUNT(DISTINCT city), MIN(signup_date), MAX(signup_date) FROM customers",
}


def fingerprint(path: Path) -> str:
    """SHA-256 over the results of FINGERPRINT_QUERIES."""
    with closing(sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)) as con:
        out = {k: con.execute(q).fetchall() for k, q in FINGERPRINT_QUERIES.items()}
    return hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()


# -- contracts, policy, and the org they belong to -------------------------------------

def schema_tables(path: Path) -> dict[str, list[str]]:
    with closing(sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)) as con:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {n: [c[1] for c in con.execute(f"PRAGMA table_info({n})")] for n in names}


def load_contracts(tables: dict[str, list[str]] | None = None) -> list[dict]:
    """contracts.yaml, validated (against ``tables`` when given). Raises ContractError."""
    from verdict.engine.contracts import parse_contracts

    text = (EXAMPLE_DIR / "contracts.yaml").read_text(encoding="utf-8")
    return [c.model_dump(mode="json") for c in parse_contracts(text, "yaml", tables)]


def load_policy() -> dict:
    """policy.json, validated as a DataPolicy."""
    from verdict.trust.policy import DataPolicy

    raw = json.loads((EXAMPLE_DIR / "policy.json").read_text(encoding="utf-8"))
    return DataPolicy.model_validate(raw).model_dump(mode="json")


def _account(store: Any, email: str, name: str, password: str | None, *, org_id: str | None,
             org_role: str) -> tuple[dict, bool]:
    """(user, created). An unusable hash ("!") when ``password`` is None: no login."""
    from verdict.api.auth import hash_password

    row = store.user_login_row(email)
    if row is not None:
        return store.get_user(row["id"]), False
    pw_hash = hash_password(password) if password else "!"
    return store.create_user(name, email, pw_hash, "analyst", 0, org_id=org_id, org_role=org_role), True


def seed_store(store: Any, path: Path | None = None, password: str | None = None) -> dict[str, Any]:
    """Seed the demo org into ``store``: idempotent, safe to run again.

    * an org with an owner and an analyst login (created once; ``password`` or a
      random one, returned only when an account is created),
    * an inactive "Demo seed" account that records the approvals and the policy,
      so the audit trail says the seed did it, not a person,
    * every contract in contracts.yaml, approved (a changed definition becomes a
      new approved version; an unchanged one is left alone),
    * policy.json as the org's data policy for demo_shop.
    """
    import secrets

    from verdict.api.audit_log import audit
    from verdict.api.routes.org import _policy_problems
    from verdict.store.scope import SYSTEM, use_scope
    from verdict.trust.policy import DataPolicy

    path = Path(path or default_path())
    tables = schema_tables(path)
    contracts = load_contracts(tables)
    policy = load_policy()
    problems = _policy_problems(DataPolicy.model_validate(policy), tables)
    if problems:
        raise ValueError("policy.json does not fit the database: " + "; ".join(problems))

    with use_scope(SYSTEM):
        pw = password or secrets.token_urlsafe(12)
        owner, owner_new = _account(store, OWNER_EMAIL, "Demo owner", pw, org_id=None, org_role="owner")
        org_id = owner["org_id"]
        analyst, analyst_new = _account(store, ANALYST_EMAIL, "Demo analyst", pw, org_id=org_id,
                                        org_role="analyst")
        seed, seed_new = _account(store, SEED_EMAIL, SEED_NAME, None, org_id=org_id, org_role="approver")
        if seed_new:
            store.set_active(seed["id"], False)   # not a person: never counts as an approver
        for u in (analyst, seed):
            if u["org_id"] != org_id:
                raise ValueError(f"{u['email']} exists in another org; remove it or use a fresh app database")

        approved = {r["metric_id"]: r for r in store.approved_contracts(org_id, DATABASE_ID)}
        changed = [c for c in contracts
                   if approved.get(c["metric_id"], {}).get("contract") != c]
        for row in store.add_contracts(seed["id"], DATABASE_ID, changed) if changed else []:
            done = store.approve_contract(row["id"], org_id, seed["id"])
            audit(store, seed, "contract.approve", row["id"],
                  {"metric_id": done["metric_id"], "version": done["version"], "database_id": DATABASE_ID})

        policy_changed = store.get_data_policy(org_id, DATABASE_ID) != policy
        if policy_changed:
            store.put_data_policy(seed["id"], DATABASE_ID, policy)
            audit(store, seed, "policy.update", DATABASE_ID,
                  {"database_id": DATABASE_ID, "count": len(policy["tables"])})

    return {
        "org_id": org_id,
        "logins": {OWNER_EMAIL: "owner", ANALYST_EMAIL: "analyst"},
        "accounts_created": owner_new or analyst_new,
        #: only a generated password is returned (to print once); a chosen one is not echoed
        "password": pw if (owner_new or analyst_new) and not password else None,
        "contracts_approved": [c["metric_id"] for c in changed],
        "contracts_total": len(contracts),
        "policy_updated": policy_changed,
    }
