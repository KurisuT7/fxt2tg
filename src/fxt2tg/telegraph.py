from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from . import __version__
from .storage import Storage

_ARTICLE_URL_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/i/article/\d+[^\s]*",
    re.IGNORECASE,
)
_SAFE_CONTENT_BYTES = 40_000
RENDERER_VERSION = "v2"
_SPLITTABLE_BLOCK_TAGS = {"p", "pre", "blockquote", "li"}
_STYLE_ORDER = ("Bold", "Italic", "Underline", "Strikethrough", "Code")
_STYLE_TAGS = {
    "Bold": "b",
    "Italic": "i",
    "Underline": "u",
    "Strikethrough": "s",
    "Code": "code",
}
_HR_TEXTS = {"---", "***", "___"}


class TelegraphError(RuntimeError):
    pass


class _ContentTooBigError(TelegraphError):
    pass


@dataclass(frozen=True, slots=True)
class ParsedArticle:
    article_id: str
    cache_key: str
    title: str
    author_name: str
    author_url: str | None
    source_url: str
    extra_text: str
    nodes: tuple[dict[str, Any], ...]
    preview_text: str = ""


@dataclass(frozen=True, slots=True)
class _LinkSpan:
    start: int
    end: int
    href: str


@dataclass(frozen=True, slots=True)
class _StyleSpan:
    start: int
    end: int
    style: str


def _clamp_text(value: str, limit: int, *, suffix: str = "") -> str:
    text = value.strip()
    if len(text) + len(suffix) <= limit:
        return f"{text}{suffix}"
    keep = max(0, limit - len(suffix) - 1)
    truncated = text[:keep].rstrip()
    return f"{truncated}…{suffix}" if keep > 0 else suffix[:limit]


def _normalize_href(raw: object, *, allow_bare_domain: bool = False) -> str | None:
    if not isinstance(raw, str):
        return None
    href = raw.strip()
    if not href or any(ch.isspace() for ch in href):
        return None
    if allow_bare_domain and "://" not in href and not href.startswith("mailto:") and "." in href:
        href = f"https://{href}"
    parsed = urlparse(href)
    if parsed.scheme.lower() not in {"http", "https", "mailto"}:
        return None
    if parsed.scheme.lower() in {"http", "https"} and not parsed.netloc:
        return None
    return href


def _clean_extra_text(raw_text: object) -> str:
    if not isinstance(raw_text, str):
        return ""
    stripped = _ARTICLE_URL_RE.sub("", raw_text)
    stripped = re.sub(r"[ \t]+\n", "\n", stripped)
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    return stripped.strip()


def _normalize_entity_map(raw: object) -> dict[str, dict[str, Any]]:
    entities: dict[str, dict[str, Any]] = {}
    if isinstance(raw, list):
        for entry in raw:
            if (
                isinstance(entry, dict)
                and "key" in entry
                and isinstance(entry.get("value"), dict)
            ):
                entities[str(entry["key"])] = entry["value"]
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                entities[str(key)] = value
    return entities


def _positive_number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value > 0 else 0


def _pick_article_video_url(info: dict[str, Any]) -> str | None:
    variants = info.get("variants")
    if not isinstance(variants, list):
        video_info = info.get("video_info")
        variants = video_info.get("variants") if isinstance(video_info, dict) else None
    if not isinstance(variants, list):
        return None

    candidates = [
        item
        for item in variants
        if isinstance(item, dict)
        and isinstance(item.get("url"), str)
        and item["url"]
        and ".m3u8" not in item["url"].lower()
    ]
    if not candidates:
        return None
    mp4 = [
        item
        for item in candidates
        if item.get("content_type") == "video/mp4" or ".mp4" in urlparse(item["url"]).path.lower()
    ]
    pool = mp4 or candidates
    best = max(
        pool,
        key=lambda item: _positive_number(item.get("bitrate")) or _positive_number(item.get("bit_rate")),
    )
    return _normalize_href(best.get("url"))


def _media_node(media_obj: dict[str, Any], *, caption: str = "") -> dict[str, Any] | None:
    info = media_obj.get("media_info") if isinstance(media_obj.get("media_info"), dict) else media_obj
    if not isinstance(info, dict):
        return None

    typename = info.get("__typename")
    child: dict[str, Any] | None = None
    if typename == "ApiImage" or isinstance(info.get("original_img_url"), str):
        img_url = _normalize_href(info.get("original_img_url"))
        if img_url:
            child = {"tag": "img", "attrs": {"src": img_url}}
    elif (
        typename in {"ApiVideo", "ApiGif"}
        or info.get("type") in {"video", "animated_gif"}
        or "variants" in info
        or "video_info" in info
    ):
        video_url = _pick_article_video_url(info)
        if video_url:
            child = {"tag": "video", "attrs": {"src": video_url}}
        else:
            fallback_img = _normalize_href(info.get("media_url_https"))
            if fallback_img:
                child = {"tag": "img", "attrs": {"src": fallback_img}}

    if child is None:
        return None

    children: list[Any] = [child]
    clean_caption = caption.strip()
    if clean_caption:
        children.append({"tag": "figcaption", "children": [clean_caption]})
    return {"tag": "figure", "children": children}


def _index_media_entities(raw_entities: object) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_entities, list):
        return by_id
    for item in raw_entities:
        if not isinstance(item, dict):
            continue
        for key in ("media_id", "id"):
            value = item.get(key)
            if value is not None and str(value):
                by_id[str(value)] = item
    return by_id


def _build_utf16_to_py_map(text: str) -> list[int]:
    mapping: list[int] = []
    for py_idx, ch in enumerate(text):
        mapping.append(py_idx)
        if ord(ch) > 0xFFFF:
            mapping.append(py_idx)
    mapping.append(len(text))
    return mapping


def _utf16_slice_bounds(utf16_to_py: list[int], start_u16: int, end_u16: int) -> tuple[int, int]:
    max_u16 = len(utf16_to_py) - 1
    start = utf16_to_py[max(0, min(start_u16, max_u16))]
    end = utf16_to_py[max(0, min(end_u16, max_u16))]
    return start, end


def _overlaps(candidate: _LinkSpan, existing: list[_LinkSpan]) -> bool:
    return any(candidate.start < item.end and candidate.end > item.start for item in existing)


def _collect_inline_links(
    block: dict[str, Any], entity_map: dict[str, dict[str, Any]], utf16_to_py: list[int]
) -> list[_LinkSpan]:
    links: list[_LinkSpan] = []

    raw_entity_ranges = block.get("entityRanges")
    if isinstance(raw_entity_ranges, list):
        for er in raw_entity_ranges:
            if not isinstance(er, dict):
                continue
            entity = entity_map.get(str(er.get("key")))
            if not isinstance(entity, dict) or str(entity.get("type") or "").upper() != "LINK":
                continue
            offset = er.get("offset")
            length = er.get("length")
            if isinstance(offset, bool) or isinstance(length, bool):
                continue
            if not isinstance(offset, int) or not isinstance(length, int) or length <= 0:
                continue
            start, end = _utf16_slice_bounds(utf16_to_py, offset, offset + length)
            if start >= end:
                continue
            edata = entity.get("data") if isinstance(entity.get("data"), dict) else {}
            href = _normalize_href(edata.get("url") or edata.get("href"))
            if href:
                span = _LinkSpan(start, end, href)
                if not _overlaps(span, links):
                    links.append(span)

    data = block.get("data") if isinstance(block.get("data"), dict) else {}
    data_specs = (
        ("urls", lambda item: _normalize_href(item.get("url") or item.get("text"), allow_bare_domain=True)),
        (
            "mentions",
            lambda item: (
                f"https://x.com/{quote(str(item.get('text') or '').strip().lstrip('@'))}"
                if str(item.get("text") or "").strip().lstrip("@")
                else None
            ),
        ),
        (
            "hashtags",
            lambda item: (
                f"https://x.com/hashtag/{quote(str(item.get('text') or '').strip().lstrip('#'))}"
                if str(item.get("text") or "").strip().lstrip("#")
                else None
            ),
        ),
        (
            "cashtags",
            lambda item: (
                f"https://x.com/search?q=%24{quote(str(item.get('text') or '').strip().lstrip('$'))}"
                if str(item.get("text") or "").strip().lstrip("$")
                else None
            ),
        ),
    )
    for field, build_href in data_specs:
        entries = data.get(field)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            from_idx = item.get("fromIndex")
            to_idx = item.get("toIndex")
            if isinstance(from_idx, bool) or isinstance(to_idx, bool):
                continue
            if not isinstance(from_idx, int) or not isinstance(to_idx, int):
                continue
            start, end = _utf16_slice_bounds(utf16_to_py, from_idx, to_idx)
            if start >= end:
                continue
            href = build_href(item)
            if href:
                span = _LinkSpan(start, end, href)
                if not _overlaps(span, links):
                    links.append(span)

    links.sort(key=lambda item: item.start)
    return links


def _collect_style_spans(
    block: dict[str, Any], utf16_to_py: list[int], *, allow_bold: bool
) -> list[_StyleSpan]:
    spans: list[_StyleSpan] = []
    raw_ranges = block.get("inlineStyleRanges")
    if not isinstance(raw_ranges, list):
        return spans
    for item in raw_ranges:
        if not isinstance(item, dict):
            continue
        style = str(item.get("style") or "")
        if style not in _STYLE_TAGS or (style == "Bold" and not allow_bold):
            continue
        offset = item.get("offset")
        length = item.get("length")
        if isinstance(offset, bool) or isinstance(length, bool):
            continue
        if not isinstance(offset, int) or not isinstance(length, int) or length <= 0:
            continue
        start, end = _utf16_slice_bounds(utf16_to_py, offset, offset + length)
        if start < end:
            spans.append(_StyleSpan(start, end, style))
    return spans


def _text_to_nodes(value: str) -> list[Any]:
    clean = value.replace("\r", "")
    if "\n" not in clean:
        return [clean] if clean else []
    parts = clean.split("\n")
    nodes: list[Any] = []
    for index, part in enumerate(parts):
        if part:
            nodes.append(part)
        if index < len(parts) - 1:
            nodes.append({"tag": "br"})
    return nodes


def _append_child(target: list[Any], child: Any) -> None:
    if isinstance(child, str) and target and isinstance(target[-1], str):
        target[-1] += child
    elif child != "":
        target.append(child)


def _render_inline(
    text: str,
    style_spans: list[_StyleSpan],
    link_spans: list[_LinkSpan],
) -> list[Any]:
    if not text:
        return []
    boundaries = {0, len(text)}
    for span in style_spans:
        boundaries.add(span.start)
        boundaries.add(span.end)
    for span in link_spans:
        boundaries.add(span.start)
        boundaries.add(span.end)
    points = sorted(boundaries)

    children: list[Any] = []
    current_href: str | None = None
    link_children: list[Any] = []

    def flush_link() -> None:
        nonlocal current_href, link_children
        if current_href is not None and link_children:
            _append_child(
                children,
                {"tag": "a", "attrs": {"href": current_href}, "children": link_children},
            )
        current_href = None
        link_children = []

    for start, end in zip(points, points[1:], strict=False):
        if start >= end:
            continue
        slice_text = text[start:end]
        active_href = next(
            (span.href for span in link_spans if span.start <= start and end <= span.end),
            None,
        )
        active_styles = [
            style
            for style in _STYLE_ORDER
            if any(span.style == style and span.start <= start and end <= span.end for span in style_spans)
        ]

        run_nodes = _text_to_nodes(slice_text)
        for style in reversed(active_styles):
            run_nodes = [{"tag": _STYLE_TAGS[style], "children": run_nodes}]

        if active_href != current_href:
            flush_link()
            current_href = active_href

        target = link_children if current_href is not None else children
        for node in run_nodes:
            _append_child(target, node)

    flush_link()
    return children


def _markdown_block_nodes(markdown: str) -> list[dict[str, Any]]:
    if markdown.startswith("```"):
        lines = markdown.splitlines()
        body_lines = lines[1:-1] if len(lines) >= 2 and lines[-1].strip() == "```" else lines[1:]
        code = "\n".join(body_lines)
        return [{"tag": "pre", "children": [code]}] if code else []
    stripped = markdown.strip()
    return [{"tag": "blockquote", "children": [stripped]}] if stripped else []


def _entity_block_nodes(
    block: dict[str, Any],
    entity_map: dict[str, dict[str, Any]],
    media_by_id: dict[str, dict[str, Any]],
    utf16_to_py: list[int],
) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    nodes: list[dict[str, Any]] = []
    consumed_ranges: list[tuple[int, int]] = []
    raw_ranges = block.get("entityRanges")
    if not isinstance(raw_ranges, list):
        return nodes, consumed_ranges

    ordered = sorted(
        (item for item in raw_ranges if isinstance(item, dict)),
        key=lambda item: item.get("offset") if isinstance(item.get("offset"), int) else 0,
    )
    for er in ordered:
        entity = entity_map.get(str(er.get("key")))
        if not isinstance(entity, dict):
            continue
        etype = str(entity.get("type") or "").upper()
        edata = entity.get("data") if isinstance(entity.get("data"), dict) else {}
        offset = er.get("offset")
        length = er.get("length")
        if (
            not isinstance(offset, bool)
            and not isinstance(length, bool)
            and isinstance(offset, int)
            and isinstance(length, int)
            and length > 0
        ):
            start, end = _utf16_slice_bounds(utf16_to_py, offset, offset + length)
            consumed = (start, end) if start < end else None
        else:
            consumed = None

        if etype == "MEDIA":
            items = edata.get("mediaItems")
            if not isinstance(items, list) and edata.get("mediaId"):
                items = [{"mediaId": edata["mediaId"]}]
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    media_id = str(item.get("mediaId") or "")
                    media_obj = media_by_id.get(media_id)
                    if media_obj is None:
                        continue
                    caption = str(item.get("caption") or edata.get("caption") or "")
                    node = _media_node(media_obj, caption=caption)
                    if node is not None:
                        nodes.append(node)
            if consumed is not None:
                consumed_ranges.append(consumed)
        elif etype == "MARKDOWN":
            nodes.extend(_markdown_block_nodes(str(edata.get("markdown") or "")))
            if consumed is not None:
                consumed_ranges.append(consumed)
        elif etype == "TWEET":
            tweet_id = str(edata.get("tweetId") or "").strip()
            if tweet_id:
                tweet_url = f"https://x.com/i/status/{tweet_id}"
                nodes.append(
                    {
                        "tag": "p",
                        "children": [
                            {"tag": "a", "attrs": {"href": tweet_url}, "children": [tweet_url]}
                        ],
                    }
                )
            if consumed is not None:
                consumed_ranges.append(consumed)
        elif etype == "DIVIDER":
            nodes.append({"tag": "hr"})
            if consumed is not None:
                consumed_ranges.append(consumed)

    return nodes, consumed_ranges


def _remaining_text_after_ranges(text: str, ranges: list[tuple[int, int]]) -> str:
    if not ranges:
        return text
    result = text
    for start, end in sorted(ranges, reverse=True):
        s = max(0, min(start, len(result)))
        e = max(0, min(end, len(result)))
        result = result[:s] + result[e:]
    return result


def parse_article(status: dict[str, Any]) -> ParsedArticle | None:
    article = status.get("article")
    if not isinstance(article, dict) or not article:
        return None

    content = article.get("content") if isinstance(article.get("content"), dict) else {}
    blocks = content.get("blocks") if isinstance(content.get("blocks"), list) else []
    cover_media = article.get("cover_media") if isinstance(article.get("cover_media"), dict) else {}
    cover_node = _media_node(cover_media) if cover_media else None
    raw_title = " ".join(str(article.get("title") or "").split())
    preview_text = " ".join(str(article.get("preview_text") or "").split())

    if not raw_title and not blocks and cover_node is None and not preview_text:
        return None

    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    author_handle = str(author.get("screen_name") or "").strip().lstrip("@")
    author_name = str(author.get("name") or author_handle or "X").strip()
    author_url = f"https://x.com/{author_handle}" if author_handle else None
    source_url = str(status.get("url") or "").replace("https://twitter.com/", "https://x.com/").strip()

    article_id = str(article.get("id") or status.get("id") or "").strip()
    version = str(article.get("modified_at") or article.get("created_at") or "").strip()
    base_key = f"{article_id}:{version}" if version else article_id
    cache_key = f"{RENDERER_VERSION}:{base_key}" if base_key else RENDERER_VERSION
    title = raw_title or (preview_text[:100] if preview_text else f"{author_name} Article")

    entity_map = _normalize_entity_map(content.get("entityMap"))
    media_by_id = _index_media_entities(article.get("media_entities"))

    nodes: list[dict[str, Any]] = []
    if cover_node is not None:
        nodes.append(cover_node)

    list_tag: str | None = None
    list_items: list[dict[str, Any]] = []

    def flush_list() -> None:
        nonlocal list_tag, list_items
        if list_tag and list_items:
            nodes.append({"tag": list_tag, "children": list_items})
        list_tag = None
        list_items = []

    for raw_block in blocks:
        if not isinstance(raw_block, dict):
            continue
        block_type = str(raw_block.get("type") or "unstyled")
        block_text = str(raw_block.get("text") or "")
        utf16_to_py = _build_utf16_to_py_map(block_text)

        entity_nodes, consumed = _entity_block_nodes(raw_block, entity_map, media_by_id, utf16_to_py)
        if entity_nodes:
            flush_list()
            nodes.extend(entity_nodes)
            if block_type == "atomic" or not _remaining_text_after_ranges(block_text, consumed).strip():
                continue

        if block_type == "atomic":
            continue

        if block_type == "code-block":
            flush_list()
            if block_text.strip():
                nodes.append({"tag": "pre", "children": [block_text]})
            continue

        inline_links = _collect_inline_links(raw_block, entity_map, utf16_to_py)
        if block_type in {"unstyled", ""} and block_text.strip() in _HR_TEXTS and not inline_links:
            flush_list()
            nodes.append({"tag": "hr"})
            continue

        if not block_text.strip():
            continue

        allow_bold = block_type not in {"header-one", "header-two", "header-three"}
        style_spans = _collect_style_spans(raw_block, utf16_to_py, allow_bold=allow_bold)
        children = _render_inline(block_text, style_spans, inline_links)
        if not children:
            continue

        if block_type in {"unordered-list-item", "ordered-list-item"}:
            desired_tag = "ul" if block_type == "unordered-list-item" else "ol"
            if list_tag != desired_tag:
                flush_list()
                list_tag = desired_tag
            list_items.append({"tag": "li", "children": children})
            continue

        flush_list()
        if block_type == "header-one":
            tag = "h3"
        elif block_type in {"header-two", "header-three"}:
            tag = "h4"
        elif block_type == "blockquote":
            tag = "blockquote"
        else:
            tag = "p"
        nodes.append({"tag": tag, "children": children})

    flush_list()

    if not nodes:
        nodes.append({"tag": "p", "children": [preview_text or title]})

    return ParsedArticle(
        article_id=article_id,
        cache_key=cache_key,
        title=title,
        author_name=author_name,
        author_url=author_url,
        source_url=source_url,
        extra_text=_clean_extra_text(status.get("text")),
        nodes=tuple(nodes),
        preview_text=preview_text,
    )


def _encoded_size(nodes: list[dict[str, Any]]) -> int:
    return len(json.dumps(nodes, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _footer_nodes(
    *,
    next_url: str | None = None,
    next_label: str = "",
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    children: list[Any] = []
    if next_url and next_label:
        children.append({"tag": "a", "attrs": {"href": next_url}, "children": [next_label]})
    normalized_source = _normalize_href(source_url)
    if normalized_source:
        if children:
            children.append(" · ")
        children.append(
            {"tag": "a", "attrs": {"href": normalized_source}, "children": ["Original post on X"]}
        )
    if not children:
        return []
    return [
        {"tag": "hr"},
        {"tag": "p", "children": children},
    ]


def _make_node(template: dict[str, Any], children: list[Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"tag": template["tag"], "children": children}
    if "attrs" in template:
        node["attrs"] = dict(template["attrs"])
    return node


def _split_string_for_budget(text: str, fits: Callable[[str], bool]) -> list[str]:
    if not text:
        return []
    if fits(text):
        return [text]
    parts: list[str] = []
    remaining = text
    while remaining:
        if fits(remaining):
            parts.append(remaining)
            break
        lo, hi = 1, len(remaining)
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if fits(remaining[:mid]):
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best == 0:
            best = 1

        if best < len(remaining) and remaining[best] == "\n":
            part = remaining[:best]
            remaining = remaining[best + 1 :]
        elif best < len(remaining) and remaining[best] in (" ", "\t"):
            part = remaining[:best]
            remaining = remaining[best + 1 :]
        else:
            chunk = remaining[:best]
            newline_pos = chunk.rfind("\n")
            if newline_pos > 0:
                part = remaining[:newline_pos]
                remaining = remaining[newline_pos + 1 :]
            else:
                ws_pos = max(chunk.rfind(" "), chunk.rfind("\t"))
                if ws_pos > 0:
                    part = remaining[:ws_pos]
                    remaining = remaining[ws_pos + 1 :]
                else:
                    part = remaining[:best]
                    remaining = remaining[best:]
        if part:
            parts.append(part)
    return parts


def _split_container_node(node: dict[str, Any], max_bytes: int) -> list[dict[str, Any]]:
    if _encoded_size([node]) <= max_bytes:
        return [node]
    children = node.get("children")
    if not isinstance(children, list) or not children:
        return [node]

    expanded: list[Any] = []
    wrapper_overhead = _encoded_size([_make_node(node, [])])
    inner_budget = max(64, max_bytes - wrapper_overhead)

    for child in children:
        if _encoded_size([_make_node(node, [child])]) <= max_bytes:
            expanded.append(child)
        elif isinstance(child, str):
            pieces = _split_string_for_budget(
                child,
                lambda s: _encoded_size([_make_node(node, [s])]) <= max_bytes,
            )
            expanded.extend(pieces)
        elif isinstance(child, dict) and isinstance(child.get("children"), list):
            expanded.extend(_split_container_node(child, inner_budget))
        else:
            expanded.append(child)

    result: list[dict[str, Any]] = []
    current: list[Any] = []
    for child in expanded:
        candidate = [*current, child]
        if current and _encoded_size([_make_node(node, candidate)]) > max_bytes:
            result.append(_make_node(node, current))
            current = [child]
        else:
            current = candidate
    if current:
        result.append(_make_node(node, current))
    return result or [node]


def _split_oversized_node(node: dict[str, Any], max_bytes: int) -> list[dict[str, Any]]:
    if _encoded_size([node]) <= max_bytes:
        return [node]
    tag = node.get("tag")
    if tag in _SPLITTABLE_BLOCK_TAGS:
        return _split_container_node(node, max_bytes)
    if tag in {"ul", "ol"}:
        children = node.get("children")
        if not isinstance(children, list) or not children:
            return [node]
        list_overhead = _encoded_size([{"tag": tag, "children": []}])
        li_budget = max(128, max_bytes - list_overhead)
        expanded_items: list[dict[str, Any]] = []
        for item in children:
            if isinstance(item, dict) and item.get("tag") == "li":
                expanded_items.extend(_split_container_node(item, li_budget))
            else:
                expanded_items.append(item)
        result: list[dict[str, Any]] = []
        current_items: list[dict[str, Any]] = []
        for item in expanded_items:
            candidate = [*current_items, item]
            if current_items and _encoded_size([{"tag": tag, "children": candidate}]) > max_bytes:
                result.append({"tag": tag, "children": current_items})
                current_items = [item]
            else:
                current_items = candidate
        if current_items:
            result.append({"tag": tag, "children": current_items})
        return result or [node]
    return [node]


def _split_single_node_for_bisect(node: dict[str, Any]) -> list[dict[str, Any]]:
    tag = node.get("tag")
    if tag not in _SPLITTABLE_BLOCK_TAGS and tag not in {"ul", "ol"}:
        return [node]
    size = _encoded_size([node])
    target = max(64, size // 2)
    parts = _split_oversized_node(node, target)
    if len(parts) >= 2 and all(_encoded_size([part]) < size for part in parts):
        return parts
    children = node.get("children")
    if isinstance(children, list) and len(children) >= 2:
        mid = len(children) // 2
        left = _make_node(node, children[:mid])
        right = _make_node(node, children[mid:])
        if _encoded_size([left]) < size and _encoded_size([right]) < size:
            return [left, right]
    return [node]


def _split_nodes(nodes: list[dict[str, Any]], max_bytes: int = _SAFE_CONTENT_BYTES) -> list[list[dict[str, Any]]]:
    footer_reserve = 512
    limit = max(1024, max_bytes - footer_reserve) if max_bytes > footer_reserve + 128 else max_bytes
    if _encoded_size(nodes) <= limit:
        return [nodes]

    expanded_nodes: list[dict[str, Any]] = []
    for node in nodes:
        if _encoded_size([node]) > limit:
            expanded_nodes.extend(_split_oversized_node(node, limit))
        else:
            expanded_nodes.append(node)

    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    for node in expanded_nodes:
        candidate = [*current, node]
        if current and _encoded_size(candidate) > limit:
            chunks.append(current)
            current = [node]
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


class TelegraphClient:
    def __init__(
        self,
        storage: Storage,
        *,
        base_url: str = "https://api.telegra.ph",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._storage = storage
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            transport=transport,
            headers={"User-Agent": f"FxT2TG/{__version__} (+Telegram bot)"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(self, method: str, data: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self._client.post(f"/{method}", data=data)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegraphError(f"Could not reach Telegraph ({method})") from exc
        if not isinstance(payload, dict):
            raise TelegraphError("Telegraph returned an invalid response")
        return payload

    async def _ensure_token(self, *, refresh: bool = False) -> str:
        if not refresh:
            existing = self._storage.get_setting("telegraph_token")
            if existing:
                return existing

        payload = await self._post(
            "createAccount",
            {"short_name": "FxT2TG", "author_name": "FxT2TG"},
        )
        if not payload.get("ok"):
            raise TelegraphError(str(payload.get("error") or "Telegraph account creation failed"))
        result = payload.get("result")
        token = result.get("access_token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token:
            raise TelegraphError("Telegraph did not return an access token")
        self._storage.set_setting("telegraph_token", token)
        return token

    async def _create_page(
        self,
        title: str,
        nodes: list[dict[str, Any]],
        author_name: str,
        author_url: str | None,
    ) -> str:
        token = await self._ensure_token()
        content_json = json.dumps(nodes, ensure_ascii=False, separators=(",", ":"))
        base_data: dict[str, str] = {
            "title": _clamp_text(title, 256) or "X Article",
            "content": content_json,
            "return_content": "false",
        }
        if author_name.strip():
            base_data["author_name"] = _clamp_text(author_name, 128)
        if author_url:
            base_data["author_url"] = _clamp_text(author_url, 512)

        for attempt in range(2):
            payload = await self._post("createPage", {**base_data, "access_token": token})
            if payload.get("ok"):
                result = payload.get("result")
                url = result.get("url") if isinstance(result, dict) else None
                if isinstance(url, str) and url:
                    return url
                raise TelegraphError("Telegraph did not return a page URL")

            error = str(payload.get("error") or "Telegraph request failed")
            if error == "ACCESS_TOKEN_INVALID" and attempt == 0:
                token = await self._ensure_token(refresh=True)
                continue
            if error == "CONTENT_TOO_BIG":
                raise _ContentTooBigError(error)
            raise TelegraphError(error)

        raise TelegraphError("Telegraph page creation failed")

    async def _create_page_with_bisect(
        self,
        title: str,
        content_nodes: list[dict[str, Any]],
        author_name: str,
        author_url: str | None,
        *,
        footer: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
        source_url: str | None = None,
    ) -> str:
        payload_nodes = [*content_nodes, *footer]
        try:
            return await self._create_page(title, payload_nodes, author_name, author_url)
        except _ContentTooBigError:
            nodes_to_split = content_nodes
            if len(nodes_to_split) <= 1:
                if not nodes_to_split:
                    raise
                split_parts = _split_single_node_for_bisect(nodes_to_split[0])
                if len(split_parts) <= 1:
                    raise
                nodes_to_split = split_parts
            mid = len(nodes_to_split) // 2
            second_url = await self._create_page_with_bisect(
                _clamp_text(title, 256, suffix=" (cont.)"),
                nodes_to_split[mid:],
                author_name,
                author_url,
                footer=footer,
                source_url=source_url,
            )
            return await self._create_page_with_bisect(
                title,
                nodes_to_split[:mid],
                author_name,
                author_url,
                footer=_footer_nodes(
                    next_url=second_url,
                    next_label="Continue reading →",
                    source_url=source_url,
                ),
                source_url=source_url,
            )

    async def publish_article(self, article: ParsedArticle) -> str:
        cached = self._storage.get_telegraph_page(article.cache_key)
        if cached:
            return cached

        chunks = _split_nodes(list(article.nodes))
        total = len(chunks)
        next_url: str | None = None
        for idx in range(total - 1, -1, -1):
            footer = _footer_nodes(
                next_url=next_url,
                next_label=f"Continue reading ({idx + 2}/{total}) →" if next_url is not None else "",
                source_url=article.source_url,
            )
            page_title = (
                article.title
                if idx == 0
                else _clamp_text(article.title, 256, suffix=f" ({idx + 1}/{total})")
            )
            next_url = await self._create_page_with_bisect(
                page_title,
                chunks[idx],
                article.author_name,
                article.author_url,
                footer=footer,
                source_url=article.source_url,
            )

        assert next_url is not None
        self._storage.set_telegraph_page(article.cache_key, next_url)
        return next_url
