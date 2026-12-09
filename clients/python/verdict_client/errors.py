"""Exceptions raised by the Verdict client.

Every error is a :class:`VerdictError`. An HTTP error carries the status code,
the server's ``detail`` and the ``X-Request-ID`` to quote when reporting it.
Messages never contain the API key: the client removes it from any text it puts
in an exception.
"""

from __future__ import annotations

from typing import Any


class VerdictError(Exception):
    """Base class: any failure of a Verdict call."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: Any = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        #: the server's ``detail`` field (a string, or a list/dict for validation errors)
        self.detail = detail
        #: the server's ``X-Request-ID`` for this call; quote it when reporting a problem
        self.request_id = request_id

    def __str__(self) -> str:
        parts = [self.message]
        if self.status_code is not None:
            parts.insert(0, f"HTTP {self.status_code}:")
        if self.request_id:
            parts.append(f"(request id {self.request_id})")
        return " ".join(parts)


class AuthError(VerdictError):
    """401 (missing, wrong or expired credential) or 403 (not allowed)."""


class PaymentRequired(VerdictError):
    """402: the org has no credits left for this call (``ask`` only)."""


class NotFound(VerdictError):
    """404: unknown id, or one the caller's org may not see."""


class Conflict(VerdictError):
    """409: the item is in a state that refuses this change."""


class ValidationError(VerdictError):
    """422 from the server, or a request the client refused before sending it."""


class RateLimited(VerdictError):
    """429 after the client's retries ran out."""

    def __init__(self, message: str, *, retry_after: float | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        #: seconds the server asked to wait (``Retry-After``), if it said
        self.retry_after = retry_after


class ServerError(VerdictError):
    """5xx: the server failed (500), is busy or has no model (503), or timed out (504)."""

    def __init__(self, message: str, *, retry_after: float | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.retry_after = retry_after


class ConnectionFailed(VerdictError):
    """The server could not be reached, or did not answer within the timeout."""


def error_for_status(status: int) -> type[VerdictError]:
    if status in (401, 403):
        return AuthError
    if status == 402:
        return PaymentRequired
    if status == 404:
        return NotFound
    if status == 409:
        return Conflict
    if status == 422:
        return ValidationError
    if status == 429:
        return RateLimited
    if status >= 500:
        return ServerError
    return VerdictError
