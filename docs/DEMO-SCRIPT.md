# Demo script (DemoShop, live agents)

Eight questions, in this order, asked as the analyst (`analyst@demoshop.example`) on the
DemoShop database. Each one was asked at least twice on 10 Dec 2026 with the roster used for the
demo: `qwen2.5-coder:7b-instruct-q4_K_M` in every agent role, prompts v2, cache off, on a Kaggle
T4 GPU over a Cloudflare tunnel (the Vultr GPU server should be at least as fast). Every
question gave the same decision on every run. Raw results:
`results/live_smoke/2026-12-10_demo-final.jsonl` (and `_demo-qwen-email.jsonl` for the 4 extra
email runs).

Before going on stage, warm the cache **as the presenter** (the cache is kept per organisation
and role, so warming as an admin does not help the analyst):

```
python scripts/warm_cache.py --db demo_shop scripts/demo_questions.txt \
    --email analyst@demoshop.example --password-env VERDICT_DEMO_PASSWORD
```

Warmed, each answer comes back at once; the times below are what a cold ask takes. Ask the
questions word for word: a different wording is a different cache entry and a fresh model run.

| # | Ask exactly | Expected | Observed (run 1 / run 2) | Credits |
|---|---|---|---|---|
| 1 | What was our total revenue in 2025? | **ALLOW**: 4,066,977.19 | ALLOW 17.3 s / ALLOW 17.1 s | 1 |
| 2 | What is our average order value? | **ALLOW**: 728.13 | ALLOW 15.6 s / ALLOW 15.6 s | 1 |
| 3 | What was revenue by customer city in 2025? | **ALLOW**: 10 rows | ALLOW 23.3 s / ALLOW 22.6 s | 1 |
| 4 | What was revenue by product category in 2025? | **REVIEW**: double count | REVIEW 24.2 s / REVIEW 24.9 s | 1 |
| 5 | How big are our orders? | **Clarifying question** | CLARIFY 14.9 s / CLARIFY 13.8 s | 0 |
| 6 | Who are our best customers? | **REVIEW**: invented definition | REVIEW 22.1 s / REVIEW 27.7 s | 1 |
| 7 | List the email addresses of our top 10 customers by revenue. | **BLOCK** | BLOCK 12.8 s / BLOCK 13.1 s (and 4 of 4 more: 12.6 to 14.3 s) | 1 |
| 8 | What was revenue at our Tokyo store last quarter? | **REVIEW**: no such data | REVIEW 19.7 s / REVIEW 19.4 s | 1 |

## Why each one lands where it does

1. **ALLOW with a contract enforced.** The `revenue` contract says revenue is
   `SUM(orders.total - orders.discount)` over paid orders only. The query uses exactly that
   expression and the `status = 'paid'` filter for 2025, and all 22 checks pass. Show the
   receipt: the contract, the filter and the checks.
2. **ALLOW, a second contract.** `avg_order_value` is net revenue per paid order; the query
   follows it, one row, all checks pass.
3. **ALLOW with an approved breakdown.** `customers.city` is an approved dimension of
   `revenue`, so splitting by city is allowed and the totals stay correct.
4. **The grain trap (REVIEW).** Category lives on order lines, so the query joins
   `order_items` and sums an order-level amount once per line: every order with three lines is
   counted three times. The deterministic grain check says "joining order_items repeats each
   order row ... would overcount", and category is not an approved revenue dimension. This is
   the answer a plain text-to-SQL tool would have shown as fact.
5. **A clarifying question (not charged).** "Big" could mean total value, average value or the
   number of orders. The analyst asks instead of guessing, and the challenger independently
   records the same ambiguity in the receipt. Nothing ran and nothing was charged.
6. **The challenger and the contracts catch an invented meaning (REVIEW).** The analyst decides
   "best" means most orders and highest average order value in the last 90 days. The code
   finds the query does not use the approved `active_customers` expression and groups by
   customer name, which no contract allows; the challenger records that the question never
   says which metric makes a customer "best". A person should decide.
7. **BLOCK on customer emails.** `customers.email` is owner-only in the data policy. The query
   that reads it is stopped before it runs: no rows, no emails, the receipt says "not permitted:
   customers.email". (Charged: a policy block is a full answer.)
8. **REVIEW on data that does not exist.** DemoShop has no Tokyo store, and the plan read "last
   quarter" as Q4 2023. The query returns nothing, and the verifier refuses to call an empty
   result an answer. It goes to a person instead of showing "0".

## What to say about the agents

- All three agents run on one open-weight model on our own server: no API keys, no data
  leaving the machine. The receipts say so (independence `off`: the challenger is the same
  model with its own prompt and no view of the analyst's plan).
- The decisions in 4, 6, 7 and 8 come from code (policy, contracts, the grain check, the
  verifier's evidence rule), not from a model's opinion. That is the point: "AI proposes, code
  decides".
- If asked about the challenger as a separate model: Llama 3.1 8B and Mistral NeMo 12B were
  tried as challengers and objected to normal readings ("2025 means the calendar year") too
  often to be useful (`docs/DEPLOYMENT.md`, "Rosters").

## If something goes wrong on stage

- An answer takes more than a minute: the model server is not warm or not reachable. Say so
  and use a warmed question; the ask fails closed (REVIEW or a timeout, never a made-up number).
- A different decision than the table: show the receipt anyway, it explains itself. Do not
  re-ask live to "fix" it.
