"""Encryption of tenant credentials at rest (connection settings), with key rotation.

``VERDICT_SECRET_KEY``: the current Fernet key (32 bytes, url-safe base64; make one
with ``python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"``).
``VERDICT_SECRET_KEYS_OLD``: comma-separated earlier keys, still accepted for
decryption while connections are re-encrypted (``SecretBox.rotate``).

Without a key, no credential can be stored: creating a connection is refused
rather than saving it in plain text. Decrypted settings live only as long as
the connector that uses them; they are never logged or returned by the API.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class SecretBoxError(RuntimeError):
    """No key is configured, or a stored secret cannot be decrypted with the configured keys."""


def key_id(key: str) -> str:
    """A short, non-reversible name for a key (stored next to each secret)."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


class SecretBox:
    def __init__(self, current: str, old: list[str] | None = None):
        try:
            keys = [Fernet(current.encode())] + [Fernet(k.encode()) for k in (old or [])]
        except (ValueError, TypeError) as e:
            raise SecretBoxError("VERDICT_SECRET_KEY is not a valid Fernet key (32 bytes, url-safe base64)") from e
        self._fernet = MultiFernet(keys)
        self.key_id = key_id(current)

    def encrypt(self, settings: dict[str, Any]) -> tuple[str, str]:
        """(token, key id) for ``settings``."""
        return self._fernet.encrypt(json.dumps(settings, sort_keys=True).encode()).decode(), self.key_id

    def decrypt(self, token: str) -> dict[str, Any]:
        try:
            return json.loads(self._fernet.decrypt(token.encode()))
        except InvalidToken:
            raise SecretBoxError("a stored secret cannot be decrypted with the configured keys") from None

    def rotate(self, token: str) -> tuple[str, str]:
        """Re-encrypt ``token`` under the current key."""
        try:
            return self._fernet.rotate(token.encode()).decode(), self.key_id
        except InvalidToken:
            raise SecretBoxError("a stored secret cannot be decrypted with the configured keys") from None


def secretbox_from_env(env: Any = None) -> SecretBox | None:
    """The configured box, or None when VERDICT_SECRET_KEY is not set."""
    get = env or (lambda k, d="": os.environ.get(k, d))
    current = (get("VERDICT_SECRET_KEY", "") or "").strip()
    if not current:
        return None
    old = [k.strip() for k in (get("VERDICT_SECRET_KEYS_OLD", "") or "").split(",") if k.strip()]
    return SecretBox(current, old)
