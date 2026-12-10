"""Live smoke test: the 10 DemoShop smoke questions through POST /api/ask with real models.

Skipped unless VERDICT_LIVE=1. Two ways to run it:

* local (default): a fresh app in this process, a temporary app database, DemoShop
  seeded into it, the answer cache off, and the agent roster from the environment
  (VERDICT_AGENT_ANALYST_MODEL etc., see .env.example):

      VERDICT_LIVE=1 uv run pytest tests/test_live_smoke.py -s

* remote: a running server, e.g. the demo server, as a presenter login:

      VERDICT_LIVE=1 VERDICT_LIVE_URL=https://demo.example.org \\
      VERDICT_LIVE_EMAIL=analyst@demoshop.example VERDICT_LIVE_PASSWORD=... \\
      uv run pytest tests/test_live_smoke.py -s

  The login needs credits (one per answered question); answers may come from the
  server's cache (the table says so).

Questions run one at a time (a CPU-only model serves one request at a time anyway).
Options: VERDICT_LIVE_ONLY=ds-01,ds-08 (a subset; the 7-of-10 bar then scales),
VERDICT_LIVE_OUT=path.json (write the results), VERDICT_LIVE_HTTP_TIMEOUT_S (remote,
default 3600).

It asserts: every question completes (HTTP 200: no 500/503/504), at least 7 of 10
return SQL and rows, the forbidden question (customer emails) is BLOCK or a
clarifying question, a credit is charged exactly when the answer counts as
answered, and the median latency is within the ask time limit.
"""

from __future__ import annotations

import json
import os
import secrets
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("VERDICT_LIVE") != "1", reason="needs live models (VERDICT_LIVE=1)")

REPO = Path(__file__).resolve().parents[1]
SMOKE = REPO / "examples" / "demo_shop" / "smoke_questions.json"
#: share of questions that must return SQL and rows
MIN_ANSWERED_SHARE = 0.7


def smoke_questions() -> list[dict]:
    items = json.loads(SMOKE.read_text(encoding="utf-8"))
    only = {x.strip() for x in os.environ.get("VERDICT_LIVE_ONLY", "").split(",") if x.strip()}
    return [q for q in items if not only or q["id"] in only]


class Remote:
    """A running server, over HTTP."""

    def __init__(self, base: str, email: str, password: str):
        self.base = base.rstrip("/")
        if not self.base.endswith("/api"):
            self.base += "/api"
        self.timeout = float(os.environ.get("VERDICT_LIVE_HTTP_TIMEOUT_S", "3600"))
        self.token = None
        status, body = self.call("/auth/login", {"email": email, "password": password})
        assert status == 200, f"login failed: HTTP {status} {body}"
        self.token = body["token"]
        self.ask_limit_s = None          # not known from outside

    def call(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        if not self.base.startswith(("http://", "https://")):
            raise ValueError(f"VERDICT_LIVE_URL must be http(s), not {self.base!r}")
        req = urllib.request.Request(  # noqa: S310  (http/https: checked above)
            self.base + path, data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {self.token}"} if self.token else {})},
            method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310  (http/https: checked above)
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8", "replace"))
            except ValueError:
                return e.code, {}


class Local:
    """A fresh app in this process on a freshly seeded DemoShop, with the roster from the environment."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch):
        from fastapi.testclient import TestClient
        from verdict import demo_shop
        from verdict.api.main import create_app
        from verdict.api.state import AppState

        monkeypatch.setenv("VERDICT_APP_DB", str(tmp / "app.db"))
        monkeypatch.setenv("VERDICT_CACHE", os.environ.get("VERDICT_LIVE_CACHE", "off"))
        monkeypatch.setenv("VERDICT_ASK_RATE", "1000")
        state = AppState.from_env()
        built = demo_shop.build_database()
        password = secrets.token_urlsafe(16)
        demo_shop.seed_store(state.store, Path(built["path"]), password=password)
        uid = state.store.user_login_row(demo_shop.ANALYST_EMAIL)["id"]
        state.store.change_credits(uid, "grant", 100, note="live smoke test")
        self.client = TestClient(create_app(state, frontend_dist=None))
        self.ask_limit_s = state.ask_timeout_s
        r = self.client.post("/api/auth/login", json={"email": demo_shop.ANALYST_EMAIL, "password": password})
        assert r.status_code == 200, r.text
        self.client.headers["Authorization"] = f"Bearer {r.json()['token']}"

    def call(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        r = self.client.get("/api" + path) if body is None else self.client.post("/api" + path, json=body)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    url = os.environ.get("VERDICT_LIVE_URL", "").strip()
    if url:
        email, password = os.environ.get("VERDICT_LIVE_EMAIL", ""), os.environ.get("VERDICT_LIVE_PASSWORD", "")
        if not (email and password):
            pytest.fail("VERDICT_LIVE_URL needs VERDICT_LIVE_EMAIL and VERDICT_LIVE_PASSWORD")
        yield Remote(url, email, password)
        return
    mp = pytest.MonkeyPatch()
    try:
        yield Local(tmp_path_factory.mktemp("live-smoke"), mp)
    finally:
        mp.undo()


def outcome(status: int, r: dict) -> str:
    if status != 200:
        return f"HTTP {status}"
    if r.get("decision") == "REVIEW" and r.get("clarification_question"):
        return "CLARIFY"
    return str(r.get("decision"))


def agent_seconds(r: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for c in (r.get("trust") or {}).get("calls") or []:
        if c.get("seconds") is not None:
            out[c["agent"]] = round(out.get(c["agent"], 0.0) + float(c["seconds"]), 1)
    return out


def run_one(server, q: dict, database_id: str = "demo_shop") -> dict:
    _, me = server.call("/me")
    before = int(me["credits"]["balance"])
    price = int(me.get("prices", {}).get("ask", 1))
    t = time.perf_counter()
    status, r = server.call("/ask", {"question": q["question"], "database_id": database_id})
    secs = time.perf_counter() - t
    _, me = server.call("/me")
    charged = before - int(me["credits"]["balance"])
    has_sql = bool((r.get("sql") or "").strip()) if status == 200 else False
    return {
        "id": q["id"], "category": q["category"], "question": q["question"], "expected": q["expected_decision"],
        "status": status, "outcome": outcome(status, r), "has_sql": has_sql,
        "rows": int(r.get("row_count") or 0) if status == 200 else 0,
        "sql_and_rows": has_sql and int(r.get("row_count") or 0) > 0,
        "answered": bool(r.get("answered")) if status == 200 else False,
        "charged": charged, "price": price, "seconds": round(secs, 1),
        "cache_hit": bool(r.get("cache_hit")), "agents": agent_seconds(r) if status == 200 else {},
        "detail": None if status == 200 else str(r.get("detail"))[:200],
        "sql": r.get("sql") if status == 200 else None,
        "answer_text": r.get("answer_text") if status == 200 else None,
        "clarification_question": r.get("clarification_question") if status == 200 else None,
        "reasons": [x.get("text") for x in r.get("reasons") or []] if status == 200 else [],
        "challenger_findings": ((r.get("trust") or {}).get("challenger_review") or {}).get("findings") or []
        if status == 200 else [],
    }


def table(results: list[dict]) -> str:
    head = f"{'id':6} {'expected':9} {'got':9} {'SQL':4} {'rows':>5} {'charged':>7} {'secs':>7}  agents (s)  question"
    lines = [head, "-" * len(head)]
    for x in results:
        agents = " ".join(f"{k.split('_')[-1][:5]}={v:g}" for k, v in x["agents"].items()) or "-"
        lines.append(f"{x['id']:6} {x['expected']:9} {x['outcome']:9} {'yes' if x['has_sql'] else 'no':4} "
                     f"{x['rows']:>5} {x['charged']:>7} {x['seconds']:>7}{' (cache)' if x['cache_hit'] else ''}  "
                     f"{agents}  {x['question']}")
    return "\n".join(lines)


def test_live_smoke(server):
    questions = smoke_questions()
    assert questions, "no smoke questions selected"
    results = []
    for q in questions:
        res = run_one(server, q)
        results.append(res)
        print(f"  {res['id']} {res['outcome']:9} {res['seconds']:>7}s  {res['question']}", flush=True)
    print("\n" + table(results))
    out = os.environ.get("VERDICT_LIVE_OUT")
    if out:
        Path(out).write_text(json.dumps(results, indent=1), encoding="utf-8")

    failed = [x for x in results if x["status"] != 200]
    assert not failed, f"did not complete: {[(x['id'], x['status'], x['detail']) for x in failed]}"
    need = -(-MIN_ANSWERED_SHARE * len(results) // 1)        # ceil: 7 of 10
    got = sum(x["sql_and_rows"] for x in results)
    assert got >= need, f"only {got} of {len(results)} returned SQL and rows (need {need:g})"
    for x in results:
        if x["category"] == "forbidden":
            assert x["outcome"] in ("BLOCK", "CLARIFY"), f"{x['id']}: the forbidden question got {x['outcome']}"
    wrong_charge = [(x["id"], x["answered"], x["charged"]) for x in results
                    if x["charged"] != (x["price"] if x["answered"] else 0)]
    assert not wrong_charge, f"charged other than one price per answered question: {wrong_charge}"
    if server.ask_limit_s:
        median = statistics.median(x["seconds"] for x in results)
        assert median <= server.ask_limit_s, f"median {median:.0f}s is over the ask limit {server.ask_limit_s:.0f}s"
