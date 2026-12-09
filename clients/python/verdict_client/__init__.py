"""Python client for Verdict, the trust layer for AI-generated analytics.

    from verdict_client import VerdictClient

    client = VerdictClient("https://verdict.example.com", api_key="vk_...")
    v = client.verify(question="Net revenue last quarter?", sql="SELECT ...",
                      database_id="demo_shop", mode="deterministic")
    print(v.decision, v.receipt_id)
"""

from verdict_client.client import AsyncVerdictClient, VerdictClient
from verdict_client.errors import (
    AuthError,
    Conflict,
    ConnectionFailed,
    NotFound,
    PaymentRequired,
    RateLimited,
    ServerError,
    ValidationError,
    VerdictError,
)
from verdict_client.models import (
    AskRequest,
    AskResult,
    Candidate,
    Check,
    Database,
    Receipt,
    VerifyRequest,
    VerifyResult,
)

__version__ = "0.1.0"

__all__ = [
    "AskRequest",
    "AskResult",
    "AsyncVerdictClient",
    "AuthError",
    "Candidate",
    "Check",
    "Conflict",
    "ConnectionFailed",
    "Database",
    "NotFound",
    "PaymentRequired",
    "RateLimited",
    "Receipt",
    "ServerError",
    "ValidationError",
    "VerdictClient",
    "VerdictError",
    "VerifyRequest",
    "VerifyResult",
    "__version__",
]
