from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Sequence
from contextlib import AsyncExitStack, ExitStack, suppress
from html import escape
from pathlib import Path
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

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
MAX_TOTAL_DOWNLOAD_BYTES = 250 * 1024 * 1024
LOCAL_MAX_TOTAL_DOWNLOAD_BYTES = LOCAL_MAX_VIDEO_BYTES
MAX_CONCURRENT_DOWNLOAD_JOBS = 3
ALBUM_LIMIT = 10
DOWNLOAD_WRITE_BUFFER_BYTES = 1024 * 1024
RICH_MEDIA_LIMIT = 50
DOWNLOAD_CONCURRENCY = 6

_DOWNLOAD_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _default_download_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _DOWNLOAD_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOAD_JOBS)
        _DOWNLOAD_SEMAPHORES[loop] = semaphore
    return semaphore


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


class _DownloadBudget:
    def __init__(self, remaining: int) -> None:
        self.remaining = remaining

    def check_declared(self, size: int) -> None:
        if size > self.remaining:
            raise SendError("Total media size exceeds the per-draft download limit")

    def consume(self, size: int) -> None:
        if size > self.remaining:
            raise SendError("Total media size exceeds the per-draft download limit")
        self.remaining -= size


async def _download(
    client: httpx.AsyncClient,
    asset: MediaAsset,
    destination: Path,
    *,
    local_bot_api: bool = False,
    remaining_budget: int | None = None,
    budget: _DownloadBudget | None = None,
) -> int:
    total = 0
    if budget is None and remaining_budget is not None:
        budget = _DownloadBudget(remaining_budget)
    limit = LOCAL_MAX_VIDEO_BYTES if local_bot_api and asset.kind != "photo" else MAX_DOWNLOAD_BYTES
    if limit == LOCAL_MAX_VIDEO_BYTES:
        limit_label = "2000 MB local Bot API"
    elif local_bot_api:
        limit_label = "50 MB photo download"
    else:
        limit_label = "50 MB cloud Bot API"
    headers = {"Referer": asset.referer} if asset.referer else None
    async with client.stream("GET", asset.url, headers=headers) as response:
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and declared.strip().isdigit():
            declared_bytes = int(declared)
            if declared_bytes > limit:
                raise SendError(f"Media is larger than the {limit_label} limit")
            if budget is not None:
                budget.check_declared(declared_bytes)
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
                    raise SendError(f"Media is larger than the {limit_label} limit")
                if budget is not None:
                    budget.consume(len(chunk))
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


async def _download_batch(
    client: httpx.AsyncClient,
    batch_media: Sequence[MediaAsset],
    temp_dir: Path,
    *,
    local_bot_api: bool,
    budget: _DownloadBudget,
) -> list[Path | None]:
    paths: list[Path | None] = [None] * len(batch_media)
    uncached = [(index, asset) for index, asset in enumerate(batch_media) if not asset.file_id]
    if not uncached:
        return paths

    semaphore = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

    async def download_item(index: int, asset: MediaAsset) -> None:
        path = temp_dir / f"media-{index}{_temporary_suffix(asset)}"
        async with semaphore:
            await _download(
                client,
                asset,
                path,
                local_bot_api=local_bot_api,
                budget=budget,
            )
        paths[index] = path

    tasks = [asyncio.create_task(download_item(index, asset)) for index, asset in uncached]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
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
    return paths


async def send_draft(
    bot: Bot,
    chat_id: int | str,
    draft: Draft,
    *,
    silent: bool = False,
    spoiler: bool = False,
    local_bot_api: bool = False,
    http_client: httpx.AsyncClient | None = None,
    max_total_bytes: int | None = None,
    download_semaphore: asyncio.Semaphore | None = None,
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
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        disable_notification=silent,
                    )
                )

        needs_download = any(not item.file_id for item in media)
        budget = _DownloadBudget(
            max_total_bytes
            if max_total_bytes is not None
            else (LOCAL_MAX_TOTAL_DOWNLOAD_BYTES if local_bot_api else MAX_TOTAL_DOWNLOAD_BYTES)
        )
        file_ids: list[str] = []

        async with AsyncExitStack() as stack:
            client: httpx.AsyncClient | None = None
            if needs_download:
                semaphore = (
                    download_semaphore
                    if download_semaphore is not None
                    else _default_download_semaphore()
                )
                await stack.enter_async_context(semaphore)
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
            if rich:
                for offset in range(0, len(media), RICH_MEDIA_LIMIT):
                    end = offset + RICH_MEDIA_LIMIT
                    batch_media = media[offset:end]
                    chunk_posts = draft.posts if end >= len(media) else ()
                    async with AsyncExitStack() as batch_stack:
                        batch_paths: list[Path | None] | None = None
                        if client is not None and any(not item.file_id for item in batch_media):
                            temp_dir = await asyncio.to_thread(
                                tempfile.TemporaryDirectory, prefix="fxt2tg-"
                            )
                            batch_stack.push_async_callback(asyncio.to_thread, temp_dir.cleanup)
                            batch_paths = await _download_batch(
                                client,
                                batch_media,
                                Path(temp_dir.name),
                                local_bot_api=local_bot_api,
                                budget=budget,
                            )
                        rich_message = await _send_rich(
                            bot,
                            chat_id,
                            chunk_posts,
                            draft.mode,
                            batch_media,
                            batch_paths,
                            silent=silent,
                            media_spoilers=media_spoilers[offset:end],
                            slideshow=slideshow,
                        )
                    messages.append(rich_message)
                    file_ids.extend(_rich_file_ids(rich_message))
            else:
                for offset in range(0, len(media), ALBUM_LIMIT):
                    end = offset + ALBUM_LIMIT
                    batch_media = media[offset:end]
                    async with AsyncExitStack() as batch_stack:
                        batch_paths = None
                        if client is not None and any(not item.file_id for item in batch_media):
                            temp_dir = await asyncio.to_thread(
                                tempfile.TemporaryDirectory, prefix="fxt2tg-"
                            )
                            batch_stack.push_async_callback(asyncio.to_thread, temp_dir.cleanup)
                            batch_paths = await _download_batch(
                                client,
                                batch_media,
                                Path(temp_dir.name),
                                local_bot_api=local_bot_api,
                                budget=budget,
                            )
                        media_messages = await _send_media(
                            bot,
                            chat_id,
                            batch_media,
                            caption if offset == 0 else "",
                            batch_paths,
                            silent=silent,
                            spoiler=spoiler,
                            media_spoilers=media_spoilers[offset:end],
                        )
                    messages.extend(media_messages)
                    file_ids.extend(_message_file_id(message) for message in media_messages)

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
    paths: Sequence[Path | None] | None,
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
    paths: Sequence[Path | None] | None,
    *,
    silent: bool,
    spoiler: bool,
    media_spoilers: tuple[bool, ...] | None = None,
) -> list[Message]:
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
