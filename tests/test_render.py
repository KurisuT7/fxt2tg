import unittest

from fxt2tg.models import MediaAsset, Post
from fxt2tg.render import (
    CAPTION_LIMIT,
    MESSAGE_LIMIT,
    album_row_count,
    combined_source_messages,
    combined_text_messages,
    media_caption,
    rich_message_blocks,
    should_use_slideshow,
    source_link,
    split_message,
    text_messages,
)


def post(text: str) -> Post:
    return Post(
        "1234567890123456789",
        "https://x.com/a/status/1234567890123456789",
        text,
        "A",
        "a",
        (MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),),
    )


class RenderTests(unittest.TestCase):
    def test_clean_mode_is_only_source(self) -> None:
        before, caption = media_caption(post("#tag"), "clean")
        self.assertIsNone(before)
        self.assertEqual(
            caption,
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source: A post</a>',
        )

    def test_text_mode_escapes_original_text(self) -> None:
        before, caption = media_caption(post("A < B & C"), "text")
        self.assertIsNone(before)
        self.assertTrue(
            caption.startswith(
                '<a href="https://x.com/a">A</a>:\n\nA &lt; B &amp; C\n\n'
            )
        )

    def test_long_text_folds_into_expandable_quote(self) -> None:
        short = "第一行\n第二行"
        _, caption = media_caption(post(short), "text")
        self.assertNotIn("blockquote", caption)

        value = "\n".join(f"{index}.步骤说明" for index in range(1, 9))
        _, caption = media_caption(post(value), "text")
        self.assertIn(f"<blockquote expandable>{value}</blockquote>\n\n❙", caption)

        value = "长" * 150
        _, caption = media_caption(post(value), "text")
        self.assertIn(f"<blockquote expandable>{value}</blockquote>", caption)

    def test_long_text_folds_in_every_split_message_and_rich_message(self) -> None:
        value = "字" * 5000
        messages = text_messages(post(value), include_source=True)
        self.assertEqual(len(messages), 2)
        for message in messages:
            self.assertEqual(message.count("<blockquote expandable>"), 1)

        blocks = rich_message_blocks((post(value),), "text", [])
        self.assertEqual(blocks[1], {"type": "expandable_blockquote", "text": value})
        blocks = rich_message_blocks((post("短文"),), "text", [])
        self.assertEqual(blocks[1], {"type": "paragraph", "text": "短文"})

    def test_long_text_moves_before_media_without_truncating(self) -> None:
        value = "字" * CAPTION_LIMIT
        before, caption = media_caption(post(value), "text")
        self.assertIn(value, before)
        self.assertIn("Source", caption)
        self.assertEqual("".join(split_message(value, 200)), value)

    def test_text_only_message_has_author_body_and_source(self) -> None:
        value = post("正文")
        value = Post(
            value.status_id,
            value.source_url,
            value.text,
            value.author_name,
            value.author_handle,
            (),
        )
        messages = text_messages(value, include_source=True)
        self.assertEqual(len(messages), 1)
        self.assertEqual(
            messages[0],
            '<a href="https://x.com/a">A</a>:\n\n正文\n\n'
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source: A post</a>',
        )

    def test_article_post_renders_telegraph_link_and_optional_note(self) -> None:
        article = Post(
            "1000000000000000030",
            "https://x.com/author/status/1000000000000000030",
            "Example Article Title\n\nExtra <note>",
            "Example Author",
            "author",
            (),
            article_url="https://telegra.ph/Example-Article-Title-01-01",
        )
        clean = text_messages(article, include_source=True, mode="clean")
        self.assertEqual(
            clean,
            [
                '<a href="https://x.com/author">Example Author</a>:\n\n'
                '<a href="https://telegra.ph/Example-Article-Title-01-01">Example Article Title</a>\n\n'
                '❙ <a href="https://x.com/author/status/1000000000000000030">Source: Example Author post</a>'
            ],
        )
        with_note = text_messages(article, include_source=True, mode="text")
        self.assertEqual(
            with_note,
            [
                '<a href="https://x.com/author">Example Author</a>:\n\n'
                '<a href="https://telegra.ph/Example-Article-Title-01-01">Example Article Title</a>\n\n'
                'Extra &lt;note&gt;\n\n'
                '❙ <a href="https://x.com/author/status/1000000000000000030">Source: Example Author post</a>'
            ],
        )

    def test_combined_article_renders_in_source_text_and_rich_blocks(self) -> None:
        article = Post(
            "1000000000000000030",
            "https://x.com/author/status/1000000000000000030",
            "Article Title\n\nNote",
            "Author",
            "author",
            (),
            article_url="https://telegra.ph/Article-Title-01-01",
        )
        photo_post = post("caption")
        sources = combined_source_messages((article, photo_post))
        self.assertEqual(
            sources,
            [
                '❙ <a href="https://telegra.ph/Article-Title-01-01">Article Title</a> · '
                '<a href="https://x.com/author/status/1000000000000000030">Source 1: Author post</a>\n'
                '❙ <a href="https://x.com/a/status/1234567890123456789">Source 2: A post</a>'
            ],
        )
        combined_text = combined_text_messages((article, photo_post))
        self.assertIn("https://telegra.ph/Article-Title-01-01", combined_text[0])
        self.assertIn("Note", combined_text[0])
        self.assertIn("Source 1: Author post", combined_text[0])
        self.assertIn("Source 2: A post", combined_text[0])

        blocks = rich_message_blocks((article, photo_post), "clean", [])
        self.assertEqual(
            blocks[0],
            {
                "type": "paragraph",
                "text": [
                    {"type": "url", "text": "❙ Article Title", "url": "https://telegra.ph/Article-Title-01-01"},
                    " · ",
                    {
                        "type": "url",
                        "text": "Source 1: Author post",
                        "url": "https://x.com/author/status/1000000000000000030",
                    },
                ],
            },
        )
        self.assertEqual(
            blocks[1],
            {
                "type": "paragraph",
                "text": {
                    "type": "url",
                    "text": "❙ Source 2: A post",
                    "url": "https://x.com/a/status/1234567890123456789",
                },
            },
        )

    def test_source_links_escape_html_handle_fallbacks_and_protect_limits(self) -> None:
        handle_only = Post(
            "42",
            "https://x.com/author/status/42",
            "hello",
            "",
            "author",
            (),
        )
        self.assertEqual(
            source_link(handle_only),
            '❙ <a href="https://x.com/author/status/42">Source: @author post</a>',
        )

        anonymous = Post(
            "999",
            "https://x.com/i/status/999",
            "hello",
            "",
            "",
            (),
        )
        self.assertEqual(
            source_link(anonymous),
            '❙ <a href="https://x.com/i/status/999">Source: post #999</a>',
        )

        escaped_author = Post(
            "77",
            "https://x.com/a/status/77?x=1&y=2",
            "",
            "A <B> & C",
            "a",
            (),
        )
        self.assertEqual(
            source_link(escaped_author),
            '❙ <a href="https://x.com/a/status/77?x=1&amp;y=2">Source: A &lt;B&gt; &amp; C post</a>',
        )

        long_author = Post(
            "88",
            "https://x.com/a/status/88",
            "x" * 3500,
            "LongAuthor" * 40,
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),),
        )
        before, caption = media_caption(long_author, "clean")
        self.assertIsNone(before)
        self.assertLessEqual(len(caption), CAPTION_LIMIT)
        messages = text_messages(long_author, include_source=True, mode="text")
        self.assertTrue(all(len(msg) <= MESSAGE_LIMIT for msg in messages))

        # Combined posts from the same author still receive distinct source labels.
        first = Post("1", "https://x.com/a/status/1", "one", "Same Author", "same", ())
        second = Post("2", "https://x.com/a/status/2", "two", "Same Author", "same", ())
        combined_sources = combined_source_messages((first, second))
        self.assertIn(">Source 1: Same Author post</a>", combined_sources[0])
        self.assertIn(">Source 2: Same Author post</a>", combined_sources[0])
        rich_blocks = rich_message_blocks((first, second), "clean", [])
        self.assertEqual(rich_blocks[0]["text"]["text"], "❙ Source 1: Same Author post")
        self.assertEqual(rich_blocks[1]["text"]["text"], "❙ Source 2: Same Author post")

    def test_album_row_count_and_slideshow_threshold(self) -> None:
        def items(count: int, width: int | None, height: int | None) -> tuple[MediaAsset, ...]:
            return tuple(
                MediaAsset("photo", f"https://example.com/{index}.jpg", width, height)
                for index in range(count)
            )

        self.assertEqual(album_row_count(items(2, 900, 1200)), 1)
        self.assertEqual(album_row_count(items(4, 900, 1200)), 2)
        self.assertEqual(album_row_count(items(6, 900, 1200)), 2)
        self.assertFalse(should_use_slideshow(items(6, 900, 1200)))
        self.assertGreater(album_row_count(items(7, 900, 1200)), 2)
        self.assertTrue(should_use_slideshow(items(7, 900, 1200)))

        self.assertFalse(should_use_slideshow(items(5, None, None)))
        self.assertTrue(should_use_slideshow(items(6, None, None)))

        self.assertFalse(should_use_slideshow(items(4, 1600, 900)))
        self.assertTrue(should_use_slideshow(items(5, 1600, 900)))

        self.assertFalse(should_use_slideshow(items(2, 1800, 600)))
        self.assertTrue(should_use_slideshow(items(3, 1800, 600)))

        self.assertTrue(should_use_slideshow(items(11, 900, 1200)))

    def test_rich_message_blocks_switches_between_collage_and_slideshow(self) -> None:
        four = Post(
            "1",
            "https://x.com/a/status/1",
            "",
            "A",
            "a",
            tuple(
                MediaAsset("photo", f"https://pbs.twimg.com/{index}.jpg", 900, 1200)
                for index in range(4)
            ),
        )
        four_payloads = [{"type": "photo", "media": f"p{index}"} for index in range(4)]
        four_blocks = rich_message_blocks((four,), "clean", four_payloads)
        self.assertEqual(four_blocks[0]["type"], "collage")
        self.assertEqual(len(four_blocks[0]["blocks"]), 4)

        seven = Post(
            "2",
            "https://x.com/a/status/2",
            "",
            "A",
            "a",
            tuple(
                MediaAsset("photo", f"https://pbs.twimg.com/{index}.jpg", 900, 1200)
                for index in range(7)
            ),
        )
        seven_payloads = [{"type": "photo", "media": f"p{index}"} for index in range(7)]
        seven_blocks = rich_message_blocks((seven,), "clean", seven_payloads)
        self.assertEqual(seven_blocks[0]["type"], "slideshow")
        self.assertEqual(len(seven_blocks[0]["blocks"]), 7)


if __name__ == "__main__":
    unittest.main()
