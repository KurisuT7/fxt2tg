import unittest

from fxt2tg.models import MediaAsset, Post
from fxt2tg.render import (
    CAPTION_LIMIT,
    album_row_count,
    combined_media_caption,
    combined_source_messages,
    combined_text_messages,
    format_alt_text,
    media_caption,
    rich_message_blocks,
    should_use_slideshow,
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
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>',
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
            '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>',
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
                '❙ <a href="https://x.com/author/status/1000000000000000030">Source</a>'
            ],
        )
        with_note = text_messages(article, include_source=True, mode="text")
        self.assertEqual(
            with_note,
            [
                '<a href="https://x.com/author">Example Author</a>:\n\n'
                '<a href="https://telegra.ph/Example-Article-Title-01-01">Example Article Title</a>\n\n'
                'Extra &lt;note&gt;\n\n'
                '❙ <a href="https://x.com/author/status/1000000000000000030">Source</a>'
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
                '<a href="https://x.com/author/status/1000000000000000030">Source</a>\n'
                '❙ <a href="https://x.com/a/status/1234567890123456789">Source</a>'
            ],
        )
        combined_text = combined_text_messages((article, photo_post))
        self.assertIn("https://telegra.ph/Article-Title-01-01", combined_text[0])
        self.assertIn("Note", combined_text[0])

        blocks = rich_message_blocks((article, photo_post), "clean", [])
        self.assertEqual(
            blocks[0],
            {
                "type": "paragraph",
                "text": [
                    {"type": "url", "text": "❙ Article Title", "url": "https://telegra.ph/Article-Title-01-01"},
                    " · ",
                    {"type": "url", "text": "Source", "url": "https://x.com/author/status/1000000000000000030"},
                ],
            },
        )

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

    def test_format_alt_text_handles_single_and_numbered_albums(self) -> None:
        self.assertEqual(format_alt_text((MediaAsset("photo", "https://example.com/1.jpg"),)), "")
        self.assertEqual(
            format_alt_text((MediaAsset("photo", "https://example.com/1.jpg", alt_text="A cat"),)),
            "Alt: A cat",
        )
        album = (
            MediaAsset("photo", "https://example.com/1.jpg", alt_text="First photo"),
            MediaAsset("photo", "https://example.com/2.jpg"),
            MediaAsset("photo", "https://example.com/3.jpg", alt_text="Third photo"),
        )
        self.assertEqual(format_alt_text(album), "Alt:\n1. First photo\n3. Third photo")

    def test_media_caption_includes_alt_text_folds_long_and_respects_limit(self) -> None:
        described = Post(
            "1",
            "https://x.com/a/status/1",
            "Hello world",
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", alt_text="A <cat> & dog"),),
        )
        before, caption = media_caption(described, "clean")
        self.assertIsNone(before)
        self.assertIn("Alt: A &lt;cat&gt; &amp; dog", caption)
        self.assertNotIn("Hello world", caption)
        self.assertLessEqual(len(caption), CAPTION_LIMIT)

        before, caption = media_caption(described, "text")
        self.assertIsNone(before)
        self.assertIn("Hello world", caption)
        self.assertIn("Alt: A &lt;cat&gt; &amp; dog", caption)
        self.assertLessEqual(len(caption), CAPTION_LIMIT)

        long_alt = "Detailed visual description " * 12
        folded_post = Post(
            "2",
            "https://x.com/a/status/2",
            "",
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", alt_text=long_alt),),
        )
        before, caption = media_caption(folded_post, "clean")
        self.assertIsNone(before)
        self.assertIn("<blockquote expandable>Alt:", caption)
        self.assertLessEqual(len(caption), CAPTION_LIMIT)

        overflow_post = Post(
            "3",
            "https://x.com/a/status/3",
            "Body " * 120,
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", alt_text="Desc " * 120),),
        )
        before, caption = media_caption(overflow_post, "text")
        self.assertIsNotNone(before)
        assert before is not None
        self.assertIn("Body", before)
        self.assertIn("Alt:", before)
        self.assertIn("Source", caption)
        self.assertLessEqual(len(caption), CAPTION_LIMIT)

    def test_combined_media_caption_and_rich_blocks_include_alt_text(self) -> None:
        first = Post(
            "1",
            "https://x.com/a/status/1",
            "First text",
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/1.jpg", alt_text="First alt"),),
        )
        second = Post(
            "2",
            "https://x.com/b/status/2",
            "Second text",
            "B",
            "b",
            (MediaAsset("photo", "https://pbs.twimg.com/2.jpg", alt_text="Second alt"),),
        )

        before_clean, caption_clean = combined_media_caption((first, second), "clean")
        self.assertEqual(before_clean, [])
        self.assertIn("Alt:\n1. First alt\n2. Second alt", caption_clean)
        self.assertLessEqual(len(caption_clean), CAPTION_LIMIT)

        before_text, caption_text = combined_media_caption((first, second), "text")
        self.assertEqual(before_text, [])
        self.assertIn("Alt: First alt", caption_text)
        self.assertIn("Alt: Second alt", caption_text)
        self.assertLessEqual(len(caption_text), CAPTION_LIMIT)

        huge = Post(
            "3",
            "https://x.com/c/status/3",
            "Text",
            "C",
            "c",
            (MediaAsset("photo", "https://pbs.twimg.com/3.jpg", alt_text="Detail " * 200),),
        )
        overflow_before, overflow_caption = combined_media_caption((first, huge), "clean")
        self.assertTrue(overflow_before)
        self.assertEqual(overflow_caption, "")
        self.assertIn("<blockquote expandable>Alt:", overflow_before[0])

        short_blocks = rich_message_blocks((first,), "clean", [{"type": "photo", "media": "p1"}])
        self.assertIn({"type": "paragraph", "text": "Alt: First alt"}, short_blocks)

        long_blocks = rich_message_blocks((huge,), "clean", [{"type": "photo", "media": "p3"}])
        self.assertTrue(
            any(
                block.get("type") == "expandable_blockquote"
                and str(block.get("text", "")).startswith("Alt: Detail")
                for block in long_blocks
            )
        )


if __name__ == "__main__":
    unittest.main()
