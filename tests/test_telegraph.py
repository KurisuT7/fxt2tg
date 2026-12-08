import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from fxt2tg.storage import Storage
from fxt2tg.telegraph import (
    _SAFE_CONTENT_BYTES,
    RENDERER_VERSION,
    TelegraphClient,
    parse_article,
)

_ALLOWED_TAGS = {
    "a",
    "aside",
    "b",
    "blockquote",
    "br",
    "code",
    "em",
    "figcaption",
    "figure",
    "h3",
    "h4",
    "hr",
    "i",
    "iframe",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "strong",
    "u",
    "ul",
    "video",
}
_ALLOWED_ATTRS = {"a": {"href"}, "img": {"src"}, "video": {"src"}, "iframe": {"src"}}


def _assert_valid_telegraph_nodes(test: unittest.TestCase, nodes: tuple[dict, ...] | list[dict]) -> None:
    def walk(node: object) -> None:
        if isinstance(node, str):
            return
        test.assertIsInstance(node, dict)
        assert isinstance(node, dict)
        tag = node.get("tag")
        test.assertIn(tag, _ALLOWED_TAGS)
        attrs = node.get("attrs")
        if attrs is not None:
            test.assertIsInstance(attrs, dict)
            test.assertTrue(set(attrs.keys()).issubset(_ALLOWED_ATTRS.get(tag, set())))
        for child in node.get("children", []):
            walk(child)

    for item in nodes:
        walk(item)


class ParseArticleTests(unittest.TestCase):
    def test_parses_rich_article_blocks_media_and_emoji_offsets(self) -> None:
        status = {
            "id": "1000000000000000040",
            "url": "https://twitter.com/author/status/1000000000000000040",
            "text": "Read this commentary\nhttps://x.com/i/article/999",
            "author": {"name": "Author", "screen_name": "author"},
            "article": {
                "id": "999",
                "title": "Sample\nTitle",
                "created_at": "2026-11-17T18:00:00.000Z",
                "modified_at": "2026-11-17T19:00:00.000Z",
                "cover_media": {
                    "media_id": "cover-1",
                    "media_info": {
                        "__typename": "ApiImage",
                        "original_img_url": "https://pbs.twimg.com/media/cover.jpg",
                    },
                },
                "media_entities": [
                    {
                        "media_id": "img-1",
                        "media_info": {
                            "__typename": "ApiImage",
                            "original_img_url": "https://pbs.twimg.com/media/one.jpg",
                        },
                    },
                    {
                        "media_id": "img-2",
                        "media_info": {
                            "__typename": "ApiImage",
                            "original_img_url": "https://pbs.twimg.com/media/two.jpg",
                        },
                    },
                    {
                        "media_id": "vid-1",
                        "media_info": {
                            "__typename": "ApiVideo",
                            "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                            "variants": [
                                {"content_type": "application/x-mpegURL", "url": "https://video/x.m3u8"},
                                {"content_type": "video/mp4", "bitrate": 300, "url": "https://video/low.mp4"},
                                {"content_type": "video/mp4", "bitrate": 1200, "url": "https://video/high.mp4"},
                            ],
                        },
                    },
                ],
                "content": {
                    "entityMap": [
                        {
                            "key": "0",
                            "value": {
                                "type": "MEDIA",
                                "data": {
                                    "mediaItems": [
                                        {"mediaId": "img-1", "caption": "First image"},
                                        {"mediaId": "img-2"},
                                    ]
                                },
                            },
                        },
                        {
                            "key": "1",
                            "value": {
                                "type": "MEDIA",
                                "data": {"mediaItems": [{"mediaId": "vid-1"}]},
                            },
                        },
                        {
                            "key": "2",
                            "value": {
                                "type": "MARKDOWN",
                                "data": {"markdown": "```python\nprint('hi')\n```"},
                            },
                        },
                        {
                            "key": "3",
                            "value": {
                                "type": "TWEET",
                                "data": {"tweetId": "123456"},
                            },
                        },
                        {
                            "key": "4",
                            "value": {
                                "type": "TWEMOJI",
                                "data": {"url": "https://abs-0.twimg.com/emoji/v2/svg/1f91d.svg"},
                            },
                        },
                        {
                            "key": "5",
                            "value": {
                                "type": "LINK",
                                "data": {"url": "https://openai.com"},
                            },
                        },
                        {
                            "key": "6",
                            "value": {"type": "DIVIDER", "data": {}},
                        },
                    ],
                    "blocks": [
                        {
                            "type": "header-one",
                            "text": "Section One",
                            "inlineStyleRanges": [{"offset": 0, "length": 11, "style": "Bold"}],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "header-two",
                            "text": "Subhead",
                            "inlineStyleRanges": [],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "unstyled",
                            "text": "Visit OpenAI and @CreatorsHQ 🤝 #AI $T3\nNext",
                            "inlineStyleRanges": [
                                {"offset": 6, "length": 6, "style": "Bold"},
                                {"offset": 8, "length": 4, "style": "Italic"},
                                {"offset": 0, "length": 5, "style": "Code"},
                            ],
                            "entityRanges": [
                                {"offset": 6, "length": 6, "key": 5},
                                {"offset": 29, "length": 2, "key": 4},
                            ],
                            "data": {
                                "mentions": [{"fromIndex": 17, "toIndex": 28, "text": "CreatorsHQ"}],
                                "hashtags": [{"fromIndex": 32, "toIndex": 35, "text": "AI"}],
                                "cashtags": [{"fromIndex": 36, "toIndex": 39, "text": "T3"}],
                            },
                        },
                        {"type": "unstyled", "text": "   ", "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                        {"type": "unstyled", "text": "---", "inlineStyleRanges": [], "entityRanges": [], "data": {}},
                        {
                            "type": "unordered-list-item",
                            "text": "Bullet A",
                            "inlineStyleRanges": [],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "unordered-list-item",
                            "text": "Bullet B",
                            "inlineStyleRanges": [],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "ordered-list-item",
                            "text": "Step 1",
                            "inlineStyleRanges": [],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "blockquote",
                            "text": "Quoted text",
                            "inlineStyleRanges": [],
                            "entityRanges": [],
                            "data": {},
                        },
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 0}],
                            "data": {},
                        },
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 1}],
                            "data": {},
                        },
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 2}],
                            "data": {},
                        },
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 3}],
                            "data": {},
                        },
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 6}],
                            "data": {},
                        },
                    ],
                },
            },
        }

        parsed = parse_article(status)
        assert parsed is not None
        self.assertEqual(parsed.title, "Sample Title")
        self.assertEqual(parsed.cache_key, f"{RENDERER_VERSION}:999:2026-11-17T19:00:00.000Z")
        self.assertEqual(parsed.author_name, "Author")
        self.assertEqual(parsed.author_url, "https://x.com/author")
        self.assertEqual(parsed.source_url, "https://x.com/author/status/1000000000000000040")
        self.assertEqual(parsed.extra_text, "Read this commentary")

        _assert_valid_telegraph_nodes(self, parsed.nodes)
        tags = [node["tag"] for node in parsed.nodes]
        self.assertEqual(
            tags,
            [
                "figure",
                "h3",
                "h4",
                "p",
                "hr",
                "ul",
                "ol",
                "blockquote",
                "figure",
                "figure",
                "figure",
                "pre",
                "p",
                "hr",
            ],
        )
        self.assertEqual(
            parsed.nodes[0],
            {"tag": "figure", "children": [{"tag": "img", "attrs": {"src": "https://pbs.twimg.com/media/cover.jpg"}}]},
        )
        self.assertEqual(parsed.nodes[1], {"tag": "h3", "children": ["Section One"]})
        self.assertEqual(parsed.nodes[2], {"tag": "h4", "children": ["Subhead"]})

        para_children = parsed.nodes[3]["children"]
        self.assertEqual(para_children[0], {"tag": "code", "children": ["Visit"]})
        self.assertEqual(
            para_children[2],
            {
                "tag": "a",
                "attrs": {"href": "https://openai.com"},
                "children": [
                    {"tag": "b", "children": ["Op"]},
                    {"tag": "b", "children": [{"tag": "i", "children": ["enAI"]}]},
                ],
            },
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/CreatorsHQ"}, "children": ["@CreatorsHQ"]},
            para_children,
        )
        self.assertIn(" 🤝 ", para_children)
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/hashtag/AI"}, "children": ["#AI"]},
            para_children,
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/search?q=%24T3"}, "children": ["$T3"]},
            para_children,
        )
        self.assertEqual(para_children[-2:], [{"tag": "br"}, "Next"])

        self.assertEqual(len(parsed.nodes[5]["children"]), 2)
        self.assertEqual(len(parsed.nodes[6]["children"]), 1)
        self.assertEqual(
            parsed.nodes[8],
            {
                "tag": "figure",
                "children": [
                    {"tag": "img", "attrs": {"src": "https://pbs.twimg.com/media/one.jpg"}},
                    {"tag": "figcaption", "children": ["First image"]},
                ],
            },
        )
        self.assertEqual(
            parsed.nodes[9],
            {"tag": "figure", "children": [{"tag": "img", "attrs": {"src": "https://pbs.twimg.com/media/two.jpg"}}]},
        )
        self.assertEqual(
            parsed.nodes[10],
            {"tag": "figure", "children": [{"tag": "video", "attrs": {"src": "https://video/high.mp4"}}]},
        )
        self.assertEqual(parsed.nodes[11], {"tag": "pre", "children": ["print('hi')"]})
        self.assertEqual(
            parsed.nodes[12],
            {
                "tag": "p",
                "children": [
                    {"tag": "a", "attrs": {"href": "https://x.com/i/status/123456"}, "children": ["https://x.com/i/status/123456"]}
                ],
            },
        )

    def test_video_falls_back_to_poster_image_when_only_m3u8(self) -> None:
        status = {
            "id": "1",
            "url": "https://x.com/a/status/1",
            "text": "https://x.com/i/article/1",
            "author": {"name": "A", "screen_name": "a"},
            "article": {
                "id": "1",
                "title": "Video Fallback",
                "created_at": "2026-11-17T00:00:00Z",
                "cover_media": {
                    "media_info": {
                        "__typename": "ApiVideo",
                        "media_url_https": "https://pbs.twimg.com/poster.jpg",
                        "variants": [{"url": "https://video/stream.m3u8"}],
                    }
                },
                "content": {"blocks": [], "entityMap": []},
                "media_entities": [],
            },
        }
        parsed = parse_article(status)
        assert parsed is not None
        self.assertEqual(
            parsed.nodes[0],
            {"tag": "figure", "children": [{"tag": "img", "attrs": {"src": "https://pbs.twimg.com/poster.jpg"}}]},
        )

    def test_astral_emoji_offsets_align_styles_links_and_consumed_ranges(self) -> None:
        # "🚀 Bold Link @user #tag $SYM example.com"
        # UTF-16 indices:
        # 🚀 = 0..2, " " = 2..3, "Bold" = 3..7, " " = 7..8, "Link" = 8..12,
        # " " = 12..13, "@user" = 13..18, " " = 18..19, "#tag" = 19..23,
        # " " = 23..24, "$SYM" = 24..28, " " = 28..29, "example.com" = 29..40
        text = "🚀 Bold Link @user #tag $SYM example.com"
        status = {
            "id": "2",
            "url": "https://x.com/a/status/2",
            "text": "https://x.com/i/article/2",
            "author": {"name": "A", "screen_name": "a"},
            "article": {
                "id": "2",
                "title": "Emoji Offsets",
                "created_at": "2026-11-17T00:00:00Z",
                "cover_media": {},
                "media_entities": [],
                "content": {
                    "entityMap": [
                        {"key": "0", "value": {"type": "LINK", "data": {"url": "https://example.org"}}},
                        {"key": "1", "value": {"type": "DIVIDER", "data": {}}},
                    ],
                    "blocks": [
                        {
                            "type": "unstyled",
                            "text": text,
                            "inlineStyleRanges": [
                                {"offset": 3, "length": 4, "style": "Bold"},
                                {"offset": 8, "length": 4, "style": "Italic"},
                            ],
                            "entityRanges": [{"offset": 8, "length": 4, "key": 0}],
                            "data": {
                                "mentions": [{"fromIndex": 13, "toIndex": 18, "text": "user"}],
                                "hashtags": [{"fromIndex": 19, "toIndex": 23, "text": "tag"}],
                                "cashtags": [{"fromIndex": 24, "toIndex": 28, "text": "SYM"}],
                                "urls": [{"fromIndex": 29, "toIndex": 40, "text": "example.com"}],
                            },
                        },
                        {
                            # "😀X" where UTF-16 offset 2..3 is "X" consumed by DIVIDER; "😀" remains.
                            "type": "unstyled",
                            "text": "😀X",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 2, "length": 1, "key": 1}],
                            "data": {},
                        },
                        {
                            # "😀" (UTF-16 0..2) consumed by DIVIDER; nothing remains so no <p> emitted.
                            "type": "unstyled",
                            "text": "😀",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 2, "key": 1}],
                            "data": {},
                        },
                    ],
                },
            },
        }
        parsed = parse_article(status)
        assert parsed is not None
        _assert_valid_telegraph_nodes(self, parsed.nodes)

        para_children = parsed.nodes[0]["children"]
        self.assertEqual(para_children[0], "🚀 ")
        self.assertEqual(para_children[1], {"tag": "b", "children": ["Bold"]})
        self.assertEqual(
            para_children[3],
            {
                "tag": "a",
                "attrs": {"href": "https://example.org"},
                "children": [{"tag": "i", "children": ["Link"]}],
            },
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/user"}, "children": ["@user"]},
            para_children,
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/hashtag/tag"}, "children": ["#tag"]},
            para_children,
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://x.com/search?q=%24SYM"}, "children": ["$SYM"]},
            para_children,
        )
        self.assertIn(
            {"tag": "a", "attrs": {"href": "https://example.com"}, "children": ["example.com"]},
            para_children,
        )

        # Second block emits <hr> AND keeps remaining <p> with "😀X".
        # Third block emits <hr> only (no trailing <p> because "😀" was fully consumed).
        self.assertEqual([node["tag"] for node in parsed.nodes], ["p", "hr", "p", "hr"])


class TelegraphClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

    def tearDown(self) -> None:
        self.storage.close()
        self.temp.cleanup()

    @staticmethod
    def _sample_article(article_id: str = "100", modified_at: str = "t1", blocks: int = 2) -> object:
        return parse_article(
            {
                "id": "555",
                "url": "https://x.com/author/status/555",
                "text": "https://x.com/i/article/100",
                "author": {"name": "Author", "screen_name": "author"},
                "article": {
                    "id": article_id,
                    "title": "Long Article",
                    "modified_at": modified_at,
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "unstyled",
                                "text": f"Paragraph {index}: " + ("x" * 20),
                                "inlineStyleRanges": [],
                                "entityRanges": [],
                                "data": {},
                            }
                            for index in range(blocks)
                        ],
                    },
                },
            }
        )

    async def test_creates_account_caches_page_and_refreshes_expired_token(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []
        created_pages = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal created_pages
            parsed_form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            calls.append((request.url.path, parsed_form))
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": f"tok-{len(calls)}"}})
            if parsed_form["access_token"] == "stale-token":
                return httpx.Response(200, json={"ok": False, "error": "ACCESS_TOKEN_INVALID"})
            created_pages += 1
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Page-{created_pages}"}}
            )

        self.storage.set_setting("telegraph_token", "stale-token")
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            article = self._sample_article()
            url = await client.publish_article(article)
            self.assertEqual(url, "https://telegra.ph/Page-1")
            self.assertEqual([path for path, _ in calls], ["/createPage", "/createAccount", "/createPage"])
            self.assertNotEqual(self.storage.get_setting("telegraph_token"), "stale-token")

            # Cache hit skips network calls.
            cached_url = await client.publish_article(article)
            self.assertEqual(cached_url, url)
            self.assertEqual(len(calls), 3)

            # Modified version generates a new page without creating a second account.
            edited = self._sample_article(modified_at="t2")
            edited_url = await client.publish_article(edited)
            self.assertEqual(edited_url, "https://telegra.ph/Page-2")
            self.assertEqual([path for path, _ in calls], ["/createPage", "/createAccount", "/createPage", "/createPage"])
        finally:
            await client.close()

    async def test_splits_oversized_articles_and_handles_content_too_big(self) -> None:
        created: list[dict[str, str]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            nodes = json.loads(form["content"])
            # Reject pages with >3 nodes to force dynamic bisection in addition to pre-splitting.
            if len(nodes) > 3:
                return httpx.Response(200, json={"ok": False, "error": "CONTENT_TOO_BIG"})
            created.append({"title": form["title"], "nodes": nodes})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Part-{len(created)}"}}
            )

        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            article = self._sample_article(blocks=5)
            first_url = await client.publish_article(article)
            self.assertEqual(first_url, "https://telegra.ph/Part-5")
            self.assertEqual(len(created), 5)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
                self.assertEqual(page["nodes"][-2], {"tag": "hr"})
                self.assertIn(
                    {
                        "tag": "a",
                        "attrs": {"href": "https://x.com/author/status/555"},
                        "children": ["Original post on X"],
                    },
                    page["nodes"][-1]["children"],
                )
            # Every non-final page links to the next page with English continuation copy.
            for idx in range(1, len(created)):
                next_link = created[idx]["nodes"][-1]["children"][0]
                self.assertEqual(next_link["children"], ["Continue reading →"])
                self.assertEqual(next_link["attrs"]["href"], f"https://telegra.ph/Part-{idx}")
        finally:
            await client.close()

    async def test_presplits_over_40kb_into_numbered_parts(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            created.append({"title": form["title"], "nodes": json.loads(form["content"])})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Chunk-{len(created)}"}}
            )

        big_article = parse_article(
            {
                "id": "888",
                "url": "https://x.com/author/status/888",
                "text": "https://x.com/i/article/888",
                "author": {"name": "Author", "screen_name": "author"},
                "article": {
                    "id": "888",
                    "title": "Huge Essay",
                    "created_at": "2026-11-17T00:00:00Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "unstyled",
                                "text": f"Block {i} " + ("a" * 5000),
                                "inlineStyleRanges": [],
                                "entityRanges": [],
                                "data": {},
                            }
                            for i in range(10)
                        ],
                    },
                },
            }
        )
        assert big_article is not None
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            url = await client.publish_article(big_article)
            self.assertEqual(len(created), 2)
            self.assertEqual(url, "https://telegra.ph/Chunk-2")
            self.assertEqual(created[0]["title"], "Huge Essay (2/2)")
            self.assertEqual(created[1]["title"], "Huge Essay")
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],
                ["Continue reading (2/2) →"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Chunk-1",
            )
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
                self.assertIn(
                    {
                        "tag": "a",
                        "attrs": {"href": "https://x.com/author/status/888"},
                        "children": ["Original post on X"],
                    },
                    page["nodes"][-1]["children"],
                )
        finally:
            await client.close()

    async def test_splits_single_oversized_paragraph_and_pre_blocks(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            raw_content = form["content"]
            if len(raw_content.encode("utf-8")) > _SAFE_CONTENT_BYTES:
                return httpx.Response(200, json={"ok": False, "error": "CONTENT_TOO_BIG"})
            created.append({"title": form["title"], "nodes": json.loads(raw_content)})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Big-{len(created)}"}}
            )

        long_para = " ".join(f"word{i:05d}" for i in range(6000))
        long_code = "\n".join(f"line_{i:04d} = 'value_{i:04d}' # comment" for i in range(1600))

        for article_id, block_type, block_text in (
            ("p-big", "unstyled", long_para),
            ("pre-big", "code-block", long_code),
        ):
            created.clear()
            article = parse_article(
                {
                    "id": article_id,
                    "url": f"https://x.com/author/status/{article_id}",
                    "text": f"https://x.com/i/article/{article_id}",
                    "author": {"name": "Author", "screen_name": "author"},
                    "article": {
                        "id": article_id,
                        "title": f"Oversized {block_type}",
                        "created_at": "2026-11-17T00:00:00Z",
                        "cover_media": {},
                        "media_entities": [],
                        "content": {
                            "entityMap": [],
                            "blocks": [
                                {
                                    "type": block_type,
                                    "text": block_text,
                                    "inlineStyleRanges": [],
                                    "entityRanges": [],
                                    "data": {},
                                }
                            ],
                        },
                    },
                }
            )
            assert article is not None
            client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
            try:
                url = await client.publish_article(article)
                self.assertEqual(url, f"https://telegra.ph/Big-{len(created)}")
                self.assertGreaterEqual(len(created), 2)
                for page in created:
                    _assert_valid_telegraph_nodes(self, page["nodes"])
                    self.assertIn(
                        {
                            "tag": "a",
                            "attrs": {"href": f"https://x.com/author/status/{article_id}"},
                            "children": ["Original post on X"],
                        },
                        page["nodes"][-1]["children"],
                    )
            finally:
                await client.close()

    async def test_bisect_splits_single_node_when_telegraph_returns_content_too_big(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            raw_content = form["content"]
            # Force bisect on a single node well below _SAFE_CONTENT_BYTES.
            if len(raw_content.encode("utf-8")) > 600:
                return httpx.Response(200, json={"ok": False, "error": "CONTENT_TOO_BIG"})
            created.append({"title": form["title"], "nodes": json.loads(raw_content)})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Bisect-{len(created)}"}}
            )

        article = parse_article(
            {
                "id": "777",
                "url": "https://x.com/author/status/777",
                "text": "https://x.com/i/article/777",
                "author": {"name": "Author", "screen_name": "author"},
                "article": {
                    "id": "777",
                    "title": "Single Block Bisect",
                    "created_at": "2026-11-17T00:00:00Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "blockquote",
                                "text": " ".join(f"sentence{i}" for i in range(120)),
                                "inlineStyleRanges": [],
                                "entityRanges": [],
                                "data": {},
                            }
                        ],
                    },
                },
            }
        )
        assert article is not None
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            url = await client.publish_article(article)
            self.assertEqual(url, f"https://telegra.ph/Bisect-{len(created)}")
            self.assertGreaterEqual(len(created), 2)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
                self.assertIn(
                    {
                        "tag": "a",
                        "attrs": {"href": "https://x.com/author/status/777"},
                        "children": ["Original post on X"],
                    },
                    page["nodes"][-1]["children"],
                )
            self.assertEqual(
                created[-1]["nodes"][-1]["children"][0]["children"],
                ["Continue reading →"],
            )
        finally:
            await client.close()

    async def test_versioned_cache_key_misses_legacy_rows_and_renderer_bumps(self) -> None:
        pages_created = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal pages_created
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            pages_created += 1
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Fresh-{pages_created}"}}
            )

        # Seed a legacy unversioned cache row.
        self.storage.set_telegraph_page("100:t1", "https://telegra.ph/Legacy-Unversioned")

        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            article_v2 = self._sample_article(article_id="100", modified_at="t1")
            assert article_v2 is not None
            self.assertEqual(article_v2.cache_key, f"{RENDERER_VERSION}:100:t1")

            url_v2 = await client.publish_article(article_v2)
            self.assertEqual(url_v2, "https://telegra.ph/Fresh-1")
            self.assertEqual(self.storage.get_telegraph_page(article_v2.cache_key), url_v2)

            with patch("fxt2tg.telegraph.RENDERER_VERSION", "v99"):
                article_v99 = self._sample_article(article_id="100", modified_at="t1")
            assert article_v99 is not None
            self.assertEqual(article_v99.cache_key, "v99:100:t1")
            self.assertNotEqual(article_v99.cache_key, article_v2.cache_key)
            self.assertIsNone(self.storage.get_telegraph_page(article_v99.cache_key))

            url_v99 = await client.publish_article(article_v99)
            self.assertEqual(url_v99, "https://telegra.ph/Fresh-2")
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
