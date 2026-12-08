#!/usr/bin/env python3
"""Validate release version parity and extract CHANGELOG release notes."""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
import tomllib
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")


class ReleaseCheckError(ValueError):
    """Raised when release metadata fails parity or completeness checks."""


def read_pyproject_version(pyproject_path: Path) -> str:
    """Return ``project.version`` from ``pyproject.toml``."""
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReleaseCheckError(f"Unable to read {pyproject_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseCheckError(f"Invalid TOML in {pyproject_path}: {exc}") from exc

    project = data.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("version"), str):
        raise ReleaseCheckError(f"Missing string [project].version in {pyproject_path}")
    version = project["version"].strip()
    if not version:
        raise ReleaseCheckError(f"Empty [project].version in {pyproject_path}")
    return version


def read_init_version(init_path: Path) -> str:
    """Return the string literal assigned to ``__version__`` in ``__init__.py``."""
    try:
        source = init_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseCheckError(f"Unable to read {init_path}: {exc}") from exc

    try:
        tree = ast.parse(source, filename=str(init_path))
    except SyntaxError as exc:
        raise ReleaseCheckError(f"Invalid Python syntax in {init_path}: {exc}") from exc

    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(
                        node.value.value, str
                    ):
                        return node.value.value.strip()
                    raise ReleaseCheckError(
                        f"__version__ in {init_path} must be a string literal"
                    )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__version__"
        ):
            if isinstance(node.value, ast.Constant) and isinstance(
                node.value.value, str
            ):
                return node.value.value.strip()
            raise ReleaseCheckError(
                f"__version__ in {init_path} must be a string literal"
            )

    raise ReleaseCheckError(f"Missing __version__ assignment in {init_path}")


def extract_changelog_notes(changelog_path: Path, version: str) -> str:
    """Extract the Markdown release notes body for ``version`` from ``CHANGELOG.md``."""
    try:
        text = changelog_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseCheckError(f"Unable to read {changelog_path}: {exc}") from exc

    heading_re = re.compile(
        rf"^## \[{re.escape(version)}\](?:\s+-\s+\S.*)?\s*$"
    )
    lines = text.splitlines()

    start_index: int | None = None
    for idx, line in enumerate(lines):
        if heading_re.match(line):
            start_index = idx + 1
            break

    if start_index is None:
        raise ReleaseCheckError(
            f"Missing release heading '## [{version}]' in {changelog_path}"
        )

    body_lines: list[str] = []
    for line in lines[start_index:]:
        if line.startswith("## ") or LINK_REF_RE.match(line):
            break
        body_lines.append(line)

    notes = "\n".join(body_lines).strip()
    if not notes:
        raise ReleaseCheckError(
            f"Release section '## [{version}]' in {changelog_path} is empty"
        )
    return notes + "\n"


def validate_release(
    *,
    tag: str | None = None,
    root_dir: Path = ROOT_DIR,
) -> tuple[str, str]:
    """Validate version parity across tag, pyproject.toml, __init__.py, and CHANGELOG.md.

    Returns ``(version, release_notes)`` when all checks pass.
    """
    pyproject_path = root_dir / "pyproject.toml"
    init_path = root_dir / "src" / "fxt2tg" / "__init__.py"
    changelog_path = root_dir / "CHANGELOG.md"

    pyproject_version = read_pyproject_version(pyproject_path)
    init_version = read_init_version(init_path)

    effective_tag = tag if tag is not None else f"v{pyproject_version}"
    if not effective_tag.startswith("v"):
        raise ReleaseCheckError(
            f"Release tag '{effective_tag}' must start with 'v' (expected 'v{pyproject_version}')"
        )
    tag_version = effective_tag[1:]
    if not SEMVER_RE.match(tag_version):
        raise ReleaseCheckError(
            f"Release tag '{effective_tag}' is not a valid SemVer tag (expected 'vX.Y.Z')"
        )

    mismatches: list[str] = []
    if tag_version != pyproject_version:
        mismatches.append(
            f"git tag '{effective_tag}' ({tag_version}) != pyproject.toml ({pyproject_version})"
        )
    if init_version != pyproject_version:
        mismatches.append(
            f"src/fxt2tg/__init__.py ({init_version}) != pyproject.toml ({pyproject_version})"
        )
    if tag_version != init_version and pyproject_version == init_version:
        # Already captured by tag vs pyproject, avoid duplicate wording.
        pass
    elif tag_version != init_version and pyproject_version == tag_version:
        # Already captured by init vs pyproject.
        pass
    elif tag_version != init_version:
        mismatches.append(
            f"git tag '{effective_tag}' ({tag_version}) != src/fxt2tg/__init__.py ({init_version})"
        )

    if mismatches:
        raise ReleaseCheckError("Version mismatch detected: " + "; ".join(mismatches))

    notes = extract_changelog_notes(changelog_path, tag_version)
    return tag_version, notes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify exact version parity across git tag, pyproject.toml, "
            "src/fxt2tg/__init__.py, and CHANGELOG.md."
        )
    )
    parser.add_argument(
        "--tag",
        default=None,
        help=(
            "Release tag to validate (e.g. v0.1.0). Defaults to RELEASE_TAG env var "
            "or v<pyproject.toml version> when omitted."
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT_DIR,
        help="Repository root directory (defaults to the repo containing this script).",
    )
    parser.add_argument(
        "--write-notes",
        type=Path,
        default=None,
        help="Optional output path to write extracted CHANGELOG.md release notes.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    tag = args.tag if args.tag is not None else os.environ.get("RELEASE_TAG") or None
    try:
        version, notes = validate_release(tag=tag, root_dir=args.root)
    except ReleaseCheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.write_notes is not None:
        args.write_notes.parent.mkdir(parents=True, exist_ok=True)
        args.write_notes.write_text(notes, encoding="utf-8")

    print(
        f"Verified release v{version}: tag, pyproject.toml, "
        f"src/fxt2tg/__init__.py, and CHANGELOG.md match."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
