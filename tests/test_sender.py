import asyncio
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from telegram import InputFile, InputMediaDocument, LinkPreviewOptions
from telegram.request._requestparameter import RequestParameter

from fxt2tg.models import Draft, MediaAsset, Post
from fxt2tg.sender import (
    DOWNLOAD_CONCURRENCY,
    DOWNLOAD_WRITE_BUFFER_BYTES,
    SendError,
    _download,
    _send_media,
    send_draft,
)


class FakeBot:
    def __init__(self) -> None:
        self.calls = []
        self._rich_counter = 0
        self._rich_message_id = 20

    async def send_photo(self, **kwargs):
        self.calls.append(("photo", kwargs))
        return SimpleNamespace(
            message_id=10,
            photo=[SimpleNamespace(file_id="cached-photo")],
            video=None,
            animation=None,
            document=None,
        )

    async def send_video(self, **kwargs):
        self.calls.append(("video", kwargs))
        return SimpleNamespace(
            message_id=14,
            photo=None,
            video=SimpleNamespace(file_id="cached-video"),
            animation=None,
            document=None,
        )

    async def send_animation(self, **kwargs):
        self.calls.append(("animation", kwargs))
        return SimpleNamespace(
            message_id=11,
            photo=None,
            video=None,
            animation=SimpleNamespace(file_id="cached-animation"),
            document=None,
        )

    async def send_document(self, **kwargs):
        self.calls.append(("document", kwargs))
        return SimpleNamespace(
            message_id=15,
            photo=None,
            video=None,
            animation=None,
            document=SimpleNamespace(file_id="cached-document"),
        )

    async def send_media_group(self, **kwargs):
        prior_media = sum(
            len(call_kwargs["media"])
            for name, call_kwargs in self.calls
            if name == "media_group"
        )
        self.calls.append(("media_group", kwargs))
        messages = []
        for index, item in enumerate(kwargs["media"]):
            if isinstance(item, InputMediaDocument):
                messages.append(
                    SimpleNamespace(
                        message_id=12 + prior_media + index,
                        photo=None,
                        video=None,
                        animation=None,
                        document=SimpleNamespace(
                            file_id=f"cached-document-{prior_media + index + 1}"
                        ),
                    )
                )
            else:
                messages.append(
                    SimpleNamespace(
                        message_id=12 + prior_media + index,
                        photo=[SimpleNamespace(file_id=f"cached-photo-{prior_media + index + 1}")],
                        video=None,
                        animation=None,
                        document=None,
                    )
                )
        return messages

    async def send_message(self, **kwargs):
        self.calls.append(("message", kwargs))
        return SimpleNamespace(message_id=9, photo=None, video=None, animation=None)

    async def do_api_request(self, endpoint, *, api_kwargs, return_type):
        self.calls.append(("rich", api_kwargs))

        def next_id() -> str:
            self._rich_counter += 1
            return f"rich-{self._rich_counter}"

        def sent(block):
            kind = block["type"]
            if kind in {"collage", "slideshow"}:
                return {"type": kind, "blocks": [sent(item) for item in block["blocks"]]}
            if kind == "photo":
                size = {"file_unique_id": "u", "width": 1, "height": 1}
                return {"type": "photo", "photo": [
                    {**size, "file_id": "thumb"}, {**size, "file_id": next_id()}
                ]}
            if kind in {"video", "animation"}:
                return {"type": kind, kind: {
                    "file_id": next_id(), "file_unique_id": "u",
                    "width": 1, "height": 1, "duration": 1,
                }}
            return block

        message_id = self._rich_message_id
        self._rich_message_id += 1
        return return_type.de_json(
            {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": 42, "type": "private"},
                "rich_message": {"blocks": [sent(block) for block in api_kwargs["rich_message"]["blocks"]]},
            },
            None,
        )

    async def delete_message(self, **kwargs):
        self.calls.append(("delete", kwargs))


def draft(mode="clean", text="#tag") -> Draft:
    post = Post(
        "1234567890123456789",
        "https://x.com/a/status/1234567890123456789",
        text,
        "A",
        "a",
        (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="input-file-id"),),
    )
    return Draft(1, 42, post, mode, "pending")


class SenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_api_streams_video_over_50_mb(self) -> None:
        chunk = b"x" * (1024 * 1024)
        test_case = self

        class VideoStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(51):
                    yield chunk

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-length": str(51 * 1024 * 1024)},
                stream=VideoStream(),
            )

        class StreamingBot(FakeBot):
            async def send_video(self, **kwargs):
                self.assert_streamed_file(kwargs["video"])
                return await super().send_video(**kwargs)

            async def send_media_group(self, **kwargs):
                self.assert_streamed_file(kwargs["media"][0].media)
                return await super().send_media_group(**kwargs)

            @staticmethod
            def assert_streamed_file(value):
                test_case.assertIsInstance(value, InputFile)
                test_case.assertEqual(value.input_file_content.read(1), b"x")

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "video.mp4"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                await _download(
                    client,
                    MediaAsset("video", "https://video.twimg.com/video.mp4"),
                    destination,
                    local_bot_api=True,
                )
            self.assertEqual(destination.stat().st_size, 51 * 1024 * 1024)
            bot = StreamingBot()
            await _send_media(
                bot,
                42,
                (MediaAsset("video", "https://video.twimg.com/video.mp4"),),
                "caption",
                [destination],
                silent=False,
                spoiler=False,
            )
            self.assertEqual(bot.calls[0][0], "video")
            photo_path = Path(temp_dir) / "photo.jpg"
            photo_path.write_bytes(b"photo")
            await _send_media(
                bot,
                42,
                (
                    MediaAsset("video", "https://video.twimg.com/video.mp4"),
                    MediaAsset("photo", "https://pbs.twimg.com/photo.jpg"),
                ),
                "caption",
                [destination, photo_path],
                silent=False,
                spoiler=False,
            )
            self.assertEqual(bot.calls[1][0], "media_group")
            album = RequestParameter.from_input("media", bot.calls[1][1]["media"])
            self.assertEqual(len(album.input_files), 2)
            self.assertTrue(
                all(item["media"].startswith("attach://") for item in json.loads(album.json_value))
            )

    async def test_cloud_api_rejects_video_over_50_mb(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-length": str(51 * 1024 * 1024)})

        with tempfile.TemporaryDirectory() as temp_dir:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaisesRegex(SendError, "50 MB"):
                    await _download(
                        client,
                        MediaAsset("video", "https://video.twimg.com/video.mp4"),
                        Path(temp_dir) / "video.mp4",
                    )

    async def test_local_api_rejects_video_over_2000_mb(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-length": "2000000001"})

        with tempfile.TemporaryDirectory() as temp_dir:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaisesRegex(SendError, "2000 MB"):
                    await _download(
                        client,
                        MediaAsset("video", "https://video.twimg.com/video.mp4"),
                        Path(temp_dir) / "video.mp4",
                        local_bot_api=True,
                    )

    async def test_download_sends_asset_referer(self) -> None:
        seen_referer = None

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal seen_referer
            seen_referer = request.headers.get("referer")
            return httpx.Response(200, content=b"image")

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "image.png"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                await _download(
                    client,
                    MediaAsset(
                        "photo",
                        "https://i.pximg.net/image.png",
                        referer="https://www.pixiv.net/",
                    ),
                    destination,
                )
            self.assertEqual(destination.read_bytes(), b"image")

        self.assertEqual(seen_referer, "https://www.pixiv.net/")

    async def test_photo_over_10_mb_switches_to_fallback_url_as_photo(self) -> None:
        requested: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            if request.url.path.endswith("original.png"):
                return httpx.Response(200, headers={"content-length": str(12 * 1024 * 1024)})
            return httpx.Response(200, content=b"regular-jpg")

        asset = MediaAsset(
            "photo",
            "https://i.pximg.net/original.png",
            2000,
            3000,
            referer="https://www.pixiv.net/",
            fallback_url="https://i.pximg.net/regular.jpg",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "photo.png"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                resolved = await _download(client, asset, destination)
            self.assertEqual(destination.read_bytes(), b"regular-jpg")

        self.assertEqual(
            requested,
            ["https://i.pximg.net/original.png", "https://i.pximg.net/regular.jpg"],
        )
        self.assertEqual(resolved.kind, "photo")
        self.assertEqual(resolved.url, "https://i.pximg.net/regular.jpg")

    async def test_photo_over_10_mb_without_fallback_downgrades_to_document(self) -> None:
        chunk = b"a" * (1024 * 1024)

        class ElevenMbStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(11):
                    yield chunk

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-length": str(11 * 1024 * 1024)},
                stream=ElevenMbStream(),
            )

        asset = MediaAsset("photo", "https://i.pximg.net/huge.png", 2000, 2000)
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "huge.png"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                resolved = await _download(client, asset, destination)
            self.assertEqual(destination.stat().st_size, 11 * 1024 * 1024)

        self.assertEqual(resolved.kind, "document")
        self.assertEqual(resolved.url, "https://i.pximg.net/huge.png")

    async def test_photo_fallback_over_50_mb_still_raises_send_error(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("original.png"):
                return httpx.Response(200, headers={"content-length": str(12 * 1024 * 1024)})
            return httpx.Response(200, headers={"content-length": str(51 * 1024 * 1024)})

        asset = MediaAsset(
            "photo",
            "https://i.pximg.net/original.png",
            2000,
            2000,
            fallback_url="https://i.pximg.net/regular.png",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaisesRegex(SendError, "50 MB"):
                    await _download(client, asset, Path(temp_dir) / "photo.png")

    async def test_dimension_sum_over_10000_uses_fallback_url_without_fetching_original(self) -> None:
        requested: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(200, content=b"regular-bytes")

        asset = MediaAsset(
            "photo",
            "https://i.pximg.net/original.png",
            6000,
            5000,
            referer="https://www.pixiv.net/",
            fallback_url="https://i.pximg.net/regular.jpg",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "photo.png"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                resolved = await _download(client, asset, destination)
            self.assertEqual(destination.read_bytes(), b"regular-bytes")

        self.assertEqual(requested, ["https://i.pximg.net/regular.jpg"])
        self.assertEqual(resolved.kind, "photo")
        self.assertEqual(resolved.url, "https://i.pximg.net/regular.jpg")

    async def test_tall_aspect_ratio_downgrades_to_document_and_caches_file_id(self) -> None:
        requested: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(200, content=b"tall-manga")

        value = draft()
        tall_post = Post(
            "pixiv:999",
            "https://www.pixiv.net/artworks/999",
            "Tall Manga",
            "Artist",
            "",
            (
                MediaAsset(
                    "photo",
                    "https://i.pximg.net/tall.png",
                    500,
                    12000,
                    referer="https://www.pixiv.net/",
                    fallback_url="https://i.pximg.net/tall_regular.jpg",
                ),
            ),
        )
        bot = FakeBot()
        transport = httpx.MockTransport(handler)
        original_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return original_client(transport=transport, **kwargs)

        with patch("fxt2tg.sender.httpx.AsyncClient", client_factory):
            _, cached = await send_draft(
                bot, 42, replace(value, post=tall_post), spoiler=True
            )

        self.assertEqual(requested, ["https://i.pximg.net/tall_regular.jpg"])
        self.assertEqual([name for name, _ in bot.calls], ["document"])
        self.assertNotIn("has_spoiler", bot.calls[0][1])
        self.assertEqual(cached[0].kind, "document")
        self.assertEqual(cached[0].file_id, "cached-document")
        self.assertEqual(cached[0].url, "https://i.pximg.net/tall_regular.jpg")
        self.assertEqual(cached[0].fallback_url, "https://i.pximg.net/tall_regular.jpg")

        # Re-sending with the cached document file_id skips download and sends as document.
        cached_bot = FakeBot()
        await send_draft(
            cached_bot, 42, replace(value, post=replace(tall_post, media=cached)), spoiler=True
        )
        self.assertEqual([name for name, _ in cached_bot.calls], ["document"])
        self.assertEqual(cached_bot.calls[0][1]["document"], "cached-document")
        self.assertNotIn("has_spoiler", cached_bot.calls[0][1])

    async def test_mixed_photo_and_document_batch_bypasses_rich_and_sends_individually(self) -> None:
        value = draft()
        mixed_assets = (
            MediaAsset("photo", "https://i.pximg.net/1.jpg", 900, 1200, file_id="p-1"),
            MediaAsset("document", "https://i.pximg.net/2.png", 500, 12000, file_id="d-2"),
            MediaAsset("photo", "https://i.pximg.net/3.jpg", 900, 1200, file_id="p-3"),
            MediaAsset("photo", "https://i.pximg.net/4.jpg", 900, 1200, file_id="p-4"),
            MediaAsset("photo", "https://i.pximg.net/5.jpg", 900, 1200, file_id="p-5"),
            MediaAsset("photo", "https://i.pximg.net/6.jpg", 900, 1200, file_id="p-6"),
            MediaAsset("photo", "https://i.pximg.net/7.jpg", 900, 1200, file_id="p-7"),
        )
        bot = FakeBot()
        messages, cached = await send_draft(
            bot, 42, replace(value, post=replace(value.post, media=mixed_assets)), spoiler=True
        )

        self.assertEqual(
            [name for name, _ in bot.calls],
            ["photo", "document", "photo", "photo", "photo", "photo", "photo"],
        )
        self.assertTrue(bot.calls[0][1]["has_spoiler"])
        self.assertNotIn("has_spoiler", bot.calls[1][1])
        self.assertEqual(len(messages), 7)
        self.assertEqual(cached[1].kind, "document")
        self.assertEqual(cached[1].file_id, "cached-document")

    async def test_all_document_batch_uses_media_group_with_input_media_document(self) -> None:
        value = draft()
        docs = (
            MediaAsset("document", "https://i.pximg.net/1.png", 500, 12000, file_id="doc-1"),
            MediaAsset("document", "https://i.pximg.net/2.png", 500, 12000, file_id="doc-2"),
        )
        bot = FakeBot()
        messages, cached = await send_draft(
            bot, 42, replace(value, post=replace(value.post, media=docs)), spoiler=True
        )

        self.assertEqual([name for name, _ in bot.calls], ["media_group"])
        album = bot.calls[0][1]["media"]
        self.assertTrue(all(isinstance(item, InputMediaDocument) for item in album))
        self.assertEqual([item.media for item in album], ["doc-1", "doc-2"])
        self.assertEqual(len(messages), 2)
        self.assertEqual([item.file_id for item in cached], ["cached-document-1", "cached-document-2"])

    async def test_download_buffers_multi_chunk_writes_and_handles_empty(self) -> None:
        chunk_size = DOWNLOAD_WRITE_BUFFER_BYTES // 4
        chunks = [bytes([index % 251]) * chunk_size for index in range(10)] + [b"", b"tail-bytes"]
        expected = b"".join(chunks)

        class MultiChunkStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for item in chunks:
                    yield item

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/empty.bin"):
                return httpx.Response(200, content=b"")
            return httpx.Response(200, stream=MultiChunkStream())

        write_sizes: list[int] = []
        original_open = Path.open

        class TrackingWriter:
            def __init__(self, wrapped) -> None:
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                write_sizes.append(len(data))
                return self._wrapped.write(data)

            def close(self) -> None:
                self._wrapped.close()

        def tracking_open(path_self: Path, mode: str = "r", *args, **kwargs):
            handle = original_open(path_self, mode, *args, **kwargs)
            if mode == "wb":
                return TrackingWriter(handle)
            return handle

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "buffered.bin"
            empty_dest = Path(temp_dir) / "empty.bin"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with patch.object(Path, "open", tracking_open):
                    await _download(
                        client,
                        MediaAsset("video", "https://video.twimg.com/buffered.bin"),
                        destination,
                    )
                    await _download(
                        client,
                        MediaAsset("photo", "https://pbs.twimg.com/empty.bin"),
                        empty_dest,
                    )
            self.assertEqual(destination.read_bytes(), expected)
            self.assertEqual(
                write_sizes,
                [
                    DOWNLOAD_WRITE_BUFFER_BYTES,
                    DOWNLOAD_WRITE_BUFFER_BYTES,
                    2 * chunk_size + len(b"tail-bytes"),
                ],
            )
            self.assertEqual(empty_dest.read_bytes(), b"")

    async def test_download_rejects_mid_stream_size_over_limit_and_closes_file(self) -> None:
        class OversizeStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"a" * 600
                yield b"b" * 600

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=OversizeStream())

        closed = False
        written = 0
        original_open = Path.open

        class TrackingWriter:
            def __init__(self, wrapped) -> None:
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                nonlocal written
                written += len(data)
                return self._wrapped.write(data)

            def close(self) -> None:
                nonlocal closed
                closed = True
                self._wrapped.close()

        def tracking_open(path_self: Path, mode: str = "r", *args, **kwargs):
            handle = original_open(path_self, mode, *args, **kwargs)
            return TrackingWriter(handle) if mode == "wb" else handle

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "oversize.mp4"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with (
                    patch("fxt2tg.sender.MAX_DOWNLOAD_BYTES", 1024),
                    patch.object(Path, "open", tracking_open),
                    self.assertRaisesRegex(SendError, "50 MB cloud Bot API"),
                ):
                    await _download(
                        client,
                        MediaAsset("video", "https://video.twimg.com/oversize.mp4"),
                        destination,
                    )
        self.assertTrue(closed)
        self.assertEqual(written, 0)

    async def test_download_closes_file_on_http_error_and_cancellation(self) -> None:
        class FailingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"partial"
                raise httpx.ReadError("stream interrupted")

        async def failing_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=FailingStream())

        closed_handles: list[bool] = []
        original_open = Path.open

        class ErrorTrackingWriter:
            def __init__(self, wrapped) -> None:
                self._wrapped = wrapped
                self.closed = False

            def write(self, data: bytes) -> int:
                return self._wrapped.write(data)

            def close(self) -> None:
                self.closed = True
                closed_handles.append(True)
                self._wrapped.close()

        def tracking_open(path_self: Path, mode: str = "r", *args, **kwargs):
            handle = original_open(path_self, mode, *args, **kwargs)
            return ErrorTrackingWriter(handle) if mode == "wb" else handle

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "fail.mp4"
            async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
                with (
                    patch.object(Path, "open", tracking_open),
                    self.assertRaises(httpx.ReadError),
                ):
                    await _download(
                        client,
                        MediaAsset("video", "https://video.twimg.com/fail.mp4"),
                        destination,
                    )
        self.assertEqual(closed_handles, [True])

        # Verify cancellation while a write is in flight still waits and closes cleanly.
        write_started = threading.Event()
        release_write = threading.Event()
        events: list[str] = []

        class BlockingWriter:
            def __init__(self, wrapped) -> None:
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                write_started.set()
                release_write.wait(timeout=2.0)
                events.append("write_done")
                return self._wrapped.write(data)

            def close(self) -> None:
                events.append("closed")
                self._wrapped.close()

        class BigChunkStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"z" * DOWNLOAD_WRITE_BUFFER_BYTES

        async def big_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=BigChunkStream())

        def blocking_open(path_self: Path, mode: str = "r", *args, **kwargs):
            handle = original_open(path_self, mode, *args, **kwargs)
            return BlockingWriter(handle) if mode == "wb" else handle

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "cancel.mp4"
            async with httpx.AsyncClient(transport=httpx.MockTransport(big_handler)) as client:
                with patch.object(Path, "open", blocking_open):
                    task = asyncio.create_task(
                        _download(
                            client,
                            MediaAsset("video", "https://video.twimg.com/cancel.mp4"),
                            destination,
                        )
                    )
                    await asyncio.to_thread(write_started.wait, 2.0)
                    task.cancel()
                    release_write.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        self.assertEqual(events, ["write_done", "closed"])

    async def test_download_and_send_draft_cleanup_run_off_event_loop(self) -> None:
        main_thread_id = threading.get_ident()
        io_threads: list[int] = []
        original_open = Path.open

        class SlowWriter:
            def __init__(self, wrapped) -> None:
                self._wrapped = wrapped

            def write(self, data: bytes) -> int:
                io_threads.append(threading.get_ident())
                time.sleep(0.05)
                return self._wrapped.write(data)

            def close(self) -> None:
                io_threads.append(threading.get_ident())
                self._wrapped.close()

        def slow_open(path_self: Path, mode: str = "r", *args, **kwargs):
            handle = original_open(path_self, mode, *args, **kwargs)
            return SlowWriter(handle) if mode == "wb" else handle

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"media-bytes")

        ticks = 0
        stop = asyncio.Event()

        async def heartbeat() -> None:
            nonlocal ticks
            while not stop.is_set():
                await asyncio.sleep(0.005)
                ticks += 1

        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "slow.jpg"
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                hb_task = asyncio.create_task(heartbeat())
                try:
                    with patch.object(Path, "open", slow_open):
                        await _download(
                            client,
                            MediaAsset("photo", "https://pbs.twimg.com/slow.jpg"),
                            destination,
                        )
                finally:
                    stop.set()
                    await hb_task
            self.assertEqual(destination.read_bytes(), b"media-bytes")

        self.assertGreaterEqual(ticks, 3)
        self.assertTrue(io_threads)
        self.assertTrue(all(tid != main_thread_id for tid in io_threads))

        # Verify send_draft creates and cleans up TemporaryDirectory off the event loop
        # both on success and when _download fails.
        created_dirs: list[Path] = []
        cleanup_threads: list[int] = []
        real_temp_dir = tempfile.TemporaryDirectory

        class TrackingTempDir:
            def __init__(self, *args, **kwargs) -> None:
                self._inner = real_temp_dir(*args, **kwargs)
                self.name = self._inner.name
                created_dirs.append(Path(self.name))

            def cleanup(self) -> None:
                cleanup_threads.append(threading.get_ident())
                self._inner.cleanup()

        value = draft()
        uncached_post = replace(
            value.post,
            media=(MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),),
        )
        uncached_draft = replace(value, post=uncached_post)

        original_client = httpx.AsyncClient
        ok_transport = httpx.MockTransport(handler)
        fail_transport = httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"content-length": str(60 * 1024 * 1024)})
        )

        with (
            patch("fxt2tg.sender.tempfile.TemporaryDirectory", TrackingTempDir),
            patch(
                "fxt2tg.sender.httpx.AsyncClient",
                lambda **kwargs: original_client(transport=ok_transport, **kwargs),
            ),
        ):
            await send_draft(FakeBot(), 42, uncached_draft)

        with (
            patch("fxt2tg.sender.tempfile.TemporaryDirectory", TrackingTempDir),
            patch(
                "fxt2tg.sender.httpx.AsyncClient",
                lambda **kwargs: original_client(transport=fail_transport, **kwargs),
            ),
            self.assertRaises(SendError),
        ):
            await send_draft(FakeBot(), 42, uncached_draft)

        self.assertEqual(len(created_dirs), 2)
        self.assertTrue(all(not path.exists() for path in created_dirs))
        self.assertEqual(len(cleanup_threads), 2)
        self.assertTrue(all(tid != main_thread_id for tid in cleanup_threads))

    async def test_cached_clean_preview_is_media_plus_source(self) -> None:
        bot = FakeBot()
        messages, media = await send_draft(bot, 42, draft())

        self.assertEqual([name for name, _ in bot.calls], ["photo"])
        self.assertEqual(bot.calls[0][1]["photo"], "input-file-id")
        self.assertFalse(bot.calls[0][1]["disable_notification"])
        self.assertEqual(
            bot.calls[0][1]["caption"],
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>',
        )
        self.assertEqual([message.message_id for message in messages], [10])
        self.assertEqual(media[0].file_id, "cached-photo")

    async def test_cached_text_preview_includes_original_text(self) -> None:
        bot = FakeBot()
        await send_draft(bot, 42, draft("text", "正文"))
        self.assertIn('<a href="https://x.com/a">A</a>:', bot.calls[0][1]["caption"])
        self.assertIn("正文", bot.calls[0][1]["caption"])

    async def test_combined_preview_keeps_each_media_mask_and_source(self) -> None:
        first = draft("clean", "A < B")
        second = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/b.jpg", file_id="pixiv-file"),),
        )
        combined = Draft(
            first.id,
            first.owner_id,
            first.post,
            "clean",
            "pending",
            other_posts=(second,),
            media_spoilers=(True, False),
        )
        bot = FakeBot()
        messages, cached = await send_draft(bot, 42, combined)

        self.assertEqual([name for name, _ in bot.calls], ["media_group"])
        album = bot.calls[0][1]["media"]
        self.assertEqual([item.media for item in album], ["input-file-id", "pixiv-file"])
        self.assertEqual([item.has_spoiler for item in album], [True, False])
        self.assertEqual(
            album[0].caption,
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>\n'
            '❙ <a href="https://www.pixiv.net/artworks/123">Source</a>',
        )
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(cached), 2)

        masked_bot = FakeBot()
        await send_draft(masked_bot, 42, combined, spoiler=True)
        self.assertEqual(
            [item.has_spoiler for item in masked_bot.calls[0][1]["media"]],
            [True, True],
        )

    async def test_long_combined_text_stays_complete_before_media(self) -> None:
        first = draft("text", "字" * 1100)
        second = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/b.jpg", file_id="pixiv-file"),),
        )
        combined = Draft(first.id, 42, first.post, "text", "pending", other_posts=(second,))
        bot = FakeBot()
        await send_draft(bot, 42, combined)

        self.assertEqual([name for name, _ in bot.calls], ["message", "media_group"])
        self.assertIn("字" * 1100, bot.calls[0][1]["text"])
        self.assertIn("作品说明", bot.calls[0][1]["text"])
        self.assertIn("https://www.pixiv.net/artworks/123", bot.calls[0][1]["text"])
        self.assertNotIn("disable_web_page_preview", bot.calls[0][1])
        self.assertEqual(
            bot.calls[0][1]["link_preview_options"],
            LinkPreviewOptions(is_disabled=True),
        )
        self.assertEqual(bot.calls[1][1]["media"][0].caption, "")

    async def test_combined_text_only_clean_preview_shows_sources_only(self) -> None:
        first = draft().post
        second = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            (),
        )
        combined = Draft(
            1,
            42,
            Post(
                first.status_id,
                first.source_url,
                first.text,
                first.author_name,
                first.author_handle,
                (),
            ),
            "clean",
            "pending",
            other_posts=(second,),
        )
        bot = FakeBot()
        await send_draft(bot, 42, combined)

        self.assertEqual([name for name, _ in bot.calls], ["message"])
        self.assertEqual(
            bot.calls[0][1]["text"],
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>\n'
            '❙ <a href="https://www.pixiv.net/artworks/123">Source</a>',
        )

    async def test_combined_masks_follow_media_across_rich_slideshow(self) -> None:
        pixiv = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            tuple(
                MediaAsset("photo", f"https://i.pximg.net/{index}.jpg", file_id=f"pixiv-{index}")
                for index in range(10)
            ),
        )
        other = draft("text", "推文").post
        combined = Draft(
            1,
            42,
            pixiv,
            "text",
            "pending",
            other_posts=(other,),
            media_spoilers=(True,) * 10 + (False,),
        )
        bot = FakeBot()
        messages, cached = await send_draft(bot, 42, combined)

        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual(len(blocks[0]["blocks"]), 11)
        self.assertTrue(all(item["photo"]["has_spoiler"] for item in blocks[0]["blocks"][:10]))
        self.assertNotIn("has_spoiler", blocks[0]["blocks"][10]["photo"])
        self.assertEqual(blocks[1]["text"], ["1. ", "Artist:"])
        self.assertEqual(blocks[-1]["text"]["url"], "https://x.com/a/status/1234567890123456789")
        self.assertEqual([message.message_id for message in messages], [20])
        self.assertEqual([item.file_id for item in cached], [f"rich-{index}" for index in range(1, 12)])

    async def test_combined_animation_keeps_its_own_mask(self) -> None:
        first = draft("text", "照片")
        animation = Post(
            "987654321",
            "https://x.com/c/status/987654321",
            "动画",
            "C",
            "c",
            (MediaAsset("animation", "https://video.twimg.com/c.mp4", file_id="gif-file"),),
        )
        combined = Draft(
            first.id,
            42,
            first.post,
            "text",
            "pending",
            other_posts=(animation,),
            media_spoilers=(False, True),
        )
        bot = FakeBot()
        await send_draft(bot, 42, combined)

        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["photo"], {"type": "photo", "media": "input-file-id"})
        self.assertEqual(
            blocks[1]["animation"], {"type": "animation", "media": "gif-file", "has_spoiler": True}
        )

    async def test_cached_gif_is_sent_as_animation(self) -> None:
        bot = FakeBot()
        value = draft()
        animated = Draft(
            value.id,
            value.owner_id,
            Post(
                value.post.status_id,
                value.post.source_url,
                value.post.text,
                value.post.author_name,
                value.post.author_handle,
                (
                    MediaAsset(
                        "animation",
                        "https://video.twimg.com/a.mp4",
                        file_id="animation-file-id",
                    ),
                ),
            ),
            value.mode,
            value.state,
        )
        _, media = await send_draft(bot, 42, animated)
        self.assertEqual([name for name, _ in bot.calls], ["animation"])
        self.assertFalse(bot.calls[0][1]["disable_notification"])
        self.assertEqual(media[0].file_id, "cached-animation")

    async def test_silent_publish_flag_applies_to_text_and_media(self) -> None:
        bot = FakeBot()
        await send_draft(bot, "@channel", draft("text", "正文"), silent=True)
        self.assertTrue(bot.calls[0][1]["disable_notification"])

        bot = FakeBot()
        await send_draft(bot, "@channel", draft(), silent=True)
        self.assertTrue(bot.calls[0][1]["disable_notification"])
        self.assertFalse(bot.calls[0][1]["has_spoiler"])

        bot = FakeBot()
        value = draft()
        animated = Draft(
            value.id,
            value.owner_id,
            Post(
                value.post.status_id,
                value.post.source_url,
                value.post.text,
                value.post.author_name,
                value.post.author_handle,
                (
                    MediaAsset(
                        "animation",
                        "https://video.twimg.com/a.mp4",
                        file_id="animation-file-id",
                    ),
                ),
            ),
            value.mode,
            value.state,
        )
        await send_draft(bot, "@channel", animated, silent=True)
        self.assertTrue(bot.calls[0][1]["disable_notification"])
        self.assertFalse(bot.calls[0][1]["has_spoiler"])

        bot = FakeBot()
        video = Draft(
            value.id,
            value.owner_id,
            Post(
                value.post.status_id,
                value.post.source_url,
                value.post.text,
                value.post.author_name,
                value.post.author_handle,
                (
                    MediaAsset(
                        "video",
                        "https://video.twimg.com/a.mp4",
                        file_id="video-file-id",
                    ),
                ),
            ),
            value.mode,
            value.state,
        )
        await send_draft(bot, "@channel", video, silent=True)
        self.assertTrue(bot.calls[0][1]["disable_notification"])
        self.assertFalse(bot.calls[0][1]["has_spoiler"])

        bot = FakeBot()
        group = Draft(
            value.id,
            value.owner_id,
            Post(
                value.post.status_id,
                value.post.source_url,
                value.post.text,
                value.post.author_name,
                value.post.author_handle,
                (
                    MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="photo-1"),
                    MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-2"),
                ),
            ),
            value.mode,
            value.state,
        )
        await send_draft(bot, "@channel", group, silent=True)
        self.assertEqual([name for name, _ in bot.calls], ["media_group"])
        self.assertTrue(bot.calls[0][1]["disable_notification"])

        bot = FakeBot()
        await send_draft(bot, "@channel", draft(), silent=True, spoiler=True)
        self.assertTrue(bot.calls[0][1]["disable_notification"])
        self.assertTrue(bot.calls[0][1]["has_spoiler"])

        bot = FakeBot()
        await send_draft(bot, "@channel", group, silent=True, spoiler=True)
        self.assertEqual([name for name, _ in bot.calls], ["media_group"])
        self.assertTrue(bot.calls[0][1]["disable_notification"])
        self.assertTrue(bot.calls[0][1]["media"][0].has_spoiler)
        self.assertTrue(bot.calls[0][1]["media"][1].has_spoiler)

    async def test_text_only_post_sends_author_body_and_source(self) -> None:
        bot = FakeBot()
        value = draft()
        text_only = Draft(
            value.id,
            value.owner_id,
            Post(
                value.post.status_id,
                value.post.source_url,
                "正文",
                value.post.author_name,
                value.post.author_handle,
                (),
            ),
            value.mode,
            value.state,
        )
        messages, media = await send_draft(bot, 42, text_only)
        self.assertEqual([name for name, _ in bot.calls], ["message"])
        self.assertNotIn("disable_web_page_preview", bot.calls[0][1])
        self.assertEqual(
            bot.calls[0][1]["link_preview_options"],
            LinkPreviewOptions(is_disabled=True),
        )
        self.assertEqual(
            bot.calls[0][1]["text"],
            '<a href="https://x.com/a">A</a>:\n\n正文\n\n'
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>',
        )
        self.assertEqual([message.message_id for message in messages], [9])
        self.assertEqual(media, ())

    async def test_more_than_ten_photos_are_one_rich_slideshow(self) -> None:
        bot = FakeBot()
        value = draft()
        assets = tuple(
            MediaAsset(
                "photo",
                f"https://i.pximg.net/{index}.jpg",
                file_id=f"input-{index}",
                referer="https://www.pixiv.net/",
            )
            for index in range(11)
        )
        pixiv = Draft(
            value.id,
            value.owner_id,
            Post(
                "pixiv:123",
                "https://www.pixiv.net/artworks/123",
                "title",
                "Artist",
                "",
                assets,
            ),
            value.mode,
            value.state,
        )

        messages, cached = await send_draft(bot, 42, pixiv, spoiler=True)

        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual(len(blocks[0]["blocks"]), 11)
        self.assertTrue(all(item["photo"]["has_spoiler"] for item in blocks[0]["blocks"]))
        self.assertEqual(blocks[1]["text"]["text"], "❙ Source")
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(cached), 11)
        self.assertEqual(cached[-1].referer, "https://www.pixiv.net/")

    async def test_twenty_x_photos_are_sent_as_one_rich_slideshow(self) -> None:
        bot = FakeBot()
        value = draft()
        assets = tuple(
            MediaAsset(
                "photo",
                f"https://pbs.twimg.com/media/{index}.jpg?name=orig",
                file_id=f"input-{index}",
            )
            for index in range(20)
        )
        x_draft = Draft(
            value.id,
            value.owner_id,
            Post(
                "1000000000000000020",
                "https://x.com/artist/status/1000000000000000020",
                "",
                "Example Artist",
                "artist",
                assets,
            ),
            value.mode,
            value.state,
        )

        messages, cached = await send_draft(bot, 42, x_draft)

        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual(len(blocks[0]["blocks"]), 20)
        self.assertEqual(
            blocks[1],
            {
                "type": "paragraph",
                "text": {
                    "type": "url",
                    "text": "❙ Source",
                    "url": "https://x.com/artist/status/1000000000000000020",
                },
            },
        )
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(cached), 20)

    async def test_more_than_two_album_rows_uses_rich_slideshow(self) -> None:
        def make_draft(count: int, width: int, height: int) -> Draft:
            base = draft()
            assets = tuple(
                MediaAsset(
                    "photo",
                    f"https://pbs.twimg.com/media/{index}.jpg",
                    width,
                    height,
                    file_id=f"p-{index}",
                )
                for index in range(count)
            )
            return replace(base, post=replace(base.post, media=assets))

        bot = FakeBot()
        await send_draft(bot, 42, make_draft(6, 900, 1200))
        self.assertEqual([name for name, _ in bot.calls], ["media_group"])

        bot = FakeBot()
        messages, cached = await send_draft(bot, 42, make_draft(7, 900, 1200))
        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual(len(blocks[0]["blocks"]), 7)
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(cached), 7)

        bot = FakeBot()
        await send_draft(bot, 42, make_draft(4, 1600, 900))
        self.assertEqual([name for name, _ in bot.calls], ["media_group"])

        bot = FakeBot()
        await send_draft(bot, 42, make_draft(5, 1600, 900))
        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        self.assertEqual(bot.calls[0][1]["rich_message"]["blocks"][0]["type"], "slideshow")

    async def test_slideshow_keeps_mixed_animation_and_chunks_over_fifty(self) -> None:
        base = draft()
        mixed_assets = tuple(
            MediaAsset("photo", f"https://pbs.twimg.com/{index}.jpg", 900, 1200, file_id=f"p-{index}")
            for index in range(6)
        ) + (MediaAsset("animation", "https://video.twimg.com/g.mp4", 900, 1200, file_id="gif-1"),)
        bot = FakeBot()
        _, cached = await send_draft(bot, 42, replace(base, post=replace(base.post, media=mixed_assets)))
        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        slideshow = bot.calls[0][1]["rich_message"]["blocks"][0]
        self.assertEqual(slideshow["type"], "slideshow")
        self.assertEqual([item["type"] for item in slideshow["blocks"]], ["photo"] * 6 + ["animation"])
        self.assertEqual(len(cached), 7)

        many_assets = tuple(
            MediaAsset("photo", f"https://i.pximg.net/{index}.jpg", 900, 1200, file_id=f"m-{index}")
            for index in range(52)
        )
        bot = FakeBot()
        messages, cached = await send_draft(bot, 42, replace(base, post=replace(base.post, media=many_assets)))
        self.assertEqual([name for name, _ in bot.calls], ["rich", "rich"])
        first_blocks = bot.calls[0][1]["rich_message"]["blocks"]
        second_blocks = bot.calls[1][1]["rich_message"]["blocks"]
        self.assertEqual(len(first_blocks), 1)
        self.assertEqual(first_blocks[0]["type"], "slideshow")
        self.assertEqual(len(first_blocks[0]["blocks"]), 50)
        self.assertEqual(second_blocks[0]["type"], "slideshow")
        self.assertEqual(len(second_blocks[0]["blocks"]), 2)
        self.assertEqual(second_blocks[1]["text"]["text"], "❙ Source")
        self.assertEqual([msg.message_id for msg in messages], [20, 21])
        self.assertEqual(len(cached), 52)

    async def test_rich_message_uploads_downloaded_media(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"data")

        value = draft()
        post = replace(
            value.post,
            media=(
                MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),
                MediaAsset("animation", "https://video.twimg.com/b.mp4", 320, 240),
            ),
        )
        bot = FakeBot()
        transport = httpx.MockTransport(handler)
        original = httpx.AsyncClient

        def client(**kwargs):
            return original(transport=transport, **kwargs)

        with patch("fxt2tg.sender.httpx.AsyncClient", client):
            _, cached = await send_draft(bot, 42, replace(value, post=post), silent=True)

        api_kwargs = bot.calls[0][1]
        self.assertTrue(api_kwargs["disable_notification"])
        blocks = api_kwargs["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["photo"]["media"], "attach://media0")
        self.assertEqual(
            blocks[1]["animation"],
            {"type": "animation", "media": "attach://media1", "width": 320, "height": 240},
        )
        upload = RequestParameter.from_input("media1", api_kwargs["media1"])
        self.assertIsNone(upload.json_value)
        self.assertIn("media1", upload.multipart_data)
        self.assertEqual([item.file_id for item in cached], ["rich-1", "rich-2"])

    async def test_article_draft_binds_link_preview_to_telegraph_url(self) -> None:
        article = Post(
            "1000000000000000030",
            "https://x.com/author/status/1000000000000000030",
            "Example Article Title\n\nAuthor commentary",
            "Author",
            "author",
            (),
            article_url="https://telegra.ph/Example-Article-Title-01-01",
        )
        bot = FakeBot()
        await send_draft(bot, 42, Draft(1, 42, article, "clean", "pending"))
        kwargs = bot.calls[0][1]
        self.assertNotIn("disable_web_page_preview", kwargs)
        self.assertEqual(
            kwargs["link_preview_options"],
            LinkPreviewOptions(url="https://telegra.ph/Example-Article-Title-01-01"),
        )
        self.assertNotIn("Author commentary", kwargs["text"])

        bot = FakeBot()
        await send_draft(bot, "@channel", Draft(1, 42, article, "text", "pending"), silent=True)
        kwargs = bot.calls[0][1]
        self.assertTrue(kwargs["disable_notification"])
        self.assertEqual(
            kwargs["link_preview_options"],
            LinkPreviewOptions(url="https://telegra.ph/Example-Article-Title-01-01"),
        )
        self.assertIn("Author commentary", kwargs["text"])

    async def test_multi_chunk_article_draft_disables_preview_on_following_chunks(self) -> None:
        article = Post(
            "1000000000000000031",
            "https://x.com/author/status/1000000000000000031",
            "Long Article Title\n\n" + ("a" * 4000),
            "Author",
            "author",
            (),
            article_url="https://telegra.ph/Long-Article-Title-01-01",
        )
        bot = FakeBot()
        await send_draft(bot, 42, Draft(1, 42, article, "text", "pending"))

        self.assertGreaterEqual(len(bot.calls), 2)
        self.assertTrue(all(name == "message" for name, _ in bot.calls))
        first_kwargs = bot.calls[0][1]
        self.assertNotIn("disable_web_page_preview", first_kwargs)
        self.assertEqual(
            first_kwargs["link_preview_options"],
            LinkPreviewOptions(url="https://telegra.ph/Long-Article-Title-01-01"),
        )
        for _, kwargs in bot.calls[1:]:
            self.assertNotIn("disable_web_page_preview", kwargs)
            self.assertEqual(
                kwargs["link_preview_options"],
                LinkPreviewOptions(is_disabled=True),
            )

    async def test_combined_multiple_articles_disable_link_preview_on_all_chunks(self) -> None:
        first = Post(
            "1000000000000000032",
            "https://x.com/author1/status/1000000000000000032",
            "First Article\n\nFirst commentary",
            "Author One",
            "author1",
            (),
            article_url="https://telegra.ph/First-Article-01-01",
        )
        second = Post(
            "1000000000000000033",
            "https://x.com/author2/status/1000000000000000033",
            "Second Article\n\nSecond commentary",
            "Author Two",
            "author2",
            (),
            article_url="https://telegra.ph/Second-Article-01-01",
        )
        combined = Draft(1, 42, first, "text", "pending", other_posts=(second,))
        bot = FakeBot()
        await send_draft(bot, 42, combined)

        self.assertGreaterEqual(len(bot.calls), 1)
        for name, kwargs in bot.calls:
            self.assertEqual(name, "message")
            self.assertNotIn("disable_web_page_preview", kwargs)
            self.assertEqual(
                kwargs["link_preview_options"],
                LinkPreviewOptions(is_disabled=True),
            )

    async def test_concurrent_downloads_are_bounded_and_preserve_order(self) -> None:
        in_flight = 0
        max_in_flight = 0
        requested_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            requested_urls.append(str(request.url))
            try:
                await asyncio.sleep(0.02)
                index = request.url.path.rsplit("/", 1)[-1].split(".", 1)[0]
                return httpx.Response(200, content=f"img-{index}".encode())
            finally:
                in_flight -= 1

        uploaded_bytes: dict[str, bytes] = {}

        class RecordingBot(FakeBot):
            async def do_api_request(self, endpoint, *, api_kwargs, return_type):
                for key, value in api_kwargs.items():
                    if key.startswith("media") and isinstance(value, InputFile):
                        uploaded_bytes[key] = value.input_file_content.read()
                return await super().do_api_request(
                    endpoint, api_kwargs=api_kwargs, return_type=return_type
                )

        base = draft()
        assets = tuple(
            MediaAsset("photo", f"https://pbs.twimg.com/media/{index}.jpg")
            for index in range(20)
        )
        uncached_draft = replace(base, post=replace(base.post, media=assets))
        bot = RecordingBot()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            _, cached = await send_draft(bot, 42, uncached_draft, http_client=client)

        self.assertEqual(len(requested_urls), 20)
        self.assertGreater(max_in_flight, 1)
        self.assertLessEqual(max_in_flight, DOWNLOAD_CONCURRENCY)
        self.assertEqual(max_in_flight, DOWNLOAD_CONCURRENCY)
        self.assertEqual([name for name, _ in bot.calls], ["rich"])
        blocks = bot.calls[0][1]["rich_message"]["blocks"][0]["blocks"]
        self.assertEqual(
            [item["photo"]["media"] for item in blocks],
            [f"attach://media{index}" for index in range(20)],
        )
        self.assertEqual(
            [uploaded_bytes[f"media{index}"] for index in range(20)],
            [f"img-{index}".encode() for index in range(20)],
        )
        self.assertEqual([item.file_id for item in cached], [f"rich-{i}" for i in range(1, 21)])

    async def test_mixed_cached_and_uncached_media_skips_cached_downloads(self) -> None:
        requested_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            return httpx.Response(200, content=b"downloaded-bytes")

        uploaded_album_bytes: list[bytes] = []
        uploaded_rich_bytes: dict[str, bytes] = {}

        class RecordingBot(FakeBot):
            async def send_media_group(self, **kwargs):
                for item in kwargs["media"]:
                    if isinstance(item.media, InputFile):
                        uploaded_album_bytes.append(item.media.input_file_content.read())
                return await super().send_media_group(**kwargs)

            async def do_api_request(self, endpoint, *, api_kwargs, return_type):
                for key, value in api_kwargs.items():
                    if key.startswith("media") and isinstance(value, InputFile):
                        uploaded_rich_bytes[key] = value.input_file_content.read()
                return await super().do_api_request(
                    endpoint, api_kwargs=api_kwargs, return_type=return_type
                )

        # Case 1: 2-item combined album with 1 cached file_id and 1 uncached item
        first = draft("clean", "first")
        second = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "second",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/uncached.jpg"),),
        )
        combined = Draft(
            first.id,
            first.owner_id,
            first.post,
            "clean",
            "pending",
            other_posts=(second,),
            media_spoilers=(True, False),
        )
        bot = RecordingBot()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            _, cached = await send_draft(bot, 42, combined, http_client=client)

        self.assertEqual(requested_urls, ["https://i.pximg.net/uncached.jpg"])
        self.assertEqual([name for name, _ in bot.calls], ["media_group"])
        album = bot.calls[0][1]["media"]
        self.assertEqual(album[0].media, "input-file-id")
        self.assertIsInstance(album[1].media, InputFile)
        self.assertEqual(uploaded_album_bytes, [b"downloaded-bytes"])
        self.assertEqual([item.has_spoiler for item in album], [True, False])
        self.assertEqual([item.file_id for item in cached], ["cached-photo-1", "cached-photo-2"])

        # Case 2: rich message with interleaved cached and uncached items
        requested_urls.clear()
        mixed_rich = replace(
            first,
            post=replace(
                first.post,
                media=(
                    MediaAsset("photo", "https://pbs.twimg.com/c0.jpg", file_id="cached-0"),
                    MediaAsset("animation", "https://video.twimg.com/u1.mp4", 320, 240),
                    MediaAsset("photo", "https://pbs.twimg.com/c2.jpg", file_id="cached-2"),
                ),
            ),
            media_spoilers=(False, True, False),
        )
        rich_bot = RecordingBot()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            _, rich_cached = await send_draft(rich_bot, 42, mixed_rich, http_client=client)

        self.assertEqual(requested_urls, ["https://video.twimg.com/u1.mp4"])
        api_kwargs = rich_bot.calls[0][1]
        blocks = api_kwargs["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["photo"]["media"], "cached-0")
        self.assertEqual(
            blocks[1]["animation"],
            {
                "type": "animation",
                "media": "attach://media1",
                "width": 320,
                "height": 240,
                "has_spoiler": True,
            },
        )
        self.assertEqual(blocks[2]["photo"]["media"], "cached-2")
        self.assertEqual(list(uploaded_rich_bytes.keys()), ["media1"])
        self.assertEqual(uploaded_rich_bytes["media1"], b"downloaded-bytes")
        self.assertEqual([item.file_id for item in rich_cached], ["rich-1", "rich-2", "rich-3"])

    async def test_send_draft_reuses_supplied_http_client_without_closing_it(self) -> None:
        calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, content=b"img")

        base = draft()
        uncached = replace(
            base,
            post=replace(
                base.post,
                media=(MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),),
            ),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared_client:
            with patch(
                "fxt2tg.sender.httpx.AsyncClient",
                side_effect=AssertionError("should not create a new AsyncClient"),
            ):
                await send_draft(FakeBot(), 42, uncached, http_client=shared_client)
                await send_draft(FakeBot(), 42, uncached, http_client=shared_client)
            self.assertFalse(shared_client.is_closed)
        self.assertEqual(calls, 2)

    async def test_download_failure_cancels_siblings_cleans_tempdir_and_rolls_back_messages(
        self,
    ) -> None:
        sibling_started = asyncio.Event()
        sibling_cancelled = False
        created_temp_dirs: list[Path] = []
        original_tempdir = tempfile.TemporaryDirectory

        class TrackingTempDir(original_tempdir):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_temp_dirs.append(Path(self.name))

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal sibling_cancelled
            if request.url.path.endswith("/fail.jpg"):
                await sibling_started.wait()
                return httpx.Response(500, request=request)
            sibling_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                sibling_cancelled = True
                raise
            return httpx.Response(200, content=b"never")

        base = draft("text", "字" * 1100)
        failing_draft = replace(
            base,
            post=replace(
                base.post,
                media=(
                    MediaAsset("photo", "https://pbs.twimg.com/slow1.jpg"),
                    MediaAsset("photo", "https://pbs.twimg.com/fail.jpg"),
                    MediaAsset("photo", "https://pbs.twimg.com/slow2.jpg"),
                ),
            ),
        )
        bot = FakeBot()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch("fxt2tg.sender.tempfile.TemporaryDirectory", TrackingTempDir),
                self.assertRaises(httpx.HTTPStatusError),
            ):
                await send_draft(bot, 42, failing_draft, http_client=client)
            self.assertFalse(client.is_closed)

        self.assertTrue(sibling_cancelled)
        self.assertEqual(len(created_temp_dirs), 1)
        self.assertFalse(created_temp_dirs[0].exists())
        self.assertEqual([name for name, _ in bot.calls], ["message", "delete"])
        self.assertEqual(bot.calls[1][1], {"chat_id": 42, "message_id": 9})


if __name__ == "__main__":
    unittest.main()
