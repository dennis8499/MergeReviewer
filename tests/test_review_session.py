from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import sys
import tempfile
import uuid
import unittest
from unittest import mock

from tests.support import load_module

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "merge-reviewer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
SESSION = load_module("merge_reviewer_session_tests", SCRIPTS / "review_session.py")


class ReviewSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="merge-reviewer-session-test-")
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_cleanup_removes_the_owned_session_and_is_idempotent(self) -> None:
        context = SESSION.create_session(self.root / "context")
        report_draft = context / "review-result-draft.json"
        report_draft.write_text("{}\n", encoding="utf-8")

        self.assertTrue(SESSION.cleanup_session(context))
        self.assertFalse(context.exists())
        self.assertFalse(SESSION.cleanup_session(context))

    @unittest.skipUnless(os.name == "nt", "Windows extended paths are platform-specific")
    def test_cleanup_removes_owned_pack_files_beyond_windows_max_path(self) -> None:
        context = SESSION.create_session(self.root / "long-context")
        extended = Path("\\\\?\\" + str(context))
        pack_dir = extended / ("a" * 80) / ("b" * 80) / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        pack = pack_dir / ("snapshot-" + "1" * 40 + ".pack")
        pack.write_bytes(b"fixture")
        self.assertGreater(len(str(pack)) - 4, 260)
        try:
            self.assertTrue(SESSION.cleanup_session(context))
            self.assertFalse(context.exists())
        finally:
            # Only the fresh, verified test fixture may be removed on failure.
            if context.exists():
                self.assertTrue(context.resolve().is_relative_to(self.root.resolve()))
                self.assertTrue((context / SESSION.OWNER_FILE).is_file())
                shutil.rmtree(extended)

    @unittest.skipUnless(os.name == "nt", "Windows extended paths are platform-specific")
    def test_owned_cache_cleanup_handles_long_paths_and_rejects_a_sibling(self) -> None:
        import review_coordinator

        cache = self.root / "cache"
        cache.mkdir()
        owned = cache / "owned"
        owned.mkdir()
        extended = Path("\\\\?\\" + str(owned.resolve()))
        deep = extended / ("a" * 80) / ("b" * 80) / "objects"
        deep.mkdir(parents=True)
        (deep / ("x" * 70)).write_bytes(b"fixture")
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        try:
            with self.assertRaisesRegex(ValueError, "outside the owned cache"):
                review_coordinator.remove_owned(outside, cache)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            review_coordinator.remove_owned(owned, cache)
            self.assertFalse(owned.exists())
        finally:
            if owned.exists():
                self.assertTrue(owned.resolve().is_relative_to(cache.resolve()))
                shutil.rmtree(extended)

    @unittest.skipUnless(os.name == "nt", "Windows extended paths are platform-specific")
    def test_temporary_tree_cleanup_handles_long_paths(self) -> None:
        import git_review_context

        temporary = self.root / "capture-temp"
        temporary.mkdir()
        extended = Path("\\\\?\\" + str(temporary.resolve()))
        deep = extended / ("a" * 80) / ("b" * 80)
        deep.mkdir(parents=True)
        (deep / ("x" * 70)).write_bytes(b"fixture")
        try:
            git_review_context.remove_tree(temporary)
            self.assertFalse(temporary.exists())
        finally:
            if temporary.exists():
                self.assertTrue(temporary.resolve().is_relative_to(self.root.resolve()))
                shutil.rmtree(extended)

    @unittest.skipUnless(os.name == "nt", "Windows extended paths are platform-specific")
    def test_pack_receipt_reads_and_detects_changes_to_long_pack_files(self) -> None:
        import hashlib
        import review_flow
        import review_workspace

        context = self.root / ("c" * 140)
        context.mkdir()
        extended = Path("\\\\?\\" + str(context.resolve()))
        pack_dir = extended / "snapshot.git" / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        name = "snapshot-" + ("1" * 40) + ".pack"
        pack = pack_dir / name
        pack.write_bytes(b"original")
        self.assertGreater(len(str(pack)) - 4, 260)
        manifest = {"repositories": [{"state": "captured", "snapshot": {}}]}
        try:
            with mock.patch.object(review_workspace, "evidence_repository", return_value=context / "snapshot.git"):
                receipt = review_flow._pack_receipt(context, manifest)
                self.assertEqual(receipt, [{"path": "snapshot.git/objects/pack/" + name,
                                            "size": 8, "sha256": hashlib.sha256(b"original").hexdigest()}])
                pack.write_bytes(b"changed")
                self.assertNotEqual(receipt, review_flow._pack_receipt(context, manifest))
                (pack_dir / "unexpected-directory").mkdir()
                with self.assertRaisesRegex(ValueError, "unexpected entry"):
                    review_flow._pack_receipt(context, manifest)
        finally:
            self.assertTrue(context.resolve().is_relative_to(self.root.resolve()))
            shutil.rmtree(extended)

    def test_unowned_and_existing_paths_are_preserved(self) -> None:
        context = self.root / "caller-owned"
        context.mkdir()
        original = context / "keep.txt"
        original.write_text("keep", encoding="utf-8")

        with self.assertRaises(SESSION.SessionError):
            SESSION.create_session(context)
        with self.assertRaises(SESSION.SessionError):
            SESSION.cleanup_session(context)
        self.assertEqual("keep", original.read_text(encoding="utf-8"))

    def test_paths_outside_the_system_temp_folder_are_rejected_without_writes(self) -> None:
        outside = Path(__file__).resolve().parents[1] / ".merge-reviewer-outside-test"
        self.assertFalse(outside.exists())
        with self.assertRaises(SESSION.SessionError):
            SESSION.create_session(outside)
        self.assertFalse(outside.exists())

    @unittest.skipUnless(os.name == "nt", "Windows short-path aliases are platform-specific")
    def test_short_path_alias_inside_the_system_temp_folder_is_accepted(self) -> None:
        # The user's Temp path may already be 8.3-compatible (e.g. denni),
        # while an owned long-name child still has a real short alias.
        root = self.root.resolve()
        buffer = ctypes.create_unicode_buffer(32768)
        get_short_path_name = ctypes.windll.kernel32.GetShortPathNameW
        get_short_path_name.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        )
        get_short_path_name.restype = ctypes.c_uint32
        length = get_short_path_name(str(root), ctypes.cast(buffer, ctypes.c_wchar_p), len(buffer))
        if not length or length >= len(buffer):
            self.skipTest("the system temporary directory has no short-path alias")
        alias = Path(buffer.value)
        if os.path.normcase(str(alias)) == os.path.normcase(str(root)):
            self.skipTest("the system temporary directory has no short-path alias")

        context = SESSION.create_session(alias / f"merge-reviewer-short-{uuid.uuid4().hex}")
        try:
            self.assertEqual(root, context.parent)
            self.assertEqual(context, SESSION.validate_session(context))
        finally:
            SESSION.cleanup_session(context)

    def test_linked_session_paths_are_rejected(self) -> None:
        context = SESSION.create_session(self.root / "context")
        link = self.root / "linked-context"
        try:
            link.symlink_to(context, target_is_directory=True)
        except OSError as exc:
            SESSION.cleanup_session(context)
            self.skipTest(f"symlink creation is unavailable in this environment: {exc}")

        with self.assertRaises(SESSION.SessionError):
            SESSION.cleanup_session(link)
        self.assertTrue((context / SESSION.OWNER_FILE).is_file())
        SESSION.cleanup_session(context)

    def test_manifest_cleanup_error_is_reported_with_the_residual_path(self) -> None:
        context = SESSION.create_session(self.root / "context")
        self.assertEqual(context.resolve(), SESSION.validate_session(context))

        marker = context / SESSION.OWNER_FILE
        marker.unlink()
        with self.assertRaisesRegex(SESSION.SessionError, "未刪除任何檔案"):
            SESSION.cleanup_session(context)
        self.assertTrue(context.exists())

    def test_partial_cleanup_preserves_owner_for_a_successful_retry(self) -> None:
        context = SESSION.create_session(self.root / "context")
        (context / "removed-first.txt").write_text("temporary", encoding="utf-8")
        blocked = context / "blocked-pack"
        blocked.mkdir()
        (blocked / "snapshot.idx").write_bytes(b"temporary pack")
        original = SESSION.shutil.rmtree
        def fail_pack(path, *args, **kwargs):
            if Path(path).name == blocked.name:
                raise PermissionError("synthetic pack ACL")
            return original(path, *args, **kwargs)
        with mock.patch.object(SESSION.shutil, "rmtree", side_effect=fail_pack):
            with self.assertRaisesRegex(SESSION.SessionError, "synthetic pack ACL"):
                SESSION.cleanup_session(context)
        self.assertEqual(context.resolve(), SESSION.validate_session(context))
        self.assertTrue((context / SESSION.OWNER_FILE).is_file())
        self.assertTrue(SESSION.cleanup_session(context))
        self.assertFalse(context.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
