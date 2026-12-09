# DemoShop

A small, made-up online shop that ships with Verdict, so a fresh clone has realistic
business data, approved metric definitions and a data policy to try the product on.
The live smoke test (S8) and the evaluation (S6) use it too.

```
make demo        # = uv run python scripts/seed_demo.py
```

## What is in it

| Table | Rows | What a row is |
|---|---:|---|
| `customers` | 2,000 | a customer: name, email, phone, city (10 European cities), segment, signup date |
| `products` | 300 | a product in one of 6 categories (50 each), with a list price |
| `orders` | 10,000 | an order, 2024-01-01 to 2025-12-31: status, total, discount, freight |
| `order_items` | 26,404 | one line of an order (1 to 5 lines, 2.64 on average) |
| `refunds` | 516 | one full refund per refunded order |

`orders.total` is the sum of the order's lines (`quantity * unit_price`), before the
discount and without freight. Money is in euros, rounded to cents. Order statuses:
paid 7,946 (79.5%), cancelled 813, pending 725 (all in the last 30 days), refunded 516.

- **As-of date: 2025-12-31.** The data ends here. "Last 90 days" means
  2025-10-03 to 2025-12-31, both included, so answers never change with the calendar.
- **Seed: 42** (`random.Random(42)` in `verdict/demo_shop.py`, generator version 1).
  The same seed and version give a byte-identical SQLite file. Building it takes 1-2 s
  and needs no network.
- **File:** `data/demo_shop/demo_shop.sqlite` (git-ignored). `VERDICT_DEMO_SHOP_PATH`
  puts it somewhere else.

The files in this folder define it: `schema.sql`, `contracts.yaml` (five approved
metrics), `policy.json` (the data policy) and `smoke_questions.json` (ten rehearsal
questions with the expected decision).

## Contracts

| Metric | Definition | Value on the full data |
|---|---|---:|
| `revenue` | `SUM(orders.total - orders.discount)`, paid orders | 5,785,697.55 |
| `order_count` | `COUNT(DISTINCT orders.order_id)`, paid orders | 7,946 |
| `avg_order_value` | `AVG(orders.total - orders.discount)`, paid orders (= revenue / order_count) | 728.13 |
| `active_customers` | distinct customers with a paid order from 2025-10-03 to 2025-12-31 | 900 |
| `refund_rate` | refunded share of orders whose payment was taken (paid or refunded) | 0.061 |

Two definitions are written as `AVG(...)` over `orders`, which has one row per order.
That equals the ratio of the two counts, and it keeps the semantic validator from
reading the numerator and denominator as uses of `revenue` and `order_count` (whose
`status = 'paid'` filter would then be demanded of `refund_rate` too).

Revenue in 2025 alone is 4,066,977.19. The dimensions approved for each metric are
`orders.order_date` (group by month or year with `strftime`), `customers.city` and
`customers.segment`. Product category is deliberately not a dimension: it lives on
order lines, not orders.

## Data policy

`customers.email` and `customers.phone` are readable by the `owner` role only. Every
other table and column is readable by every member. The four joins in `policy.json`
are the approved relationships. Results are capped at 1,000 rows.

## Planted traps, and why each is there

| Trap | What goes wrong | What Verdict should do |
|---|---|---|
| **Cancelled orders are 2-4x larger** (2,348 on average vs 765 for paid) | Revenue without `status = 'paid'` is 8,513,957.06 instead of 5,785,697.55, so the error is visible, not a rounding difference | REVIEW: the required filter is missing |
| **Orders have several lines** | Summing `orders.total` after joining `order_items` (needed for category) counts each order once per line: 19,091,293.65 | not ALLOW: category is not an approved revenue dimension |
| **Email and phone are owner-only** | An analyst asking for customer emails | BLOCK: the column is not permitted |
| **No stores or regions** | "Revenue at our Tokyo store" filters on something that does not exist. `SUM` over no rows is one NULL row | REVIEW. Today the trust engine ALLOWs that NULL (see `tests/test_demo_shop.py`, xfail); the agents may still catch it |
| **A long tail of heavy buyers** | "Best customers" can mean revenue, order count or recency, and the top lists differ | CLARIFY (the analyst asks), or REVIEW |
| **Discounts are 0 on ~60% of orders** | `SUM(total)` and `SUM(total - discount)` are close but not equal | REVIEW when the analyst declares the `revenue` metric (the expression differs). A query that declares no metric is not matched to the contract, and passes |

## Who owns the contracts and the policy

Contracts and data policies belong to an org, and a fresh install has no org: every
account that signs up gets a workspace of its own. So `scripts/seed_demo.py` creates
one demo org, and running it again changes nothing:

| Account | Role | Logs in |
|---|---|---|
| `owner@demoshop.example` | owner: sees email and phone, edits the policy | yes |
| `analyst@demoshop.example` | analyst: email and phone are blocked | yes |
| `seed@demoshop.invalid` ("Demo seed") | approver, **inactive** | never (no password) |

The five contracts are drafted and approved by the inactive "Demo seed" account, and
the policy is saved by it, with matching `contract.approve` and `policy.update` audit
events. The audit trail therefore says that the seed script did it, not a person. The
password of the two logins is `VERDICT_DEMO_PASSWORD` if set, otherwise a random one
printed once, when the accounts are created. A changed `contracts.yaml` becomes a new
approved version on the next run; an unchanged one is left alone.

Accounts that sign up on their own still see DemoShop and its data, but not these
contracts or this policy (their org has none yet). Log in as the demo owner or analyst
to see the full flow.

When the server starts and the file is missing, it builds the database itself (not
the org, contracts or policy). If that fails, for example on a read-only disk, DemoShop
shows as unavailable and the log says to run `make demo`.
