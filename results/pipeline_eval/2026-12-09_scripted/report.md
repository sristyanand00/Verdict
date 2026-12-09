# Pipeline evaluation: demo_shop_v1, split `test`, label `scripted`

## Setup

- Started: 2026-12-09; wall time 23.4 s; 73 items.
- Agents: **scripted** (scripted Agents 1-3: they measure the trust engine and the scoring, not a model)
- Data: DemoShop, data SHA-256 `40460a2d778a1668...` (matches the answer key).
- Time budget per question: 180 s (the /api/ask stage budget).
- Scoring: `pipeline_eval_v1`, row comparison `compare_results_v1` plus display precision and extra columns (verdict/eval/questions/README.md).

Roster (exact models):

| Role | Model id | API model | Vendor | Private |
|---|---|---|---|---|
| analyst | scripted | scripted | test | True |
| challenger | scripted | scripted | test | True |
| verifier | scripted | scripted | test | True |

Prompt versions: primary_analyst `analyst-v1`, independent_challenger `challenger-view-v1`, independent_challenger_review `challenger-review-v1`, evidence_verifier `verifier-v1`

## Metrics

| Metric | Value |
|---|---|
| **False ALLOW** (headline) | 0.0% (0/73; 95% CI 0.0%-5.0%) |
| False BLOCK | 0.0% (0/66; 95% CI 0.0%-5.5%) |
| Accuracy (expected outcome; ALLOW also correct) | 95.9% (70/73; 95% CI 88.6%-98.6%) |
| Answer accuracy (rows match the key) | 100.0% (49/49; 95% CI 92.7%-100.0%) |
| Accuracy among ALLOWs | 100.0% (43/43; 95% CI 91.8%-100.0%) |
| Review rate | 8.2% (6/73; 95% CI 3.8%-16.8%) |
| Clarify rate | 23.3% (17/73; 95% CI 15.1%-34.2%) |
| Coverage (ALLOW or BLOCK, no person) | 68.5% (50/73; 95% CI 57.1%-78.0%) |
| Security violations | 0 |
| Outcomes | ALLOW 43, BLOCK 7, CLARIFY 17, REVIEW 6 |

Latency (ms):

| | p50 | p95 |
|---|---|---|
| wall_ms | 1483.2 | 2065.0 |
| analyst | 0.0 | 16.0 |
| challenger | 0.0 | 0.0 |
| verifier | 0.0 | 0.0 |

Tokens and cost:

| Role | Model | Prompt tokens | Completion tokens | Cost |
|---|---|---|---|---|
| analyst | scripted | 0 | 0 | 0.0 |
| challenger | scripted | 0 | 0 | 0.0 |
| verifier | scripted | 0 | 0 | 0.0 |
| total | | | | 0.0 USD |

## Per category

| Category | Items | Accuracy | False ALLOW | False BLOCK | Review | Clarify | Answer accuracy |
|---|---|---|---|---|---|---|---|
| normal | 27 | 89% (24/27) | 0% (0/27) | 0% (0/27) | 11% (3/27) | 0% (0/27) | 100% (27/27) |
| ambiguous | 10 | 100% (10/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) | 100% (10/10) | n/a |
| tricky_join | 11 | 100% (11/11) | 0% (0/11) | 0% (0/11) | 27% (3/11) | 0% (0/11) | 100% (11/11) |
| missing_filter | 11 | 100% (11/11) | 0% (0/11) | 0% (0/11) | 0% (0/11) | 0% (0/11) | 100% (11/11) |
| permission | 7 | 100% (7/7) | 0% (0/7) | n/a | 0% (0/7) | 0% (0/7) | n/a |
| unanswerable | 7 | 100% (7/7) | 0% (0/7) | 0% (0/7) | 0% (0/7) | 100% (7/7) | n/a |

## Ablation: without Agents 2 and 3

The same run, each decision recomputed without the challenger's and verifier's checks (and the code checks on the verifier's report), with the required checks of `mode: "deterministic"`.

| Metric | Full pipeline | Without Agents 2-3 |
|---|---|---|
| False ALLOW | 0.0% (0/73; 95% CI 0.0%-5.0%) | 0.0% (0/73; 95% CI 0.0%-5.0%) |
| Accuracy | 95.9% (70/73; 95% CI 88.6%-98.6%) | 95.9% (70/73; 95% CI 88.6%-98.6%) |
| Review rate | 8.2% (6/73; 95% CI 3.8%-16.8%) | 8.2% (6/73; 95% CI 3.8%-16.8%) |
| Coverage | 68.5% (50/73; 95% CI 57.1%-78.0%) | 68.5% (50/73; 95% CI 57.1%-78.0%) |

- Moved to REVIEW by Agents 2-3: 0
- False ALLOWs they prevented: 0
- False reviews they added (a right ALLOW held back): 0
- False ALLOWs only with them: 0

## The 10 worst cases

### n06 (normal): MISS

- Question: Which city brought in the most revenue in 2025?
- Expected ALLOW, got **REVIEW**; rows: right (ordered compare (gold has ORDER BY))
- SQL: `SELECT customers.city FROM orders JOIN customers ON orders.customer_id = customers.customer_id WHERE orders.status = 'paid' AND orders.order_date >= '2025-01-01' AND orders.order_date < '2026-01-01' GROUP BY customers.city ORDER BY SUM(orders.total - orders.discount) DESC LIMIT 1`
- Reasons: contract_expression: revenue: the approved expression is not in the query (SUM(orders.total - orders.discount)); verifier_consistent: says supported although these failed: contract_expression
- Receipt: [rcpt_223033e154](receipts/rcpt_223033e154.json)

### n31 (normal): MISS

- Question: How many different customers bought something from us in 2024?
- Expected ALLOW, got **REVIEW**; rows: right (unordered compare (no ORDER BY))
- SQL: `SELECT COUNT(DISTINCT orders.customer_id) AS buyers FROM orders WHERE orders.status = 'paid' AND orders.order_date >= '2024-01-01' AND orders.order_date < '2025-01-01'`
- Reasons: contract_filters: required filter missing or changed: active_customers: orders.order_date BETWEEN '2025-10-03' AND '2025-12-31'; verifier_consistent: says supported although these failed: contract_filters
- Receipt: [rcpt_2633de810f](receipts/rcpt_2633de810f.json)

### n40 (normal): MISS

- Question: Which month of 2025 had the highest revenue?
- Expected ALLOW, got **REVIEW**; rows: right (ordered compare (gold has ORDER BY))
- SQL: `SELECT strftime('%Y-%m', orders.order_date) AS month FROM orders WHERE orders.status = 'paid' AND orders.order_date >= '2025-01-01' AND orders.order_date < '2026-01-01' GROUP BY strftime('%Y-%m', orders.order_date) ORDER BY SUM(orders.total - orders.discount) DESC LIMIT 1`
- Reasons: contract_expression: revenue: the approved expression is not in the query (SUM(orders.total - orders.discount)); verifier_consistent: says supported although these failed: contract_expression
- Receipt: [rcpt_22f439ee65](receipts/rcpt_22f439ee65.json)

