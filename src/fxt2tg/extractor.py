from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import (
    parse_qsl,
    unquote,
    urlencode,
    urljoin,
    urlparse,
    urlsplit,
    urlunparse,
)

import httpx

from . import __version__
from ._urls import normalize_x_source_url
from .models import MediaAsset, Post
from .telegraph import ParsedArticle, TelegraphClient, TelegraphError, parse_article

_X_BASE_HOSTS = frozenset(
    {
        "x.com",
        "twitter.com",
        "fxtwitter.com",
        "vxtwitter.com",
        "fixupx.com",
        "fixvx.com",
    }
)
_X_ALLOWED_HOSTS = frozenset(
    f"{prefix}{host}"
    for host in _X_BASE_HOSTS
    for prefix in ("", "www.", "mobile.", "m.")
)
_PIXIV_BASE_HOSTS = frozenset({"pixiv.net", "phixiv.net"})
_PIXIV_ALLOWED_HOSTS = frozenset(
    {
        *(
            f"{prefix}{host}"
            for host in _PIXIV_BASE_HOSTS
            for prefix in ("", "www.", "m.", "mobile.")
        ),
        "touch.pixiv.net",
    }
)
_URL_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)
_X_ID_RE = re.compile(r"[0-9]{2,20}")
_PIXIV_ID_RE = re.compile(r"[0-9]{1,20}")
_PIXIV_LANG_RE = re.compile(r"[a-z]{2}(?:-[a-z]{2})?", re.IGNORECASE)
_SHORT_STATUS_RE = re.compile(
    r"(?<![/A-Za-z0-9_.-])(?:(?:i/web|[A-Za-z0-9_]{1,15})/status(?:es)?/|x/)([0-9]{2,20})(?![/A-Za-z0-9_])",
    re.IGNORECASE,
)
_SHORT_PIXIV_RE = re.compile(
    r"(?<![/A-Za-z0-9_.-])pixiv/(?:artworks/)?([0-9]{1,20})(?![/A-Za-z0-9_])",
    re.IGNORECASE,
)
_LIST_ITEM_LINK_RE = re.compile(r"(\d{1,2}\.)([A-Z][A-Za-z]*)")


@dataclass(frozen=True, slots=True)
class PostReference:
    provider: Literal["x", "pixiv"]
    post_id: str


class ExtractError(RuntimeError):
    pass


class UnsupportedContentError(ExtractError):
    pass


def _trim_url(raw: str) -> str:
    trimmed = raw.rstrip(".,;:!?\"'<>")
    while trimmed.endswith(")") and trimmed.count(")") > trimmed.count("("):
        trimmed = trimmed[:-1].rstrip(".,;:!?\"'<>")
    while trimmed.endswith("]") and trimmed.count("]") > trimmed.count("["):
        trimmed = trimmed[:-1].rstrip(".,;:!?\"'<>")
    return trimmed


def _parse_url_reference(raw_url: str) -> PostReference | None:
    try:
        parsed = urlsplit(_trim_url(raw_url))
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None or port is not None:
        return None
    host = (parsed.hostname or "").lower()
    segments = [segment for segment in parsed.path.split("/") if segment]

    if host in _X_ALLOWED_HOSTS:
        if (
            len(segments) >= 2
            and segments[0].lower() in ("status", "statuses")
            and _X_ID_RE.fullmatch(segments[1])
        ):
            return PostReference("x", segments[1])
        if (
            len(segments) >= 3
            and segments[1].lower() in ("status", "statuses")
            and _X_ID_RE.fullmatch(segments[2])
        ):
            return PostReference("x", segments[2])
        if (
            len(segments) >= 4
            and segments[0].lower() == "i"
            and segments[1].lower() == "web"
            and segments[2].lower() in ("status", "statuses")
            and _X_ID_RE.fullmatch(segments[3])
        ):
            return PostReference("x", segments[3])
        return None

    if host in _PIXIV_ALLOWED_HOSTS:
        if (
            len(segments) >= 2
            and segments[0].lower() in ("artworks", "i")
            and _PIXIV_ID_RE.fullmatch(segments[1])
        ):
            return PostReference("pixiv", segments[1])
        if (
            len(segments) >= 3
            and _PIXIV_LANG_RE.fullmatch(segments[0])
            and segments[1].lower() == "artworks"
            and _PIXIV_ID_RE.fullmatch(segments[2])
        ):
            return PostReference("pixiv", segments[2])
        if (
            len(segments) == 1
            and segments[0].lower() == "member_illust.php"
        ) or (
            len(segments) == 2
            and _PIXIV_LANG_RE.fullmatch(segments[0])
            and segments[1].lower() == "member_illust.php"
        ):
            for key, value in parse_qsl(parsed.query, keep_blank_values=False):
                if key == "illust_id" and _PIXIV_ID_RE.fullmatch(value):
                    return PostReference("pixiv", value)
        return None

    return None


def find_post_references(text: str) -> list[tuple[int, PostReference]]:
    matches: list[tuple[int, PostReference]] = []
    url_spans: list[tuple[int, int]] = []
    for url_match in _URL_RE.finditer(text):
        url_spans.append((url_match.start(), url_match.end()))
        ref = _parse_url_reference(url_match.group(0))
        if ref is not None:
            matches.append((url_match.start(), ref))

    def overlaps_url(start: int, end: int) -> bool:
        return any(start < url_end and end > url_start for url_start, url_end in url_spans)

    for provider, pattern in (
        ("x", _SHORT_STATUS_RE),
        ("pixiv", _SHORT_PIXIV_RE),
    ):
        for short_match in pattern.finditer(text):
            if overlaps_url(short_match.start(), short_match.end()):
                continue
            matches.append((short_match.start(), PostReference(provider, short_match.group(1))))

    matches.sort(key=lambda item: item[0])
    return matches


def extract_post_references(text: str) -> list[PostReference]:
    seen: set[PostReference] = set()
    result: list[PostReference] = []
    for _, ref in find_post_references(text):
        if ref not in seen:
            seen.add(ref)
            result.append(ref)
    return result


def extract_post_reference(text: str) -> PostReference | None:
    references = extract_post_references(text)
    return references[0] if references else None


def original_photo_url(url: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["name"] = "orig"
    return urlunparse(parsed._replace(query=urlencode(query)))


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


def _best_video_url(item: dict[str, object]) -> str | None:
    formats = item.get("formats")
    candidates: list[dict[str, object]] = []
    if isinstance(formats, list):
        candidates = [value for value in formats if isinstance(value, dict) and value.get("url")]

    mp4 = [value for value in candidates if value.get("container") == "mp4"]
    h264 = [value for value in mp4 if value.get("codec") in (None, "h264")]
    pool = h264 or mp4 or candidates
    if pool:
        best = max(
            pool,
            key=lambda value: (
                _positive_int(value.get("width")) or 0,
                _positive_int(value.get("height")) or 0,
                _positive_int(value.get("bitrate")) or 0,
                _positive_int(value.get("size")) or 0,
            ),
        )
        return str(best["url"])

    direct = item.get("url")
    return str(direct) if isinstance(direct, str) and direct else None


def _typed_links(text: str, raw_text: object) -> str:
    """Shows links X detected in scheme-less text the way the author typed them."""
    facets = raw_text.get("facets") if isinstance(raw_text, dict) else None
    if not isinstance(facets, list):
        return text
    start = 0
    for facet in facets:
        if not isinstance(facet, dict) or facet.get("type") != "url":
            continue
        expanded = facet.get("replacement")
        # X expands typed text such as "example.com" or "2.Google" to "http://...".
        if not isinstance(expanded, str) or not expanded.startswith("http://"):
            continue
        position = text.find(expanded, start)
        if position < 0:
            continue
        typed = expanded.removeprefix("http://")
        item = _LIST_ITEM_LINK_RE.fullmatch(typed)
        if item:
            # A numbered step like "2.Google" is not a link; a word joiner stops Telegram linking it.
            typed = f"{item[1]}\u2060{item[2]}"
        text = f"{text[:position]}{typed}{text[position + len(expanded):]}"
        start = position + len(typed)
    return text


def parse_post(
    payload: dict[str, object],
    *,
    article_url: str | None = None,
    article: ParsedArticle | None = None,
) -> Post:
    code = payload.get("code")
    status = payload.get("status")
    if code != 200 or not isinstance(status, dict):
        raise ExtractError("FxTwitter could not read this post")

    raw_id = status.get("id")
    status_id = "" if isinstance(raw_id, bool) or raw_id is None else str(raw_id).strip()
    raw_url = status.get("url")
    if not status_id or not isinstance(raw_url, str) or not raw_url.strip():
        raise ExtractError("FxTwitter returned an incomplete post")
    source_url = normalize_x_source_url(raw_url, status_id)
    if source_url is None:
        raise ExtractError("FxTwitter returned an invalid source URL")

    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    if article_url:
        parsed_article = article if article is not None else parse_article(status)
        if parsed_article is not None:
            extra = _typed_links(parsed_article.extra_text, status.get("raw_text")).strip()
            text = f"{parsed_article.title}\n\n{extra}" if extra else parsed_article.title
            return Post(
                status_id=status_id,
                source_url=source_url,
                text=text,
                author_name=str(author.get("name") or "").strip(),
                author_handle=str(author.get("screen_name") or "").strip(),
                media=(),
                article_url=article_url,
            )

    media_container = status.get("media") if isinstance(status.get("media"), dict) else {}
    all_media = media_container.get("all") if isinstance(media_container, dict) else None
    if not isinstance(all_media, list):
        all_media = []

    media: list[MediaAsset] = []
    for raw in all_media:
        if not isinstance(raw, dict):
            continue
        media_type = raw.get("type")
        if media_type == "photo":
            url = raw.get("url")
            if isinstance(url, str) and url:
                media.append(
                    MediaAsset(
                        "photo",
                        original_photo_url(url),
                        _positive_int(raw.get("width")),
                        _positive_int(raw.get("height")),
                    )
                )
        elif media_type in {"video", "gif"}:
            url = _best_video_url(raw)
            if url:
                media.append(
                    MediaAsset(
                        "animation" if media_type == "gif" else "video",
                        url,
                        _positive_int(raw.get("width")),
                        _positive_int(raw.get("height")),
                    )
                )

    return Post(
        status_id=status_id,
        source_url=source_url,
        text=_typed_links(str(status.get("text") or ""), status.get("raw_text")).strip(),
        author_name=str(author.get("name") or "").strip(),
        author_handle=str(author.get("screen_name") or "").strip(),
        media=tuple(media),
    )


def _normalize_pixiv_href(href: str) -> str | None:
    raw = href.strip()
    if not raw:
        return None
    resolved = urljoin("https://www.pixiv.net/", raw)
    try:
        parsed = urlsplit(resolved)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if host in ("pixiv.net", "www.pixiv.net") and parsed.path == "/jump.php" and parsed.query:
        query = parsed.query
        lower_query = query.lower()
        target = ""
        if lower_query.startswith(("http://", "https://")):
            target = query
        elif lower_query.startswith(("http%3a", "https%3a")):
            target = unquote(query)
        else:
            for key, value in parse_qsl(query, keep_blank_values=False):
                if key == "url" and value:
                    target = value
                    break
        target = target.strip()
        if not target:
            return None
        try:
            target_parsed = urlsplit(target)
        except ValueError:
            return None
        if target_parsed.scheme.lower() not in ("http", "https") or not target_parsed.netloc:
            return None
        return target
    return resolved


def _url_compare_key(value: str) -> str:
    stripped = value.strip()
    lower = stripped.lower()
    if lower.startswith("https://"):
        stripped = stripped[8:]
    elif lower.startswith("http://"):
        stripped = stripped[7:]
    return stripped.rstrip("/")


def _label_matches_url(label: str, url: str) -> bool:
    if _url_compare_key(label) == _url_compare_key(url):
        return True
    if label.lower().startswith(("http://", "https://")) and label.endswith(("...", "…")):
        prefix = label.removesuffix("...").removesuffix("…")
        if prefix and url.startswith(prefix):
            return True
    return False


class _PixivDescriptionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_parts: list[str] | None = None

    def _emit(self, text: str) -> None:
        if self._anchor_parts is not None:
            self._anchor_parts.append(text)
        else:
            self._parts.append(text)

    def _flush_anchor(self) -> None:
        if self._anchor_parts is None:
            return
        raw_label = "".join(self._anchor_parts)
        href = self._anchor_href
        self._anchor_href = None
        self._anchor_parts = None
        label = raw_label.strip()
        leading = " " if label and raw_label[:1].isspace() else ""
        trailing = " " if label and raw_label[-1:].isspace() else ""
        url = _normalize_pixiv_href(href) if href else None
        if not url:
            if label:
                self._parts.append(f"{leading}{label}{trailing}")
            return
        if not label or _label_matches_url(label, url):
            self._parts.append(f"{leading}{url}{trailing}")
        else:
            self._parts.append(f"{leading}{label} ({url}){trailing}")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "br":
            self._emit("\n")
        elif lower in ("p", "div"):
            self._flush_anchor()
            if self._parts and not self._parts[-1].endswith("\n\n"):
                self._parts.append("\n" if self._parts[-1].endswith("\n") else "\n\n")
        elif lower == "a":
            self._flush_anchor()
            attr_map = {key.lower(): value for key, value in attrs}
            self._anchor_href = attr_map.get("href")
            self._anchor_parts = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "br":
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "a":
            self._flush_anchor()
        elif lower in ("p", "div"):
            self._flush_anchor()
            self._parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def render(self) -> str:
        self._flush_anchor()
        raw = "".join(self._parts).replace("\r\n", "\n").replace("\r", "\n")
        lines = [line.strip() for line in raw.split("\n")]
        normalized: list[str] = []
        blank_run = 0
        for line in lines:
            if line:
                normalized.append(line)
                blank_run = 0
            elif normalized and blank_run == 0:
                normalized.append("")
                blank_run = 1
        while normalized and not normalized[-1]:
            normalized.pop()
        return "\n".join(normalized)


def _format_pixiv_description(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    parser = _PixivDescriptionParser()
    parser.feed(value)
    parser.close()
    return parser.render()


def parse_pixiv_post(
    artwork_id: str,
    detail_payload: dict[str, object],
    pages_payload: dict[str, object],
) -> Post:
    detail = detail_payload.get("body")
    pages = pages_payload.get("body")
    if (
        detail_payload.get("error") is not False
        or pages_payload.get("error") is not False
        or not isinstance(detail, dict)
        or not isinstance(pages, list)
    ):
        raise ExtractError("Pixiv could not read this artwork")

    if detail.get("illustType") == 2:
        raise UnsupportedContentError("Pixiv ugoira is not supported")
    if detail.get("illustType") not in (0, 1):
        raise ExtractError("Pixiv returned an unsupported artwork type")

    media: list[MediaAsset] = []
    for raw in pages:
        if not isinstance(raw, dict):
            continue
        urls = raw.get("urls")
        if not isinstance(urls, dict):
            continue
        original = urls.get("original")
        if isinstance(original, str) and original:
            media.append(
                MediaAsset(
                    "photo",
                    original,
                    _positive_int(raw.get("width")),
                    _positive_int(raw.get("height")),
                    referer="https://www.pixiv.net/",
                )
            )
    if not media:
        raise ExtractError("Pixiv returned no downloadable images")

    title = str(detail.get("title") or detail.get("illustTitle") or "").strip()
    description = _format_pixiv_description(detail.get("description") or detail.get("illustComment"))
    text = title
    if description and description != title:
        text = f"{title}\n\n{description}" if title else description

    raw_user_id = detail.get("userId")
    user_id = ""
    if isinstance(raw_user_id, int) and not isinstance(raw_user_id, bool) and raw_user_id > 0:
        user_id = str(raw_user_id)
    elif isinstance(raw_user_id, str):
        candidate = raw_user_id.strip()
        if _PIXIV_ID_RE.fullmatch(candidate):
            user_id = candidate
    author_url = f"https://www.pixiv.net/users/{user_id}" if user_id else None

    return Post(
        status_id=f"pixiv:{artwork_id}",
        source_url=f"https://www.pixiv.net/artworks/{artwork_id}",
        text=text,
        author_name=str(detail.get("userName") or "").strip(),
        author_handle="",
        media=tuple(media),
        author_url=author_url,
    )


class FxTwitterClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30.0,
        telegraph: TelegraphClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._telegraph = telegraph
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            transport=transport,
            headers={"User-Agent": f"FxT2TG/{__version__} (+Telegram bot)"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def get_post(self, status_id: str) -> Post:
        try:
            response = await self._client.get(f"/2/status/{status_id}")
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ExtractError("Could not reach FxTwitter") from exc
        if not isinstance(payload, dict):
            raise ExtractError("FxTwitter returned an invalid response")

        article_url: str | None = None
        article: ParsedArticle | None = None
        status = payload.get("status")
        if payload.get("code") == 200 and isinstance(status, dict) and self._telegraph is not None:
            article = parse_article(status)
            if article is not None:
                try:
                    article_url = await self._telegraph.publish_article(article)
                except TelegraphError as exc:
                    raise ExtractError("Could not publish article to Telegraph") from exc
        return parse_post(payload, article_url=article_url, article=article)


class PixivClient:
    def __init__(
        self,
        *,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url="https://www.pixiv.net",
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            transport=transport,
            headers={
                "User-Agent": f"FxT2TG/{__version__} (+Telegram bot)",
                "Referer": "https://www.pixiv.net/",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def get_post(self, artwork_id: str) -> Post:
        try:
            detail_response, pages_response = await asyncio.gather(
                self._client.get(f"/ajax/illust/{artwork_id}"),
                self._client.get(f"/ajax/illust/{artwork_id}/pages"),
            )
            detail_response.raise_for_status()
            pages_response.raise_for_status()
            detail_payload = detail_response.json()
            pages_payload = pages_response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ExtractError("Could not reach Pixiv") from exc
        if not isinstance(detail_payload, dict) or not isinstance(pages_payload, dict):
            raise ExtractError("Pixiv returned an invalid response")
        return parse_pixiv_post(artwork_id, detail_payload, pages_payload)
