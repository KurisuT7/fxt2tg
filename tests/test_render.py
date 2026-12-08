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

    def test_combined_messages_return_empty_for_empty_input(self) -> None:
        self.assertEqual(combined_text_messages(()), [])
        self.assertEqual(combined_source_messages(()), [])

    def test_combined_text_messages_packs_at_exact_limit_and_splits_over_limit(self) -> None:
        first = post("a" * 2000)
        first_block = f"1. {text_messages(first, include_source=True, mode='text')[0]}"
        probe = post("b" * 1000)
        probe_block = f"2. {text_messages(probe, include_source=True, mode='text')[0]}"
        overhead = len(probe_block) - 1000
        exact_len = MESSAGE_LIMIT - len(first_block) - 2 - overhead
        self.assertGreater(exact_len, 300)

        second_exact = post("b" * exact_len)
        exact_messages = combined_text_messages((first, second_exact))
        self.assertEqual(len(exact_messages), 1)
        self.assertEqual(len(exact_messages[0]), MESSAGE_LIMIT)

        second_overflow = post("b" * (exact_len + 1))
        overflow_messages = combined_text_messages((first, second_overflow))
        self.assertEqual(len(overflow_messages), 2)
        self.assertEqual(overflow_messages[0], first_block)
        self.assertEqual(
            overflow_messages[1],
            f"2. {text_messages(second_overflow, include_source=True, mode='text')[0]}",
        )

    def test_combined_source_messages_packs_at_exact_limit_and_splits_over_limit(self) -> None:
        def article_with_title(title: str) -> Post:
            return Post(
                "1000000000000000030",
                "https://x.com/author/status/1000000000000000030",
                title,
                "Author",
                "author",
                (),
                article_url="https://telegra.ph/Article-01-01",
            )

        first = article_with_title("A" * 2000)
        first_line = combined_source_messages((first,))[0]
        probe_line = combined_source_messages((article_with_title(""),))[0]
        overhead = len(probe_line) - len("Author")
        exact_title_len = MESSAGE_LIMIT - len(first_line) - 1 - overhead
        self.assertGreater(exact_title_len, 0)

        second_exact = article_with_title("B" * exact_title_len)
        exact_messages = combined_source_messages((first, second_exact))
        self.assertEqual(len(exact_messages), 1)
        self.assertEqual(len(exact_messages[0]), MESSAGE_LIMIT)

        second_overflow = article_with_title("B" * (exact_title_len + 1))
        overflow_messages = combined_source_messages((first, second_overflow))
        self.assertEqual(len(overflow_messages), 2)
        self.assertEqual(overflow_messages[0], first_line)
        self.assertEqual(overflow_messages[1], combined_source_messages((second_overflow,))[0])

    def test_combined_messages_keep_oversized_single_block_intact(self) -> None:
        oversized_text = post("<" * 1500)
        oversized_block = f"1. {text_messages(oversized_text, include_source=True, mode='text')[0]}"
        self.assertGreater(len(oversized_block), MESSAGE_LIMIT)
        self.assertEqual(combined_text_messages((oversized_text,)), [oversized_block])

        follow_up = post("short")
        packed_text = combined_text_messages((oversized_text, follow_up))
        self.assertEqual(len(packed_text), 2)
        self.assertEqual(packed_text[0], oversized_block)

        oversized_article = Post(
            "1000000000000000031",
            "https://x.com/author/status/1000000000000000031",
            "T" * (MESSAGE_LIMIT + 50),
            "Author",
            "author",
            (),
            article_url="https://telegra.ph/Long-Title-01-01",
        )
        source_messages = combined_source_messages((oversized_article,))
        self.assertEqual(len(source_messages), 1)
        self.assertGreater(len(source_messages[0]), MESSAGE_LIMIT)

    def test_multi_chunk_article_note_and_regular_post_mode(self) -> None:
        long_note = "字" * 5000
        article = Post(
            "1000000000000000032",
            "https://x.com/author/status/1000000000000000032",
            f"Article Title\n\n{long_note}",
            "Example Author",
            "author",
            (),
            article_url="https://telegra.ph/Article-Title-01-01",
        )
        chunks = text_messages(article, include_source=True, mode="text")
        self.assertEqual(len(chunks), 2)
        self.assertTrue(
            chunks[0].startswith(
                '<a href="https://x.com/author">Example Author</a>:\n\n'
                '<a href="https://telegra.ph/Article-Title-01-01">Article Title</a>\n\n'
                "<blockquote expandable>"
            )
        )
        self.assertNotIn("Source", chunks[0])
        self.assertTrue(chunks[1].startswith("<blockquote expandable>"))
        self.assertNotIn("Article Title", chunks[1])
        self.assertTrue(
            chunks[1].endswith(
                '</blockquote>\n\n❙ <a href="https://x.com/author/status/1000000000000000032">Source</a>'
            )
        )

        without_source = text_messages(article, include_source=False, mode="text")
        self.assertEqual(len(without_source), 2)
        for chunk in without_source:
            self.assertNotIn("Source", chunk)

        clean_article = text_messages(article, include_source=True, mode="clean")
        self.assertEqual(len(clean_article), 1)
        self.assertNotIn("blockquote", clean_article[0])

        no_note_article = Post(
            article.status_id,
            article.source_url,
            "Article Title",
            article.author_name,
            article.author_handle,
            (),
            article_url=article.article_url,
        )
        self.assertEqual(
            text_messages(no_note_article, include_source=True, mode="text"),
            clean_article,
        )

        regular_clean = text_messages(post("kept body"), include_source=True, mode="clean")
        self.assertEqual(
            regular_clean,
            text_messages(post("kept body"), include_source=True, mode="text"),
        )


if __name__ == "__main__":
    unittest.main()
