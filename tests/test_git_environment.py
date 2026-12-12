"""The selected repository must not inherit a caller's unrelated Git state."""
import os
from unittest import mock

from tests.fixtures import ReviewFixture, api, workspace
from tests.support import run_git as git


class GitEnvironmentTests(ReviewFixture):
    def test_capture_uses_selected_repo_with_inherited_git_variables(self):
        self.commit()
        other = self.make_repo("other", {"other.py": "other = True\n"})
        expected = git(self.repo, "rev-parse", "HEAD")
        expected_count = git(self.repo, "rev-list", "--count", "HEAD")
        other_head = git(other, "rev-parse", "HEAD")
        self.assertNotEqual(expected, other_head)
        shallow, graft = self.root / "inherited-shallow", self.root / "inherited-grafts"
        shallow.write_text(expected + "\n", encoding="ascii")
        graft.write_text(expected + "\n", encoding="ascii")
        git_dir = other / ".git"
        inherited = {
            "GIT_DIR": str(git_dir), "GIT_COMMON_DIR": str(git_dir), "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(git_dir / "index"), "GIT_OBJECT_DIRECTORY": str(git_dir / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects"),
            "GIT_SHALLOW_FILE": str(shallow), "GIT_GRAFT_FILE": str(graft),
        }
        with mock.patch.dict(os.environ, inherited):
            self.assertEqual(expected, str(api.run_git(self.repo, ["rev-parse", "HEAD"])).strip())
            self.assertEqual("false", str(api.run_git(self.repo, ["rev-parse", "--is-shallow-repository"])).strip())
            self.assertEqual(expected_count, str(api.run_git(self.repo, ["rev-list", "--count", "HEAD"])).strip())
            code, output, _ = api.run_git_capture(self.repo, ["rev-parse", "HEAD"])
            self.assertEqual((0, expected), (code, output.strip()))
            self.assertTrue(api.git_ok(self.repo, ["cat-file", "-e", expected + "^{commit}"]))
            context, manifest = self.capture("--no-fetch")
            seed = workspace.repository(manifest, manifest["selected_repo"])
            self.assertEqual(expected, seed["sources"]["head"]["ref"])
            self.assertEqual(other_head, str(api.run_git(
                self.repo, ["rev-parse", "HEAD"], env={"GIT_DIR": str(git_dir)})).strip())
