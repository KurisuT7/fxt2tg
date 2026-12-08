import sqlite3
import tempfile
import unittest
from pathlib import Path

from fxt2tg.models import MediaAsset, Poll, PollChoice, Post, QuotedPost
from fxt2tg.storage import Storage


class StorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")
        self.post = Post(
            "1234567890123456789",
            "https://x.com/a/status/1234567890123456789",
            "text",
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="file-1"),),
        )

    def tearDown(self) -> None:
        self.storage.close()
        self.temp.cleanup()

    def test_message_mapping_and_publish_deduplication(self) -> None:
        first = self.storage.create_draft(42, self.post, "clean")
        self.storage.map_messages(first.id, 42, [100, 101])
        self.assertEqual(self.storage.find_by_message(42, 101).id, first.id)
        self.assertTrue(self.storage.claim_publish(first.id))
        self.storage.publish_succeeded(first.id, [900])

        second = self.storage.create_draft(42, self.post, "text")
        self.assertFalse(self.storage.claim_publish(second.id))
        self.assertEqual(self.storage.published_for_status(self.post.status_id).id, first.id)

    def test_spoiler_mapping_migrates_old_database(self) -> None:
        path = Path(self.temp.name) / "legacy.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """
                CREATE TABLE draft_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    draft_id INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
            connection.commit()
        finally:
            connection.close()
        legacy = Storage(path)
        try:
            draft = legacy.create_draft(42, self.post, "clean")
            legacy.map_messages(draft.id, 42, [100])
            legacy.map_messages(draft.id, 42, [101], spoiler=True)
            self.assertFalse(legacy.message_has_spoiler(42, 100))
            self.assertTrue(legacy.message_has_spoiler(42, 101))
        finally:
            legacy.close()

    def test_existing_published_draft_is_included_in_source_deduplication(self) -> None:
        path = Path(self.temp.name) / "old-drafts.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """
                CREATE TABLE drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    status_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    post_text TEXT NOT NULL,
                    author_name TEXT NOT NULL,
                    author_handle TEXT NOT NULL,
                    media_json TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK (mode IN ('clean', 'text')),
                    state TEXT NOT NULL DEFAULT 'pending',
                    published_message_ids TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    published_at TEXT
                )
                """
            )
            connection.execute(
                "INSERT INTO drafts (owner_id, status_id, source_url, post_text, author_name, "
                "author_handle, media_json, mode, state, published_message_ids) "
                "VALUES (42, ?, ?, 'text', 'A', 'a', '[]', 'clean', 'published', '[900]')",
                (self.post.status_id, self.post.source_url),
            )
            connection.commit()
        finally:
            connection.close()

        legacy = Storage(path)
        try:
            self.assertEqual(legacy.published_for_status(self.post.status_id).id, 1)
            self.assertEqual(legacy.get_draft(1).other_posts, ())
            self.assertEqual(legacy.get_draft(1).media_spoilers, ())
            duplicate = legacy.create_draft(42, self.post, "text")
            self.assertFalse(legacy.claim_publish(duplicate.id))
        finally:
            legacy.close()

    def test_allowed_users_persist_and_can_be_revoked(self) -> None:
        self.assertFalse(self.storage.is_allowed(99))
        self.assertTrue(self.storage.allow_user(99))
        self.assertFalse(self.storage.allow_user(99))
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")
        self.assertTrue(self.storage.is_allowed(99))
        self.assertEqual(self.storage.allowed_users(), [99])
        self.assertTrue(self.storage.revoke_user(99))
        self.assertFalse(self.storage.revoke_user(99))
        self.assertFalse(self.storage.is_allowed(99))

    def test_republication_preserves_first_publication(self) -> None:
        draft = self.storage.create_draft(42, self.post, "clean")
        self.assertTrue(self.storage.claim_publish(draft.id))
        self.storage.publish_succeeded(draft.id, [900])
        self.storage.record_republication(draft.id, [901, 902], spoiler=True)
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        self.assertEqual(self.storage.get_draft(draft.id).published_message_ids, (900,))
        row = self.storage._connection.execute(
            "SELECT channel_message_ids, has_spoiler FROM republications WHERE draft_id = ?",
            (draft.id,),
        ).fetchone()
        self.assertEqual(tuple(row), ("[901, 902]", 1))

    def test_failed_publish_returns_to_pending(self) -> None:
        draft = self.storage.create_draft(42, self.post, "clean")
        self.assertTrue(self.storage.claim_publish(draft.id))
        self.storage.publish_failed(draft.id)
        self.assertEqual(self.storage.get_draft(draft.id).state, "pending")

    def test_failed_preview_draft_can_be_removed(self) -> None:
        draft = self.storage.create_draft(42, self.post, "clean")
        self.storage.delete_pending_draft(draft.id)
        with self.assertRaises(KeyError):
            self.storage.get_draft(draft.id)

    def test_legacy_tweet_video_drafts_migrate_to_animation(self) -> None:
        legacy_post = Post(
            self.post.status_id,
            self.post.source_url,
            self.post.text,
            self.post.author_name,
            self.post.author_handle,
            (
                MediaAsset(
                    "video",
                    "https://video.twimg.com/tweet_video/example.mp4",
                    file_id="legacy-video-file-id",
                ),
            ),
        )
        draft = self.storage.create_draft(42, legacy_post, "clean")
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        migrated = self.storage.get_draft(draft.id)
        self.assertEqual(migrated.post.media[0].kind, "animation")
        self.assertIsNone(migrated.post.media[0].file_id)

    def test_media_referer_is_persisted(self) -> None:
        pixiv_post = Post(
            "pixiv:10000001",
            "https://www.pixiv.net/artworks/10000001",
            "Artwork Title",
            "Example Artist",
            "",
            (
                MediaAsset(
                    "photo",
                    "https://i.pximg.net/original.png",
                    referer="https://www.pixiv.net/",
                ),
            ),
        )
        draft = self.storage.create_draft(42, pixiv_post, "clean")
        self.assertEqual(
            self.storage.get_draft(draft.id).post.media[0].referer,
            "https://www.pixiv.net/",
        )

    def test_combined_draft_persists_sources_masks_and_cached_media(self) -> None:
        pixiv = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/original.jpg", referer="https://www.pixiv.net/"),),
        )
        draft = self.storage.create_draft(
            42, self.post, "text", other_posts=(pixiv,), media_spoilers=(True, False)
        )
        self.storage.set_combine_selection(42, [(draft, (True, False))])
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        stored = self.storage.get_draft(draft.id)
        self.assertEqual(stored.posts, (self.post, pixiv))
        self.assertEqual(stored.media_spoilers, (True, False))
        self.assertEqual(self.storage.get_combine_selection(42), [(stored, (True, False))])

        cached = self.storage.update_media(
            draft.id,
            (self.post.media[0], MediaAsset("photo", pixiv.media[0].url, file_id="cached-pixiv", referer=pixiv.media[0].referer)),
        )
        self.assertEqual(cached.posts[1].media[0].file_id, "cached-pixiv")
        self.assertEqual(cached.posts[1].media[0].referer, "https://www.pixiv.net/")
        self.assertTrue(self.storage.claim_publish(draft.id))
        self.storage.publish_succeeded(draft.id, [900, 901])
        self.assertEqual(self.storage.published_for_status(pixiv.status_id).id, draft.id)
        self.assertEqual(self.storage.published_for_draft(draft, exact=True).id, draft.id)
        self.assertFalse(self.storage.claim_publish(self.storage.create_draft(42, pixiv, "clean").id))

    def test_article_url_persists_and_migrates_legacy_drafts(self) -> None:
        article_post = Post(
            "777",
            "https://x.com/author/status/777",
            "Essay Title\n\nExtra note",
            "Author",
            "author",
            (),
            article_url="https://telegra.ph/Essay-Title-01-01",
        )
        draft = self.storage.create_draft(42, article_post, "clean")
        self.storage.set_setting("telegraph_token", "secret-token")
        self.storage.set_telegraph_page("art:v1", "https://telegra.ph/Essay-Title-01-01")
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        loaded = self.storage.get_draft(draft.id)
        self.assertEqual(loaded.post.article_url, "https://telegra.ph/Essay-Title-01-01")
        self.assertEqual(self.storage.get_setting("telegraph_token"), "secret-token")
        self.assertEqual(
            self.storage.get_telegraph_page("art:v1"), "https://telegra.ph/Essay-Title-01-01"
        )

        legacy_path = Path(self.temp.name) / "legacy-no-article.sqlite3"
        connection = sqlite3.connect(legacy_path)
        try:
            connection.execute(
                """
                CREATE TABLE drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    status_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    post_text TEXT NOT NULL,
                    author_name TEXT NOT NULL,
                    author_handle TEXT NOT NULL,
                    media_json TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK (mode IN ('clean', 'text')),
                    state TEXT NOT NULL DEFAULT 'pending',
                    published_message_ids TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    published_at TEXT
                )
                """
            )
            connection.execute(
                "INSERT INTO drafts (owner_id, status_id, source_url, post_text, author_name, "
                "author_handle, media_json, mode) VALUES (42, '1', 'https://x.com/a/status/1', "
                "'hi', 'A', 'a', '[]', 'clean')"
            )
            connection.commit()
        finally:
            connection.close()

        legacy = Storage(legacy_path)
        try:
            self.assertIsNone(legacy.get_draft(1).post.article_url)
            self.assertIsNone(legacy.get_draft(1).post.quote)
            self.assertIsNone(legacy.get_draft(1).post.poll)
        finally:
            legacy.close()

    def test_quote_and_poll_persist_cache_quoted_media_and_keep_dedup_top_level(self) -> None:
        quoted = QuotedPost(
            status_id="999000111",
            source_url="https://x.com/bob/status/999000111",
            text="Quoted body",
            author_name="Bob",
            author_handle="bob",
            media=(MediaAsset("photo", "https://pbs.twimg.com/quoted.jpg"),),
            poll=Poll(
                choices=(PollChoice("Opt 1", 5, 50.0), PollChoice("Opt 2", 5, 50.0)),
                total_votes=10,
                time_left="Final results",
            ),
        )
        poll = Poll(
            choices=(PollChoice("Yes", 2, 100.0),),
            total_votes=2,
            ends_at="2026-01-02T00:00:00Z",
            time_left="1 hour left",
        )
        quote_tweet = Post(
            "999000222",
            "https://x.com/alice/status/999000222",
            "Quoting Bob",
            "Alice",
            "alice",
            (MediaAsset("photo", "https://pbs.twimg.com/primary.jpg"),),
            quote=quoted,
            poll=poll,
        )

        draft = self.storage.create_draft(42, quote_tweet, "text", media_spoilers=(True, False))
        updated = self.storage.update_media(
            draft.id,
            (
                MediaAsset("photo", "https://pbs.twimg.com/primary.jpg", file_id="primary-fid"),
                MediaAsset("photo", "https://pbs.twimg.com/quoted.jpg", file_id="quoted-fid"),
            ),
        )
        self.assertEqual(updated.post.media[0].file_id, "primary-fid")
        self.assertEqual(updated.post.quote.media[0].file_id, "quoted-fid")

        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")
        reloaded = self.storage.get_draft(draft.id)
        self.assertEqual(reloaded.post.media[0].file_id, "primary-fid")
        self.assertEqual(reloaded.post.quote.media[0].file_id, "quoted-fid")
        self.assertEqual(reloaded.post.quote.poll, quoted.poll)
        self.assertEqual(reloaded.post.poll, poll)
        self.assertEqual(reloaded.media_spoilers, (True, False))

        # Publish the quote tweet; the original quoted status_id must remain publishable.
        self.assertTrue(self.storage.claim_publish(draft.id))
        self.storage.publish_succeeded(draft.id, [900, 901])
        self.assertIsNotNone(self.storage.published_for_status("999000222"))
        self.assertIsNone(self.storage.published_for_status("999000111"))

        standalone_quoted = Post(
            "999000111",
            "https://x.com/bob/status/999000111",
            "Quoted body",
            "Bob",
            "bob",
            quoted.media,
        )
        quoted_draft = self.storage.create_draft(42, standalone_quoted, "clean")
        self.assertTrue(self.storage.claim_publish(quoted_draft.id))


if __name__ == "__main__":
    unittest.main()
