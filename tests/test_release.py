from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zipfile import ZIP_DEFLATED, ZipFile

from tests.support import load_module


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "package_release.py"


def load_release_module():
    return load_module("merge_reviewer_package_release", SCRIPT)


class ReleasePackageTests(unittest.TestCase):
    def test_crlf_text_payload_is_canonical_and_binary_is_exact(self):
        release = load_release_module()
        (self.skill / "SKILL.md").write_bytes(b"---\r\nname: merge-reviewer\r\n---\r\n")
        (self.skill / "fixture.bin").write_bytes(b"\x00\r\n\xff")
        archive = release.build_release(tag="v0.1.0", version_file=self.skill / "VERSION", skill_dir=self.skill, output_dir=self.output)
        with ZipFile(archive) as packaged:
            self.assertEqual(b"---\nname: merge-reviewer\n---\n", packaged.read("merge-reviewer/SKILL.md"))
            self.assertEqual(b"\x00\r\n\xff", packaged.read("merge-reviewer/fixture.bin"))

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="merge-reviewer-release-test-")
        self.root = Path(self.temp.name)
        self.skill = self.root / "skill"
        self.output = self.root / "dist"
        (self.skill / "agents").mkdir(parents=True)
        (self.skill / "references").mkdir()
        (self.skill / "scripts").mkdir()
        (self.skill / "SKILL.md").write_text("---\nname: merge-reviewer\n---\n", encoding="utf-8")
        (self.skill / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        (self.skill / "agents" / "openai.yaml").write_text("interface:\n", encoding="utf-8")
        (self.skill / "references" / "review-rules.md").write_text("# Rules\n", encoding="utf-8")
        (self.skill / "scripts" / "git_review_context.py").write_text("print('ok')\n", encoding="utf-8")
        (self.skill / "scripts" / "review_report.py").write_text("print('report')\n", encoding="utf-8")
        (self.skill / "scripts" / "__pycache__").mkdir()
        (self.skill / "scripts" / "__pycache__" / "stale.cpython-314.pyc").write_bytes(b"cache")
        (self.root / "tests" / "test_should_not_ship.py").parent.mkdir()
        (self.root / "tests" / "test_should_not_ship.py").write_text("not packaged\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_matching_tag_creates_installable_skill_zip(self) -> None:
        release = load_release_module()

        archive_path = release.build_release(
            tag="v0.1.0",
            version_file=self.skill / "VERSION",
            skill_dir=self.skill,
            output_dir=self.output,
        )

        self.assertEqual(archive_path, self.output / "merge-reviewer-0.1.0.zip")
        self.assertTrue(archive_path.exists())
        with ZipFile(archive_path) as archive:
            names = set(archive.namelist())
        self.assertIn("merge-reviewer/SKILL.md", names)
        self.assertIn("merge-reviewer/VERSION", names)
        self.assertIn("merge-reviewer/agents/openai.yaml", names)
        self.assertIn("merge-reviewer/references/review-rules.md", names)
        self.assertIn("merge-reviewer/scripts/git_review_context.py", names)
        self.assertIn("merge-reviewer/scripts/review_report.py", names)
        self.assertNotIn("merge-reviewer/scripts/__pycache__/stale.cpython-314.pyc", names)
        self.assertNotIn("tests/test_should_not_ship.py", names)

    def test_mismatched_tag_stops_before_creating_archive(self) -> None:
        release = load_release_module()

        with self.assertRaisesRegex(release.ReleasePackageError, "does not match"):
            release.build_release(
                tag="v0.1.1",
                version_file=self.skill / "VERSION",
                skill_dir=self.skill,
                output_dir=self.output,
            )

        self.assertFalse(self.output.exists())

    def test_requested_version_must_match_the_packaged_version(self) -> None:
        release = load_release_module()
        requested_version = self.root / "VERSION"
        requested_version.write_text("0.2.0\n", encoding="utf-8")

        with self.assertRaisesRegex(release.ReleasePackageError, "does not match"):
            release.build_release(tag="v0.2.0", version_file=requested_version,
                                  skill_dir=self.skill, output_dir=self.output)
        self.assertFalse(self.output.exists())

    def test_cli_defaults_to_the_selected_skills_version(self) -> None:
        release = load_release_module()
        code = release.main(["--tag", "v0.1.0", "--skill-dir", str(self.skill), "--output-dir", str(self.output)])
        self.assertEqual(0, code)
        with ZipFile(self.output / "merge-reviewer-0.1.0.zip") as archive:
            self.assertEqual(b"0.1.0\n", archive.read("merge-reviewer/VERSION"))

    def test_deflated_archive_preserves_fixed_metadata_and_repeatable_bytes(self) -> None:
        release = load_release_module()
        arguments = dict(tag="v0.1.0", version_file=self.skill / "VERSION",
                         skill_dir=self.skill, output_dir=self.output)
        first = release.build_release(**arguments).read_bytes()
        for path in self.skill.rglob("*"):
            if path.is_file():
                os.utime(path, (1700000000, 1700000000))
        archive_path = release.build_release(**arguments)
        self.assertEqual(archive_path.read_bytes(), first)
        with ZipFile(archive_path) as archive:
            for info in archive.infolist():
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(info.create_system, 3)
                self.assertEqual(info.external_attr >> 16, 0o100644)
                self.assertEqual(info.compress_type, ZIP_DEFLATED)

    def test_failed_packaging_keeps_the_previous_archive(self) -> None:
        release = load_release_module()
        arguments = dict(tag="v0.1.0", skill_dir=self.skill, output_dir=self.output)
        archive = release.build_release(**arguments)
        original = archive.read_bytes()
        canonical_bytes = release.canonical_bytes

        def read_input(path):
            if path == self.skill / "SKILL.md":
                raise OSError("cannot read skill input")
            return canonical_bytes(path)

        with mock.patch.object(release, "canonical_bytes", side_effect=read_input):
            with self.assertRaisesRegex(OSError, "cannot read skill input"):
                release.build_release(**arguments)
        self.assertEqual(original, archive.read_bytes())
        self.assertEqual([archive], list(self.output.iterdir()))

    def test_invalid_version_stops_before_creating_archive(self) -> None:
        release = load_release_module()
        (self.skill / "VERSION").write_text("0.1\n", encoding="utf-8")

        with self.assertRaisesRegex(release.ReleasePackageError, "valid SemVer"):
            release.build_release(
                tag="v0.1",
                version_file=self.skill / "VERSION",
                skill_dir=self.skill,
                output_dir=self.output,
            )

        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
