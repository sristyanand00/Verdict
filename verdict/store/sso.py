"""Single sign-on rows in the app database (migration 0004).

    sso_identities     (provider, subject) -> user: the link made at the first SSO
                       login. Later logins match on ``sub``, never on email alone.
    org_sso_settings   per org: auto-join role for verified domains, "require SSO"
                       and the owners' break-glass password.
    org_domains        email domains an org claims; ``verified_at`` is set once a
                       DNS TXT record proves the org controls the domain. A domain
                       is verified for at most one org.
    org_invites        an email invited into an org with a role (used at SSO login).
    sso_logins         one row per started login: hashed state, the nonce, the PKCE
                       verifier and the hashed browser cookie. Deleted on use.
    sso_handoffs       a one-time code (hashed) the browser trades for a session
                       right after the callback. Deleted on use, lives 60 seconds.

Login-time lookups run with the SYSTEM scope (``@system``): the caller's org is
not known yet. Owner settings run in the owner's org scope (row-level security
on PostgreSQL, see migrations/postgres/0004_sso.sql).

``Store`` (verdict/store/db.py) inherits these methods; the SQL is portable, as
everywhere in the store.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from verdict.store.scope import system

#: Roles an org may give SSO users who join through a verified domain. Never
#: owner or approver: those are granted by a person.
AUTO_JOIN_ROLES = ("analyst", "viewer")

#: How long an invite is valid.
INVITE_DAYS = 7

SQLITE_0004 = """
CREATE TABLE IF NOT EXISTS sso_identities (
    provider TEXT NOT NULL, subject TEXT NOT NULL, user_id TEXT NOT NULL REFERENCES users(id),
    org_id TEXT, email TEXT, created_at TEXT NOT NULL, last_login_at TEXT,
    PRIMARY KEY (provider, subject)
);
CREATE UNIQUE INDEX IF NOT EXISTS sso_identities_user_provider ON sso_identities (user_id, provider);
CREATE TABLE IF NOT EXISTS org_sso_settings (
    org_id TEXT PRIMARY KEY,
    auto_join_role TEXT CHECK (auto_join_role IS NULL OR auto_join_role IN ('analyst', 'viewer')),
    require_sso INTEGER NOT NULL DEFAULT 0, owner_password_fallback INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS org_domains (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, domain TEXT NOT NULL, challenge TEXT NOT NULL,
    verified_at TEXT, created_by TEXT, created_at TEXT NOT NULL,
    UNIQUE (org_id, domain)
);
CREATE UNIQUE INDEX IF NOT EXISTS org_domains_verified ON org_domains (domain) WHERE verified_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS org_invites (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, email TEXT NOT NULL,
    org_role TEXT NOT NULL CHECK (org_role IN ('owner', 'approver', 'analyst', 'viewer')),
    created_by TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    accepted_at TEXT, accepted_by TEXT, revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS org_invites_email ON org_invites (email);
CREATE TABLE IF NOT EXISTS sso_logins (
    state_hash TEXT PRIMARY KEY, provider TEXT NOT NULL, nonce TEXT NOT NULL,
    code_verifier TEXT NOT NULL, browser_hash TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sso_handoffs (
    code_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), provider TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
"""


def sqlite_0004_sso(con: sqlite3.Connection) -> None:
    con.executescript(SQLITE_0004)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _later(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class SsoStoreMixin:
    """SSO methods of ``Store``. Relies on its ``_one``, ``_all``, ``_run``, ``_tx``
    and ``integrity_errors``."""

    # Provided by Store.
    integrity_errors: tuple[type[Exception], ...]
    _one: Any
    _all: Any
    _run: Any
    _tx: Any
    get_user: Any

    # -- login state -----------------------------------------------------------

    @system
    def sso_begin(self, state_hash: str, provider: str, nonce: str, code_verifier: str,
                  browser_hash: str, ttl_s: float) -> None:
        with self._tx() as con:
            con.execute("DELETE FROM sso_logins WHERE expires_at <= ?", (_now(),))
            con.execute("DELETE FROM sso_handoffs WHERE expires_at <= ?", (_now(),))
            con.execute(
                "INSERT INTO sso_logins (state_hash, provider, nonce, code_verifier, browser_hash,"
                " created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (state_hash, provider, nonce, code_verifier, browser_hash, _now(), _later(ttl_s)),
            )

    @system
    def sso_consume(self, state_hash: str, provider: str) -> dict | None:
        """The started login for ``state_hash``, deleted in the same transaction so it
        is used once. None if unknown, for another provider, or expired."""
        with self._tx() as con:
            row = con.execute(
                "SELECT state_hash, provider, nonce, code_verifier, browser_hash, expires_at"
                " FROM sso_logins WHERE state_hash = ?", (state_hash,)).fetchone()
            if row is None:
                return None
            con.execute("DELETE FROM sso_logins WHERE state_hash = ?", (state_hash,))
        keys = ("state_hash", "provider", "nonce", "code_verifier", "browser_hash", "expires_at")
        d = {k: row[k] for k in keys}          # by name: sqlite3.Row and PostgreSQL rows alike
        if d["provider"] != provider or d["expires_at"] <= _now():
            return None
        return d

    @system
    def sso_handoff_put(self, code_hash: str, user_id: str, provider: str, ttl_s: float) -> None:
        self._run("INSERT INTO sso_handoffs (code_hash, user_id, provider, created_at, expires_at)"
                  " VALUES (?, ?, ?, ?, ?)", (code_hash, user_id, provider, _now(), _later(ttl_s)))

    @system
    def sso_handoff_take(self, code_hash: str) -> dict | None:
        with self._tx() as con:
            row = con.execute("SELECT user_id, provider, expires_at FROM sso_handoffs WHERE code_hash = ?",
                              (code_hash,)).fetchone()
            if row is None:
                return None
            con.execute("DELETE FROM sso_handoffs WHERE code_hash = ?", (code_hash,))
        if row["expires_at"] <= _now():
            return None
        return {"user_id": row["user_id"], "provider": row["provider"]}

    # -- identities --------------------------------------------------------------

    @system
    def sso_identity(self, provider: str, subject: str) -> dict | None:
        return self._one("SELECT * FROM sso_identities WHERE provider = ? AND subject = ?", (provider, subject))

    @system
    def sso_identity_of_user(self, user_id: str, provider: str) -> dict | None:
        return self._one("SELECT * FROM sso_identities WHERE user_id = ? AND provider = ?", (user_id, provider))

    @system
    def sso_link(self, provider: str, subject: str, user_id: str, email: str) -> None:
        """Link (provider, subject) to the user. Raises an integrity error if either the
        identity or the user's link for this provider exists already."""
        self._run(
            "INSERT INTO sso_identities (provider, subject, user_id, org_id, email, created_at, last_login_at)"
            " VALUES (?, ?, ?, (SELECT org_id FROM users WHERE id = ?), ?, ?, ?)",
            (provider, subject, user_id, user_id, email, _now(), _now()),
        )

    @system
    def sso_touch(self, provider: str, subject: str, email: str) -> None:
        """Record a login: the time, and the email the IdP sent this time."""
        self._run("UPDATE sso_identities SET last_login_at = ?, email = ? WHERE provider = ? AND subject = ?",
                  (_now(), email, provider, subject))

    @system
    def sso_user_has_identity(self, user_id: str) -> bool:
        return self._one("SELECT 1 AS x FROM sso_identities WHERE user_id = ?", (user_id,)) is not None

    # -- org settings ------------------------------------------------------------

    @system
    def org_sso_settings(self, org_id: str) -> dict:
        """The org's SSO settings, defaults when it has none: no auto-join, SSO not
        required, owners keep a password."""
        row = self._one("SELECT * FROM org_sso_settings WHERE org_id = ?", (org_id,))
        return {
            "auto_join_role": (row or {}).get("auto_join_role"),
            "require_sso": bool((row or {}).get("require_sso", 0)),
            "owner_password_fallback": bool((row or {}).get("owner_password_fallback", 1)),
        }

    def put_org_sso_settings(self, org_id: str, user_id: str, auto_join_role: str | None,
                             require_sso: bool, owner_password_fallback: bool) -> dict:
        if auto_join_role is not None and auto_join_role not in AUTO_JOIN_ROLES:
            raise ValueError("auto-join role must be analyst or viewer")
        with self._tx() as con:
            con.execute("DELETE FROM org_sso_settings WHERE org_id = ?", (org_id,))
            con.execute(
                "INSERT INTO org_sso_settings (org_id, auto_join_role, require_sso, owner_password_fallback,"
                " updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (org_id, auto_join_role, int(require_sso), int(owner_password_fallback), user_id, _now()),
            )
        return self.org_sso_settings(org_id)

    # -- domains -------------------------------------------------------------------

    def list_org_domains(self, org_id: str) -> list[dict]:
        return self._all("SELECT id, domain, challenge, verified_at, created_at FROM org_domains"
                         " WHERE org_id = ? ORDER BY domain", (org_id,))

    def add_org_domain(self, domain_id: str, org_id: str, domain: str, challenge: str, user_id: str) -> dict:
        """Raises an integrity error if the org claimed the domain already."""
        self._run("INSERT INTO org_domains (id, org_id, domain, challenge, created_by, created_at)"
                  " VALUES (?, ?, ?, ?, ?, ?)", (domain_id, org_id, domain, challenge, user_id, _now()))
        return self._one("SELECT id, domain, challenge, verified_at, created_at FROM org_domains WHERE id = ?",
                         (domain_id,))

    def get_org_domain(self, domain_id: str, org_id: str) -> dict | None:
        return self._one("SELECT id, domain, challenge, verified_at, created_at FROM org_domains"
                         " WHERE id = ? AND org_id = ?", (domain_id, org_id))

    @system
    def domain_verified_elsewhere(self, domain: str, org_id: str) -> bool:
        return self._one("SELECT 1 AS x FROM org_domains WHERE domain = ? AND org_id <> ?"
                         " AND verified_at IS NOT NULL", (domain, org_id)) is not None

    def mark_org_domain_verified(self, domain_id: str, org_id: str) -> dict | None:
        """Raises an integrity error if another org verified the domain first."""
        self._run("UPDATE org_domains SET verified_at = ? WHERE id = ? AND org_id = ? AND verified_at IS NULL",
                  (_now(), domain_id, org_id))
        return self.get_org_domain(domain_id, org_id)

    def delete_org_domain(self, domain_id: str, org_id: str) -> bool:
        return self._run("DELETE FROM org_domains WHERE id = ? AND org_id = ?", (domain_id, org_id)) > 0

    @system
    def org_for_verified_domain(self, domain: str) -> str | None:
        row = self._one("SELECT org_id FROM org_domains WHERE domain = ? AND verified_at IS NOT NULL", (domain,))
        return row["org_id"] if row else None

    # -- invites ---------------------------------------------------------------------

    def list_org_invites(self, org_id: str) -> list[dict]:
        return self._all("SELECT id, email, org_role, created_by, created_at, expires_at, accepted_at,"
                         " accepted_by, revoked_at FROM org_invites WHERE org_id = ?"
                         " ORDER BY created_at DESC, id", (org_id,))

    def add_org_invite(self, invite_id: str, org_id: str, email: str, org_role: str, user_id: str) -> dict:
        with self._tx() as con:
            # A new invite for the same email replaces an open one.
            con.execute("UPDATE org_invites SET revoked_at = ? WHERE org_id = ? AND lower(email) = lower(?)"
                        " AND accepted_at IS NULL AND revoked_at IS NULL", (_now(), org_id, email))
            con.execute(
                "INSERT INTO org_invites (id, org_id, email, org_role, created_by, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (invite_id, org_id, email, org_role, user_id, _now(), _later(INVITE_DAYS * 86400)),
            )
        return self._one("SELECT id, email, org_role, created_by, created_at, expires_at, accepted_at,"
                         " accepted_by, revoked_at FROM org_invites WHERE id = ?", (invite_id,))

    def revoke_org_invite(self, invite_id: str, org_id: str) -> bool:
        return self._run("UPDATE org_invites SET revoked_at = ? WHERE id = ? AND org_id = ?"
                         " AND accepted_at IS NULL AND revoked_at IS NULL", (_now(), invite_id, org_id)) > 0

    @system
    def open_invites_for(self, email: str) -> list[dict]:
        """Open (not accepted, revoked or expired) invites for ``email``, newest first."""
        return self._all("SELECT * FROM org_invites WHERE lower(email) = lower(?) AND accepted_at IS NULL"
                         " AND revoked_at IS NULL AND expires_at > ? ORDER BY created_at DESC, id DESC",
                         (email, _now()))

    @system
    def join_by_sso(self, *, invite_id: str | None, org_id: str, org_role: str, name: str, email: str,
                    provider: str, subject: str, user_id: str) -> dict:
        """Create the account in ``org_id`` with ``org_role``, link the identity and, for
        an invite, mark it accepted: one transaction. The account has no usable password
        ("!" never matches a bcrypt hash). Raises an integrity error if the email or the
        identity exists already, LookupError if the invite was used or revoked meanwhile."""
        with self._tx() as con:
            if invite_id is not None:
                n = con.execute("UPDATE org_invites SET accepted_at = ?, accepted_by = ? WHERE id = ?"
                                " AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
                                (_now(), user_id, invite_id, _now())).rowcount
                if n != 1:
                    raise LookupError("invite no longer open")
            con.execute(
                "INSERT INTO users (id, name, email, password_hash, role, active, balance, created_at,"
                " org_id, org_role) VALUES (?, ?, ?, '!', 'analyst', 1, 0, ?, ?, ?)",
                (user_id, name.strip() or email, email, _now(), org_id, org_role),
            )
            con.execute(
                "INSERT INTO sso_identities (provider, subject, user_id, org_id, email, created_at, last_login_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", (provider, subject, user_id, org_id, email, _now(), _now()),
            )
        user = self.get_user(user_id)
        if user is None:
            raise LookupError(user_id)
        return user
