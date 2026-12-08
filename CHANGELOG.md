# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Pixiv ugoira (animated artwork) support across DM previews, `/text`, `/spoiler`, `/combine`,
  `/publish`, Guest Mode, Inline Mode, and background HTTP ingest via local `ffmpeg` H.264 MP4
  conversion with safe ZIP extraction, bounded concurrency, and SQLite `file_id` caching.

## [0.1.0] - 2026-12-02

### Added

- Private-chat X and Pixiv media previews (`clean` and `/text` modes), media spoiler masks
  (`/spoiler`), single-item selection (`/pick`), and multi-post draft combination (`/combine`).
- Explicit owner-only channel publishing (`/publish`, `/publish_spoiler`) with SQLite-backed
  cross-restart deduplication and intentional `/republish` support.
- Telegram Guest Mode (`@bot [s] [t] <link>`) and Inline Mode (`@bot [s] [t] <link>`) support for
  allowlisted users, including domainless shorthand references (`<user>/status/<id>`, `x/<id>`,
  `pixiv/<id>`) that suppress input-box link previews.
- Bot API 10.3 rich-message `slideshow` and `collage` rendering for galleries exceeding two album
  rows or mixing animations, plus expandable blockquotes for long post text.
- X Article conversion to cached Telegraph pages with automatic pagination for Instant View cards.
- Optional loopback HTTP ingest endpoint (`INGEST_LISTEN` + `INGEST_TOKEN`) and companion Cherri
  iOS Shortcuts (`shortcuts/`).
- Optional same-host `--local` Telegram Bot API support (`BOT_API_BASE_URL`) for streamed video
  uploads up to 2000 MB.

[Unreleased]: https://github.com/KurisuT7/fxt2tg/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/KurisuT7/fxt2tg/releases/tag/v0.1.0
