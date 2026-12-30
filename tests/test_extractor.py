import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from fxt2tg import extractor
from fxt2tg.extractor import (
    ExtractError,
    FxTwitterClient,
    PixivClient,
    PostReference,
    UnsupportedContentError,
    extract_post_reference,
    extract_post_references,
    original_photo_url,
    parse_pixiv_post,
    parse_post,
)
from fxt2tg.storage import Storage
from fxt2tg.telegraph import TelegraphClient, parse_article


class ExtractorTests(unittest.TestCase):
    def test_extracts_x_and_twitter_status_ids(self) -> None:
        self.assertEqual(
            extract_post_reference("see https://x.com/example/status/1000000000000000001?s=20"),
            PostReference("x", "1000000000000000001"),
        )
        self.assertEqual(
            extract_post_reference("https://mobile.twitter.com/i/status/1234567890123456789"),
            PostReference("x", "1234567890123456789"),
        )
        self.assertEqual(
            extract_post_reference("https://x.com/i/web/status/1000000000000000002"),
            PostReference("x", "1000000000000000002"),
        )

    def test_rejects_non_status_urls(self) -> None:
        self.assertIsNone(extract_post_reference("https://x.com/example"))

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
            extract_post_reference("@example_bot\nexample_user/status/1000000000000000003"),
            PostReference("x", "1000000000000000003"),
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

    def test_extracts_x_embed_mirrors_and_legacy_statuses_paths(self) -> None:
        cases = [
            ("https://fxtwitter.com/example/status/1000000000000000001", "1000000000000000001"),
            ("https://www.vxtwitter.com/example/status/1000000000000000002?s=20", "1000000000000000002"),
            ("https://fixupx.com/example/status/1000000000000000003/photo/1", "1000000000000000003"),
            ("https://m.fixvx.com/i/web/status/1000000000000000004", "1000000000000000004"),
            ("https://twitter.com/example/statuses/1000000000000000005", "1000000000000000005"),
            ("(https://mobile.x.com/i/statuses/1000000000000000006).", "1000000000000000006"),
            ("看看https://fxtwitter.com/example/status/1000000000000000007！", "1000000000000000007"),
        ]
        for text, expected_id in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_post_reference(text), PostReference("x", expected_id))

    def test_extracts_alternate_and_legacy_pixiv_urls(self) -> None:
        cases = [
            ("https://www.pixiv.net/i/10000001", "10000001"),
            ("https://pixiv.net/member_illust.php?mode=medium&illust_id=10000002", "10000002"),
            ("https://www.pixiv.net/member_illust.php?illust_id=10000003&mode=medium.", "10000003"),
            ("https://touch.pixiv.net/artworks/10000004", "10000004"),
            ("https://touch.pixiv.net/member_illust.php?illust_id=10000005", "10000005"),
            ("https://phixiv.net/artworks/10000006", "10000006"),
            ("https://www.phixiv.net/en/artworks/10000007?foo=1", "10000007"),
            ("https://m.phixiv.net/i/10000008", "10000008"),
            ("https://www.pixiv.net/artworks/10000009好看", "10000009"),
        ]
        for text, expected_id in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_post_reference(text), PostReference("pixiv", expected_id))

    def test_extracts_cjk_adjacent_shorthands_and_rejects_invalid_boundaries(self) -> None:
        self.assertEqual(
            extract_post_reference("看看x/1234567890"),
            PostReference("x", "1234567890"),
        )
        self.assertEqual(
            extract_post_reference("pixiv/10000001好看"),
            PostReference("pixiv", "10000001"),
        )
        self.assertEqual(
            extract_post_reference("看看example_user/status/1000000000000000003好看"),
            PostReference("x", "1000000000000000003"),
        )
        self.assertEqual(
            extract_post_reference("（i/web/statuses/1000000000000000002）"),
            PostReference("x", "1000000000000000002"),
        )
        for rejected in (
            "https://other.example/user/status/1000000000000000003",
            "https://other.example/?next=x/1234567890",
            "https://other.example/?next=pixiv/10000001",
            "https://fxtwitter.com/example",
            "https://www.pixiv.net/users/10000001",
            "https://www.pixiv.net/member_illust.php?mode=medium",
            "https://user@x.com/example/status/1000000000000000001",
            "https://x.com:8443/example/status/1000000000000000001",
            "https://[invalid-ipv6/status/1234567890",
            "box/1234567890",
            "x/1234567890abc",
            "pixiv/10000001/extra",
        ):
            with self.subTest(rejected=rejected):
                self.assertIsNone(extract_post_reference(rejected))

    def test_extract_post_references_preserves_order_and_deduplicates(self) -> None:
        text = (
            "看看x/1000000000000000001 "
            "https://phixiv.net/artworks/10000002 "
            "https://fxtwitter.com/user/status/1000000000000000001 "
            "pixiv/10000003好看"
        )
        self.assertEqual(
            extract_post_references(text),
            [
                PostReference("x", "1000000000000000001"),
                PostReference("pixiv", "10000002"),
                PostReference("pixiv", "10000003"),
            ],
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

    def test_parse_pixiv_post_preserves_artist_url_paragraph_breaks_and_links(self) -> None:
        post = parse_pixiv_post(
            "10000001",
            {
                "error": False,
                "body": {
                    "illustType": 0,
                    "title": "Artwork Title",
                    "description": (
                        "Intro line 1<br />Intro line 2<br /><br /><br />"
                        'Support: <a href="/jump.php?https%3A%2F%2Fartist.fanbox.cc%2F" target="_blank">FANBOX</a><br />'
                        'Same: <a href="/jump.php?https%3A%2F%2Fx.com%2Fartist">https://x.com/artist</a><br />'
                        'Truncated: <a href="/jump.php?https%3A%2F%2Fexample.com%2Fvery%2Flong%2Fpath">https://example.com/very...</a><br />'
                        'Query: <a href="/jump.php?url=https%3A%2F%2Fexample.com%2F%3Fa%3D1">Site</a><br />'
                        'Raw: <a href="/jump.php?https://example.com/?a=1&url=keep">Raw</a><br />'
                        'Next: <a href="/artworks/10000002">illust/10000002</a><br />'
                        'Unsafe: <a href="javascript:alert(1)">ignore</a>'
                    ),
                    "userId": "54321",
                    "userName": "Example Artist",
                },
            },
            {
                "error": False,
                "body": [
                    {
                        "urls": {"original": "https://i.pximg.net/original-1.png"},
                        "width": 1200,
                        "height": 1600,
                    }
                ],
            },
        )

        self.assertEqual(post.author_url, "https://www.pixiv.net/users/54321")
        self.assertEqual(
            post.text,
            "Artwork Title\n\n"
            "Intro line 1\n"
            "Intro line 2\n\n"
            "Support: FANBOX (https://artist.fanbox.cc/)\n"
            "Same: https://x.com/artist\n"
            "Truncated: https://example.com/very/long/path\n"
            "Query: Site (https://example.com/?a=1)\n"
            "Raw: Raw (https://example.com/?a=1&url=keep)\n"
            "Next: illust/10000002 (https://www.pixiv.net/artworks/10000002)\n"
            "Unsafe: ignore",
        )

    def test_parse_pixiv_post_ignores_invalid_user_id(self) -> None:
        pages = {
            "error": False,
            "body": [{"urls": {"original": "https://i.pximg.net/original-1.png"}}],
        }
        for bad_user_id in (None, "", "abc", True, 0, -5):
            with self.subTest(user_id=bad_user_id):
                post = parse_pixiv_post(
                    "10000001",
                    {"error": False, "body": {"illustType": 0, "title": "T", "userId": bad_user_id}},
                    pages,
                )
                self.assertIsNone(post.author_url)

    def test_parse_pixiv_post_rejects_ugoira(self) -> None:
        with self.assertRaisesRegex(ExtractError, "ugoira"):
            parse_pixiv_post(
                "123",
                {"error": False, "body": {"illustType": 2}},
                {"error": False, "body": []},
            )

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

    def test_parse_post_reuses_supplied_parsed_article(self) -> None:
        status = {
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
        }
        payload = {"code": 200, "status": status}
        parsed = parse_article(status)
        self.assertIsNotNone(parsed)
        with patch.object(extractor, "parse_article", side_effect=AssertionError("should not re-parse")):
            post = parse_post(
                payload,
                article_url="https://telegra.ph/Example-Article-Title-01-01",
                article=parsed,
            )
        self.assertEqual(post.source_url, "https://x.com/author/status/1000000000000000030")
        self.assertEqual(post.article_url, "https://telegra.ph/Example-Article-Title-01-01")
        self.assertEqual(post.media, ())
        self.assertEqual(post.text, "Example Article Title\n\nMy thoughts example.com/ref")

    def test_parse_post_canonicalizes_valid_x_source_urls(self) -> None:
        status_id = "1234567890123456789"
        cases = [
            (
                f"https://x.com/Example_User/status/{status_id}",
                f"https://x.com/Example_User/status/{status_id}",
            ),
            (
                f"https://twitter.com/example_user/status/{status_id}",
                f"https://x.com/example_user/status/{status_id}",
            ),
            (
                f"https://mobile.twitter.com/i/status/{status_id}",
                f"https://x.com/i/status/{status_id}",
            ),
            (
                f"https://www.x.com/i/web/status/{status_id}?s=20",
                f"https://x.com/i/web/status/{status_id}",
            ),
            (
                f"https://m.twitter.com/example_user/statuses/{status_id}/",
                f"https://x.com/example_user/status/{status_id}",
            ),
            (
                f"https://x.com/status/{status_id}",
                f"https://x.com/i/web/status/{status_id}",
            ),
        ]
        for raw_url, expected in cases:
            with self.subTest(raw_url=raw_url):
                post = parse_post(
                    {
                        "code": 200,
                        "status": {
                            "id": status_id,
                            "url": raw_url,
                            "text": "ok",
                            "author": {"name": "Example", "screen_name": "example_user"},
                            "media": {"all": []},
                        },
                    }
                )
                self.assertEqual(post.source_url, expected)

    def test_parse_post_rejects_untrusted_source_urls_and_invalid_ids(self) -> None:
        status_id = "1234567890123456789"
        bad_urls = [
            "https://untrusted.example/marker-source",
            f"https://untrusted.example/user/status/{status_id}",
            f"http://x.com/user/status/{status_id}",
            "tg://resolve?domain=example",
            "javascript:alert(1)",
            f"https://x.com.untrusted.example/user/status/{status_id}",
            f"https://x.com@untrusted.example/user/status/{status_id}",
            f"https://user@x.com/user/status/{status_id}",
            f"https://x.com:8443/user/status/{status_id}",
            "https://x.com/user/status/9999999999999999999",
            f"https://x.com/user/status/{status_id}/extra",
            "https://x.com/user/likes",
            f"https://x.com//user/status/{status_id}",
            f"https://x.com/user/status/{status_id}\nhttps://untrusted.example/",
        ]
        for bad_url in bad_urls:
            with self.subTest(bad_url=bad_url):
                with self.assertRaisesRegex(ExtractError, "invalid source URL"):
                    parse_post(
                        {
                            "code": 200,
                            "status": {
                                "id": status_id,
                                "url": bad_url,
                                "text": "body",
                                "author": {"name": "A", "screen_name": "a"},
                                "media": {"all": []},
                            },
                        }
                    )

        for bad_id in ("abc", "123/456", True, "١٢٣"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ExtractError):
                    parse_post(
                        {
                            "code": 200,
                            "status": {
                                "id": bad_id,
                                "url": f"https://x.com/a/status/{bad_id}",
                                "text": "body",
                                "author": {"name": "A", "screen_name": "a"},
                                "media": {"all": []},
                            },
                        }
                    )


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

    async def test_fxtwitter_client_parses_article_once_per_request_on_miss_and_hit(self) -> None:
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
        create_page_calls = 0

        async def fx_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=fx_payload)

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            nonlocal create_page_calls
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            create_page_calls += 1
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
                with patch.object(extractor, "parse_article", wraps=parse_article) as spy:
                    first = await fx.get_post("1000000000000000030")
                    self.assertEqual(spy.call_count, 1)
                    self.assertEqual(create_page_calls, 1)
                    self.assertEqual(first.article_url, "https://telegra.ph/Article-01-01")
                    self.assertEqual(first.text, "Example Article Title")

                    second = await fx.get_post("1000000000000000030")
                    self.assertEqual(spy.call_count, 2)
                    self.assertEqual(create_page_calls, 1)
                    self.assertEqual(second.article_url, "https://telegra.ph/Article-01-01")
                    self.assertEqual(second.text, "Example Article Title")
            finally:
                await fx.close()
                await telegraph.close()
                storage.close()

    async def test_fxtwitter_client_rejects_untrusted_source_url_without_publishing_article(
        self,
    ) -> None:
        telegraph_calls = 0

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            nonlocal telegraph_calls
            telegraph_calls += 1
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/X"}})

        payloads = [
            {
                "code": 200,
                "status": {
                    "id": "1234567890123456789",
                    "url": "https://untrusted.example/marker-source",
                    "text": "Sample post text",
                    "author": {"name": "Example Author", "screen_name": "example_author"},
                    "media": {"all": []},
                },
            },
            {
                "code": 200,
                "status": {
                    "id": "1234567890123456789",
                    "url": "https://untrusted.example/marker-source",
                    "text": "https://x.com/i/article/99",
                    "author": {"name": "Example Author", "screen_name": "example_author"},
                    "media": {},
                    "article": {
                        "id": "99",
                        "title": "Spoofed Article",
                        "created_at": "2026-01-01T00:00:00.000Z",
                        "cover_media": {},
                        "media_entities": [],
                        "content": {
                            "entityMap": [],
                            "blocks": [
                                {
                                    "type": "unstyled",
                                    "text": "Body",
                                    "inlineStyleRanges": [],
                                    "entityRanges": [],
                                    "data": {},
                                }
                            ],
                        },
                    },
                },
            },
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            storage = Storage(Path(temp_dir) / "db.sqlite3")
            telegraph = TelegraphClient(storage, transport=httpx.MockTransport(tg_handler))
            try:
                for payload in payloads:
                    async def fx_handler(
                        request: httpx.Request, body: dict[str, object] = payload
                    ) -> httpx.Response:
                        return httpx.Response(200, json=body)

                    fx = FxTwitterClient(
                        "https://api.fxtwitter.com",
                        telegraph=telegraph,
                        transport=httpx.MockTransport(fx_handler),
                    )
                    try:
                        with self.assertRaisesRegex(ExtractError, "invalid source URL"):
                            await fx.get_post("1234567890123456789")
                    finally:
                        await fx.close()
                self.assertEqual(telegraph_calls, 0)
            finally:
                await telegraph.close()
                storage.close()


class PixivClientTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _detail_payload(*, illust_type: int = 0) -> dict[str, object]:
        return {
            "error": False,
            "body": {
                "illustType": illust_type,
                "title": "Artwork Title",
                "description": "first<br>second",
                "userName": "Example Artist",
            },
        }

    @staticmethod
    def _pages_payload() -> dict[str, object]:
        return {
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
        }

    async def test_pixiv_client_fetches_detail_and_pages_concurrently(self) -> None:
        in_flight = 0
        max_in_flight = 0
        both_started = asyncio.Event()
        seen_paths: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            seen_paths.append(request.url.path)
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight == 2:
                both_started.set()
            try:
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
            finally:
                in_flight -= 1

            if request.url.path == "/ajax/illust/10000001":
                return httpx.Response(200, json=self._detail_payload())
            if request.url.path == "/ajax/illust/10000001/pages":
                return httpx.Response(200, json=self._pages_payload())
            return httpx.Response(404)

        client = PixivClient(transport=httpx.MockTransport(handler))
        try:
            post = await client.get_post("10000001")
        finally:
            await client.close()

        self.assertEqual(max_in_flight, 2)
        self.assertCountEqual(seen_paths, ["/ajax/illust/10000001", "/ajax/illust/10000001/pages"])
        self.assertEqual(post.status_id, "pixiv:10000001")
        self.assertEqual(post.source_url, "https://www.pixiv.net/artworks/10000001")
        self.assertEqual(post.author_name, "Example Artist")
        self.assertEqual(post.text, "Artwork Title\n\nfirst\nsecond")
        self.assertEqual(len(post.media), 2)

    async def test_pixiv_client_reduces_latency_with_simulated_rtt(self) -> None:
        rtt_seconds = 0.1

        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(rtt_seconds)
            if request.url.path == "/ajax/illust/10000001":
                return httpx.Response(200, json=self._detail_payload())
            if request.url.path == "/ajax/illust/10000001/pages":
                return httpx.Response(200, json=self._pages_payload())
            return httpx.Response(404)

        client = PixivClient(transport=httpx.MockTransport(handler))
        try:
            started = time.perf_counter()
            post = await client.get_post("10000001")
            elapsed = time.perf_counter() - started
        finally:
            await client.close()

        self.assertEqual(post.status_id, "pixiv:10000001")
        self.assertLess(elapsed, rtt_seconds * 1.7)

    async def test_pixiv_client_raises_extract_error_on_http_and_json_failures(self) -> None:
        async def status_error_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/pages"):
                return httpx.Response(503)
            return httpx.Response(200, json=self._detail_payload())

        async def network_error_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/pages"):
                raise httpx.ConnectError("connection failed", request=request)
            return httpx.Response(200, json=self._detail_payload())

        async def invalid_json_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/pages"):
                return httpx.Response(200, content=b"{not-json")
            return httpx.Response(200, json=self._detail_payload())

        async def non_dict_json_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/pages"):
                return httpx.Response(200, json=["unexpected"])
            return httpx.Response(200, json=self._detail_payload())

        cases = [
            ("http_status", status_error_handler, "Could not reach Pixiv"),
            ("network_error", network_error_handler, "Could not reach Pixiv"),
            ("invalid_json", invalid_json_handler, "Could not reach Pixiv"),
            ("non_dict_json", non_dict_json_handler, "Pixiv returned an invalid response"),
        ]
        for label, handler, expected_message in cases:
            with self.subTest(case=label):
                client = PixivClient(transport=httpx.MockTransport(handler))
                try:
                    with self.assertRaisesRegex(ExtractError, expected_message):
                        await client.get_post("10000001")
                finally:
                    await client.close()

    async def test_pixiv_client_raises_unsupported_content_error_on_ugoira(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/ajax/illust/10000001":
                return httpx.Response(200, json=self._detail_payload(illust_type=2))
            if request.url.path == "/ajax/illust/10000001/pages":
                return httpx.Response(200, json={"error": False, "body": []})
            return httpx.Response(404)

        client = PixivClient(transport=httpx.MockTransport(handler))
        try:
            with self.assertRaisesRegex(UnsupportedContentError, "ugoira"):
                await client.get_post("10000001")
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
