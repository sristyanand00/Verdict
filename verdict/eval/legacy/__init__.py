"""The retired agreement-voting engine, kept only for offline evaluation.

Before Phase 4, /api/ask wrote the SQL n times, ran every attempt, grouped equal
results and set a green/yellow/red level from how many attempts agreed
(``agreement``, ``thresholds.json``). The product now decides with the
deterministic trust engine (``verdict.engine.trust``) over the three agents
(``verdict.agents``), and nothing in ``verdict.api``, ``verdict.agents``,
``verdict.trust`` or ``verdict.store`` imports this package.

It stays because the published trust-run numbers (``scripts/trust_run.py``,
``verdict.eval.trust_run``) and the v1 regression gate (``scripts/eval_v1.py``,
``verdict.eval.v1_suite``) measure this engine. Imports go one way only: this
package uses ``verdict.engine`` and ``verdict.verifier``; they never use it.
"""
