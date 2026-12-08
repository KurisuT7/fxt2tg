from __future__ import annotations

from typing import Any

from .models import Post

SOURCE_LABEL_LIMIT = 80
TWEET_LABEL_LIMIT = 80
CONTINUATION_TITLE_LIMIT = 40
CONTINUATION_LABEL_MAX_BYTES = 120


def _normalize_whitespace(value: str) -> str:
    return " ".join(value.split())


def clamp_text(value: str, limit: int, *, suffix: str = "") -> str:
    text = value.strip()
    if len(text) + len(suffix) <= limit:
        return f"{text}{suffix}"
    keep = max(0, limit - len(suffix) - 1)
    truncated = text[:keep].rstrip()
    return f"{truncated}…{suffix}" if keep > 0 else suffix[:limit]


def clamp_utf8_bytes(value: str, max_bytes: int, *, suffix: str = "") -> str:
    text = value.strip()
    combined = f"{text}{suffix}"
    if len(combined.encode("utf-8")) <= max_bytes:
        return combined

    ellipsis = "…"
    reserve = len(f"{ellipsis}{suffix}".encode())
    budget = max_bytes - reserve
    if budget <= 0:
        kept: list[str] = []
        used = 0
        for ch in suffix:
            size = len(ch.encode("utf-8"))
            if used + size > max_bytes:
                break
            kept.append(ch)
            used += size
        return "".join(kept)

    kept_chars: list[str] = []
    used_bytes = 0
    for ch in text:
        size = len(ch.encode("utf-8"))
        if used_bytes + size > budget:
            break
        kept_chars.append(ch)
        used_bytes += size
    truncated = "".join(kept_chars).rstrip()
    return f"{truncated}{ellipsis}{suffix}"


def source_link_label(
    post: Post,
    *,
    index: int | None = None,
    max_length: int = SOURCE_LABEL_LIMIT,
) -> str:
    prefix = f"Source {index}: " if index is not None else "Source: "
    author_name = _normalize_whitespace(post.author_name)
    handle = _normalize_whitespace(post.author_handle).lstrip("@")

    subject = author_name or (f"@{handle}" if handle else "")
    if subject:
        suffix = " post"
        body_limit = max_length - len(prefix) - len(suffix)
        if body_limit >= 1:
            return f"{prefix}{clamp_text(subject, body_limit)}{suffix}"
        return clamp_text(f"{prefix}{subject}{suffix}", max_length)

    status_id = _normalize_whitespace(post.status_id)
    fallback = f"post #{status_id}" if status_id else "original post"
    return clamp_text(f"{prefix}{fallback}", max_length)


def _extract_tweet_author(entity_data: dict[str, Any] | None) -> str:
    if not isinstance(entity_data, dict):
        return ""

    for nested_key in ("author", "user"):
        nested = entity_data.get(nested_key)
        if isinstance(nested, dict):
            name = _normalize_whitespace(str(nested.get("name") or ""))
            if name:
                return name
            handle = _normalize_whitespace(
                str(nested.get("screen_name") or nested.get("username") or "")
            ).lstrip("@")
            if handle:
                return f"@{handle}"

    for name_key in ("authorName", "author_name"):
        name = _normalize_whitespace(str(entity_data.get(name_key) or ""))
        if name:
            return name

    for handle_key in ("screenName", "screen_name", "username", "handle"):
        handle = _normalize_whitespace(str(entity_data.get(handle_key) or "")).lstrip("@")
        if handle:
            return f"@{handle}"

    return ""


def embedded_tweet_link_label(
    tweet_id: str,
    entity_data: dict[str, Any] | None = None,
    *,
    max_length: int = TWEET_LABEL_LIMIT,
) -> str:
    clean_id = _normalize_whitespace(tweet_id)
    author = _extract_tweet_author(entity_data)
    if author:
        prefix = "Embedded X post by "
        suffix = f" (#{clean_id})" if clean_id else ""
        body_limit = max_length - len(prefix) - len(suffix)
        if body_limit >= 1:
            return f"{prefix}{clamp_text(author, body_limit)}{suffix}"
        return clamp_text(f"{prefix}{author}{suffix}", max_length)

    base = f"Embedded X post #{clean_id}" if clean_id else "Embedded X post"
    return clamp_text(base, max_length)


def continuation_link_label(
    title: str,
    *,
    next_part: int | None = None,
    total_parts: int | None = None,
    max_title_chars: int = CONTINUATION_TITLE_LIMIT,
    max_bytes: int = CONTINUATION_LABEL_MAX_BYTES,
) -> str:
    clean_title = _normalize_whitespace(title) or "X Article"
    prefix = "继续阅读：《"
    if next_part is not None and total_parts is not None:
        suffix = f"》（{next_part}/{total_parts}）→"
    else:
        suffix = "》（续）→"

    clamped_title = clamp_text(clean_title, max_title_chars)
    title_byte_budget = max(0, max_bytes - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8")))
    clamped_title = clamp_utf8_bytes(clamped_title, title_byte_budget)
    return f"{prefix}{clamped_title}{suffix}"
