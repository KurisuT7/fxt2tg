# Contributing

Keep changes focused. Open an issue before starting a new upstream provider, database backend, or
deployment architecture.

## Development setup

```bash
python3 -m venv .venv
. .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
ruff check src tests
python -m unittest discover -s tests
python -m build
python -m twine check dist/*
```

All tests must use synthetic post IDs, handles, URLs, and payloads. Never submit real bot tokens,
ingest tokens, Telegram `api_id` / `api_hash` values, real chat or user IDs, personal browsing
links, server hostnames, or SQLite database files.

Keep [README.md](README.md), [README.zh-CN.md](README.zh-CN.md), and paired guides under `docs/`
and `shortcuts/` behaviorally equivalent when changing commands, configuration variables, or
deployment steps.

## Commits and changelog

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):

```text
type(optional-scope): concise imperative summary
```

Record user-visible changes under `Unreleased` in [CHANGELOG.md](CHANGELOG.md). By contributing,
you agree that your contribution is licensed under the [MIT License](LICENSE).

## Releases

Python wheel and source distribution releases are automated by
[`.github/workflows/release.yml`](.github/workflows/release.yml) on `v*.*.*` tags:

1. Update the version to `X.Y.Z` in `pyproject.toml`, `src/fxt2tg/__init__.py`, and a dated
   `## [X.Y.Z] - YYYY-MM-DD` section in `CHANGELOG.md`.
2. Run local release verification before tagging:

   ```bash
   python scripts/verify_release.py --tag vX.Y.Z
   ruff check src tests
   python -m unittest discover -s tests
   rm -rf dist && python -m build && python -m twine check dist/*
   (cd dist && sha256sum -- * > ../SHA256SUMS.txt) && mv SHA256SUMS.txt dist/SHA256SUMS.txt
   (cd dist && sha256sum -c SHA256SUMS.txt)
   ```

3. Push the annotated or lightweight tag `vX.Y.Z` (or trigger the **Release** workflow via
   `workflow_dispatch` for a dry-run validation).
4. Review the generated draft GitHub Release containing the `.whl`, `.tar.gz`, `SHA256SUMS.txt`,
   and SLSA build provenance attestations. If companion shortcuts changed, compile and attach the
   pre-signed `.shortcut` bundles manually following [shortcuts/README.md](shortcuts/README.md),
   then publish the release.

