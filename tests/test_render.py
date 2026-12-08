import unittest

from fxt2tg.models import MediaAsset, Poll, PollChoice, Post, QuotedPost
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

    def test_quote_and_poll_render_across_modes_and_rich_blocks(self) -> None:
        poll = Poll(
            choices=(
                PollChoice("Python", 120, 60.0),
                PollChoice("Rust", 80, 40.0),
            ),
            total_votes=200,
            ends_at="2026-01-02T12:00:00Z",
            time_left="2 hours left",
        )
        quoted = QuotedPost(
            status_id="222",
            source_url="https://x.com/bob/status/222",
            text="Quoted <text>",
            author_name="Bob",
            author_handle="bob",
            media=(MediaAsset("photo", "https://pbs.twimg.com/quoted.jpg", 900, 1200),),
            poll=Poll(
                choices=(PollChoice("Yes", 3, 75.0), PollChoice("No", 1, 25.0)),
                total_votes=4,
                time_left="Final results",
            ),
        )
        quoted_post = Post(
            "111",
            "https://x.com/alice/status/111",
            "My comment",
            "Alice",
            "alice",
            (MediaAsset("photo", "https://pbs.twimg.com/primary.jpg", 900, 1200),),
            quote=quoted,
            poll=poll,
        )

        before, clean_caption = media_caption(quoted_post, "clean")
        self.assertIsNone(before)
        self.assertEqual(
            clean_caption,
            '❙ <a href="https://x.com/alice/status/111">Source</a> · '
            '<a href="https://x.com/bob/status/222">Quoted</a>',
        )

        before, text_caption = media_caption(quoted_post, "text")
        self.assertIsNone(before)
        self.assertIn("My comment", text_caption)
        self.assertIn("• Python — 60% (120)", text_caption)
        self.assertIn("200 votes · 2 hours left", text_caption)
        self.assertIn('<blockquote>Quoted <a href="https://x.com/bob">Bob</a>:', text_caption)
        self.assertIn("Quoted &lt;text&gt;", text_caption)
        self.assertIn("• Yes — 75% (3)", text_caption)
        self.assertIn('❙ <a href="https://x.com/bob/status/222">Quoted Source</a></blockquote>', text_caption)

        combined_sources = combined_source_messages((quoted_post,))
        self.assertEqual(combined_sources, [clean_caption])
        combined_texts = combined_text_messages((quoted_post,))
        self.assertIn("• Python — 60% (120)", combined_texts[0])
        self.assertIn("Quoted Source", combined_texts[0])

        payloads = [{"type": "photo", "media": "p1"}, {"type": "photo", "media": "p2"}]
        clean_blocks = rich_message_blocks((quoted_post,), "clean", payloads)
        self.assertEqual(clean_blocks[0]["type"], "collage")
        self.assertEqual(
            clean_blocks[1],
            {
                "type": "paragraph",
                "text": [
                    {"type": "url", "text": "❙ Source", "url": "https://x.com/alice/status/111"},
                    " · ",
                    {"type": "url", "text": "Quoted", "url": "https://x.com/bob/status/222"},
                ],
            },
        )

        text_blocks = rich_message_blocks((quoted_post,), "text", payloads)
        self.assertTrue(any(block.get("text") == "• Python — 60% (120)" for block in text_blocks))
        self.assertTrue(any(block.get("type") == "blockquote" for block in text_blocks))
        self.assertTrue(
            any(
                isinstance(block.get("text"), dict)
                and block["text"].get("url") == "https://x.com/bob/status/222"
                for block in text_blocks
            )
        )

    def test_long_quote_splits_within_message_limit_and_overflows_caption(self) -> None:
        long_quote = QuotedPost(
            status_id="333",
            source_url="https://x.com/bob/status/333",
            text="引" * 4000,
            author_name="Bob",
            author_handle="bob",
        )
        long_post = Post(
            "332",
            "https://x.com/alice/status/332",
            "主" * 3000,
            "Alice",
            "alice",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),),
            quote=long_quote,
        )
        before, caption = media_caption(long_post, "text")
        self.assertIsNotNone(before)
        self.assertEqual(caption, '❙ <a href="https://x.com/alice/status/332">Source</a>')

        messages = text_messages(long_post, include_source=True, mode="text")
        self.assertGreaterEqual(len(messages), 2)
        for message in messages:
            self.assertLessEqual(len(message), MESSAGE_LIMIT)
        self.assertIn("Quoted Source", messages[-1])
        self.assertIn("https://x.com/alice/status/332", messages[-1])


if __name__ == "__main__":
    unittest.main()
