from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_release.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _load_verify_release():
    spec = importlib.util.spec_from_file_location("verify_release", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify_release = _load_verify_release()


class ReleaseVerificationTest(unittest.TestCase):
    def _create_repo_fixture(
        self,
        root: Path,
        *,
        pyproject_version: str = "1.2.3",
        init_version: str = "1.2.3",
        changelog_text: str | None = None,
    ) -> None:
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "fxt2tg"\nversion = "{pyproject_version}"\n',
            encoding="utf-8",
        )
        init_file = root / "src" / "fxt2tg" / "__init__.py"
        init_file.parent.mkdir(parents=True, exist_ok=True)
        init_file.write_text(
            f'"""FxT2TG package."""\n\n__version__ = "{init_version}"\n',
            encoding="utf-8",
        )
        if changelog_text is None:
            changelog_text = (
                "# Changelog\n\n"
                "## [Unreleased]\n\n"
                "## [1.2.3] - 2026-12-08\n\n"
                "### Added\n\n"
                "- Automated wheel releases.\n\n"
                "## [1.2.2] - 2026-12-01\n\n"
                "### Fixed\n\n"
                "- Earlier bug fix.\n\n"
                "[Unreleased]: https://example.com/compare/v1.2.3...HEAD\n"
                "[1.2.3]: https://example.com/releases/tag/v1.2.3\n"
            )
        (root / "CHANGELOG.md").write_text(changelog_text, encoding="utf-8")

    def test_valid_release_passes_and_extracts_only_target_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(root)
            notes_path = root / "out" / "release-notes.md"

            exit_code = verify_release.main(
                ["--root", str(root), "--tag", "v1.2.3", "--write-notes", str(notes_path)]
            )

            self.assertEqual(exit_code, 0)
            notes = notes_path.read_text(encoding="utf-8")
            self.assertIn("### Added", notes)
            self.assertIn("- Automated wheel releases.", notes)
            self.assertNotIn("Earlier bug fix.", notes)
            self.assertNotIn("[Unreleased]:", notes)

    def test_rejects_tag_without_v_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(root)

            with self.assertRaisesRegex(
                verify_release.ReleaseCheckError, "must start with 'v'"
            ):
                verify_release.validate_release(tag="1.2.3", root_dir=root)

    def test_rejects_tag_mismatch_with_pyproject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(root, pyproject_version="1.2.3", init_version="1.2.3")

            with self.assertRaisesRegex(
                verify_release.ReleaseCheckError, "Version mismatch detected"
            ):
                verify_release.validate_release(tag="v1.2.4", root_dir=root)

    def test_rejects_init_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(root, pyproject_version="1.2.3", init_version="1.2.0")

            with self.assertRaisesRegex(
                verify_release.ReleaseCheckError, r"src/fxt2tg/__init__\.py"
            ):
                verify_release.validate_release(tag="v1.2.3", root_dir=root)

    def test_rejects_missing_changelog_heading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(
                root,
                changelog_text="# Changelog\n\n## [Unreleased]\n\n- Pending change.\n",
            )

            with self.assertRaisesRegex(
                verify_release.ReleaseCheckError, r"Missing release heading '## \[1\.2\.3\]'"
            ):
                verify_release.validate_release(tag="v1.2.3", root_dir=root)

    def test_rejects_empty_changelog_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_repo_fixture(
                root,
                changelog_text=(
                    "# Changelog\n\n"
                    "## [Unreleased]\n\n"
                    "## [1.2.3] - 2026-12-08\n\n"
                    "[1.2.3]: https://example.com/releases/tag/v1.2.3\n"
                ),
            )

            with self.assertRaisesRegex(
                verify_release.ReleaseCheckError, r"Release section '## \[1\.2\.3\]'.*empty"
            ):
                verify_release.validate_release(tag="v1.2.3", root_dir=root)

    def test_repository_current_metadata_is_in_parity(self) -> None:
        version, notes = verify_release.validate_release(root_dir=REPO_ROOT)
        self.assertTrue(version)
        self.assertIn("### Added", notes)


class ReleaseWorkflowSecurityTest(unittest.TestCase):
    def test_actions_are_pinned_to_40_char_shas(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        uses_matches = re.findall(r"^\s*uses:\s*([^\s#]+)", content, flags=re.MULTILINE)
        self.assertGreaterEqual(len(uses_matches), 5)
        sha_pattern = re.compile(r"^[^@]+@[0-9a-f]{40}$")
        for action_ref in uses_matches:
            self.assertRegex(
                action_ref,
                sha_pattern,
                f"Action '{action_ref}' must be pinned to a full 40-character commit SHA",
            )

    def test_permissions_are_least_privilege(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        # Top-level permissions block before jobs:
        top_section, jobs_section = content.split("\njobs:\n", maxsplit=1)
        self.assertIn("permissions:\n  contents: read", top_section)
        self.assertNotIn(": write", top_section)

        # Only publish-release may request write permissions.
        validate_section, publish_section = jobs_section.split(
            "\n  publish-release:\n", maxsplit=1
        )
        self.assertNotIn("permissions:", validate_section)
        self.assertNotIn(": write", validate_section)
        self.assertIn("contents: write", publish_section)
        self.assertIn("id-token: write", publish_section)
        self.assertIn("attestations: write", publish_section)

    def test_artifact_name_and_provenance_present(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("python-release-dist-${{ github.run_id }}", content)
        self.assertIn("actions/attest-build-provenance@", content)
        self.assertIn("SHA256SUMS.txt", content)
        self.assertIn("--draft", content)

    def test_event_context_is_not_interpolated_directly_in_run_blocks(self) -> None:
        content = WORKFLOW_PATH.read_text(encoding="utf-8")
        # Ensure github.ref_name / inputs.tag are never interpolated inline inside shell run blocks.
        in_run_block = False
        run_indent = 0
        for line in content.splitlines():
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if stripped.startswith("run:"):
                in_run_block = stripped == "run: |" or stripped == "run: >"
                run_indent = indent
                if not in_run_block:
                    self.assertNotIn("${{", stripped)
                continue
            if in_run_block:
                if stripped and indent <= run_indent:
                    in_run_block = False
                else:
                    self.assertNotIn(
                        "${{",
                        line,
                        f"Avoid direct expression interpolation in run script: {line}",
                    )


if __name__ == "__main__":
    unittest.main()
