from __future__ import annotations

import re
from urllib.parse import urlsplit

_X_SOURCE_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "m.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "m.twitter.com",
    }
)
_X_HANDLE_RE = re.compile(r"[A-Za-z0-9_]{1,50}")


def normalize_x_source_url(raw_url: object, status_id: str) -> str | None:
    """Validates an upstream X status URL and canonicalizes it to https://x.com/..."""
    if not isinstance(raw_url, str):
        return None
    clean_id = status_id.strip()
    if not clean_id or not clean_id.isascii() or not clean_id.isdigit():
        return None
    candidate = raw_url.strip()
    if (
        not candidate
        or "\\" in candidate
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate)
    ):
        return None
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or port is not None
        or ":" in parsed.netloc
    ):
        return None
    host = (parsed.hostname or "").lower()
    if host not in _X_SOURCE_HOSTS:
        return None
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    path = parsed.path.strip("/")
    if not path:
        return None
    segments = path.split("/")
    if (
        len(segments) == 3
        and _X_HANDLE_RE.fullmatch(segments[0])
        and segments[1].lower() in ("status", "statuses")
        and segments[2] == clean_id
    ):
        return f"https://x.com/{segments[0]}/status/{clean_id}"
    if (
        len(segments) == 4
        and segments[0].lower() == "i"
        and segments[1].lower() == "web"
        and segments[2].lower() in ("status", "statuses")
        and segments[3] == clean_id
    ):
        return f"https://x.com/i/web/status/{clean_id}"
    if (
        len(segments) == 2
        and segments[0].lower() in ("status", "statuses")
        and segments[1] == clean_id
    ):
        return f"https://x.com/i/web/status/{clean_id}"
    return None
