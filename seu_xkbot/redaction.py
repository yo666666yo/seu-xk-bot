from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

# Headers that should never be logged with their values
SENSITIVE_HEADER_KEYS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-csrf-token",
    "x-xsrf-token",
    "csrf-token",
    "xsrf-token",
    "token",
}

# Query params that should be redacted if present in URL logs
SENSITIVE_QUERY_KEYS = {
    "token",
    "access_token",
    "id_token",
    "ticket",
    "service",
    "sso",
    "jsessionid",
    "session",
    "sid",
    "skey",
    "csrf",
    "xsrf",
}

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_COOKIE_KV_RE = re.compile(r"(?i)\b(JSESSIONID|SESSION|sid|skey|token)=([^;,\s]+)")
_PASSWORD_LIKE_RE = re.compile(r"(?i)\b(password|passwd|pwd)\b\s*[:=]\s*([^\s]+)")


def redact_url(url: str) -> str:
    """Redact sensitive query params in an URL string (best-effort)."""
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        q = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k.lower() in SENSITIVE_QUERY_KEYS:
                q.append((k, "***"))
            else:
                q.append((k, v))
        new_query = urlencode(q, doseq=True)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except Exception:
        return url


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return a copy of headers with sensitive values replaced."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in SENSITIVE_HEADER_KEYS:
            out[k] = "***"
        else:
            out[k] = redact_text(v)
    return out


def redact_text(text: str) -> str:
    """Redact common credential/token patterns from arbitrary text."""
    if not text:
        return text
    t = text

    t = _BEARER_RE.sub(r"\1***", t)
    t = _COOKIE_KV_RE.sub(r"\1=***", t)
    t = _PASSWORD_LIKE_RE.sub(lambda m: f"{m.group(1)}=***", t)
    t = re.sub(r"(?i)(token|access_token|id_token|csrf|xsrf)\s*[:=]\s*([A-Za-z0-9_\-\.]+)", r"\1=***", t)

    return t


def mask_user_id(user_id: str) -> str:
    """Mask SEU ID for logs: keep first 2 and last 2 chars."""
    if not user_id:
        return ""
    if len(user_id) <= 4:
        return "***"
    return f"{user_id[:2]}***{user_id[-2:]}"
