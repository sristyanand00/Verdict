"""Which model plays which agent role, and the policy that constrains the choice.

The analyst, the independent challenger and the evidence verifier can each run
on a different model, and on a different vendor where the customer's policy
permits. Where the choice comes from, first match wins:

1. the org's active intelligence profile (verdict/intelligence/profiles.py);
2. the deployment defaults (VERDICT_AGENT_ANALYST_MODEL, ..._CHALLENGER_MODEL,
   ..._VERIFIER_MODEL);
3. the model the request asked for.

Nothing is chosen silently: the resolved roster (model and vendor per role) is
recorded in every receipt and response, and ``independence_check`` turns the
policy's independence requirement into a trust check:

* required and met     -> passed
* required and not met -> failed, severity review  (the answer goes to REVIEW)
* not required         -> skipped, naming the shared model, so it is visible

A configuration that breaks the policy (a vendor the org does not allow, an
unknown or Arena-only model, result rows to a non-private verifier when the
policy forbids it) raises ``RosterError``: the run is refused rather than
quietly downgraded to a less secure setup.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from verdict.engine.trust import Check, failed, passed, skipped

Role = Literal["analyst", "challenger", "verifier"]
ROLES: tuple[Role, ...] = ("analyst", "challenger", "verifier")
Independence = Literal["off", "challenger", "all"]


class RosterError(ValueError):
    """The agent configuration breaks the org's policy, or names a model that cannot be used."""


@dataclass(frozen=True)
class RosterPolicy:
    """``independence``: "challenger" needs Agent 2 on a different model from Agent 1;
    "all" needs three different models. ``allowed_vendors``: None allows any.
    ``rows_to_private_only``: the verifier sees result rows, so it must be a private model."""

    independence: Independence = "off"
    allowed_vendors: frozenset[str] | None = None
    rows_to_private_only: bool = False


def vendor_of(m: object) -> str:
    """Who runs the model: an explicit ``vendor``, else read from its kind and address."""
    explicit = str(getattr(m, "vendor", "") or "").strip().lower()
    if explicit:
        return explicit
    kind = getattr(m, "kind", "")
    if kind == "fixed":
        return "test"
    if kind == "gemini":
        return "google"
    host = (urlsplit(str(getattr(m, "base_url", "") or "")).hostname or "").lower()
    if not host:
        return "unknown"
    if host == "api.openai.com" or host.endswith(".openai.com"):
        return "openai"
    if host.endswith("groq.com"):
        return "groq"
    if host.endswith("anthropic.com"):
        return "anthropic"
    if host in ("localhost", "host.docker.internal") or host.endswith((".local", ".internal")):
        return "self-hosted"
    try:
        if ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback:
            return "self-hosted"
    except ValueError:
        pass
    return host


@dataclass(frozen=True)
class Roster:
    analyst: object
    challenger: object
    verifier: object
    source: str                       # "profile v3", "deployment", "request"
    policy: RosterPolicy

    def model(self, role: Role) -> object:
        return getattr(self, role)

    def describe(self) -> dict:
        """For receipts and responses: model, vendor and privacy per role."""
        return {
            "source": self.source,
            "independence": self.policy.independence,
            "roles": {r: {"model": getattr(self.model(r), "id", "?"), "vendor": vendor_of(self.model(r)),
                          "private": bool(getattr(self.model(r), "private", False))} for r in ROLES},
        }

    def distinct_models(self) -> int:
        return len({getattr(self.model(r), "id", "?") for r in ROLES})


def resolve_roster(
    lookup: Callable[[str], object | None], requested: object, configured: Mapping[str, str],
    policy: RosterPolicy, source: str,
) -> Roster:
    """``configured``: role -> model id (missing roles use ``requested``)."""
    chosen: dict[str, object] = {}
    for role in ROLES:
        mid = (configured.get(role) or "").strip()
        m = lookup(mid) if mid else requested
        if m is None:
            raise RosterError(f"the {role} model {mid!r} is not configured on this server")
        # A configured role may not name an Arena-only model; the requested model was
        # already accepted by its caller (Ask refuses Arena-only models, the Arena uses them).
        if mid and getattr(m, "arena_only", False):
            raise RosterError(f"the {role} model {getattr(m, 'id', mid)!r} is for the Model Arena only")
        vendor = vendor_of(m)
        if policy.allowed_vendors is not None and vendor not in policy.allowed_vendors:
            raise RosterError(f"the {role} model {getattr(m, 'id', mid)!r} runs at {vendor!r}, "
                              "which this organization's policy does not allow")
        chosen[role] = m
    if policy.rows_to_private_only and not getattr(chosen["verifier"], "private", False):
        raise RosterError("the verifier sees result rows, and this organization's policy sends rows "
                          f"only to private models; {getattr(chosen['verifier'], 'id', '?')!r} is not private")
    return Roster(chosen["analyst"], chosen["challenger"], chosen["verifier"], source, policy)


def independence_check(roster: Roster) -> Check:
    a, c, v = (getattr(roster.model(r), "id", "?") for r in ROLES)
    need = roster.policy.independence
    if need == "off":
        shared = "all three agents use" if a == c == v else "agents use"
        detail = f"{shared} {', '.join(sorted({a, c, v}))}; independence is not required by policy"
        return skipped("agent_independence", "agent", detail)
    ok = (c != a) if need == "challenger" else roster.distinct_models() == 3
    detail = f"analyst {a}, challenger {c}, verifier {v}"
    if ok:
        return passed("agent_independence", "agent", detail)
    want = "the challenger on a different model from the analyst" if need == "challenger" \
        else "three different models"
    return failed("agent_independence", "agent", f"policy needs {want}; {detail}", "review")


def parse_vendors(raw: str | Iterable[str] | None) -> frozenset[str] | None:
    """"openai, self-hosted" -> frozenset; empty or None -> None (any vendor)."""
    if raw is None:
        return None
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out = frozenset(v.strip().lower() for v in items if v and v.strip())
    return out or None
