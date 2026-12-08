from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from html import unescape
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from . import __version__
from .errors import FailureReason
from .models import MediaAsset, Post
from .telegraph import TelegraphClient, TelegraphError, parse_article

_STATUS_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/(?:i/web/|[^\s/?#]+/)?status/(\d{2,20})(?:[^\s]*)?",
    re.IGNORECASE,
)
_SHORT_STATUS_RE = re.compile(
    r"(?<![/\w.-])(?:(?:i/web|[A-Za-z0-9_]{1,15})/status/|x/)(\d{2,20})(?![/\w])",
    re.IGNORECASE,
)
_STANDALONE_ARTICLE_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/i/article/(\d{2,20})(?:[^\s]*)?",
    re.IGNORECASE,
)
_SHORT_STANDALONE_ARTICLE_RE = re.compile(
    r"(?<![/\w.-])i/article/(\d{2,20})(?![/\w])",
    re.IGNORECASE,
)
_PIXIV_ARTWORK_RE = re.compile(
    r"https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}/)?artworks/(\d{1,20})(?:[^\s]*)?",
    re.IGNORECASE,
)
_SHORT_PIXIV_RE = re.compile(
    r"(?<![/\w.-])pixiv/(?:artworks/)?(\d{1,20})(?![/\w])",
    re.IGNORECASE,
)
_LIST_ITEM_LINK_RE = re.compile(r"(\d{1,2}\.)([A-Z][A-Za-z]*)")


@dataclass(frozen=True, slots=True)
class PostReference:
    provider: Literal["x", "pixiv"]
    post_id: str

    @property
    def canonical_url(self) -> str:
        if self.provider == "x":
            return f"https://x.com/i/status/{self.post_id}"
        return f"https://www.pixiv.net/artworks/{self.post_id}"


class ExtractError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        reason: FailureReason = FailureReason.EXTRACT_FAILED,
        provider: Literal["x", "pixiv"] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.provider = provider


class UnsupportedContentError(ExtractError):
    def __init__(
        self,
        message: str,
        *,
        reason: FailureReason | None = None,
        provider: Literal["x", "pixiv"] | None = None,
    ) -> None:
        resolved = reason or (
            FailureReason.UNSUPPORTED_UGOIRA
            if "ugoira" in message.lower()
            else FailureReason.UNSUPPORTED_CONTENT
        )
        super().__init__(message, reason=resolved, provider=provider)


def extract_standalone_article_url(text: str) -> str | None:
    matches = [
        (match.start(), match.group(0))
        for pattern in (_STANDALONE_ARTICLE_RE, _SHORT_STANDALONE_ARTICLE_RE)
        if (match := pattern.search(text)) is not None
    ]
    return min(matches, key=lambda item: item[0])[1] if matches else None


def extract_status_id(text: str) -> str | None:
    matches = [
        (match.start(), match.group(1))
        for pattern in (_STATUS_RE, _SHORT_STATUS_RE)
        if (match := pattern.search(text)) is not None
    ]
    return min(matches, key=lambda item: item[0])[1] if matches else None


def extract_post_reference(text: str) -> PostReference | None:
    matches = [
        (match.start(), PostReference(provider, match.group(1)))
        for provider, pattern in (
            ("x", _STATUS_RE),
            ("x", _SHORT_STATUS_RE),
            ("pixiv", _PIXIV_ARTWORK_RE),
            ("pixiv", _SHORT_PIXIV_RE),
        )
        if (match := pattern.search(text)) is not None
    ]
    return min(matches, key=lambda item: item[0])[1] if matches else None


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


def parse_post(payload: dict[str, object], *, article_url: str | None = None) -> Post:
    code = payload.get("code")
    status = payload.get("status")
    if code == 404:
        raise ExtractError(
            "FxTwitter could not find this post",
            reason=FailureReason.POST_NOT_FOUND,
            provider="x",
        )
    if code == 429:
        raise ExtractError(
            "FxTwitter rate limited this request",
            reason=FailureReason.RATE_LIMITED,
            provider="x",
        )
    if code != 200 or not isinstance(status, dict):
        raise ExtractError(
            "FxTwitter could not read this post",
            reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
            provider="x",
        )

    status_id = str(status.get("id") or "")
    source_url = str(status.get("url") or "")
    if not status_id or not source_url:
        raise ExtractError(
            "FxTwitter returned an incomplete post",
            reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
            provider="x",
        )

    author = status.get("author") if isinstance(status.get("author"), dict) else {}
    article = parse_article(status)
    if article is not None and article_url:
        extra = _typed_links(article.extra_text, status.get("raw_text")).strip()
        text = f"{article.title}\n\n{extra}" if extra else article.title
        return Post(
            status_id=status_id,
            source_url=source_url.replace("https://twitter.com/", "https://x.com/"),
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
        source_url=source_url.replace("https://twitter.com/", "https://x.com/"),
        text=_typed_links(str(status.get("text") or ""), status.get("raw_text")).strip(),
        author_name=str(author.get("name") or "").strip(),
        author_handle=str(author.get("screen_name") or "").strip(),
        media=tuple(media),
    )


def _plain_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    with_breaks = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    without_tags = re.sub(r"<[^>]+>", "", with_breaks)
    lines = [line.strip() for line in unescape(without_tags).splitlines()]
    return "\n".join(line for line in lines if line)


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
        if detail_payload.get("error") is True or pages_payload.get("error") is True:
            raise ExtractError(
                "Pixiv could not find this artwork",
                reason=FailureReason.POST_NOT_FOUND,
                provider="pixiv",
            )
        raise ExtractError(
            "Pixiv could not read this artwork",
            reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
            provider="pixiv",
        )

    if detail.get("illustType") == 2:
        raise UnsupportedContentError(
            "Pixiv ugoira is not supported",
            reason=FailureReason.UNSUPPORTED_UGOIRA,
            provider="pixiv",
        )
    if detail.get("illustType") not in (0, 1):
        raise UnsupportedContentError(
            "Pixiv returned an unsupported artwork type",
            reason=FailureReason.UNSUPPORTED_CONTENT,
            provider="pixiv",
        )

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
        raise ExtractError(
            "Pixiv returned no downloadable images",
            reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
            provider="pixiv",
        )

    title = str(detail.get("title") or detail.get("illustTitle") or "").strip()
    description = _plain_text(detail.get("description") or detail.get("illustComment"))
    text = title
    if description and description != title:
        text = f"{title}\n\n{description}" if title else description

    return Post(
        status_id=f"pixiv:{artwork_id}",
        source_url=f"https://www.pixiv.net/artworks/{artwork_id}",
        text=text,
        author_name=str(detail.get("userName") or "").strip(),
        author_handle="",
        media=tuple(media),
    )


def _classify_http_error(
    exc: Exception, provider: Literal["x", "pixiv"]
) -> ExtractError:
    service = "FxTwitter" if provider == "x" else "Pixiv"
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if status_code == 404:
            return ExtractError(
                f"{service} could not find this post",
                reason=FailureReason.POST_NOT_FOUND,
                provider=provider,
            )
        if status_code == 429:
            return ExtractError(
                f"{service} rate limited this request",
                reason=FailureReason.RATE_LIMITED,
                provider=provider,
            )
        return ExtractError(
            f"{service} returned HTTP {status_code}",
            reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
            provider=provider,
        )
    if isinstance(exc, httpx.TimeoutException):
        return ExtractError(
            f"Timed out reaching {service}",
            reason=FailureReason.UPSTREAM_TIMEOUT,
            provider=provider,
        )
    if isinstance(exc, httpx.HTTPError):
        return ExtractError(
            f"Could not reach {service}",
            reason=FailureReason.UPSTREAM_NETWORK,
            provider=provider,
        )
    return ExtractError(
        f"{service} returned an invalid response",
        reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
        provider=provider,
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
            raise _classify_http_error(exc, "x") from exc
        if not isinstance(payload, dict):
            raise ExtractError(
                "FxTwitter returned an invalid response",
                reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
                provider="x",
            )

        article_url: str | None = None
        status = payload.get("status")
        if payload.get("code") == 200 and isinstance(status, dict) and self._telegraph is not None:
            article = parse_article(status)
            if article is not None:
                try:
                    article_url = await self._telegraph.publish_article(article)
                except TelegraphError as exc:
                    raise ExtractError(
                        "Could not publish article to Telegraph",
                        reason=FailureReason.TELEGRAPH_FAILED,
                        provider="x",
                    ) from exc
        return parse_post(payload, article_url=article_url)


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
            detail_response = await self._client.get(f"/ajax/illust/{artwork_id}")
            detail_response.raise_for_status()
            pages_response = await self._client.get(f"/ajax/illust/{artwork_id}/pages")
            pages_response.raise_for_status()
            detail_payload = detail_response.json()
            pages_payload = pages_response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise _classify_http_error(exc, "pixiv") from exc
        if not isinstance(detail_payload, dict) or not isinstance(pages_payload, dict):
            raise ExtractError(
                "Pixiv returned an invalid response",
                reason=FailureReason.UPSTREAM_INVALID_RESPONSE,
                provider="pixiv",
            )
        return parse_pixiv_post(artwork_id, detail_payload, pages_payload)


def with_file_ids(media: Iterable[MediaAsset], file_ids: Iterable[str]) -> tuple[MediaAsset, ...]:
    return tuple(
        MediaAsset(item.kind, item.url, item.width, item.height, file_id, item.referer)
        for item, file_id in zip(media, file_ids, strict=True)
    )
