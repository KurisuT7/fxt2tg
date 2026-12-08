# Contributing

Keep changes focused. Open an issue before starting a new upstream provider, database backend, or
deployment architecture.

## Development setup

```bash
python3 -m venv .venv
. .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
pre-commit install
pre-commit run --all-files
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
