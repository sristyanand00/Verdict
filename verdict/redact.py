"""Remove credentials from text that may reach logs, error messages or receipts.

    redact("connect to postgresql://app:s3cret@db/verdict failed")
    -> "connect to postgresql://app:***@db/verdict failed"

Covers passwords in URLs (also ones containing "@", and with an empty user),
key=value and JSON/YAML assignments of passwords, secrets, tokens and API keys
(also with a prefix: client_secret, auth_token, VERDICT_DB_PASSWORD), Bearer and
Basic authorization, credential query parameters, Verdict API keys (vk_...)
and common provider token formats (OpenAI, Anthropic, Google, Groq, GitHub,
AWS, Hugging Face). A token/secret value is redacted only when it looks like a
credential (8+ characters, not a number or a boolean), so ordinary fields such
as {"token_count": 42} stay readable. No dependencies.
"""

from __future__ import annotations

import re

#: Key names whose values are credentials. A prefix is allowed (client_secret,
#: VERDICT_DB_PASSWORD); a suffix is not (token_count, secretary).
_KEY = r"[A-Za-z0-9_-]*?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
_VALUE_LIKE_CREDENTIAL = r"(?!(?:true|false|null|none|\d{1,7})\b)[^\s\"',;&}]{8,}"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private keys (service-account JSON, key-pair auth), whole block, escaped newlines too
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
     "-----PRIVATE KEY REDACTED-----"),
    # scheme://user:password@host (the password may contain '/'; the user may be empty)
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/@\s]*:)[^\s@]+@(?=[^@\s/]+)", re.IGNORECASE), r"\1***@"),
    # Authorization: Bearer ... / Basic ...
    (re.compile(r"(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE), r"\1***"),
    # password=... in DSNs and settings: always redacted, any length
    (re.compile(r"(\b[A-Za-z0-9_-]*?(?:password|passwd|pwd)[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}]+)",
                re.IGNORECASE), r"\1***"),
    # secret / token / api key assignments (key=value, key: value, "key": "value") when the value looks like one
    (re.compile(rf"(\b{_KEY}\b[\"']?\s*[:=]\s*[\"']?){_VALUE_LIKE_CREDENTIAL}", re.IGNORECASE), r"\1***"),
    # a bare "key" only in the compact forms credentials use: key=... and "key": "..."
    # (not prose such as "primary key = order_id")
    (re.compile(rf"(\bkey=|\"key\"\s*:\s*\"){_VALUE_LIKE_CREDENTIAL}", re.IGNORECASE), r"\1***"),
    # credential query parameters
    # (code and state: an OAuth/OIDC callback's one-time authorization code and its state)
    (re.compile(r"([?&](?:key|api_key|access_token|id_token|token|secret|password|sig|signature|code|state)=)"
                r"[^&\s]+", re.IGNORECASE),
     r"\1***"),
    # known token formats
    (re.compile(r"\bvk_[A-Za-z0-9_-]{8,}"), "vk_***"),
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}"), "sk-***"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{16,}"), "gsk_***"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "AIza***"),
    (re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"), "gh***"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AKIA***"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "hf_***"),
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
