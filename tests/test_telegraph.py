import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from fxt2tg.storage import Storage
from fxt2tg.telegraph import ParsedArticle, TelegraphClient, parse_article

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

    def test_detects_language_from_status_lang_field(self) -> None:
        def make_status(lang: object, title: str, text: str) -> dict:
            status: dict = {
                "id": "2",
                "url": "https://x.com/a/status/2",
                "text": "https://x.com/i/article/2",
                "author": {"name": "Author", "screen_name": "author"},
                "article": {
                    "id": "2",
                    "title": title,
                    "content": {
                        "entityMap": [],
                        "blocks": [{"type": "unstyled", "text": text}],
                    },
                },
            }
            if lang is not None:
                status["lang"] = lang
            return status

        for lang, expected in [
            ("zh", "zh"),
            ("zh-CN", "zh"),
            ("zh_Hant", "zh"),
            ("en", "en"),
            ("en-US", "en"),
            ("ja", "en"),
            ("fr", "en"),
        ]:
            with self.subTest(lang=lang):
                parsed = parse_article(make_status(lang, "漢字記事", "東京大学研究"))
                assert parsed is not None
                self.assertEqual(parsed.language, expected)

        for undetermined in ("und", "zxx", "qme", "qht", ""):
            with self.subTest(undetermined=undetermined):
                parsed = parse_article(make_status(undetermined, "中文标题", "这是一篇关于系统设计的长文。"))
                assert parsed is not None
                self.assertEqual(parsed.language, "zh")

    def test_detects_language_from_script_fallback(self) -> None:
        cases = [
            ("chinese", "技术总结", "今天分享一些架构实践和经验总结。", "zh"),
            ("english", "Architecture Notes", "Today we share lessons learned in production.", "en"),
            ("japanese_with_kana", "日本語の記事", "漢字が多くてもひらがなやカタカナがあれば日本語です。", "en"),
            ("digits_and_symbols", "2026-12-08", "123456 --- !!!", "en"),
        ]
        for label, title, body, expected in cases:
            with self.subTest(case=label):
                parsed = parse_article(
                    {
                        "id": "3",
                        "url": "https://x.com/a/status/3",
                        "text": "https://x.com/i/article/3",
                        "author": {"name": "Author", "screen_name": "author"},
                        "article": {
                            "id": "3",
                            "title": title,
                            "content": {
                                "entityMap": [],
                                "blocks": [{"type": "unstyled", "text": body}],
                            },
                        },
                    }
                )
                assert parsed is not None
                self.assertEqual(parsed.language, expected)

    def test_untitled_fallback_title_matches_detected_language(self) -> None:
        en_status = {
            "id": "4",
            "url": "https://x.com/alice/status/4",
            "text": "https://x.com/i/article/4",
            "author": {"name": "Alice", "screen_name": "alice"},
            "lang": "en",
            "article": {
                "id": "4",
                "title": "",
                "cover_media": {
                    "media_info": {
                        "__typename": "ApiImage",
                        "original_img_url": "https://pbs.twimg.com/media/cover.jpg",
                    }
                },
                "content": {"blocks": [], "entityMap": []},
            },
        }
        zh_status = {
            "id": "5",
            "url": "https://x.com/zhang/status/5",
            "text": "https://x.com/i/article/5",
            "author": {"name": "张三", "screen_name": "zhang"},
            "lang": "zh-CN",
            "article": {
                "id": "5",
                "title": "",
                "cover_media": {
                    "media_info": {
                        "__typename": "ApiImage",
                        "original_img_url": "https://pbs.twimg.com/media/cover.jpg",
                    }
                },
                "content": {"blocks": [], "entityMap": []},
            },
        }
        en_parsed = parse_article(en_status)
        zh_parsed = parse_article(zh_status)
        assert en_parsed is not None and zh_parsed is not None
        self.assertEqual(en_parsed.title, "Alice Article")
        self.assertEqual(zh_parsed.title, "张三的文章")
        _assert_valid_telegraph_nodes(self, en_parsed.nodes)
        _assert_valid_telegraph_nodes(self, zh_parsed.nodes)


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
            self.assertEqual(created[0]["title"], "Long Article (cont.)")
            self.assertEqual(created[1]["title"], "Long Article (cont.)")
            self.assertEqual(created[2]["title"], "Long Article")
            self.assertEqual(created[2]["nodes"][-2], {"tag": "hr"})
            self.assertEqual(
                created[2]["nodes"][-1]["children"][0]["children"],
                ["Continue reading →"],
            )
            self.assertEqual(
                created[2]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Part-2",
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],
                ["Continue reading →"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],
                "https://telegra.ph/Part-1",
            )
        finally:
            await client.close()

    async def test_bisect_chrome_uses_chinese_for_chinese_articles(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            nodes = json.loads(form["content"])
            if len(nodes) > 3:
                return httpx.Response(200, json={"ok": False, "error": "CONTENT_TOO_BIG"})
            created.append({"title": form["title"], "nodes": nodes})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/ZhPart-{len(created)}"}}
            )

        zh_article = parse_article(
            {
                "id": "556",
                "url": "https://x.com/author/status/556",
                "text": "https://x.com/i/article/101",
                "lang": "zh",
                "author": {"name": "作者", "screen_name": "author"},
                "article": {
                    "id": "101",
                    "title": "长文标题",
                    "modified_at": "t1",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "unstyled",
                                "text": f"第{index}段内容，用于测试分页。",
                                "inlineStyleRanges": [],
                                "entityRanges": [],
                                "data": {},
                            }
                            for index in range(5)
                        ],
                    },
                },
            }
        )
        assert zh_article is not None
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            first_url = await client.publish_article(zh_article)
            self.assertEqual(first_url, "https://telegra.ph/ZhPart-3")
            self.assertEqual(len(created), 3)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])  # type: ignore[arg-type]
            self.assertEqual(created[0]["title"], "长文标题（续）")
            self.assertEqual(created[1]["title"], "长文标题（续）")
            self.assertEqual(created[2]["title"], "长文标题")
            self.assertEqual(
                created[2]["nodes"][-1]["children"][0]["children"],  # type: ignore[index]
                ["继续阅读 →"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],  # type: ignore[index]
                ["继续阅读 →"],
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
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])  # type: ignore[arg-type]
            self.assertEqual(url, "https://telegra.ph/Chunk-2")
            self.assertEqual(created[0]["title"], "Huge Essay (2/2)")
            self.assertEqual(created[1]["title"], "Huge Essay")
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],  # type: ignore[index]
                ["Continue reading (2/2) →"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],  # type: ignore[index]
                "https://telegra.ph/Chunk-1",
            )
        finally:
            await client.close()

    async def test_presplits_over_40kb_uses_chinese_chrome_for_chinese_articles(self) -> None:
        created: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            created.append({"title": form["title"], "nodes": json.loads(form["content"])})
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/ZhChunk-{len(created)}"}}
            )

        big_zh_article = parse_article(
            {
                "id": "889",
                "url": "https://x.com/author/status/889",
                "text": "https://x.com/i/article/889",
                "author": {"name": "作者", "screen_name": "author"},
                "article": {
                    "id": "889",
                    "title": "超长中文文章",
                    "created_at": "2026-11-17T00:00:00Z",
                    "cover_media": {},
                    "media_entities": [],
                    "content": {
                        "entityMap": [],
                        "blocks": [
                            {
                                "type": "unstyled",
                                "text": f"段落 {i} " + ("文" * 2000),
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
        assert big_zh_article is not None
        self.assertEqual(big_zh_article.language, "zh")
        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            url = await client.publish_article(big_zh_article)
            self.assertEqual(len(created), 2)
            for page in created:
                _assert_valid_telegraph_nodes(self, page["nodes"])  # type: ignore[arg-type]
            self.assertEqual(url, "https://telegra.ph/ZhChunk-2")
            self.assertEqual(created[0]["title"], "超长中文文章（2/2）")
            self.assertEqual(created[1]["title"], "超长中文文章")
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["children"],  # type: ignore[index]
                ["继续阅读（2/2）→"],
            )
            self.assertEqual(
                created[1]["nodes"][-1]["children"][0]["attrs"]["href"],  # type: ignore[index]
                "https://telegra.ph/ZhChunk-1",
            )
        finally:
            await client.close()

    async def test_create_page_empty_title_fallback_matches_language(self) -> None:
        titles: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/createAccount":
                return httpx.Response(200, json={"ok": True, "result": {"access_token": "tok"}})
            titles.append(form["title"])
            return httpx.Response(
                200, json={"ok": True, "result": {"url": f"https://telegra.ph/Empty-{len(titles)}"}}
            )

        client = TelegraphClient(self.storage, transport=httpx.MockTransport(handler))
        try:
            en_article = ParsedArticle(
                article_id="e1",
                cache_key="e1:1",
                title="   ",
                author_name="Author",
                author_url=None,
                source_url="https://x.com/a/status/1",
                extra_text="",
                nodes=({"tag": "p", "children": ["Hello"]},),
                language="en",
            )
            zh_article = ParsedArticle(
                article_id="z1",
                cache_key="z1:1",
                title="   ",
                author_name="作者",
                author_url=None,
                source_url="https://x.com/a/status/2",
                extra_text="",
                nodes=({"tag": "p", "children": ["你好"]},),
                language="zh",
            )
            await client.publish_article(en_article)
            await client.publish_article(zh_article)
            self.assertEqual(titles, ["X Article", "X 文章"])
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
