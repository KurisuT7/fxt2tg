# Project working agreements

## Architecture and boundaries

- `src/fxt2tg/` contains the package and `fxt2tg` entry point:
  - `config.py`: validates environment variables (`BOT_TOKEN`, `OWNER_ID`, `CHANNEL_USERNAME`,
    `DATA_DIR`, `FX_API_BASE`, `BOT_API_BASE_URL`, `INGEST_LISTEN`, `INGEST_TOKEN`). Credentials
    come exclusively from environment variables and are redacted from logs.
  - `extractor.py`: parses X and Pixiv URLs plus domainless shorthand references
    (`<user>/status/<id>`, `i/web/status/<id>`, `x/<id>`, `pixiv/<id>`) and extracts media.
  - `telegraph.py`: converts X Articles into cached, paginated Telegraph pages.
  - `render.py`: formats captions, expandable blockquotes, source links, and Bot API 10.3 rich
    message blocks (`slideshow` and `collage`).
  - `sender.py`: uploads single media, native two-row albums, rich messages, and streamed large
    videos against a local Bot API server.
  - `storage.py`: manages `DATA_DIR/fxt2tg.sqlite3` (allowlist, drafts, combine state, message
    mappings, permanent `/publish` deduplication, and Telegraph caches).
  - `app.py`: wires private-chat commands, Guest Mode, Inline Mode, and the loopback-only HTTP
    ingest listener.
- Preserve the access and deduplication contract:
  - Allowlisted users may only generate private previews, add spoilers (`/spoiler`), attach post
    text (`/text`), combine their own drafts (`/combine`), and trigger Guest/Inline replies.
  - `/pick`, `/publish`, `/publish_spoiler`, `/republish`, `/allow`, `/revoke`, and `/allowlist`
    are restricted to `OWNER_ID`.
  - `/publish` deduplicates permanently by source ID across restarts; only `/republish` may repost
    an already published source.
  - `BOT_API_BASE_URL` and `INGEST_LISTEN` must remain restricted to `127.0.0.1` loopback so
    unencrypted tokens are never bound to or sent over non-local interfaces by default.
- Never commit real tokens, Telegram `api_id` / `api_hash`, real user or channel IDs, browsing
  history URLs, host-specific paths, or SQLite databases. Tests use synthetic fixtures only.

## Validation

- Lint: `ruff check src tests`
- Unit tests: `PYTHONPATH=src python -m unittest discover -s tests`
- Packaging (when `pyproject.toml`, entry points, or included files change):
  `python -m build && python -m twine check dist/*`
- Release verification (before tagging `vX.Y.Z`):
  - Check version parity across git tag, `pyproject.toml`, `src/fxt2tg/__init__.py`, and
    `CHANGELOG.md`: `python scripts/verify_release.py --tag vX.Y.Z`
  - Build distributions, verify metadata, smoke-test wheel installation (`fxt2tg --version`), and
    generate `dist/SHA256SUMS.txt`.
  - Pushing a `v*.*.*` tag runs `.github/workflows/release.yml` to validate parity, run tests and
    packaging checks, attach SLSA build provenance, and create a draft GitHub Release (where
    optional pre-signed `.shortcut` bundles may be attached before publishing).
- Keep `README.md`, `README.zh-CN.md`, `docs/`, and `shortcuts/` synchronized whenever user-facing
  behavior or configuration changes.
