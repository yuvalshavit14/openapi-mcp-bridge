"""Redaction of secrets before anything reaches a log line.

Two layers:
  * key-based: values under keys that look sensitive (password, token, ...) are masked;
  * value-based: known secret values (the configured API credential) are masked
    wherever they appear, including inside free-form strings such as error messages.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

MASK = "[REDACTED]"

DEFAULT_SENSITIVE_KEYS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "x-api-key",
    "client_secret",
    "private_key",
    "session",
)

# Secrets shorter than this are not substituted inside free text; masking every
# "1" in a log line because the token happens to be "1" helps nobody.
_MIN_SECRET_LEN = 4


class Redactor:
    def __init__(self, extra_keys: Iterable[str] = (), secrets: Iterable[str] = ()) -> None:
        keys = {k.lower() for k in (*DEFAULT_SENSITIVE_KEYS, *extra_keys)}
        self._key_re = re.compile("|".join(re.escape(k) for k in sorted(keys)), re.IGNORECASE)
        self._secrets = sorted(
            {s for s in secrets if s and len(s) >= _MIN_SECRET_LEN}, key=len, reverse=True
        )

    def is_sensitive_key(self, key: str) -> bool:
        # Substring match so "X-Upstream-Token" and "db_password" are caught too.
        return bool(self._key_re.search(key))

    def redact(self, value: Any) -> Any:
        """Return a redacted deep copy of `value`. Never mutates the input."""
        if isinstance(value, dict):
            return {
                k: MASK if isinstance(k, str) and self.is_sensitive_key(k) else self.redact(v)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        if isinstance(value, str):
            return self.redact_text(value)
        return value

    def redact_text(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, MASK)
        return text
