# verdict-client

A small typed Python client for [Verdict](../../README.md), the trust layer for AI-generated analytics.

Its main use is **verifying another AI's work**: your own agent sends a question and the SQL it wrote, and Verdict answers `ALLOW`, `REVIEW` or `BLOCK` with the checks behind the decision and the id of an immutable receipt. It can also ask Verdict's own analyst, read receipts and list databases.

It depends only on `httpx` and `pydantic` (v2). Python 3.10 or newer.

## Install

From this repository (the package is not on PyPI yet):

```bash
pip install ./clients/python            # or: uv pip install ./clients/python
```

## Quickstart

You need an API key (`vk_...`). An org owner makes one in Verdict under Organization → API keys (`POST /api/org/api-keys`); the key acts with the role chosen then (`analyst` can verify).

```python
import os
from verdict_client import VerdictClient

with VerdictClient("http://localhost:8000", api_key=os.environ["VERDICT_API_KEY"]) as client:
    v = client.verify(
        question="How many orders are there?",
        sql="SELECT COUNT(*) AS n FROM orders",
        database_id="demo_shop",
        mode="deterministic",          # no model needed; "full" (default) adds the agent checks
    )
    print(v.decision, v.summary)       # e.g. ALLOW  All required checks passed (11 checks).
    for c in v.failed_checks:
        print(" -", c.name, c.detail)
    print(client.receipt(v.receipt_id).payload_sha256)
```

Use the answer only when `v.decision == "ALLOW"` (`v.allowed`). `REVIEW` means a person must look at it first (`v.requires_human_review`); `BLOCK` means do not use it. The response never contains the query's rows.

## What it covers

| Method | Endpoint | Returns |
|---|---|---|
| `verify(question, sql, database_id, *, metric_ids=None, mode="full", context=None)` | `POST /v1/verify` | `VerifyResult`: `decision`, `summary`, `reasons`, `checks` (`name`, `category`, `status`, `severity`, `detail`), `requires_human_review`, `receipt_id`, `verification_id`, `mode`, `latency_ms` |
| `ask(question, database_id=None, *, model=None, thread_id=None, parent_ask_id=None, mode="auto")` | `POST /api/ask` | `AskResult` (Verdict's own analyst; costs credits when answered) |
| `get_ask(ask_id)` | `GET /api/asks/{id}` | `AskResult` |
| `receipt(receipt_id)` | `GET /api/receipts/{id}` | `Receipt` |
| `databases()` | `GET /api/databases` | `list[Database]` |

- `metric_ids`: approved metrics the SQL claims to compute; Verdict then checks it against their contracts.
- `mode="full"` also runs Verdict's independent challenger and evidence verifier. It needs a model on the server (503 otherwise) and can take minutes, so the default timeout is 300 s (`timeout=`).
- `context`: up to 10 string labels for your own records (stored in the receipt).
- Your org and role come only from the API key; there is no org parameter.

Field names are the server's, unchanged (see [docs/API.md](../../docs/API.md)). Response models keep fields a newer server adds (`v.model_extra`); request models refuse unknown fields.

## Errors

Every error is a `VerdictError` with `status_code`, `detail` (the server's) and `request_id` (quote it when reporting a problem):

| Exception | When |
|---|---|
| `AuthError` | 401 (wrong or expired key) or 403 (not allowed) |
| `PaymentRequired` | 402, no credits left (`ask` only) |
| `NotFound` | 404, also for an id your org may not see |
| `Conflict` | 409 |
| `ValidationError` | 422 from the server, or a bad argument caught before sending |
| `RateLimited` | 429 after the retries ran out (`retry_after`) |
| `ServerError` | 5xx: failure (500), busy or no model (503), time limit (504) |
| `ConnectionFailed` | could not connect, or no answer within `timeout` |

```python
from verdict_client import VerdictClient, AuthError, RateLimited, ServerError, VerdictError

try:
    v = client.verify(question=q, sql=sql, database_id="demo_shop", mode="full")
except AuthError:
    ...                       # check VERDICT_API_KEY
except (RateLimited, ServerError) as e:
    ...                       # try later; e.retry_after may say when
except VerdictError as e:
    print(e.status_code, e, e.request_id)
```

Retries: only 429 and 503 are retried (default `max_retries=2`), waiting what `Retry-After` says (capped by `max_retry_wait=60`) or else 1 s, 2 s, ... with jitter. Nothing else is retried, never a 422.

The API key is never logged and never appears in exception messages or `repr(client)`.

## Async

`AsyncVerdictClient` has the same methods and models:

```python
import asyncio, os
from verdict_client import AsyncVerdictClient

async def main() -> None:
    async with AsyncVerdictClient("http://localhost:8000", api_key=os.environ["VERDICT_API_KEY"]) as client:
        v = await client.verify(question="How many orders are there?",
                                sql="SELECT COUNT(*) AS n FROM orders",
                                database_id="demo_shop", mode="deterministic")
        print(v.decision)

asyncio.run(main())
```

## Development

```bash
uv run --directory clients/python --extra dev pytest          # unit tests, no server needed
uv run --directory clients/python --extra dev ruff check .
uv run --directory clients/python --extra dev mypy
uv build --directory clients/python                           # sdist and wheel into clients/python/dist/
```

The integration test runs only when `VERDICT_SDK_LIVE_URL` and `VERDICT_SDK_LIVE_KEY` are set; it calls `POST /v1/verify` in deterministic mode on a real server (database `VERDICT_SDK_LIVE_DB`, default `demo_shop`).
