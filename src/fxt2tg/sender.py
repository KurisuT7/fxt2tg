from __future__ import annotations

import asyncio
import tempfile
from contextlib import AsyncExitStack, ExitStack, suppress
from dataclasses import replace
from html import escape
from pathlib import Path
from urllib.parse import urlparse

import httpx
from telegram import (
    Bot,
    InputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
)
from telegram.constants import ParseMode

from . import __version__
from .models import Draft, DraftMode, MediaAsset, Post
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
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_DIMENSION_SUM = 10_000
MAX_PHOTO_ASPECT_RATIO = 20
LOCAL_MAX_VIDEO_BYTES = 2_000_000_000
DOWNLOAD_WRITE_BUFFER_BYTES = 1024 * 1024
ALBUM_LIMIT = 10
RICH_MEDIA_LIMIT = 50
DOWNLOAD_CONCURRENCY = 6


class SendError(RuntimeError):
    pass


class _FileTooLargeError(SendError):
    pass


def _temporary_suffix(asset: MediaAsset, *, url: str | None = None) -> str:
    if asset.kind in {"video", "animation"}:
        return ".mp4"
    suffix = Path(urlparse(url or asset.url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else ".jpg"


def _exceeds_photo_dimension_sum(asset: MediaAsset) -> bool:
    return (
        asset.kind == "photo"
        and asset.width is not None
        and asset.height is not None
        and asset.width + asset.height > MAX_PHOTO_DIMENSION_SUM
    )


def _exceeds_photo_aspect_ratio(asset: MediaAsset) -> bool:
    if asset.kind != "photo" or not asset.width or not asset.height:
        return False
    return max(asset.width, asset.height) > min(asset.width, asset.height) * MAX_PHOTO_ASPECT_RATIO


def _message_file_id(message: Message) -> str:
    if message.photo:
        return message.photo[-1].file_id
    if message.video:
        return message.video.file_id
    if message.animation:
        return message.animation.file_id
    if getattr(message, "document", None):
        return message.document.file_id
    raise SendError("Telegram did not return a reusable media file ID")


async def _stream_to_path(
    client: httpx.AsyncClient,
    url: str,
    destination: Path,
    *,
    limit: int,
    limit_label: str,
    headers: dict[str, str] | None,
) -> int:
    total = 0
    async with client.stream("GET", url, headers=headers) as response:
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and int(declared) > limit:
            raise _FileTooLargeError(f"Media is larger than the {limit_label} limit")
        output = await asyncio.to_thread(destination.open, "wb")
        buffer = bytearray()
        pending_write: asyncio.Task[int] | None = None

        async def flush(data: bytes) -> None:
            nonlocal pending_write
            pending_write = asyncio.create_task(asyncio.to_thread(output.write, data))
            try:
                await asyncio.shield(pending_write)
            finally:
                if pending_write.done():
                    pending_write = None

        try:
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    raise _FileTooLargeError(f"Media is larger than the {limit_label} limit")
                if not buffer and len(chunk) >= DOWNLOAD_WRITE_BUFFER_BYTES:
                    await flush(chunk)
                else:
                    buffer.extend(chunk)
                    if len(buffer) >= DOWNLOAD_WRITE_BUFFER_BYTES:
                        payload = bytes(buffer)
                        buffer.clear()
                        await flush(payload)
            if buffer:
                payload = bytes(buffer)
                buffer.clear()
                await flush(payload)
        finally:
            if pending_write is not None:
                with suppress(Exception):
                    await pending_write
            await asyncio.to_thread(output.close)
    return total


async def _download(
    client: httpx.AsyncClient,
    asset: MediaAsset,
    destination: Path,
    *,
    local_bot_api: bool = False,
) -> MediaAsset:
    headers = {"Referer": asset.referer} if asset.referer else None

    if asset.kind != "photo":
        limit = (
            LOCAL_MAX_VIDEO_BYTES
            if local_bot_api and asset.kind in {"video", "animation"}
            else MAX_DOWNLOAD_BYTES
        )
        if limit == LOCAL_MAX_VIDEO_BYTES:
            limit_label = "2000 MB local Bot API"
        elif local_bot_api:
            limit_label = "50 MB document download"
        else:
            limit_label = "50 MB cloud Bot API"
        await _stream_to_path(
            client,
            asset.url,
            destination,
            limit=limit,
            limit_label=limit_label,
            headers=headers,
        )
        return asset

    download_limit_label = (
        "50 MB photo download" if local_bot_api else "50 MB cloud Bot API"
    )
    exceeds_sum = _exceeds_photo_dimension_sum(asset)
    exceeds_ratio = _exceeds_photo_aspect_ratio(asset)

    if exceeds_sum or exceeds_ratio:
        if asset.fallback_url:
            size = await _stream_to_path(
                client,
                asset.fallback_url,
                destination,
                limit=MAX_DOWNLOAD_BYTES,
                limit_label=download_limit_label,
                headers=headers,
            )
            if exceeds_ratio or size > MAX_PHOTO_BYTES:
                return replace(asset, kind="document", url=asset.fallback_url)
            return replace(asset, url=asset.fallback_url)
        await _stream_to_path(
            client,
            asset.url,
            destination,
            limit=MAX_DOWNLOAD_BYTES,
            limit_label=download_limit_label,
            headers=headers,
        )
        return replace(asset, kind="document")

    if asset.fallback_url:
        try:
            await _stream_to_path(
                client,
                asset.url,
                destination,
                limit=MAX_PHOTO_BYTES,
                limit_label="10 MB photo",
                headers=headers,
            )
            return asset
        except _FileTooLargeError:
            size = await _stream_to_path(
                client,
                asset.fallback_url,
                destination,
                limit=MAX_DOWNLOAD_BYTES,
                limit_label=download_limit_label,
                headers=headers,
            )
            if size > MAX_PHOTO_BYTES:
                return replace(asset, kind="document", url=asset.fallback_url)
            return replace(asset, url=asset.fallback_url)

    size = await _stream_to_path(
        client,
        asset.url,
        destination,
        limit=MAX_DOWNLOAD_BYTES,
        limit_label=download_limit_label,
        headers=headers,
    )
    if size > MAX_PHOTO_BYTES:
        return replace(asset, kind="document")
    return asset


async def send_draft(
    bot: Bot,
    chat_id: int | str,
    draft: Draft,
    *,
    silent: bool = False,
    spoiler: bool = False,
    local_bot_api: bool = False,
    http_client: httpx.AsyncClient | None = None,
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
                    send_kwargs["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
                messages.append(await bot.send_message(**send_kwargs))
            return messages, ()

        # Keep native albums to two rows; deeper galleries and GIF mixes use rich messages,
        # except when any item is a document (which rich messages do not support).
        slideshow = should_use_slideshow(media)
        rich = (
            not any(item.kind == "document" for item in media)
            and len(media) > 1
            and (slideshow or any(item.kind == "animation" for item in media))
        )
        caption = ""
        text_before_sent = False

        async def send_text_before() -> None:
            nonlocal caption, text_before_sent
            if text_before_sent:
                return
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
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        disable_notification=silent,
                    )
                )
            text_before_sent = True

        if not rich:
            await send_text_before()

        async with AsyncExitStack() as stack:
            paths: list[Path | None] | None = None
            uncached = [
                (index, asset) for index, asset in enumerate(media) if not asset.file_id
            ]
            if uncached:
                client = (
                    http_client
                    if http_client is not None
                    else await stack.enter_async_context(
                        httpx.AsyncClient(
                            timeout=httpx.Timeout(90.0),
                            follow_redirects=True,
                            headers={"User-Agent": f"FxT2TG/{__version__} (+Telegram bot)"},
                        )
                    )
                )
                temp_dir = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="fxt2tg-")
                stack.push_async_callback(asyncio.to_thread, temp_dir.cleanup)
                paths = [None] * len(media)
                resolved_media = list(media)
                semaphore = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

                async def download_item(index: int, asset: MediaAsset) -> None:
                    path = Path(temp_dir.name) / f"media-{index}{_temporary_suffix(asset)}"
                    async with semaphore:
                        resolved = await _download(
                            client, asset, path, local_bot_api=local_bot_api
                        )
                        resolved_suffix = _temporary_suffix(resolved)
                        if resolved_suffix != path.suffix:
                            renamed = path.with_suffix(resolved_suffix)
                            await asyncio.to_thread(path.rename, renamed)
                            path = renamed
                    resolved_media[index] = resolved
                    paths[index] = path

                tasks = [
                    asyncio.create_task(download_item(index, asset))
                    for index, asset in uncached
                ]
                try:
                    done, _ = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_EXCEPTION
                    )
                    first_exc: BaseException | None = None
                    for task in done:
                        if not task.cancelled():
                            exc = task.exception()
                            if exc is not None and first_exc is None:
                                first_exc = exc
                    if first_exc is not None:
                        raise first_exc
                except BaseException:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                media = tuple(resolved_media)

            if rich and any(item.kind == "document" for item in media):
                rich = False
                await send_text_before()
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
                item.fallback_url,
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
    paths: list[Path | None] | None,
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
            elif paths is not None and (path := paths[index]) is not None:
                # Uploaded as a separate multipart field and referenced from the block.
                name = f"media{index}"
                file = stack.enter_context(path.open("rb"))
                api_kwargs[name] = InputFile(file, filename=path.name, read_file_handle=False)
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
    paths: list[Path | None] | None,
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

    has_animation = any(asset.kind == "animation" for asset in media)
    has_document = any(asset.kind == "document" for asset in media)
    all_documents = all(asset.kind == "document" for asset in media)
    if len(media) > 1 and (has_animation or (has_document and not all_documents)):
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
            elif paths is not None and (path := paths[index]) is not None:
                file = stack.enter_context(path.open("rb"))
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
            elif asset.kind == "document":
                payloads.append(
                    InputMediaDocument(
                        value,
                        caption=item_caption,
                        parse_mode=ParseMode.HTML,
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
            elif asset.kind == "document":
                message = await bot.send_document(
                    chat_id=chat_id,
                    document=value,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    disable_notification=silent,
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
