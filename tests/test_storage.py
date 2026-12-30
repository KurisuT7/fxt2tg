import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fxt2tg.models import MediaAsset, Post
from fxt2tg.storage import SCHEMA_VERSION, Storage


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
        self.storage._connection.execute("PRAGMA user_version = 0")
        self.storage._connection.commit()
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
        finally:
            legacy.close()

    @unittest.skipUnless(os.name == "posix", "POSIX permissions test")
    def test_storage_enforces_owner_only_permissions_under_default_umask(self) -> None:
        previous_umask = os.umask(0o022)
        try:
            data_dir = Path(self.temp.name) / "private-data"
            db_path = data_dir / "fxt2tg.sqlite3"
            storage = Storage(db_path)
            try:
                storage.set_setting("telegraph_token", "secret-token")
                self.assertEqual(stat.S_IMODE(os.stat(data_dir).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)
                for target in (data_dir, db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                    if target.exists():
                        mode = stat.S_IMODE(os.stat(target).st_mode)
                        self.assertEqual(mode & 0o077, 0)
                        expected = 0o700 if target == data_dir else 0o600
                        self.assertEqual(mode, expected)
            finally:
                storage.close()
        finally:
            os.umask(previous_umask)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions test")
    def test_storage_tightens_existing_permissive_directory_and_files(self) -> None:
        previous_umask = os.umask(0o022)
        try:
            data_dir = Path(self.temp.name) / "existing-data"
            data_dir.mkdir(mode=0o755)
            os.chmod(data_dir, 0o755)
            db_path = data_dir / "fxt2tg.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
                conn.commit()
            finally:
                conn.close()
            os.chmod(db_path, 0o644)
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            wal_path.touch()
            shm_path.touch()
            os.chmod(wal_path, 0o644)
            os.chmod(shm_path, 0o644)

            storage = Storage(db_path)
            try:
                storage.set_setting("telegraph_token", "secret-token")
                self.assertEqual(stat.S_IMODE(os.stat(data_dir).st_mode), 0o700)
                for target in (db_path, wal_path, shm_path):
                    if target.exists():
                        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            finally:
                storage.close()
        finally:
            os.umask(previous_umask)

    def test_memory_database_skips_filesystem_operations(self) -> None:
        storage = Storage(Path(":memory:"))
        try:
            storage.set_setting("k", "v")
            self.assertEqual(storage.get_setting("k"), "v")
            self.assertFalse(Path(":memory:").exists())
        finally:
            storage.close()

    @unittest.skipUnless(os.name == "posix", "POSIX permissions test")
    def test_shared_sticky_parent_directory_permissions_are_not_modified(self) -> None:
        sticky_dir = Path(self.temp.name) / "shared-sticky"
        sticky_dir.mkdir(mode=0o755)
        os.chmod(sticky_dir, 0o1755)
        db_path = sticky_dir / "fxt2tg.sqlite3"
        storage = Storage(db_path)
        try:
            self.assertEqual(stat.S_IMODE(os.stat(sticky_dir).st_mode), 0o1755)
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)
        finally:
            storage.close()

    def test_migration_sets_user_version_and_indexes_publishing_recovery(self) -> None:
        version = int(self.storage._connection.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(version, SCHEMA_VERSION)

        plan_rows = self.storage._connection.execute(
            "EXPLAIN QUERY PLAN UPDATE drafts SET state = 'pending' WHERE state = 'publishing'"
        ).fetchall()
        plan_details = " ".join(str(row["detail"]) for row in plan_rows)
        self.assertIn("drafts_publishing", plan_details)

    def test_versioned_reopen_skips_one_time_migrations_and_backfills(self) -> None:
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
        self.storage._connection.execute(
            "DELETE FROM draft_sources WHERE draft_id = ?", (draft.id,)
        )
        self.storage._connection.commit()
        self.storage.close()

        with mock.patch.object(Storage, "_migrate_legacy_gifs") as migrate_gifs:
            self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        migrate_gifs.assert_not_called()
        reopened = self.storage.get_draft(draft.id)
        self.assertEqual(reopened.post.media[0].kind, "video")
        self.assertEqual(reopened.post.media[0].file_id, "legacy-video-file-id")
        source_count = int(
            self.storage._connection.execute(
                "SELECT COUNT(*) FROM draft_sources WHERE draft_id = ?", (draft.id,)
            ).fetchone()[0]
        )
        self.assertEqual(source_count, 0)

    def test_crash_recovery_resets_publishing_drafts_on_versioned_reopen(self) -> None:
        draft = self.storage.create_draft(42, self.post, "clean")
        self.assertTrue(self.storage.claim_publish(draft.id))
        self.assertEqual(self.storage.get_draft(draft.id).state, "publishing")
        self.storage.close()

        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")
        version = int(self.storage._connection.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertEqual(self.storage.get_draft(draft.id).state, "pending")

    def test_author_url_persists_and_migrates_from_v1_database(self) -> None:
        pixiv = Post(
            "pixiv:10000001",
            "https://www.pixiv.net/artworks/10000001",
            "Title",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/1.png", referer="https://www.pixiv.net/"),),
            author_url="https://www.pixiv.net/users/54321",
        )
        draft = self.storage.create_draft(42, self.post, "text", other_posts=(pixiv,))
        self.storage.close()
        self.storage = Storage(Path(self.temp.name) / "db.sqlite3")

        reloaded = self.storage.get_draft(draft.id)
        self.assertIsNone(reloaded.post.author_url)
        self.assertEqual(reloaded.other_posts[0].author_url, "https://www.pixiv.net/users/54321")

        single_pixiv = self.storage.create_draft(42, pixiv, "text")
        self.assertEqual(
            self.storage.get_draft(single_pixiv.id).post.author_url,
            "https://www.pixiv.net/users/54321",
        )

        v1_path = Path(self.temp.name) / "v1.sqlite3"
        conn = sqlite3.connect(v1_path)
        try:
            conn.executescript(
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
                    article_url TEXT,
                    other_posts_json TEXT NOT NULL DEFAULT '[]',
                    media_spoilers_json TEXT NOT NULL DEFAULT '[]',
                    mode TEXT NOT NULL CHECK (mode IN ('clean', 'text')),
                    state TEXT NOT NULL DEFAULT 'pending',
                    published_message_ids TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    published_at TEXT
                );
                CREATE TABLE draft_sources (
                    draft_id INTEGER NOT NULL,
                    status_id TEXT NOT NULL,
                    PRIMARY KEY (draft_id, status_id)
                );
                INSERT INTO drafts (
                    owner_id, status_id, source_url, post_text, author_name,
                    author_handle, media_json, mode
                ) VALUES (
                    42, '1', 'https://x.com/a/status/1', 'hi', 'A', 'a', '[]', 'clean'
                );
                PRAGMA user_version = 1;
                """
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(Storage, "_migrate_legacy_gifs") as migrate_gifs:
            migrated = Storage(v1_path)
        try:
            migrate_gifs.assert_not_called()
            version = int(migrated._connection.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(version, SCHEMA_VERSION)
            self.assertIsNone(migrated.get_draft(1).post.author_url)
            new_draft = migrated.create_draft(42, pixiv, "text")
            self.assertEqual(new_draft.post.author_url, "https://www.pixiv.net/users/54321")
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
