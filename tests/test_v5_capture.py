"""Prove optimized capture still validates every pinned tree and object."""
from types import SimpleNamespace
from unittest import mock

from tests.fixtures import ReviewFixture, api, git, workspace


class BatchedCaptureTests(ReviewFixture):
    def test_local_only_is_pinned_once_and_mixed_inputs_still_preflight(self):
        self.commit()
        args = SimpleNamespace(base="main", head="feature", no_fetch=True)
        with mock.patch.object(api, "resolve_commit_ref", wraps=api.resolve_commit_ref) as resolve:
            refs = api.pin_branch_refs(self.repo, args)
        self.assertEqual(["main", "feature"], [call.args[1] for call in resolve.call_args_list])
        for key, name in (("base_sha", "main"), ("head_sha", "feature")):
            self.assertEqual(git(self.repo, "rev-parse", name), refs[key])
        git(self.repo, "remote", "add", "origin", str(self.repo))
        args.base, args.head, args.no_fetch = "missing", "origin/feature", False
        with mock.patch.object(api, "fetch_inputs", side_effect=AssertionError("unexpected sync")):
            with self.assertRaisesRegex(api.ReviewContextError, "missing"):
                api.pin_branch_refs(self.repo, args)

    def test_same_commit_aliases_are_individually_verified_in_the_frozen_store(self):
        self.commit()
        with mock.patch.object(api, "run_git", wraps=api.run_git) as calls:
            _, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        seed = workspace.repository(manifest, manifest["selected_repo"])
        inputs, = [call.kwargs["input_bytes"] for call in calls.call_args_list
                   if call.args[1] == ["cat-file", "--batch-check"] and b"^{tree}" in call.kwargs["input_bytes"]]
        expressions = inputs.decode("ascii").splitlines()
        sources = list(seed["sources"].values())
        self.assertEqual([source["ref"]+"^{tree}" for source in sources], expressions[:len(sources)])
        self.assertEqual(2, expressions.count(seed["sources"]["base"]["ref"]+"^{tree}"))

    def test_wrong_tree_and_wrong_closure_ids_cannot_pass_the_batch(self):
        self.commit()
        run = api.run_git
        for pos, message in ((0, "tree identity"), (-1, "object closure")):
            def corrupt(repo, args, **kw):
                result = run(repo, args, **kw)
                if args == ["cat-file", "--batch-check"] and b"^{tree}" in kw["input_bytes"]:
                    lines = result.splitlines()
                    oid, rest = lines[pos].split(" ", 1)
                    lines[pos] = "0" * len(oid) + " " + rest
                    return "\n".join(lines) + "\n"
                return result
            with self.subTest(row=pos), mock.patch.object(api, "run_git", side_effect=corrupt):
                with self.assertRaisesRegex(ValueError, message):
                    self.capture("--no-fetch", workspace_root=self.repo)
