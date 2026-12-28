"""Removes credentials and image data from anything that may be logged or shown to a user."""

import re
from typing import Any

_PATTERNS = [
    re.compile(r"relay_sk_[A-Za-z0-9_\-]+"),
    re.compile(r"sk-[A-Za-z0-9_\-*]{6,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(://[^:/\s]+:)[^@/\s]+@"),
]
# Providers may repeat what they were sent. No ordinary word is this long.
_DATA = re.compile(r"data:[A-Za-z0-9.+/\-]*;base64,[A-Za-z0-9+/=_\-]*|[A-Za-z0-9+/=]{120,}")
_SENSITIVE = {
    "authorization", "x-api-key", "api_key", "password", "secret", "cookie",
    "credential", "token", "messages", "content", "prompt",
}  # fmt: skip


def redact_text(text: str) -> str:
    text = _DATA.sub("[data]", text)
    for pattern in _PATTERNS[:3]:
        text = pattern.sub("[redacted]", text)
    return _PATTERNS[3].sub(r"\1[redacted]@", text)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            k: "[redacted]" if str(k).lower() in _SENSITIVE else redact(v) for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value
