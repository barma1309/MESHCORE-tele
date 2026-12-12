"""Sanitization helpers for user-supplied text fields in MeshCore events."""

from __future__ import annotations

import re
from typing import Any

__version__ = "0.1.0"

# Strip ANSI escape sequences and non-printable control characters (preserving \n and \t)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

DEFAULT_MAX_USER_TEXT_LEN = 1024

# Keys where remote peers or users can supply arbitrary text or display names
USER_TEXT_KEYS = frozenset({
    "text",
    "message",
    "msg",
    "body",
    "sender",
    "sender_name",
    "user_name",
    "username",
    "name",
    "node_name",
    "contact_name",
    "channel_name",
    "comment",
    "note",
})


def sanitize_user_text(value: Any, max_len: int = DEFAULT_MAX_USER_TEXT_LEN) -> str:
    """Remove ANSI escapes and control characters from user text and enforce a length cap."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _CONTROL_CHARS_RE.sub("", text)
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


def sanitize_user_fields_in_payload(
    payload: Any,
    max_len: int = DEFAULT_MAX_USER_TEXT_LEN,
    _depth: int = 0,
) -> Any:
    """
    Return a copy of payload with only user-controlled text fields sanitized.
    Protocol metadata fields (SNR, RSSI, path, hashes, counters) are left untouched.
    """
    if _depth > 8:
        return payload

    if isinstance(payload, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in payload.items():
            key_str = k.lower() if isinstance(k, str) else ""
            if key_str in USER_TEXT_KEYS:
                sanitized[k] = sanitize_user_text(v, max_len=max_len)
            else:
                sanitized[k] = sanitize_user_fields_in_payload(
                    v, max_len=max_len, _depth=_depth + 1
                )
        return sanitized

    if isinstance(payload, list):
        return [
            sanitize_user_fields_in_payload(item, max_len=max_len, _depth=_depth + 1)
            for item in payload
        ]

    return payload