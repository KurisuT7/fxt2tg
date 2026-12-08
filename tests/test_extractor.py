import tempfile
import unittest
from pathlib import Path

import httpx

from fxt2tg.errors import FailureReason
from fxt2tg.extractor import (
    ExtractError,
    FxTwitterClient,
    PixivClient,
    PostReference,
    UnsupportedContentError,
    extract_post_reference,
    extract_standalone_article_url,
    extract_status_id,
    original_photo_url,
    parse_pixiv_post,
    parse_post,
)
from fxt2tg.storage import Storage
from fxt2tg.telegraph import TelegraphClient


class ExtractorTests(unittest.TestCase):
    def test_extracts_x_and_twitter_status_ids(self) -> None:
        self.assertEqual(
            extract_status_id("see https://x.com/example/status/1000000000000000001?s=20"),
            "1000000000000000001",
        )
        self.assertEqual(
            extract_status_id("https://mobile.twitter.com/i/status/1234567890123456789"),
            "1234567890123456789",
        )
        self.assertEqual(
            extract_status_id("https://x.com/i/web/status/1000000000000000002"),
            "1000000000000000002",
        )

    def test_rejects_non_status_urls(self) -> None:
        self.assertIsNone(extract_status_id("https://x.com/example"))

    def test_post_reference_canonical_url(self) -> None:
        self.assertEqual(
            PostReference("x", "1000000000000000001").canonical_url,
            "https://x.com/i/status/1000000000000000001",
        )
        self.assertEqual(
            PostReference("pixiv", "10000001").canonical_url,
            "https://www.pixiv.net/artworks/10000001",
        )

    def test_detects_standalone_article_urls(self) -> None:
        self.assertEqual(
            extract_standalone_article_url("read https://x.com/i/article/1234567890?s=20"),
            "https://x.com/i/article/1234567890?s=20",
        )
        self.assertEqual(
            extract_standalone_article_url("https://mobile.twitter.com/i/article/1234567890"),
            "https://mobile.twitter.com/i/article/1234567890",
        )
        self.assertEqual(
            extract_standalone_article_url("@bot i/article/1234567890"),
            "i/article/1234567890",
        )
        self.assertIsNone(
            extract_standalone_article_url("https://x.com/user/status/1234567890")
        )

    def test_extracts_pixiv_artwork_urls(self) -> None:
        self.assertEqual(
            extract_post_reference("https://www.pixiv.net/artworks/10000001"),
            PostReference("pixiv", "10000001"),
        )
        self.assertEqual(
            extract_post_reference("https://x.com/example/status/1000000000000000001"),
            PostReference("x", "1000000000000000001"),
        )
        self.assertEqual(
            extract_post_reference("see https://www.pixiv.net/en/artworks/10000001?foo=1"),
            PostReference("pixiv", "10000001"),
        )

    def test_extracts_domainless_shorthand_references(self) -> None:
        self.assertEqual(
            extract_status_id("@example_bot\nexample_user/status/1000000000000000003"),
            "1000000000000000003",
        )
        self.assertEqual(
            extract_post_reference("@example_bot s t example_user/status/1000000000000000003"),
            PostReference("x", "1000000000000000003"),
        )
        self.assertEqual(
            extract_post_reference("x/1000000000000000004"),
            PostReference("x", "1000000000000000004"),
        )
        self.assertEqual(
            extract_post_reference("i/web/status/1000000000000000002"),
            PostReference("x", "1000000000000000002"),
        )
        self.assertEqual(
            extract_post_reference("@example_bot pixiv/10000001"),
            PostReference("pixiv", "10000001"),
        )
        self.assertIsNone(
            extract_post_reference("https://other.example/user/status/1000000000000000003")
        )
        self.assertIsNone(
            extract_post_reference("https://other.example/pixiv/10000001")
        )

    def test_uses_first_supported_link_in_message(self) -> None:
        self.assertEqual(
            extract_post_reference(
                "https://www.pixiv.net/artworks/10000001 "
                "https://x.com/example/status/1000000000000000001"
            ),
            PostReference("pixiv", "10000001"),
        )

    def test_original_photo_url_replaces_size(self) -> None:
        self.assertEqual(
            original_photo_url("https://pbs.twimg.com/media/a.jpg?format=jpg&name=small"),
            "https://pbs.twimg.com/media/a.jpg?format=jpg&name=orig",
        )

    def test_parse_post_preserves_media_order_and_selects_h264_mp4(self) -> None:
        payload = {
            "code": 200,
            "status": {
                "id": "1234567890123456789",
                "url": "https://twitter.com/user/status/1234567890123456789",
                "text": "正文",
                "author": {"name": "User", "screen_name": "user"},
                "media": {
                    "all": [
                        {"type": "photo", "url": "https://pbs.twimg.com/media/a.jpg?name=large", "width": 800, "height": 1200},
                        {
                            "type": "video",
                            "width": 1280,
                            "height": 720,
                            "formats": [
                                {"container": "m3u8", "url": "https://video/x.m3u8", "width": 1920, "height": 1080},
                                {"container": "mp4", "codec": "h264", "url": "https://video/low.mp4", "width": 640, "height": 360, "bitrate": 300},
                                {"container": "mp4", "codec": "h264", "url": "https://video/high.mp4", "width": 1280, "height": 720, "bitrate": 900},
                            ],
                        },
                    ]
                },
            },
        }
        post = parse_post(payload)
        self.assertEqual([item.kind for item in post.media], ["photo", "video"])
        self.assertTrue(post.media[0].url.endswith("name=orig"))
        self.assertEqual(post.media[1].url, "https://video/high.mp4")
        self.assertEqual(post.source_url, "https://x.com/user/status/1234567890123456789")

    def test_parse_post_allows_text_without_media(self) -> None:
        post = parse_post(
            {
                "code": 200,
                "status": {
                    "id": "12",
                    "url": "https://x.com/a/status/12",
                    "text": "only text",
                    "author": {"name": "A", "screen_name": "a"},
                    "media": {"all": []},
                },
            }
        )
        self.assertEqual(post.text, "only text")
        self.assertEqual(post.media, ())

    def test_parse_post_shows_auto_links_as_typed(self) -> None:
        facets = [
            {"type": "url", "replacement": "http://2.Google"},
            {"type": "url", "replacement": "http://github.com/a/b"},
            {"type": "url", "replacement": "https://example.com/x"},
        ]
        post = parse_post(
            {
                "code": 200,
                "status": {
                    "id": "12",
                    "url": "https://x.com/a/status/12",
                    "text": "1.准备\n\nhttp://2.Google 账号\n\nhttp://github.com/a/b https://example.com/x",
                    "raw_text": {"facets": facets},
                    "author": {"name": "A", "screen_name": "a"},
                    "media": {"all": []},
                },
            }
        )
        self.assertEqual(
            post.text,
            "1.准备\n\n2.\u2060Google 账号\n\ngithub.com/a/b https://example.com/x",
        )

    def test_parse_post_keeps_gif_as_animation(self) -> None:
        post = parse_post(
            {
                "code": 200,
                "status": {
                    "id": "12",
                    "url": "https://x.com/a/status/12",
                    "text": "gif",
                    "author": {},
                    "media": {
                        "all": [
                            {
                                "type": "gif",
                                "url": "https://video.twimg.com/tweet_video/a.mp4",
                                "width": 500,
                                "height": 500,
                            }
                        ]
                    },
                },
            }
        )
        self.assertEqual(post.media[0].kind, "animation")

    def test_parse_post_preserves_twenty_media_items(self) -> None:
        all_media = [
            {
                "type": "photo",
                "url": f"https://pbs.twimg.com/media/item-{index}.jpg?name=large",
                "width": 1000 + index,
                "height": 1200 + index,
            }
            for index in range(19)
        ]
        all_media.append(
            {
                "type": "video",
                "width": 1280,
                "height": 720,
                "formats": [
                    {
                        "container": "mp4",
                        "codec": "h264",
                        "url": "https://video.twimg.com/20.mp4",
                        "width": 1280,
                        "height": 720,
                        "bitrate": 900,
                    }
                ],
            }
        )
        post = parse_post(
            {
                "code": 200,
                "status": {
                    "id": "1000000000000000020",
                    "url": "https://x.com/user/status/1000000000000000020",
                    "text": "",
                    "author": {"name": "User", "screen_name": "user"},
                    "media": {"all": all_media},
                },
            }
        )
        self.assertEqual(len(post.media), 20)
        self.assertEqual([item.kind for item in post.media], ["photo"] * 19 + ["video"])
        self.assertEqual(
            [item.url for item in post.media[:-1]],
            [f"https://pbs.twimg.com/media/item-{index}.jpg?name=orig" for index in range(19)],
        )
        self.assertEqual(post.media[-1].url, "https://video.twimg.com/20.mp4")

    def test_parse_pixiv_post_preserves_all_pages_and_metadata(self) -> None:
        post = parse_pixiv_post(
            "10000001",
            {
                "error": False,
                "body": {
                    "illustType": 0,
                    "title": "Artwork Title",
                    "description": "first<br>second &amp; third",
                    "userName": "Example Artist",
                },
            },
            {
                "error": False,
                "body": [
                    {
                        "urls": {"original": "https://i.pximg.net/original-1.png"},
                        "width": 2048,
                        "height": 2720,
                    },
                    {
                        "urls": {"original": "https://i.pximg.net/original-2.jpg"},
                        "width": 1200,
                        "height": 900,
                    },
                ],
            },
        )

        self.assertEqual(post.status_id, "pixiv:10000001")
        self.assertEqual(post.source_url, "https://www.pixiv.net/artworks/10000001")
        self.assertEqual(post.author_name, "Example Artist")
        self.assertEqual(post.text, "Artwork Title\n\nfirst\nsecond & third")
        self.assertEqual(len(post.media), 2)
        self.assertEqual((post.media[0].width, post.media[0].height), (2048, 2720))
        self.assertEqual(post.media[0].referer, "https://www.pixiv.net/")

    def test_parse_pixiv_post_rejects_ugoira(self) -> None:
        with self.assertRaisesRegex(ExtractError, "ugoira") as ctx:
            parse_pixiv_post(
                "123",
                {"error": False, "body": {"illustType": 2}},
                {"error": False, "body": []},
            )
        self.assertIsInstance(ctx.exception, UnsupportedContentError)
        self.assertEqual(ctx.exception.reason, FailureReason.UNSUPPORTED_UGOIRA)

    def test_parse_errors_preserve_typed_reasons(self) -> None:
        with self.assertRaises(ExtractError) as not_found:
            parse_post({"code": 404})
        self.assertEqual(not_found.exception.reason, FailureReason.POST_NOT_FOUND)

        with self.assertRaises(ExtractError) as rate_limited:
            parse_post({"code": 429})
        self.assertEqual(rate_limited.exception.reason, FailureReason.RATE_LIMITED)

        with self.assertRaises(ExtractError) as incomplete:
            parse_post({"code": 200, "status": {"id": "", "url": ""}})
        self.assertEqual(incomplete.exception.reason, FailureReason.UPSTREAM_INVALID_RESPONSE)

        with self.assertRaises(ExtractError) as pixiv_missing:
            parse_pixiv_post("123", {"error": True, "body": []}, {"error": False, "body": []})
        self.assertEqual(pixiv_missing.exception.reason, FailureReason.POST_NOT_FOUND)

        with self.assertRaises(UnsupportedContentError) as pixiv_other:
            parse_pixiv_post(
                "123",
                {"error": False, "body": {"illustType": 99}},
                {"error": False, "body": []},
            )
        self.assertEqual(pixiv_other.exception.reason, FailureReason.UNSUPPORTED_CONTENT)

    def test_parse_post_formats_article_with_optional_extra_text(self) -> None:
        payload = {
            "code": 200,
            "status": {
                "id": "1000000000000000030",
                "url": "https://twitter.com/author/status/1000000000000000030",
                "text": "My thoughts http://example.com/ref https://x.com/i/article/99",
                "raw_text": {"facets": [{"type": "url", "replacement": "http://example.com/ref"}]},
                "author": {"name": "Author", "screen_name": "author"},
                "media": {},
                "article": {
                    "id": "99",
                    "title": "Example Article Title",
                    "created_at": "2026-01-01T00:00:00.000Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [{"type": "unstyled", "text": "Body", "inlineStyleRanges": [], "entityRanges": [], "data": {}}],
                    },
                },
            },
        }
        post = parse_post(payload, article_url="https://telegra.ph/Example-Article-Title-01-01")
        self.assertEqual(post.source_url, "https://x.com/author/status/1000000000000000030")
        self.assertEqual(post.article_url, "https://telegra.ph/Example-Article-Title-01-01")
        self.assertEqual(post.media, ())
        self.assertEqual(post.text, "Example Article Title\n\nMy thoughts example.com/ref")


class FxTwitterArticleClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_fxtwitter_client_publishes_article_to_telegraph(self) -> None:
        fx_payload = {
            "code": 200,
            "status": {
                "id": "1000000000000000030",
                "url": "https://x.com/author/status/1000000000000000030",
                "text": "https://x.com/i/article/99",
                "author": {"name": "Author", "screen_name": "author"},
                "media": {},
                "article": {
                    "id": "99",
                    "title": "Example Article Title",
                    "created_at": "2026-01-01T00:00:00.000Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [{"type": "unstyled", "text": "Body", "inlineStyleRanges": [], "entityRanges": [], "data": {}}],
                    },
                },
            },
        }

        async def fx_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=fx_payload)

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/Article-01-01"}})

        with tempfile.TemporaryDirectory() as temp_dir:
            storage = Storage(Path(temp_dir) / "db.sqlite3")
            telegraph = TelegraphClient(storage, transport=httpx.MockTransport(tg_handler))
            fx = FxTwitterClient(
                "https://api.fxtwitter.com",
                telegraph=telegraph,
                transport=httpx.MockTransport(fx_handler),
            )
            try:
                post = await fx.get_post("1000000000000000030")
                self.assertEqual(post.article_url, "https://telegra.ph/Article-01-01")
                self.assertEqual(post.text, "Example Article Title")
                self.assertEqual(post.media, ())
            finally:
                await fx.close()
                await telegraph.close()
                storage.close()

    async def test_fxtwitter_client_classifies_http_network_json_and_telegraph_errors(
        self,
    ) -> None:
        cases: list[tuple[object, FailureReason]] = [
            (lambda req: httpx.Response(404, json={"code": 404}), FailureReason.POST_NOT_FOUND),
            (lambda req: httpx.Response(429, json={"code": 429}), FailureReason.RATE_LIMITED),
            (lambda req: httpx.Response(502, text="bad gateway"), FailureReason.UPSTREAM_INVALID_RESPONSE),
            (lambda req: httpx.Response(200, text="not-json"), FailureReason.UPSTREAM_INVALID_RESPONSE),
            (lambda req: httpx.Response(200, json=["not-a-dict"]), FailureReason.UPSTREAM_INVALID_RESPONSE),
        ]
        for handler, expected_reason in cases:
            fx = FxTwitterClient(
                "https://api.fxtwitter.com",
                transport=httpx.MockTransport(handler),
            )
            try:
                with self.assertRaises(ExtractError) as ctx:
                    await fx.get_post("1000000000000000030")
                self.assertEqual(ctx.exception.reason, expected_reason)
            finally:
                await fx.close()

        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        def network_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        for handler, expected_reason in (
            (timeout_handler, FailureReason.UPSTREAM_TIMEOUT),
            (network_handler, FailureReason.UPSTREAM_NETWORK),
        ):
            fx = FxTwitterClient(
                "https://api.fxtwitter.com",
                transport=httpx.MockTransport(handler),
            )
            try:
                with self.assertRaises(ExtractError) as ctx:
                    await fx.get_post("1000000000000000030")
                self.assertEqual(ctx.exception.reason, expected_reason)
            finally:
                await fx.close()

        fx_payload = {
            "code": 200,
            "status": {
                "id": "1000000000000000030",
                "url": "https://x.com/author/status/1000000000000000030",
                "text": "https://x.com/i/article/99",
                "author": {"name": "Author", "screen_name": "author"},
                "media": {},
                "article": {
                    "id": "99",
                    "title": "Example Article Title",
                    "created_at": "2026-01-01T00:00:00.000Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [{"type": "unstyled", "text": "Body", "inlineStyleRanges": [], "entityRanges": [], "data": {}}],
                    },
                },
            },
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            storage = Storage(Path(temp_dir) / "db.sqlite3")
            telegraph = TelegraphClient(
                storage,
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"ok": False, "error": "FLOOD_WAIT"})
                ),
            )
            fx = FxTwitterClient(
                "https://api.fxtwitter.com",
                telegraph=telegraph,
                transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fx_payload)),
            )
            try:
                with self.assertRaises(ExtractError) as ctx:
                    await fx.get_post("1000000000000000030")
                self.assertEqual(ctx.exception.reason, FailureReason.TELEGRAPH_FAILED)
            finally:
                await fx.close()
                await telegraph.close()
                storage.close()

    async def test_pixiv_client_classifies_http_and_network_errors(self) -> None:
        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        for handler, expected_reason in (
            (lambda req: httpx.Response(404), FailureReason.POST_NOT_FOUND),
            (lambda req: httpx.Response(429), FailureReason.RATE_LIMITED),
            (lambda req: httpx.Response(200, text="bad-json"), FailureReason.UPSTREAM_INVALID_RESPONSE),
            (timeout_handler, FailureReason.UPSTREAM_TIMEOUT),
        ):
            pixiv = PixivClient(transport=httpx.MockTransport(handler))
            try:
                with self.assertRaises(ExtractError) as ctx:
                    await pixiv.get_post("10000001")
                self.assertEqual(ctx.exception.reason, expected_reason)
            finally:
                await pixiv.close()


if __name__ == "__main__":
    unittest.main()
