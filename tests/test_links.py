import unittest

from fxt2tg.links import (
    CONTINUATION_LABEL_MAX_BYTES,
    SOURCE_LABEL_LIMIT,
    TWEET_LABEL_LIMIT,
    clamp_text,
    clamp_utf8_bytes,
    continuation_link_label,
    embedded_tweet_link_label,
    source_link_label,
)
from fxt2tg.models import Post


def _make_post(
    *,
    status_id: str = "1234567890123456789",
    source_url: str = "https://x.com/author/status/1234567890123456789",
    author_name: str = "Author One",
    author_handle: str = "author_one",
) -> Post:
    return Post(
        status_id=status_id,
        source_url=source_url,
        text="",
        author_name=author_name,
        author_handle=author_handle,
        media=(),
    )


class LinksTests(unittest.TestCase):
    def test_clamp_text_respects_limit_and_suffix(self) -> None:
        self.assertEqual(clamp_text("Hello", 10), "Hello")
        self.assertEqual(clamp_text("Hello world", 8), "Hello w…")
        self.assertEqual(clamp_text("Hello world", 12, suffix=" (2/2)"), "Hello… (2/2)")

    def test_clamp_utf8_bytes_respects_multibyte_budget(self) -> None:
        cjk = "中文标题" * 20
        clamped = clamp_utf8_bytes(cjk, 30, suffix="》")
        self.assertLessEqual(len(clamped.encode("utf-8")), 30)
        self.assertTrue(clamped.endswith("…》"))

    def test_source_link_label_uses_author_name_handle_or_status_id(self) -> None:
        self.assertEqual(source_link_label(_make_post()), "Source: Author One post")
        self.assertEqual(
            source_link_label(_make_post(), index=2),
            "Source 2: Author One post",
        )
        self.assertEqual(
            source_link_label(_make_post(author_name="   ", author_handle="@handle")),
            "Source: @handle post",
        )
        self.assertEqual(
            source_link_label(_make_post(author_name="", author_handle="")),
            "Source: post #1234567890123456789",
        )
        self.assertEqual(
            source_link_label(_make_post(author_name="", author_handle="", status_id="pixiv:42"), index=1),
            "Source 1: post #pixiv:42",
        )

    def test_source_link_label_normalizes_whitespace_and_clamps_long_author(self) -> None:
        long_author = "Very\nLong   " + ("AuthorName" * 20)
        label = source_link_label(_make_post(author_name=long_author), index=3)
        self.assertLessEqual(len(label), SOURCE_LABEL_LIMIT)
        self.assertTrue(label.startswith("Source 3: "))
        self.assertTrue(label.endswith("… post"))
        self.assertNotIn("\n", label)

    def test_embedded_tweet_link_label_uses_metadata_or_id_fallback(self) -> None:
        self.assertEqual(
            embedded_tweet_link_label("123456"),
            "Embedded X post #123456",
        )
        self.assertEqual(
            embedded_tweet_link_label("123456", {"author": {"name": "Alice", "screen_name": "alice"}}),
            "Embedded X post by Alice (#123456)",
        )
        self.assertEqual(
            embedded_tweet_link_label("123456", {"screen_name": "@alice"}),
            "Embedded X post by @alice (#123456)",
        )
        long_label = embedded_tweet_link_label("123456", {"author_name": "A" * 150})
        self.assertLessEqual(len(long_label), TWEET_LABEL_LIMIT)
        self.assertTrue(long_label.endswith("(#123456)"))

    def test_continuation_link_label_includes_clamped_title_and_part_context(self) -> None:
        self.assertEqual(
            continuation_link_label("Article Title", next_part=2, total_parts=3),
            "继续阅读：《Article Title》（2/3）→",
        )
        self.assertEqual(
            continuation_link_label("Article Title"),
            "继续阅读：《Article Title》（续）→",
        )
        self.assertEqual(
            continuation_link_label("   "),
            "继续阅读：《X Article》（续）→",
        )

        long_cjk_title = "超长文章标题测试" * 20
        planned = continuation_link_label(long_cjk_title, next_part=2, total_parts=5)
        self.assertTrue(planned.startswith("继续阅读：《"))
        self.assertTrue(planned.endswith("…》（2/5）→"))
        self.assertLessEqual(len(planned.encode("utf-8")), CONTINUATION_LABEL_MAX_BYTES)

        bisected = continuation_link_label(long_cjk_title)
        self.assertTrue(bisected.startswith("继续阅读：《"))
        self.assertTrue(bisected.endswith("…》（续）→"))
        self.assertLessEqual(len(bisected.encode("utf-8")), CONTINUATION_LABEL_MAX_BYTES)


if __name__ == "__main__":
    unittest.main()
