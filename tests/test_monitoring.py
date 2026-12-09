"""docker/monitoring: the alert rules and the dashboard use metrics that exist, and cover what ops needs."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from verdict.api.observability import BUCKETS, COUNTERS, METRICS, POOL_GAUGES
from verdict.api.state import DEFAULT_ASK_TIMEOUT_S

ROOT = Path(__file__).resolve().parent.parent
MON = ROOT / "docker" / "monitoring"
HIST = "verdict_http_request_duration_seconds"
#: Every series /metrics can expose.
EXPOSED = set(COUNTERS) | {g for g, _ in POOL_GAUGES.values()} | {f"{HIST}_{s}" for s in ("bucket", "sum", "count")}


def _rules() -> list[dict]:
    doc = yaml.safe_load((MON / "rules" / "verdict.yml").read_text(encoding="utf-8"))
    return [r for g in doc["groups"] for r in g["rules"]]


def _dashboard() -> dict:
    return json.loads((MON / "grafana" / "dashboards" / "verdict-overview.json").read_text(encoding="utf-8"))


def _exprs() -> list[str]:
    out = [r["expr"] for r in _rules()]
    for p in _dashboard()["panels"]:
        out += [t["expr"] for t in p.get("targets", [])]
    return out


def test_rules_and_dashboard_use_only_metrics_that_exist():
    recorded = {r["record"] for r in _rules() if "record" in r}
    for expr in _exprs():
        for name in re.findall(r"\bverdict_[a-z_]+", expr):
            assert name in EXPOSED, f"{name} (in {expr!r}) is not a Verdict metric"
        for name in re.findall(r"\bverdict:[a-z0-9_:]+", expr):
            assert name in recorded, f"{name} is not a recording rule"


def test_the_alerts_ops_asked_for_exist():
    alerts = {r["alert"]: r for r in _rules() if "alert" in r}
    for name in ("VerdictHighErrorRate", "VerdictAskLatencyOverBudget", "VerdictReviewRateSpike",
                 "VerdictNotReady", "VerdictAgentErrorRate"):
        assert name in alerts, name
        assert alerts[name]["labels"]["severity"] in ("page", "ticket")
    assert "rate7d" in alerts["VerdictReviewRateSpike"]["expr"]                  # against the 7-day baseline
    assert "by (agent)" in alerts["VerdictAgentErrorRate"]["expr"]               # per role
    assert 'job="verdict-ready"' in alerts["VerdictNotReady"]["expr"]


def test_the_ask_budget_rule_matches_the_default_timeout_and_the_buckets_reach_it():
    budget = next(r for r in _rules() if r.get("record") == "verdict:ask_budget_seconds")
    assert budget["expr"].strip() == f"vector({DEFAULT_ASK_TIMEOUT_S:g})"
    assert max(BUCKETS) > DEFAULT_ASK_TIMEOUT_S        # a p95 above the budget is measurable


def test_the_dashboard_covers_requests_decisions_agents_databases_pool_and_audit():
    d = _dashboard()
    assert d["uid"] == "verdict-overview"
    text = " ".join(_exprs())
    for needle in ("verdict_http_requests_total", HIST, "verdict_trust_decisions_total", "verdict_agent_calls_total",
                   "verdict_agent_seconds_total", "verdict_db_queries_total", "verdict_db_pool_size",
                   "verdict_audit_write_failures_total", "verdict_asks_cancelled_total", "probe_success"):
        assert needle in text, needle
    ds = yaml.safe_load((MON / "grafana" / "provisioning" / "datasources" / "prometheus.yml").read_text())
    uid = ds["datasources"][0]["uid"]
    assert all(p["datasource"]["uid"] == uid for p in d["panels"] if "datasource" in p)


def test_prometheus_scrapes_metrics_with_the_token_and_probes_ready():
    cfg = yaml.safe_load((MON / "prometheus.yml").read_text(encoding="utf-8"))
    jobs = {j["job_name"]: j for j in cfg["scrape_configs"]}
    assert jobs["verdict"]["metrics_path"] == "/metrics"
    assert jobs["verdict"]["authorization"]["credentials_file"] == "/prometheus/metrics_token"
    assert jobs["verdict-ready"]["static_configs"][0]["targets"] == ["http://verdict:8000/ready"]


def test_the_monitoring_compose_file_binds_to_localhost_and_needs_a_grafana_password():
    doc = yaml.safe_load((ROOT / "docker-compose.monitoring.yml").read_text(encoding="utf-8"))
    for svc in ("prometheus", "grafana"):
        assert all(p.startswith("127.0.0.1:") for p in doc["services"][svc]["ports"]), svc
    assert ":?" in doc["services"]["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"]
    for svc in doc["services"].values():
        image = svc.get("image", "")
        assert not image or (":" in image and not image.endswith(":latest")), image   # pinned


@pytest.mark.parametrize("name", ["verdict_asks_cancelled_total"])
def test_new_metrics_are_rendered(name):
    METRICS.reset()
    METRICS.inc(name, ("client",))
    assert f'{name}{{reason="client"}} 1' in METRICS.render()
