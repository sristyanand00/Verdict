"""Which org (tenant) the current store call acts for.

The PostgreSQL store copies the scope into each transaction
(``app.current_org_id`` / ``app.platform_access``), where row-level security
policies read it. The SQLite store has no RLS and ignores the scope; there,
tenancy is enforced by the application checks alone.

No scope means no rows: an RLS policy with an empty ``app.current_org_id``
matches nothing. A code path that forgets to set a scope fails closed.

How the scope gets set:

* A request: ``ScopeMiddleware`` gives each request an empty holder, and the
  login dependency (``current_user``) fills it with ``scope_for_user(user)``.
  A holder, not a plain context variable, because FastAPI runs sync
  dependencies in a copy of the request's context: a variable set there would
  not reach the endpoint, while a change to a shared holder does.
* Worker threads: start them with ``contextvars.copy_context().run`` so they
  see the request's holder.
* Internal jobs, login and session lookups: ``use_scope(SYSTEM)`` or the
  ``Store`` methods marked ``@system``.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar


@dataclass(frozen=True)
class Scope:
    """``org_id``: the one org whose rows are visible. ``platform``: every org's
    rows (the provider's panel and internal jobs)."""

    org_id: str | None = None
    platform: bool = False


#: Internal callers: login, session lookups, scheduled jobs, the first admin.
SYSTEM = Scope(platform=True)

_override: ContextVar[Scope | None] = ContextVar("verdict_scope", default=None)
_holder: ContextVar[list[Scope | None] | None] = ContextVar("verdict_scope_holder", default=None)


def current_scope() -> Scope | None:
    """The scope set by ``use_scope``, else the request's, else None."""
    s = _override.get()
    if s is not None:
        return s
    h = _holder.get()
    return h[0] if h else None


@contextmanager
def use_scope(scope: Scope) -> Iterator[None]:
    token = _override.set(scope)
    try:
        yield
    finally:
        _override.reset(token)


def bind_request_scope(scope: Scope) -> None:
    """Set the scope for the rest of this request (see the module docstring).

    Raises RuntimeError outside a request (no ScopeMiddleware holder): setting
    the scope on the context instead could never be reset and would pin one
    caller's scope, possibly the provider's, on whatever ran there next. Code
    outside a request uses ``use_scope``.
    """
    h = _holder.get()
    if h is None:
        raise RuntimeError("bind_request_scope outside a request; use use_scope() instead")
    h[0] = scope


def current_org_id() -> str:
    """The current scope's org id, or '' when there is none."""
    s = current_scope()
    return (s.org_id or "") if s else ""


def scope_for_user(user: dict) -> Scope:
    """The provider sees every org; anyone else only their own."""
    if user.get("role") == "admin":
        return Scope(org_id=user.get("org_id"), platform=True)
    return Scope(org_id=user.get("org_id"))


F = TypeVar("F", bound=Callable[..., Any])


def system(fn: F) -> F:
    """Run a store method with the SYSTEM scope (for lookups made before the
    caller's org is known, such as finding the user behind a login token)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with use_scope(SYSTEM):
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


class ScopeMiddleware:
    """Pure ASGI middleware: one empty scope holder per request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = _holder.set([None])
        try:
            await self.app(scope, receive, send)
        finally:
            _holder.reset(token)
