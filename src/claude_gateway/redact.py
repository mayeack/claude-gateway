"""Take secrets out of text before it leaves this machine.

Prompts, tool arguments and tool output pass through here before any inspector
sees them and before anything is logged. A secret becomes a marker such as
``[REDACTED:aws_access_key]``, so a rule can still match "a credential was
here" without the credential travelling anywhere.

This is a best-effort net for well-known shapes, not a data-loss-prevention
product: a secret with no recognisable shape gets through.
"""
from __future__ import annotations

import re
from typing import Any, List, Tuple

MARK = "[REDACTED:{kind}]"

# (kind, pattern, replacement). A replacement may keep groups around the secret.
_RULES: List[Tuple[str, "re.Pattern[str]", str]] = [
    ("private_key",
     re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     MARK.format(kind="private_key")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MARK.format(kind="aws_access_key")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
     MARK.format(kind="github_token")),
    ("slack_token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}\b"), MARK.format(kind="slack_token")),
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), MARK.format(kind="api_key")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{4,})?"),
     MARK.format(kind="jwt")),
    ("bearer_token", re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
     r"\1" + MARK.format(kind="bearer_token")),
    ("url_password", re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+(@)"),
     r"\1" + MARK.format(kind="url_password") + r"\2"),
    # name = value / name: value / "name": "value", where the name says it is a secret
    ("secret_value",
     re.compile(
         r"(?i)((?:pass(?:word|wd)?|secret|token|api[_-]?key|access[_-]?key|auth[_-]?key|client[_-]?secret)"
         r"[A-Za-z0-9_]*[\"']?\s*[:=]\s*[\"']?)"
         r"(?!\[REDACTED:)([^\s\"',;&]{8,})"),
     r"\1" + MARK.format(kind="secret_value")),
]


def redact_text(text: str) -> Tuple[str, int]:
    """``(clean text, how many secrets were replaced)``."""
    if not text:
        return text, 0
    total = 0
    for _kind, pattern, replacement in _RULES:
        text, n = pattern.subn(replacement, text)
        total += n
    return text, total


def redact_value(value: Any, *, _depth: int = 0) -> Tuple[Any, int]:
    """Redact every string inside a JSON-like value. The shape is kept."""
    if isinstance(value, str):
        return redact_text(value)
    if _depth > 8:
        return value, 0
    if isinstance(value, dict):
        out, total = {}, 0
        for key, item in value.items():
            clean, n = redact_value(item, _depth=_depth + 1)
            out[key] = clean
            total += n
        return out, total
    if isinstance(value, (list, tuple)):
        items, total = [], 0
        for item in value:
            clean, n = redact_value(item, _depth=_depth + 1)
            items.append(clean)
            total += n
        return items, total
    return value, 0


def cap(text: str, limit: int) -> str:
    """Keep the head and the tail of a long text, and say how much went."""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    dropped = len(text) - limit
    return f"{text[:head]}\n[... {dropped} characters left out by the gateway ...]\n{text[-tail:]}"


def cap_value(value: Any, limit: int, *, _depth: int = 0) -> Any:
    """Cap every string inside a JSON-like value."""
    if isinstance(value, str):
        return cap(value, limit)
    if _depth > 8:
        return value
    if isinstance(value, dict):
        return {k: cap_value(v, limit, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [cap_value(v, limit, _depth=_depth + 1) for v in value]
    return value
