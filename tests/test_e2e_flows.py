"""Full-stack API end-to-end tests covering auth, ingest, ask, threads, review, monitors, and guards."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from verdict.api.main import create_app, warm_databases
from verdict.api.state import AppState, Database, ModelEntry
from verdict.engine.llm import FixedWriter
from verdict.store.db import Store

T = {"green": 0.75, "yellow": 0.5, "cannot_answer": 0.5}


def _block(sql: str) -> str:
    return f"```sql\n{sql}\n```"


class ScriptedWriters:
    def __init__(self):
        self.replies = [_block("SELECT 1")]
        self.prompts: list[str] = []

    def __call__(self, model: ModelEntry):
        w = FixedWriter(self.replies)

        class Capture:
            def write(_, prompt: str, n: int):
                self.prompts.append(prompt)
                return w.write(prompt, n)

        return Capture()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_full_stack_analyst_and_admin_e2e_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr("verdict.engine.ingest.uploads_root", lambda: tmp_path / "uploads")
    writers = ScriptedWriters()
    pg_db = Database(
        "pg_warehouse",
        "External Postgres",
        Path("postgres"),
        "preloaded",
        description="Warehouse",
        engine="postgres",
        dsn="postgresql://readonly:pw@localhost:5432/analytics",
    )
    state = AppState(
        store=Store(tmp_path / "app.db"),
        models=[ModelEntry("qwen", "Qwen Scripted", "openai", True)],
        preloaded=[pg_db],
        results_dir=tmp_path / "results",
        thresholds=T,
        writer_factory=writers,
        reachable=lambda m: True,
        signup_credits=20,
        price_ask=1,
        admin_email="admin@e2e.local",
        admin_password="adminpassword123",
        auth_rate_per_minute=0,
        ask_rate_per_minute=0,
        cache_enabled=True,
        uploads_enabled=True,
        investigation_enabled=True,  # this flow covers investigation mode
    )
    app = create_app(state, frontend_dist=None)
    # warm_databases skips non-sqlite preloaded databases without crashing
    warm_databases(state)

    client = TestClient(app)

    # 1. Admin login + analyst signup + starting credits + tenant isolation
    adm_login = client.post(
        "/api/auth/login",
        json={"email": "admin@e2e.local", "password": "adminpassword123"},
    )
    assert adm_login.status_code == 200
    adm_tok = adm_login.json()["token"]
    assert adm_login.json()["me"]["user"]["role"] == "admin"

    ana1_signup = client.post(
        "/api/auth/signup",
        json={"name": "Analyst One", "email": "ana1@e2e.local", "password": "password123"},
    )
    assert ana1_signup.status_code == 200
    tok1 = ana1_signup.json()["token"]
    assert ana1_signup.json()["me"]["credits"]["balance"] == 20

    ana2_signup = client.post(
        "/api/auth/signup",
        json={"name": "Analyst Two", "email": "ana2@e2e.local", "password": "password123"},
    )
    tok2 = ana2_signup.json()["token"]

    assert client.get("/api/admin/users", headers=_auth(tok1)).status_code == 403
    assert len(client.get("/api/admin/users", headers=_auth(adm_tok)).json()) == 3

    # 2. Upload CSV -> inspect schema, profile, suggestions
    csv_bytes = (
        b"Order Date,Amount,City,Product\n"
        b"2024-01-05,50000,Pune,Laptop\n"
        b"2024-02-11,60000,Pune,Laptop\n"
        b"2024-03-02,40000,Mumbai,Phone\n"
    )
    up = client.post(
        "/api/databases/upload",
        headers=_auth(tok1),
        files={"file": ("retail_sales.csv", csv_bytes, "text/csv")},
    )
    assert up.status_code == 200
    db_id = up.json()["id"]
    assert up.json()["tables"] == {"retail_sales": 3}

    # Tenant isolation: ana2 cannot see or use ana1's uploaded DB
    assert client.get(f"/api/databases/{db_id}/schema", headers=_auth(tok2)).status_code == 404

    schema_res = client.get(f"/api/databases/{db_id}/schema", headers=_auth(tok1)).json()
    assert schema_res["tables"][0]["name"] == "retail_sales"
    prof_res = client.get(f"/api/databases/{db_id}/profile", headers=_auth(tok1)).json()
    assert prof_res["database_id"] == db_id
    assert prof_res["tables"][0]["row_count"] == 3
    sugg_res = client.get(f"/api/knowledge/suggestions?database_id={db_id}", headers=_auth(tok1)).json()
    assert any(s["term"] == "total amount" for s in sugg_res)

    # 3. Direct Ask -> trusted, lineage, checks (including sanity=pass), narrative citations, repeat cache hit
    writers.replies = [_block("SELECT city, SUM(amount) AS revenue FROM retail_sales GROUP BY city ORDER BY revenue DESC")] * 8
    ask1 = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "What is revenue by city?", "database_id": db_id},
    )
    assert ask1.status_code == 200
    a1 = ask1.json()
    assert a1["level"] == "trusted"
    assert a1["lineage"]["tables"] == ["retail_sales"]
    checks1 = {c["key"]: c["status"] for c in a1["checks"]}
    assert checks1["ran"] == "pass" and checks1["agreement"] == "pass" and checks1["sanity"] == "pass"
    assert a1["narrative"] and a1["narrative"]["citations"]

    ask1_cached = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "What is revenue by city?", "database_id": db_id},
    ).json()
    assert ask1_cached["cache_hit"] is True
    assert client.get(f"/api/asks/{a1['ask_id']}", headers=_auth(tok2)).status_code == 404

    # 4. Multi-turn follow-up -> /api/threads ordering & standalone cache isolation
    writers.replies = [_block("SELECT SUM(amount) AS total FROM retail_sales WHERE city = 'Pune'")] * 8
    fup = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={
            "question": "What about total orders?",
            "database_id": db_id,
            "thread_id": a1["thread_id"],
            "parent_ask_id": a1["ask_id"],
        },
    ).json()
    assert fup["rows"] == [[110000.0]]

    thread_turns = client.get(f"/api/threads/{a1['thread_id']}", headers=_auth(tok1)).json()
    assert [t["ask_id"] for t in thread_turns] == [a1["ask_id"], fup["ask_id"]]

    writers.replies = [_block("SELECT COUNT(*) FROM retail_sales")] * 8
    standalone = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "What about total orders?", "database_id": db_id},
    ).json()
    assert standalone["cache_hit"] is False
    assert standalone["rows"] == [[3]]

    # 5. Ambiguous 2-meaning Ask -> inline choose with save_meaning -> reload & check knowledge
    writers.replies = (
        [_block("SELECT SUM(amount) FROM retail_sales")] * 4
        + [_block("SELECT AVG(amount) FROM retail_sales")] * 4
    )
    ambig = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "What is order value?", "database_id": db_id},
    ).json()
    assert ambig["level"] == "review" and len(ambig["options"]) == 2
    choose = client.post(
        f"/api/asks/{ambig['ask_id']}/choose",
        headers=_auth(tok1),
        json={
            "option": 1,
            "save_meaning": {
                "term": "order value",
                "definition": "Average order amount across transactions",
                "sql_hint": "AVG(amount)",
            },
        },
    )
    assert choose.status_code == 200
    reloaded = client.get(f"/api/asks/{ambig['ask_id']}", headers=_auth(tok1)).json()
    assert reloaded["review_status"] == "approved" and reloaded["chosen_option"] == 1
    kn = client.get(f"/api/knowledge?database_id={db_id}", headers=_auth(tok1)).json()
    assert any(m["term"] == "order value" for m in kn["meanings"])

    # 6. Ungrounded Ask -> reject(not_in_data) with non-contradicting checks
    ungr = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "What was customer satisfaction last month?", "database_id": db_id},
    ).json()
    assert ungr["level"] == "reject"
    assert ungr["reasons"][0]["code"] == "not_in_data"
    chk_ungr = {c["key"]: c["status"] for c in ungr["checks"]}
    assert chk_ungr["agreement"] == "fail" and chk_ungr["not_empty"] == "off"

    # 7. Investigation Ask -> save -> hourly schedule -> rerun preserves mode & appends history -> check-due
    plan = {
        "analysis_type": "trend_anomaly",
        "sql_steps": [
            {
                "step_id": "step_1",
                "title": "Monthly revenue",
                "sql": "SELECT substr(order_date, 1, 7) AS period, SUM(amount) AS total_amount FROM retail_sales GROUP BY period ORDER BY period",
            }
        ],
    }
    writers.replies = [f"```json\n{json.dumps(plan)}\n```"] * 8
    inv = client.post(
        "/api/ask",
        headers=_auth(tok1),
        json={"question": "Why did revenue drop in March?", "database_id": db_id, "mode": "investigation"},
    ).json()
    assert inv["level"] == "review" and inv["analysis_mode"] == "investigation"

    sv = client.post(
        "/api/saved",
        headers=_auth(tok1),
        json={"ask_id": inv["ask_id"], "name": "Monthly rev monitor"},
    ).json()
    assert len(sv["history"]) == 1
    sched = client.put(
        f"/api/saved/{sv['id']}/schedule",
        headers=_auth(tok1),
        json={"cadence": "hourly"},
    ).json()
    assert sched["cadence"] == "hourly" and sched["next_run_at"] is not None

    rerun = client.post(f"/api/saved/{sv['id']}/rerun", headers=_auth(tok1)).json()
    assert rerun["analysis_mode"] == "investigation"
    assert len(rerun["history"]) == 2

    state.store._run(
        "UPDATE saved SET next_run_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
        (sv["id"],),
    )
    due = client.post("/api/saved/check-due", headers=_auth(tok1)).json()
    assert due["checked"] == 1 and due["anomalies"] == 0

    # 8. Flag a trusted ask -> resolve in review queue with action='fix' & save_known_number -> recheck known number
    flagged = client.post(
        f"/api/asks/{a1['ask_id']}/flag",
        headers=_auth(tok1),
        json={"note": "Need Pune total only"},
    ).json()
    assert flagged["ok"] is True
    rev_id = flagged["review_id"]
    resolved = client.post(
        f"/api/review/{rev_id}/resolve",
        headers=_auth(tok1),
        json={
            "action": "fix",
            "sql": "SELECT SUM(amount) FROM retail_sales WHERE city = 'Pune'",
            "note": "Fixed filter to Pune",
            "save_known_number": {"name": "Pune total revenue"},
        },
    ).json()
    assert resolved["status"] == "fixed"
    kn2 = client.get(f"/api/knowledge?database_id={db_id}", headers=_auth(tok1)).json()
    known_item = next(k for k in kn2["known_numbers"] if k["name"] == "Pune total revenue")
    recheck = client.post(f"/api/knowledge/known/{known_item['id']}/recheck", headers=_auth(tok1)).json()
    assert recheck["ok"] is True and recheck["changed"] is False

    # 9. Postgres is the provider's only: an analyst gets 404. The provider
    #    gets the non-SQLite guard: 400 on /api/ask, [] on suggestions.
    assert client.post(
        "/api/ask", headers=_auth(tok1), json={"question": "How many rows?", "database_id": "pg_warehouse"},
    ).status_code == 404
    pg_ask = client.post(
        "/api/ask",
        headers=_auth(adm_tok),
        json={"question": "How many rows?", "database_id": "pg_warehouse"},
    )
    assert pg_ask.status_code == 400
    assert "PostgreSQL" in pg_ask.json()["detail"]
    pg_sugg = client.get("/api/knowledge/suggestions?database_id=pg_warehouse", headers=_auth(adm_tok))
    assert pg_sugg.status_code == 200 and pg_sugg.json() == []


def test_end_product_stream_threads_delete_and_pool_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr("verdict.engine.ingest.uploads_root", lambda: tmp_path / "uploads")
    writers = ScriptedWriters()
    pg_db = Database(
        "pg_preloaded",
        "External Postgres",
        Path("postgres"),
        "preloaded",
        engine="postgres",
        dsn="postgresql://ro:pw@localhost:5432/analytics",
    )
    state = AppState(
        store=Store(tmp_path / "app.db"),
        models=[ModelEntry("qwen", "Qwen Scripted", "openai", True)],
        preloaded=[pg_db],
        results_dir=tmp_path / "results",
        thresholds=T,
        writer_factory=writers,
        price_ask=1,
        signup_credits=1,
        uploads_enabled=True,
        cache_enabled=False,
    )
    app = create_app(state)
    with TestClient(app) as client:
        s1 = client.post(
            "/api/auth/signup",
            json={"name": "StreamOne", "email": "s1@example.com", "password": "password123"},
        )
        tok1 = s1.json()["token"]
        s2 = client.post(
            "/api/auth/signup",
            json={"name": "StreamTwo", "email": "s2@example.com", "password": "password123"},
        )
        tok2 = s2.json()["token"]

        csv_bytes = b"order_date,city,amount\n2024-01-01,Mumbai,100\n2024-02-01,Delhi,200\n"
        up = client.post(
            "/api/databases/upload",
            headers=_auth(tok1),
            files={"file": ("metrics.csv", csv_bytes, "text/csv")},
        )
        assert up.status_code == 200
        db_id = up.json()["id"]
        db_file = next(d.path for d in state.databases() if d.id == db_id)
        assert db_file.exists()

        # Streaming Ask -> SSE stage events + done payload + suggested_followups + 1 credit spent
        writers.replies = [_block("SELECT COUNT(*) FROM metrics")] * 8
        with client.stream(
            "POST",
            "/api/ask/stream",
            headers=_auth(tok1),
            json={"question": "How many rows?", "database_id": db_id},
        ) as stream_res:
            assert stream_res.status_code == 200
            raw = "".join(stream_res.iter_text())

        events = []
        for frame in raw.strip().split("\n\n"):
            ev, data = "", ""
            for line in frame.splitlines():
                if line.startswith("event:"):
                    ev = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data = line.split(":", 1)[1].strip()
            if ev and data:
                events.append((ev, json.loads(data)))

        stages = [d["stage"] for e, d in events if e == "stage"]
        assert "profiling" in stages and "generating" in stages and "executing" in stages
        done_payloads = [d for e, d in events if e == "done"]
        assert len(done_payloads) == 1
        done_ask = done_payloads[0]
        assert done_ask["level"] == "trusted"
        assert isinstance(done_ask.get("suggested_followups"), list)

        # GET /api/threads lists caller threads and hides them from another analyst
        th1 = client.get("/api/threads", headers=_auth(tok1)).json()
        assert len(th1) == 1
        assert th1[0]["thread_id"] == done_ask["thread_id"]
        assert th1[0]["turn_count"] == 1
        assert client.get("/api/threads", headers=_auth(tok2)).json() == []

        # Second streaming ask with 0 credits remaining -> SSE error event (status 402)
        with client.stream(
            "POST",
            "/api/ask/stream",
            headers=_auth(tok1),
            json={"question": "Total amount?", "database_id": db_id},
        ) as low_res:
            assert low_res.status_code == 200
            low_raw = "".join(low_res.iter_text())
        assert "event: error" in low_raw and '"status": 402' in low_raw

        # DELETE /api/databases/{id} permissions and cleanup
        # A Postgres database is the provider's only: analysts do not even see it.
        assert client.delete("/api/databases/pg_preloaded", headers=_auth(tok1)).status_code == 404
        assert client.delete(f"/api/databases/{db_id}", headers=_auth(tok2)).status_code == 404
        deleted = client.delete(f"/api/databases/{db_id}", headers=_auth(tok1))
        assert deleted.status_code == 200 and deleted.json() == {"ok": True, "id": db_id}
        assert not db_file.exists()
