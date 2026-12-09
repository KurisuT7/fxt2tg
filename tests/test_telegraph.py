import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from fxt2tg import telegraph
from fxt2tg.storage import Storage
from fxt2tg.telegraph import (
    _SAFE_CONTENT_BYTES,
    TelegraphClient,
    _encoded_size_node,
    _split_nodes,
    parse_article,
)


def _encoded_size(nodes: list[dict[str, object]]) -> int:
    return len(json.dumps(nodes, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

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
                                {"offset": 29, "length": 1, "key": 4},
                            ],
                            "data": {
                                "mentions": [{"fromIndex": 17, "toIndex": 28, "text": "CreatorsHQ"}],
                                "hashtags": [{"fromIndex": 31, "toIndex": 34, "text": "AI"}],
                                "cashtags": [{"fromIndex": 35, "toIndex": 38, "text": "T3"}],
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
        self.assertEqual(parsed.cache_key, "999:2026-11-17T19:00:00.000Z")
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
                    {
                        "tag": "a",
                        "attrs": {"href": "https://x.com/i/status/123456"},
                        "children": ["Embedded X post #123456"],
                    }
                ],
            },
        )

    def test_embedded_tweet_uses_available_author_metadata(self) -> None:
        status = {
            "id": "2",
            "url": "https://x.com/a/status/2",
            "text": "https://x.com/i/article/2",
            "author": {"name": "A", "screen_name": "a"},
            "article": {
                "id": "2",
                "title": "Embedded Tweet Metadata",
                "created_at": "2026-11-17T00:00:00Z",
                "cover_media": {},
                "media_entities": [],
                "content": {
                    "entityMap": [
                        {
                            "key": "0",
                            "value": {
                                "type": "TWEET",
                                "data": {
                                    "tweetId": "987654",
                                    "author": {"name": "Ada Lovelace", "screen_name": "ada"},
                                },
                            },
                        }
                    ],
                    "blocks": [
                        {
                            "type": "atomic",
                            "text": " ",
                            "inlineStyleRanges": [],
                            "entityRanges": [{"offset": 0, "length": 1, "key": 0}],
                            "data": {},
                        }
                    ],
                },
            },
        }
        parsed = parse_article(status)
        assert parsed is not None
        _assert_valid_telegraph_nodes(self, parsed.nodes)
        self.assertEqual(
            parsed.nodes[0],
            {
                "tag": "p",
                "children": [
                    {
                        "tag": "a",
                        "attrs": {"href": "https://x.com/i/status/987654"},
                        "children": ["Embedded X post by Ada Lovelace (#987654)"],
                    }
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
            self.assertEqual(first_url, "https://telegra.ph/Part-3")
            self.assertEqual(len(created), 3)
            # Part-3 (block 0) -> Part-2 (block 1) -> Part-1 (blocks 2..4)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
            self.assertEqual(created[2]["nodes"][-2], {"tag": "hr"})
            self.assertEqual(
                created[2]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Part-2",
            )
            self.assertEqual(
                created[2]["nodes"][-1]["children"][0]["children"],
                ["继续阅读：《Long Article》（续）→"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Part-1",
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],
                ["继续阅读：《Long Article》（续）→"],
            )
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
                ["继续阅读：《Huge Essay》（2/2）→"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Chunk-1",
            )
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
                self.assertLessEqual(_encoded_size(page["nodes"]), _SAFE_CONTENT_BYTES)
        finally:
            await client.close()

    async def test_long_cjk_title_continuation_footer_fits_safe_byte_limit(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            created.append({"title": form["title"], "nodes": json.loads(form["content"])})
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "url": f"https://telegra.ph/Long-CJK-Article-Slug-{'x' * 60}-{len(created)}"
                    },
                },
            )

        long_title = "非常长的中文标题测试用于验证分页链接截断" * 6
        big_article = parse_article(
            {
                "id": "889",
                "url": "https://x.com/author/status/889",
                "text": "https://x.com/i/article/889",
                "author": {"name": "Author", "screen_name": "author"},
                "article": {
                    "id": "889",
                    "title": long_title,
                    "created_at": "2026-11-17T00:00:00Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "unstyled",
                                "text": f"Block {i} " + ("a" * 3950),
                                "inlineStyleRanges": [],
                                "entityRanges": [],
                                "data": {},
                            }
                            for i in range(11)
                        ],
                    },
                },
            }
        )
        assert big_article is not None
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            await client.publish_article(big_article)
            self.assertEqual(len(created), 2)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])
                self.assertLessEqual(_encoded_size(page["nodes"]), _SAFE_CONTENT_BYTES)
            footer_label = created[1]["nodes"][-1]["children"][0]["children"][0]
            self.assertTrue(footer_label.startswith("继续阅读：《"))
            self.assertTrue(footer_label.endswith("…》（2/2）→"))
        finally:
            await client.close()


class SplitNodesTests(unittest.TestCase):
    @staticmethod
    def _reference_encoded_size(nodes: list[dict[str, object]]) -> int:
        return len(json.dumps(nodes, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    @classmethod
    def _reference_split_nodes(
        cls,
        nodes: list[dict[str, object]],
        max_bytes: int = 40_000,
    ) -> list[list[dict[str, object]]]:
        if cls._reference_encoded_size(nodes) <= max_bytes:
            return [nodes]

        footer_reserve = 384
        limit = max(1024, max_bytes - footer_reserve)
        chunks: list[list[dict[str, object]]] = []
        current: list[dict[str, object]] = []
        for node in nodes:
            candidate = [*current, node]
            if current and cls._reference_encoded_size(candidate) > limit:
                chunks.append(current)
                current = [node]
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks

    def test_chunk_equivalence_against_full_serialization(self) -> None:
        nodes: list[dict[str, object]] = []
        for i in range(60):
            if i % 3 == 0:
                nodes.append({"tag": "h3", "children": [f"Section {i} " + ("a" * 80)]})
            elif i % 3 == 1:
                nodes.append(
                    {
                        "tag": "p",
                        "children": [
                            f"Intro {i} ",
                            {"tag": "a", "attrs": {"href": f"https://example.com/{i}"}, "children": ["link"]},
                            " " + ("b" * 120),
                        ],
                    }
                )
            else:
                nodes.append({"tag": "blockquote", "children": [f"Quote {i}: " + ("c" * 150)]})

        for max_bytes in (1500, 2000, 4000, 40_000):
            with self.subTest(max_bytes=max_bytes):
                expected = self._reference_split_nodes(nodes, max_bytes=max_bytes)
                actual = _split_nodes(nodes, max_bytes=max_bytes)
                self.assertEqual(actual, expected)
                if len(actual) > 1:
                    limit = max(1024, max_bytes - 384)
                    for chunk in actual:
                        if len(chunk) > 1:
                            self.assertLessEqual(self._reference_encoded_size(chunk), limit)

    def test_multibyte_utf8_cjk_and_emoji_nodes(self) -> None:
        nodes: list[dict[str, object]] = [
            {"tag": "p", "children": [f"第{i}段：测试中文与表情🚀✨🎉" + ("汉" * 60)]}
            for i in range(40)
        ]
        # Verify single-node helper matches full serialization for a single-element list.
        for node in nodes[:5]:
            self.assertEqual(2 + _encoded_size_node(node), self._reference_encoded_size([node]))

        expected = self._reference_split_nodes(nodes, max_bytes=2000)
        actual = _split_nodes(nodes, max_bytes=2000)
        self.assertEqual(actual, expected)
        self.assertGreater(len(actual), 1)

    def test_boundary_sizes_and_footer_reserve_window(self) -> None:
        max_bytes = 2000
        limit = max_bytes - 384  # 1616

        # Build two nodes whose combined serialized size lands inside (limit, max_bytes].
        node_a = {"tag": "p", "children": ["a" * 900]}
        node_b = {"tag": "p", "children": ["b" * 900]}
        combined_size = self._reference_encoded_size([node_a, node_b])
        self.assertGreater(combined_size, limit)
        self.assertLessEqual(combined_size, max_bytes)
        self.assertEqual(_split_nodes([node_a, node_b], max_bytes=max_bytes), [[node_a, node_b]])

        # Exact max_bytes boundary: should not split at exact total_bytes, should split at max_bytes - 1.
        self.assertEqual(_split_nodes([node_a, node_b], max_bytes=combined_size), [[node_a, node_b]])
        self.assertEqual(_split_nodes([node_a, node_b], max_bytes=combined_size - 1), [[node_a], [node_b]])

        # Exact chunk limit boundary when overall article exceeds max_bytes.
        first = {"tag": "p", "children": ["x" * 800]}
        first_bytes = _encoded_size_node(first)
        # Choose second node so that [first, second] is exactly `limit` bytes.
        overhead = len(json.dumps({"tag": "p", "children": [""]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        # 2 + first_bytes + 1 + (overhead + pad) == limit
        pad = limit - (2 + first_bytes + 1 + overhead)
        second_exact = {"tag": "p", "children": ["y" * pad]}
        second_over = {"tag": "p", "children": ["y" * (pad + 1)]}
        tail = {"tag": "p", "children": ["z" * 600]}

        self.assertEqual(self._reference_encoded_size([first, second_exact]), limit)
        self.assertEqual(self._reference_encoded_size([first, second_over]), limit + 1)
        self.assertGreater(self._reference_encoded_size([first, second_exact, tail]), max_bytes)

        self.assertEqual(
            _split_nodes([first, second_exact, tail], max_bytes=max_bytes),
            [[first, second_exact], [tail]],
        )
        self.assertEqual(
            _split_nodes([first, second_over, tail], max_bytes=max_bytes),
            [[first], [second_over, tail]],
        )

    def test_empty_nodes_returns_single_empty_chunk(self) -> None:
        self.assertEqual(_split_nodes([]), [[]])
        self.assertEqual(_split_nodes([], max_bytes=2), [[]])

    def test_oversized_single_node_stays_in_own_chunk(self) -> None:
        small_a = {"tag": "p", "children": ["short before"]}
        oversized = {"tag": "p", "children": ["x" * 2500]}
        small_b = {"tag": "p", "children": ["short after"]}

        self.assertEqual(_split_nodes([oversized], max_bytes=2000), [[oversized]])
        self.assertEqual(
            _split_nodes([small_a, oversized, small_b], max_bytes=2000),
            [[small_a], [oversized], [small_b]],
        )

    def test_linear_serialization_count(self) -> None:
        orig_dumps = json.dumps
        for block_count in (250, 500):
            nodes = [{"tag": "p", "children": [f"Block {i} " + ("x" * 200)]} for i in range(block_count)]
            calls = 0
            list_calls = 0

            def counting_dumps(obj: object, *args: object, **kwargs: object) -> str:
                nonlocal calls, list_calls
                calls += 1
                if isinstance(obj, list):
                    list_calls += 1
                return orig_dumps(obj, *args, **kwargs)

            with patch.object(telegraph.json, "dumps", side_effect=counting_dumps):
                chunks = _split_nodes(nodes)

            self.assertGreater(len(chunks), 1)
            self.assertEqual(calls, block_count)
            self.assertEqual(list_calls, 0)


if __name__ == "__main__":
    unittest.main()
