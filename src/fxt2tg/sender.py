from __future__ import annotations

import tempfile
from contextlib import AsyncExitStack, ExitStack, suppress
from html import escape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpcore
import httpx
from telegram import (
    Bot,
    InputFile,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
)
from telegram.constants import ParseMode

from . import __version__
from .models import Draft, DraftMode, MediaAsset, Post
from .net import (
    MAX_MEDIA_REDIRECTS,
    MediaURLError,
    SafeAsyncNetworkBackend,
    resolve_public_ips,
    url_origin,
    validate_media_url,
)
from .render import (
    combined_media_caption,
    combined_source_messages,
    combined_text_messages,
    media_caption,
    rich_message_blocks,
    should_use_slideshow,
    text_messages,
)

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
LOCAL_MAX_VIDEO_BYTES = 2_000_000_000
ALBUM_LIMIT = 10
RICH_MEDIA_LIMIT = 50


class SendError(RuntimeError):
    pass


def _temporary_suffix(asset: MediaAsset) -> str:
    if asset.kind != "photo":
        return ".mp4"
    suffix = Path(urlparse(asset.url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png"} else ".jpg"


def _message_file_id(message: Message) -> str:
    if message.photo:
        return message.photo[-1].file_id
    if message.video:
        return message.video.file_id
    if message.animation:
        return message.animation.file_id
    raise SendError("Telegram did not return a reusable media file ID")


def _install_safe_media_backend(client: httpx.AsyncClient) -> None:
    transport = getattr(client, "_transport", None)
    if not isinstance(transport, httpx.AsyncHTTPTransport):
        return
    pool = getattr(transport, "_pool", None)
    if not isinstance(pool, httpcore.AsyncConnectionPool):
        return
    backend = getattr(pool, "_network_backend", None)
    if backend is not None and not isinstance(backend, SafeAsyncNetworkBackend):
        pool._network_backend = SafeAsyncNetworkBackend(backend)


async def _download(
    client: httpx.AsyncClient,
    asset: MediaAsset,
    destination: Path,
    *,
    local_bot_api: bool = False,
) -> None:
    limit = LOCAL_MAX_VIDEO_BYTES if local_bot_api and asset.kind != "photo" else MAX_DOWNLOAD_BYTES
    if limit == LOCAL_MAX_VIDEO_BYTES:
        limit_label = "2000 MB local Bot API"
    elif local_bot_api:
        limit_label = "50 MB photo download"
    else:
        limit_label = "50 MB cloud Bot API"

    current_url = asset.url
    headers = {"Referer": asset.referer} if asset.referer else {}
    for hop in range(MAX_MEDIA_REDIRECTS + 1):
        try:
            parsed = validate_media_url(current_url)
            await resolve_public_ips(parsed.hostname or "", parsed.port or 443)
        except MediaURLError as exc:
            raise SendError(str(exc)) from exc

        try:
            async with client.stream(
                "GET",
                current_url,
                headers=headers or None,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    if hop >= MAX_MEDIA_REDIRECTS:
                        raise SendError("Media download exceeded maximum redirects")
                    location = response.headers.get("location")
                    if not location:
                        raise SendError("Unsupported media redirect")
                    next_url = urljoin(current_url, location)
                    try:
                        next_parsed = validate_media_url(next_url)
                    except MediaURLError as exc:
                        raise SendError(str(exc)) from exc
                    if url_origin(next_parsed) != url_origin(parsed):
                        headers.pop("Referer", None)
                    current_url = next_url
                    continue

                response.raise_for_status()
                declared = response.headers.get("content-length")
                if declared:
                    try:
                        if int(declared) > limit:
                            raise SendError(f"Media is larger than the {limit_label} limit")
                    except ValueError:
                        pass
                total = 0
                with destination.open("wb") as output:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise SendError(f"Media is larger than the {limit_label} limit")
                        output.write(chunk)
                return
        except MediaURLError as exc:
            raise SendError(str(exc)) from exc


async def send_draft(
    bot: Bot,
    chat_id: int | str,
    draft: Draft,
    *,
    silent: bool = False,
    spoiler: bool = False,
    local_bot_api: bool = False,
) -> tuple[list[Message], tuple[MediaAsset, ...]]:
    messages: list[Message] = []
    posts = draft.posts
    media = tuple(asset for post in posts for asset in post.media)
    media_spoilers = (
        (True,) * len(media) if spoiler else draft.media_spoilers or (False,) * len(media)
    )
    try:
        if not media:
            if len(posts) > 1:
                texts = (
                    combined_text_messages(posts)
                    if draft.mode == "text"
                    else combined_source_messages(posts)
                )
            else:
                texts = text_messages(draft.post, include_source=True, mode=draft.mode)
            article_urls = [post.article_url for post in posts if post.article_url]
            preview_url = article_urls[0] if len(article_urls) == 1 else None
            preview_attached = False
            for text in texts:
                send_kwargs: dict[str, object] = {
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": ParseMode.HTML,
                    "disable_notification": silent,
                }
                if (
                    preview_url
                    and not preview_attached
                    and (preview_url in text or escape(preview_url, quote=True) in text)
                ):
                    send_kwargs["link_preview_options"] = LinkPreviewOptions(url=preview_url)
                    preview_attached = True
                else:
                    send_kwargs["disable_web_page_preview"] = True
                messages.append(await bot.send_message(**send_kwargs))
            return messages, ()

        # Keep native albums to two rows; deeper galleries and GIF mixes use rich messages.
        slideshow = should_use_slideshow(media)
        rich = len(media) > 1 and (
            slideshow or any(item.kind == "animation" for item in media)
        )
        if not rich:
            if len(posts) > 1:
                text_before, caption = combined_media_caption(posts, draft.mode)
            else:
                before, caption = media_caption(draft.post, draft.mode)
                text_before = text_messages(draft.post, include_source=False) if before else []
            for chunk in text_before:
                messages.append(
                    await bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        disable_notification=silent,
                    )
                )

        async with AsyncExitStack() as stack:
            paths: list[Path] | None = None
            if not all(item.file_id for item in media):
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        timeout=httpx.Timeout(90.0),
                        follow_redirects=False,
                        headers={"User-Agent": f"FxT2TG/{__version__} (+Telegram bot)"},
                    )
                )
                _install_safe_media_backend(client)
                temp_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="fxt2tg-"))
                paths = []
                for index, asset in enumerate(media):
                    path = Path(temp_dir) / f"media-{index}{_temporary_suffix(asset)}"
                    await _download(client, asset, path, local_bot_api=local_bot_api)
                    paths.append(path)
            if rich:
                file_ids = []
                for offset in range(0, len(media), RICH_MEDIA_LIMIT):
                    end = offset + RICH_MEDIA_LIMIT
                    chunk_posts = draft.posts if end >= len(media) else ()
                    rich_message = await _send_rich(
                        bot,
                        chat_id,
                        chunk_posts,
                        draft.mode,
                        media[offset:end],
                        paths[offset:end] if paths is not None else None,
                        silent=silent,
                        media_spoilers=media_spoilers[offset:end],
                        slideshow=slideshow,
                    )
                    messages.append(rich_message)
                    file_ids.extend(_rich_file_ids(rich_message))
            else:
                media_messages = await _send_media(
                    bot,
                    chat_id,
                    media,
                    caption,
                    paths,
                    silent=silent,
                    spoiler=spoiler,
                    media_spoilers=media_spoilers,
                )
                messages.extend(media_messages)
                file_ids = [_message_file_id(message) for message in media_messages]

        if len(file_ids) != len(media):
            raise SendError("Telegram did not return a file ID for every media item")
        cached = tuple(
            MediaAsset(
                item.kind,
                item.url,
                item.width,
                item.height,
                file_id,
                item.referer,
            )
            for item, file_id in zip(media, file_ids, strict=True)
        )
        return messages, cached
    except Exception:
        for message in reversed(messages):
            with suppress(Exception):
                await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
        raise


async def _send_rich(
    bot: Bot,
    chat_id: int | str,
    posts: tuple[Post, ...],
    mode: DraftMode,
    media: tuple[MediaAsset, ...],
    paths: list[Path] | None,
    *,
    silent: bool,
    media_spoilers: tuple[bool, ...],
    slideshow: bool,
) -> Message:
    with ExitStack() as stack:
        api_kwargs: dict[str, object] = {"chat_id": chat_id, "disable_notification": silent}
        payloads: list[dict[str, object]] = []
        for index, asset in enumerate(media):
            if asset.file_id:
                value = asset.file_id
            elif paths is not None:
                # Uploaded as a separate multipart field and referenced from the block.
                name = f"media{index}"
                file = stack.enter_context(paths[index].open("rb"))
                api_kwargs[name] = InputFile(file, filename=paths[index].name, read_file_handle=False)
                value = f"attach://{name}"
            else:
                raise SendError("Media has neither a Telegram file ID nor a local file")
            payload: dict[str, object] = {"type": asset.kind, "media": value}
            if asset.kind != "photo":
                payload.update(width=asset.width, height=asset.height)
                if asset.kind == "video":
                    payload["supports_streaming"] = True
            if media_spoilers[index]:
                payload["has_spoiler"] = True
            payloads.append({key: item for key, item in payload.items() if item is not None})
        api_kwargs["rich_message"] = {
            "blocks": rich_message_blocks(posts, mode, payloads, slideshow=slideshow)
        }
        # PTB 22.8 does not model Bot API rich messages.
        return await bot.do_api_request(
            "send_rich_message", api_kwargs=api_kwargs, return_type=Message
        )


def _rich_file_ids(message: Message) -> list[str]:
    rich_message = message.api_kwargs.get("rich_message") or {}
    file_ids: list[str] = []

    def collect(blocks: list[dict[str, object]]) -> None:
        for block in blocks:
            kind = block.get("type")
            if kind in {"collage", "slideshow"}:
                collect(block.get("blocks") or [])
            elif kind == "photo" and block.get("photo"):
                file_ids.append(block["photo"][-1]["file_id"])
            elif kind in {"video", "animation"} and block.get(kind):
                file_ids.append(block[kind]["file_id"])

    collect(rich_message.get("blocks") or [])
    return file_ids


async def _send_media(
    bot: Bot,
    chat_id: int | str,
    media: tuple[MediaAsset, ...],
    caption: str,
    paths: list[Path] | None,
    *,
    silent: bool,
    spoiler: bool,
    media_spoilers: tuple[bool, ...] | None = None,
) -> list[Message]:
    if len(media) > ALBUM_LIMIT:
        messages: list[Message] = []
        try:
            for offset in range(0, len(media), ALBUM_LIMIT):
                batch_paths = paths[offset : offset + ALBUM_LIMIT] if paths is not None else None
                messages.extend(
                    await _send_media(
                        bot,
                        chat_id,
                        media[offset : offset + ALBUM_LIMIT],
                        caption if offset == 0 else "",
                        batch_paths,
                        silent=silent,
                        spoiler=spoiler,
                        media_spoilers=(
                            media_spoilers[offset : offset + ALBUM_LIMIT]
                            if media_spoilers is not None
                            else None
                        ),
                    )
                )
        except Exception:
            for message in reversed(messages):
                with suppress(Exception):
                    await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
            raise
        return messages

    if len(media) > 1 and any(asset.kind == "animation" for asset in media):
        messages: list[Message] = []
        try:
            for index, asset in enumerate(media):
                asset_paths = [paths[index]] if paths is not None else None
                messages.extend(
                    await _send_media(
                        bot,
                        chat_id,
                        (asset,),
                        caption if index == 0 else "",
                        asset_paths,
                        silent=silent,
                        spoiler=spoiler,
                        media_spoilers=(
                            media_spoilers[index : index + 1]
                            if media_spoilers is not None
                            else None
                        ),
                    )
                )
        except Exception:
            for message in reversed(messages):
                with suppress(Exception):
                    await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
            raise
        return messages

    with ExitStack() as stack:
        payloads: list[object] = []
        for index, asset in enumerate(media):
            item_spoiler = media_spoilers[index] if media_spoilers is not None else spoiler
            value: object
            if asset.file_id:
                value = asset.file_id
            elif paths is not None:
                file = stack.enter_context(paths[index].open("rb"))
                value = InputFile(file, attach=len(media) > 1, read_file_handle=False)
            else:
                raise SendError("Media has neither a Telegram file ID nor a local file")

            item_caption = caption if index == 0 else None
            if asset.kind == "photo":
                payloads.append(
                    InputMediaPhoto(
                        value,
                        caption=item_caption,
                        parse_mode=ParseMode.HTML,
                        has_spoiler=item_spoiler,
                    )
                )
            elif asset.kind == "video":
                payloads.append(
                    InputMediaVideo(
                        value,
                        caption=item_caption,
                        parse_mode=ParseMode.HTML,
                        width=asset.width,
                        height=asset.height,
                        supports_streaming=True,
                        has_spoiler=item_spoiler,
                    )
                )
            else:
                payloads.append(value)

        if len(payloads) == 1:
            asset = media[0]
            item_spoiler = media_spoilers[0] if media_spoilers is not None else spoiler
            value = payloads[0] if asset.kind == "animation" else payloads[0].media
            if asset.kind == "photo":
                message = await bot.send_photo(
                    chat_id=chat_id,
                    photo=value,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    disable_notification=silent,
                    has_spoiler=item_spoiler,
                )
            elif asset.kind == "video":
                message = await bot.send_video(
                    chat_id=chat_id,
                    video=value,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    width=asset.width,
                    height=asset.height,
                    supports_streaming=True,
                    disable_notification=silent,
                    has_spoiler=item_spoiler,
                )
            else:
                message = await bot.send_animation(
                    chat_id=chat_id,
                    animation=value,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    width=asset.width,
                    height=asset.height,
                    disable_notification=silent,
                    has_spoiler=item_spoiler,
                )
            return [message]

        return list(
            await bot.send_media_group(
                chat_id=chat_id,
                media=payloads,
                disable_notification=silent,
            )
        )
