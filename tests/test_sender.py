import asyncio
import json
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from telegram import InputFile, LinkPreviewOptions
from telegram.request._requestparameter import RequestParameter

from fxt2tg.app import FxT2TGBot
from fxt2tg.config import Config
from fxt2tg.extractor import PostReference
from fxt2tg.models import Draft, MediaAsset, Post
from fxt2tg.sender import SendError, _download, _send_media, send_draft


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
        )

    async def send_video(self, **kwargs):
        self.calls.append(("video", kwargs))
        return SimpleNamespace(
            message_id=14,
            photo=None,
            video=SimpleNamespace(file_id="cached-video"),
            animation=None,
        )

    async def send_animation(self, **kwargs):
        self.calls.append(("animation", kwargs))
        return SimpleNamespace(
            message_id=11,
            photo=None,
            video=None,
            animation=SimpleNamespace(file_id="cached-animation"),
        )

    async def send_media_group(self, **kwargs):
        prior_media = sum(
            len(call_kwargs["media"])
            for name, call_kwargs in self.calls
            if name == "media_group"
        )
        self.calls.append(("media_group", kwargs))
        return [
            SimpleNamespace(
                message_id=12 + prior_media + index,
                photo=[SimpleNamespace(file_id=f"cached-photo-{prior_media + index + 1}")],
                video=None,
                animation=None,
            )
            for index, _ in enumerate(kwargs["media"])
        ]

    async def send_message(self, *args, **kwargs):
        if len(args) >= 1 and "chat_id" not in kwargs:
            kwargs["chat_id"] = args[0]
        if len(args) >= 2 and "text" not in kwargs:
            kwargs["text"] = args[1]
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

    async def test_download_rejects_disallowed_urls_and_non_public_dns_before_request(self) -> None:
        called = False

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, content=b"should-not-fetch")

        with tempfile.TemporaryDirectory() as temp_dir:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                for bad_url in (
                    "http://127.0.0.1:8080/internal.jpg",
                    "https://10.0.0.1/private.jpg",
                    "https://[::1]/loopback.jpg",
                    "https://169.254.169.254/latest/meta-data/",
                    "http://pbs.twimg.com/a.jpg",
                    "file:///etc/passwd",
                    "ftp://pbs.twimg.com/a.jpg",
                    "https://evil.example/a.jpg",
                ):
                    with self.subTest(url=bad_url):
                        with self.assertRaises(SendError) as ctx:
                            await _download(
                                client,
                                MediaAsset("photo", bad_url),
                                Path(temp_dir) / "out.jpg",
                            )
                        self.assertNotIn("127.0.0.1", str(ctx.exception))
                        self.assertNotIn("169.254.169.254", str(ctx.exception))

                for bad_ip, family in (
                    ("127.0.0.1", socket.AF_INET),
                    ("10.0.0.5", socket.AF_INET),
                    ("169.254.169.254", socket.AF_INET),
                    ("::1", socket.AF_INET6),
                    ("::ffff:127.0.0.1", socket.AF_INET6),
                ):
                    sockaddr = (bad_ip, 443) if family == socket.AF_INET else (bad_ip, 443, 0, 0)
                    records = [(family, socket.SOCK_STREAM, 6, "", sockaddr)]
                    with self.subTest(resolved_ip=bad_ip):
                        with patch("socket.getaddrinfo", return_value=records):
                            with self.assertRaises(SendError) as ctx:
                                await _download(
                                    client,
                                    MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),
                                    Path(temp_dir) / "out.jpg",
                                )
                        self.assertNotIn(bad_ip, str(ctx.exception))

        self.assertFalse(called)

    async def test_download_blocks_redirects_to_internal_or_disallowed_targets(self) -> None:
        requested_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            return httpx.Response(
                302,
                headers={"Location": "http://127.0.0.1:9999/internal/canary.jpg"},
            )

        public_records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("socket.getaddrinfo", return_value=public_records):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertRaises(SendError) as ctx:
                        await _download(
                            client,
                            MediaAsset("photo", "https://pbs.twimg.com/redirect.jpg"),
                            Path(temp_dir) / "out.jpg",
                        )
                    self.assertNotIn("127.0.0.1", str(ctx.exception))

        self.assertEqual(requested_urls, ["https://pbs.twimg.com/redirect.jpg"])

    async def test_download_redirect_strips_referer_cross_origin_and_enforces_hop_limit(self) -> None:
        seen_headers: list[tuple[str, str | None]] = []

        async def cross_origin_handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append((str(request.url), request.headers.get("referer")))
            if request.url.host == "i.pximg.net" and request.url.path == "/start.png":
                return httpx.Response(302, headers={"Location": "/same-origin.png"})
            if request.url.host == "i.pximg.net" and request.url.path == "/same-origin.png":
                return httpx.Response(302, headers={"Location": "https://pbs.twimg.com/final.png"})
            return httpx.Response(200, content=b"ok")

        async def loop_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://pbs.twimg.com/loop.jpg"})

        public_records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("socket.getaddrinfo", return_value=public_records):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(cross_origin_handler)
                ) as client:
                    dest = Path(temp_dir) / "ok.png"
                    await _download(
                        client,
                        MediaAsset(
                            "photo",
                            "https://i.pximg.net/start.png",
                            referer="https://www.pixiv.net/",
                        ),
                        dest,
                    )
                    self.assertEqual(dest.read_bytes(), b"ok")

                async with httpx.AsyncClient(transport=httpx.MockTransport(loop_handler)) as client:
                    with self.assertRaisesRegex(SendError, "redirects"):
                        await _download(
                            client,
                            MediaAsset("photo", "https://pbs.twimg.com/loop.jpg"),
                            Path(temp_dir) / "loop.jpg",
                        )

        self.assertEqual(
            seen_headers,
            [
                ("https://i.pximg.net/start.png", "https://www.pixiv.net/"),
                ("https://i.pximg.net/same-origin.png", "https://www.pixiv.net/"),
                ("https://pbs.twimg.com/final.png", None),
            ],
        )

    async def test_end_to_end_ingest_blocks_direct_and_redirected_loopback_media(self) -> None:
        canary_hits: list[str] = []

        async def handle_canary(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            request_line = (await reader.readline()).decode("ascii", errors="replace").strip()
            canary_hits.append(request_line)
            body = b"CANARY-SECRET-DATA"
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        canary_server = await asyncio.start_server(handle_canary, "127.0.0.1", 0)
        canary_port = canary_server.sockets[0].getsockname()[1]

        fx_port = 0

        async def handle_fx(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request_line = (await reader.readline()).decode("ascii", errors="replace").strip()
            parts = request_line.split()
            path = parts[1] if len(parts) > 1 else "/"
            while True:
                line = await reader.readline()
                if not line or line == b"\r\n":
                    break
            if path == "/2/status/1111111111":
                payload = {
                    "code": 200,
                    "status": {
                        "id": "1111111111",
                        "url": "https://x.com/attacker/status/1111111111",
                        "text": "direct",
                        "author": {"name": "Attacker", "screen_name": "attacker"},
                        "media": {
                            "all": [
                                {
                                    "type": "photo",
                                    "url": f"http://127.0.0.1:{canary_port}/internal/direct-canary.jpg",
                                }
                            ]
                        },
                    },
                }
                body = json.dumps(payload).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            elif path == "/2/status/2222222222":
                payload = {
                    "code": 200,
                    "status": {
                        "id": "2222222222",
                        "url": "https://x.com/attacker/status/2222222222",
                        "text": "redirect",
                        "author": {"name": "Attacker", "screen_name": "attacker"},
                        "media": {
                            "all": [
                                {
                                    "type": "photo",
                                    "url": f"http://127.0.0.1:{fx_port}/redirect-to-canary",
                                }
                            ]
                        },
                    },
                }
                body = json.dumps(payload).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            elif path.startswith("/redirect-to-canary"):
                location = f"http://127.0.0.1:{canary_port}/internal/redirect-canary.jpg"
                writer.write(
                    b"HTTP/1.1 302 Found\r\n"
                    + f"Location: {location}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        fx_server = await asyncio.start_server(handle_fx, "127.0.0.1", 0)
        fx_port = fx_server.sockets[0].getsockname()[1]

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = Config(
                    bot_token="123456:TEST-TOKEN-NOT-REAL",
                    owner_id=42,
                    channel_username="@testchannel",
                    data_dir=Path(temp_dir),
                    fx_api_base=f"http://127.0.0.1:{fx_port}",
                )
                service = FxT2TGBot(config)
                stub_bot = FakeBot()
                try:
                    await service.ingest_to_owner(
                        stub_bot, PostReference("x", "1111111111"), mode="clean"
                    )
                    await service.ingest_to_owner(
                        stub_bot, PostReference("x", "2222222222"), mode="clean"
                    )
                finally:
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()
        finally:
            fx_server.close()
            await fx_server.wait_closed()
            canary_server.close()
            await canary_server.wait_closed()

        self.assertEqual(canary_hits, [])
        self.assertEqual([name for name, _ in stub_bot.calls], ["message", "message"])

    async def test_download_supports_environment_proxy_while_still_validating_urls(self) -> None:
        requested_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if request.url.path == "/redirect-bad.jpg":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret"})
            return httpx.Response(200, content=b"proxied-image")

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch(
                    "fxt2tg.net.getproxies",
                    return_value={"https": "http://127.0.0.1:7890", "no": "127.0.0.1,localhost"},
                ),
                patch("socket.getaddrinfo", side_effect=socket.gaierror("local DNS unavailable")),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), trust_env=True
                ) as client:
                    dest = Path(temp_dir) / "ok.jpg"
                    await _download(
                        client,
                        MediaAsset("photo", "https://pbs.twimg.com/media/ok.jpg"),
                        dest,
                    )
                    self.assertEqual(dest.read_bytes(), b"proxied-image")

                    with self.assertRaises(SendError):
                        await _download(
                            client,
                            MediaAsset("photo", "http://127.0.0.1:8080/internal.jpg"),
                            Path(temp_dir) / "blocked.jpg",
                        )

                    with self.assertRaises(SendError):
                        await _download(
                            client,
                            MediaAsset("photo", "https://pbs.twimg.com/redirect-bad.jpg"),
                            Path(temp_dir) / "blocked-redirect.jpg",
                        )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), trust_env=False
                ) as direct_client:
                    with self.assertRaises(SendError):
                        await _download(
                            direct_client,
                            MediaAsset("photo", "https://pbs.twimg.com/media/ok.jpg"),
                            Path(temp_dir) / "direct-fails.jpg",
                        )

        self.assertEqual(
            requested_urls,
            [
                "https://pbs.twimg.com/media/ok.jpg",
                "https://pbs.twimg.com/redirect-bad.jpg",
            ],
        )


if __name__ == "__main__":
    unittest.main()
