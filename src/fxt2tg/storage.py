from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from .models import Draft, DraftMode, MediaAsset, Post

COMBINE_SELECTION_TTL_SECONDS = 24 * 60 * 60
_DIR_MODE = 0o700
_FILE_MODE = 0o600
SCHEMA_VERSION = 2


def _is_file_backed_db(path: Path | str) -> bool:
    return str(path) not in {"", ":memory:"}


def _should_restrict_directory(directory: Path) -> bool:
    try:
        resolved = directory.resolve()
        dir_stat = os.stat(resolved)
    except OSError:
        return False
    if resolved == resolved.parent:
        return False
    if dir_stat.st_mode & stat.S_ISVTX:
        return False
    if hasattr(os, "geteuid") and dir_stat.st_uid != os.geteuid():
        return False
    for shared in (Path("/tmp"), Path("/var/tmp"), Path(tempfile.gettempdir())):
        try:
            if resolved == shared.resolve():
                return False
        except OSError:
            continue
    return True


def _restrict_directory_permissions(directory: Path) -> None:
    if os.name != "posix" or not _should_restrict_directory(directory):
        return
    try:
        os.chmod(directory, _DIR_MODE)
    except PermissionError:
        pass


def _ensure_private_db_file(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR, _FILE_MODE)
    try:
        pass
    finally:
        os.close(fd)
    try:
        os.chmod(path, _FILE_MODE)
    except PermissionError:
        pass


def _restrict_db_files(path: Path) -> None:
    if os.name != "posix":
        return
    for target in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if not target.exists():
            continue
        try:
            os.chmod(target, _FILE_MODE)
        except (FileNotFoundError, PermissionError):
            pass


class Storage:
    def __init__(self, path: Path | str) -> None:
        is_file_db = _is_file_backed_db(path)
        db_path = Path(path) if is_file_db else None
        if db_path is not None:
            db_path.parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
            _restrict_directory_permissions(db_path.parent)
            _ensure_private_db_file(db_path)
        self._connection = sqlite3.connect(path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        if db_path is not None:
            _restrict_db_files(db_path)

    def close(self) -> None:
        self._connection.close()

    def _migrate(self) -> None:
        user_version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
        if user_version < 1:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS drafts (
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
                    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'publishing', 'published')),
                    published_message_ids TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    published_at TEXT
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegraph_pages (
                    cache_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS draft_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
                    has_spoiler INTEGER NOT NULL DEFAULT 0 CHECK (has_spoiler IN (0, 1)),
                    PRIMARY KEY (chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS allowed_users (
                    user_id INTEGER PRIMARY KEY,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS republications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    draft_id INTEGER NOT NULL REFERENCES drafts(id),
                    channel_message_ids TEXT NOT NULL,
                    has_spoiler INTEGER NOT NULL CHECK (has_spoiler IN (0, 1)),
                    published_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS draft_sources (
                    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
                    status_id TEXT NOT NULL,
                    PRIMARY KEY (draft_id, status_id)
                );
                CREATE INDEX IF NOT EXISTS draft_sources_status ON draft_sources(status_id);
                CREATE TABLE IF NOT EXISTS combine_selections (
                    owner_id INTEGER PRIMARY KEY,
                    selections_json TEXT NOT NULL,
                    updated_at REAL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_published_status
                    ON drafts(status_id) WHERE state = 'published';
                CREATE INDEX IF NOT EXISTS drafts_publishing
                    ON drafts(state) WHERE state = 'publishing';
                """
            )
            draft_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(drafts)")
            }
            if "other_posts_json" not in draft_columns:
                self._connection.execute(
                    "ALTER TABLE drafts ADD COLUMN other_posts_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "media_spoilers_json" not in draft_columns:
                self._connection.execute(
                    "ALTER TABLE drafts ADD COLUMN media_spoilers_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "article_url" not in draft_columns:
                self._connection.execute("ALTER TABLE drafts ADD COLUMN article_url TEXT")
            self._connection.execute(
                "INSERT OR IGNORE INTO draft_sources (draft_id, status_id) "
                "SELECT id, status_id FROM drafts"
            )
            for row in self._connection.execute(
                "SELECT id, other_posts_json FROM drafts WHERE other_posts_json != '[]'"
            ).fetchall():
                self._connection.executemany(
                    "INSERT OR IGNORE INTO draft_sources (draft_id, status_id) VALUES (?, ?)",
                    [(row["id"], item["status_id"]) for item in json.loads(row["other_posts_json"])],
                )
            message_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(draft_messages)")
            }
            if "has_spoiler" not in message_columns:
                self._connection.execute(
                    "ALTER TABLE draft_messages ADD COLUMN has_spoiler INTEGER NOT NULL DEFAULT 0"
                )
            self._migrate_legacy_gifs()
        if user_version < 2:
            combine_columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(combine_selections)")
            }
            if "updated_at" not in combine_columns:
                self._connection.execute(
                    "ALTER TABLE combine_selections ADD COLUMN updated_at REAL"
                )
            self._connection.execute(
                "UPDATE combine_selections SET updated_at = ? WHERE updated_at IS NULL",
                (time.time(),),
            )
        if user_version < SCHEMA_VERSION:
            self._connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._connection.execute(
            "UPDATE drafts SET state = 'pending' WHERE state = 'publishing'"
        )
        self._connection.commit()

    def is_allowed(self, user_id: int) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)
        ).fetchone() is not None

    def allow_user(self, user_id: int) -> bool:
        cursor = self._connection.execute(
            "INSERT OR IGNORE INTO allowed_users (user_id) VALUES (?)", (user_id,)
        )
        self._connection.commit()
        return cursor.rowcount == 1

    def revoke_user(self, user_id: int) -> bool:
        cursor = self._connection.execute(
            "DELETE FROM allowed_users WHERE user_id = ?", (user_id,)
        )
        self._connection.commit()
        return cursor.rowcount == 1

    def allowed_users(self) -> list[int]:
        rows = self._connection.execute(
            "SELECT user_id FROM allowed_users ORDER BY user_id"
        ).fetchall()
        return [int(row["user_id"]) for row in rows]

    def _migrate_legacy_gifs(self) -> None:
        rows = self._connection.execute("SELECT id, media_json FROM drafts").fetchall()
        for row in rows:
            media = json.loads(row["media_json"])
            changed = False
            for item in media:
                if item.get("kind") == "video" and "/tweet_video/" in item.get("url", ""):
                    item["kind"] = "animation"
                    item["file_id"] = None
                    changed = True
            if changed:
                self._connection.execute(
                    "UPDATE drafts SET media_json = ? WHERE id = ?",
                    (json.dumps(media, ensure_ascii=False), row["id"]),
                )

    def get_setting(self, key: str) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )
        self._connection.commit()

    def get_telegraph_page(self, cache_key: str) -> str | None:
        row = self._connection.execute(
            "SELECT url FROM telegraph_pages WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return str(row["url"]) if row else None

    def set_telegraph_page(self, cache_key: str, url: str) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO telegraph_pages (cache_key, url) VALUES (?, ?)",
            (cache_key, url),
        )
        self._connection.commit()

    def create_draft(
        self,
        owner_id: int,
        post: Post,
        mode: DraftMode,
        *,
        other_posts: tuple[Post, ...] = (),
        media_spoilers: tuple[bool, ...] = (),
    ) -> Draft:
        posts = (post, *other_posts)
        if len({item.status_id for item in posts}) != len(posts):
            raise ValueError("A combined draft cannot contain the same source twice")
        if media_spoilers and len(media_spoilers) != sum(len(item.media) for item in posts):
            raise ValueError("Media spoiler count does not match the draft")
        cursor = self._connection.execute(
            """
            INSERT INTO drafts (
                owner_id, status_id, source_url, post_text, author_name,
                author_handle, media_json, article_url, other_posts_json, media_spoilers_json, mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                post.status_id,
                post.source_url,
                post.text,
                post.author_name,
                post.author_handle,
                json.dumps([item.to_dict() for item in post.media], ensure_ascii=False),
                post.article_url,
                json.dumps([item.to_dict() for item in other_posts], ensure_ascii=False),
                json.dumps(media_spoilers),
                mode,
            ),
        )
        draft_id = int(cursor.lastrowid)
        self._connection.executemany(
            "INSERT INTO draft_sources (draft_id, status_id) VALUES (?, ?)",
            [(draft_id, item.status_id) for item in posts],
        )
        self._connection.commit()
        return self.get_draft(draft_id)

    def update_media(self, draft_id: int, media: tuple[MediaAsset, ...]) -> Draft:
        draft = self.get_draft(draft_id)
        if len(media) != sum(len(post.media) for post in draft.posts):
            raise ValueError("Cached media count does not match the draft")
        offset = 0
        updated_posts = []
        for post in draft.posts:
            end = offset + len(post.media)
            updated_posts.append(replace(post, media=media[offset:end]))
            offset = end
        self._connection.execute(
            "UPDATE drafts SET media_json = ?, other_posts_json = ? WHERE id = ?",
            (
                json.dumps([item.to_dict() for item in updated_posts[0].media], ensure_ascii=False),
                json.dumps([item.to_dict() for item in updated_posts[1:]], ensure_ascii=False),
                draft_id,
            ),
        )
        self._connection.commit()
        return self.get_draft(draft_id)

    def map_messages(
        self, draft_id: int, chat_id: int, message_ids: list[int], *, spoiler: bool = False
    ) -> None:
        self._connection.executemany(
            """
            INSERT OR REPLACE INTO draft_messages (chat_id, message_id, draft_id, has_spoiler)
            VALUES (?, ?, ?, ?)
            """,
            [(chat_id, message_id, draft_id, int(spoiler)) for message_id in message_ids],
        )
        self._connection.commit()

    def message_has_spoiler(self, chat_id: int, message_id: int) -> bool:
        row = self._connection.execute(
            "SELECT has_spoiler FROM draft_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return bool(row and row["has_spoiler"])

    def delete_pending_draft(self, draft_id: int) -> None:
        self._connection.execute(
            "DELETE FROM drafts WHERE id = ? AND state = 'pending'",
            (draft_id,),
        )
        self._connection.commit()

    def find_by_message(self, chat_id: int, message_id: int) -> Draft | None:
        row = self._connection.execute(
            "SELECT draft_id FROM draft_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return self.get_draft(int(row["draft_id"])) if row else None

    def load_combine_selection(
        self,
        owner_id: int,
        *,
        ttl_seconds: float | None = COMBINE_SELECTION_TTL_SECONDS,
        now: float | None = None,
    ) -> tuple[list[tuple[Draft, tuple[bool, ...]]], bool]:
        row = self._connection.execute(
            "SELECT selections_json, updated_at FROM combine_selections WHERE owner_id = ?",
            (owner_id,),
        ).fetchone()
        if row is None:
            return [], False
        updated_at = row["updated_at"]
        if ttl_seconds is not None and updated_at is not None:
            current = time.time() if now is None else now
            if current - float(updated_at) >= ttl_seconds:
                self.clear_combine_selection(owner_id)
                return [], True
        return [
            (self.get_draft(item["draft_id"]), tuple(item["media_spoilers"]))
            for item in json.loads(row["selections_json"])
        ], False

    def get_combine_selection(self, owner_id: int) -> list[tuple[Draft, tuple[bool, ...]]]:
        selections, _ = self.load_combine_selection(owner_id)
        return selections

    def set_combine_selection(
        self,
        owner_id: int,
        selections: list[tuple[Draft, tuple[bool, ...]]],
        *,
        now: float | None = None,
    ) -> None:
        if not selections:
            self.clear_combine_selection(owner_id)
            return
        timestamp = time.time() if now is None else now
        self._connection.execute(
            "INSERT OR REPLACE INTO combine_selections (owner_id, selections_json, updated_at) "
            "VALUES (?, ?, ?)",
            (
                owner_id,
                json.dumps(
                    [
                        {"draft_id": draft.id, "media_spoilers": spoilers}
                        for draft, spoilers in selections
                    ]
                ),
                timestamp,
            ),
        )
        self._connection.commit()

    def clear_combine_selection(self, owner_id: int) -> None:
        self._connection.execute(
            "DELETE FROM combine_selections WHERE owner_id = ?", (owner_id,)
        )
        self._connection.commit()

    def get_draft(self, draft_id: int) -> Draft:
        row = self._connection.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            raise KeyError(draft_id)
        media = tuple(MediaAsset.from_dict(item) for item in json.loads(row["media_json"]))
        post = Post(
            status_id=row["status_id"],
            source_url=row["source_url"],
            text=row["post_text"],
            author_name=row["author_name"],
            author_handle=row["author_handle"],
            media=media,
            article_url=row["article_url"],
        )
        return Draft(
            id=int(row["id"]),
            owner_id=int(row["owner_id"]),
            post=post,
            mode=row["mode"],
            state=row["state"],
            published_message_ids=tuple(json.loads(row["published_message_ids"])),
            other_posts=tuple(Post.from_dict(item) for item in json.loads(row["other_posts_json"])),
            media_spoilers=tuple(json.loads(row["media_spoilers_json"])),
        )

    def published_for_status(self, status_id: str) -> Draft | None:
        row = self._connection.execute(
            "SELECT drafts.id FROM drafts JOIN draft_sources ON drafts.id = draft_sources.draft_id "
            "WHERE draft_sources.status_id = ? AND drafts.state = 'published' LIMIT 1",
            (status_id,),
        ).fetchone()
        return self.get_draft(int(row["id"])) if row else None

    def published_for_draft(self, draft: Draft, *, exact: bool = False) -> Draft | None:
        statuses = tuple(post.status_id for post in draft.posts)
        rows = self._connection.execute(
            "SELECT DISTINCT drafts.id FROM drafts "
            "JOIN draft_sources ON drafts.id = draft_sources.draft_id "
            "JOIN draft_sources AS selected ON selected.status_id = draft_sources.status_id "
            "WHERE selected.draft_id = ? AND drafts.state = 'published'",
            (draft.id,),
        )
        for row in rows:
            published = self.get_draft(int(row["id"]))
            if not exact or tuple(post.status_id for post in published.posts) == statuses:
                return published
        return None

    def claim_publish(self, draft_id: int) -> bool:
        conflict = self._connection.execute(
            "SELECT 1 FROM drafts JOIN draft_sources ON drafts.id = draft_sources.draft_id "
            "JOIN draft_sources AS selected ON selected.status_id = draft_sources.status_id "
            "WHERE selected.draft_id = ? AND drafts.id != ? "
            "AND drafts.state IN ('publishing', 'published') LIMIT 1",
            (draft_id, draft_id),
        ).fetchone()
        if conflict:
            return False
        cursor = self._connection.execute(
            "UPDATE drafts SET state = 'publishing' WHERE id = ? AND state = 'pending'",
            (draft_id,),
        )
        self._connection.commit()
        return cursor.rowcount == 1

    def publish_failed(self, draft_id: int) -> None:
        self._connection.execute(
            "UPDATE drafts SET state = 'pending' WHERE id = ? AND state = 'publishing'",
            (draft_id,),
        )
        self._connection.commit()

    def publish_succeeded(self, draft_id: int, message_ids: list[int]) -> None:
        self._connection.execute(
            """
            UPDATE drafts
            SET state = 'published', published_message_ids = ?, published_at = CURRENT_TIMESTAMP
            WHERE id = ? AND state = 'publishing'
            """,
            (json.dumps(message_ids), draft_id),
        )
        self._connection.commit()

    def record_republication(
        self, draft_id: int, message_ids: list[int], *, spoiler: bool
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO republications (draft_id, channel_message_ids, has_spoiler)
            VALUES (?, ?, ?)
            """,
            (draft_id, json.dumps(message_ids), int(spoiler)),
        )
        self._connection.commit()
