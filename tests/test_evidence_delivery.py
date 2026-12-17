"""Cold and warm snapshots plus the large-diff and lossy-search regressions."""
from pathlib import Path
import errno
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tests.fixtures import ReviewFixture, api, workspace
from tests.support import run_git as git, write_text
from tests import test_flow
import review_dependencies
import review_finding
import review_flow as flow


class DeliveryTests(ReviewFixture):
    start = test_flow.FlowTests.start

    def setUp(self):
        super().setUp()
        local = mock.patch.dict(os.environ, {"GITLAB_WORKSPACE_RUNTIME_DIR": str(self.root / "runtime")})
        local.start()
        self.addCleanup(local.stop)

    def test_cold_and_warm_sixteen_repos_do_not_move_source_objects(self):
        self.commit()
        peer = self.make_repo("peer-00")
        for n in range(1, 15):
            shutil.copytree(peer, self.root / f"peer-{n:02}")
        original = api.run_git
        packed = []
        def cross_volume(repo, args, **options):
            if args[0] == "pack-objects":
                if list(args) != ["pack-objects", "--stdout"]:
                    raise OSError(errno.EXDEV, "Improper link")
                stream = Path(options["output_file"].name)
                self.assertEqual(("objects", "pack"), stream.parts[-3:-1])
                self.assertFalse(stream.is_relative_to(repo))
                packed.append(stream)
            if args[0] == "index-pack":
                self.assertEqual("objects/pack/.capture.pack", args[-1])
            return original(repo, args, **options)
        with mock.patch.object(api, "run_git", side_effect=cross_volume):
            for expected in (0, 15):
                result = self.start(no_fetch=True)
                self.assertEqual(expected, result["pack_cache_hits"])
                context = Path(result["context_dir"])
                manifest = workspace.load(context)
                self.assertEqual(16, len(manifest["repositories"]))
                for row in manifest["repositories"]:
                    snapshot = workspace.evidence_repository(context, row)
                    self.assertTrue(list((snapshot / "objects/pack").glob("snapshot-*.idx")))
                    self.assertFalse((snapshot / "objects/info/alternates").exists())
                    self.assertIn(b"contract", workspace.fixed_bytes(context, row, "head", "app.py", api))
                self.assertFalse(list(context.rglob(".capture.*")))
        self.assertEqual(17, len(packed))

    def test_large_change_has_307_intervals_and_rejects_unchanged_anchor_without_git(self):
        git(self.repo, "switch", "main")
        def populate(changed):
            for n in range(84):
                marks = {2, 15, 28, 41} if n < 55 else {2, 15, 28}
                rows = [f"line_{i} = {n + (100 if changed and i in marks else 0)}\n" for i in range(1, 51)]
                write_text(self.repo / f"file-{n:02}.py", "".join(rows))
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-m", "populate")
        populate(False)
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        populate(True)
        context = Path(self.start(no_fetch=True)["context_dir"])
        manifest = workspace.load(context)
        self.assertEqual(84, len(manifest["coverage_requirements"]))
        self.assertEqual(307, sum(len(rule["ranges"]) for rule in manifest["coverage_requirements"]))
        key = manifest["selected_repo"], "head", "file-00.py"
        item = dict(repo=key[0], source=key[1], path=key[2], line_start=1, line_end=1)
        finding = {"evidence": [item]}
        with mock.patch.object(api, "run_git", side_effect=AssertionError("unexpected Git precheck")):
            self.assertIn("changed line", review_finding.anchor_error(manifest, finding, {key}))
            item.update(line_start=2, line_end=2)
            self.assertIsNone(review_finding.anchor_error(manifest, finding, {key}))
            self.assertIsNotNone(review_finding.anchor_error(manifest, finding, set()))

    def test_lossy_peer_retains_verified_hits_and_never_proves_absence(self):
        self.commit()
        peer = self.make_repo("consumer", {"hit.cs": "contract\n", "other.cs": "other\n"})
        (peer / "bad.cs").write_bytes(b"\x81")
        (peer / "bin.dll").write_bytes(b"MZ\x00\x01")
        (peer / "archive.dat").write_bytes(b"PK\x03\x04data")
        (peer / "null.dat").write_bytes(b"a\x00b")
        git(peer, "add", ".")
        git(peer, "commit", "-m", "unreadable")
        context = Path(self.start(no_fetch=True)["context_dir"])
        manifest = workspace.load(context)
        record = next(row for row in manifest["repositories"] if row["path"] == str(peer))
        self.draft(context, manifest)  # Register the changed symbol and its original context.
        terms = manifest["changed_contracts"][0]["search_terms"]
        cache = workspace.FixedSearchCache(context, api, legacy=False)
        for term, hits in zip(terms, (1, 0), strict=True):
            result = workspace.search(context, manifest, term["query"], [record["id"]], api,
                                      contract_id="C-001", cache=cache)["searches"][0]
            self.assertEqual("unresolved", result["status"])
            self.assertEqual(hits, len(result["matches"]))
            scope = result["search_scope"]
            self.assertEqual(hits, scope["verified_hit_files"])
            self.assertEqual(2 - hits, scope["verified_no_hit_files"])
            self.assertEqual(["bad.cs"], [item["path"] for item in scope["unresolved_files"]])

    def test_ownership_error_is_not_an_invalid_branch(self):
        args = flow.parser().parse_args(["preflight", "--workspace", str(self.root), "--project", str(self.repo),
                                         "--base", "main", "--head", "feature"])
        exc = api.GitCommandError(["rev-parse"], 128, "dubious ownership\nTo add an exception\ngit config --global")
        with mock.patch.object(api, "resolve_commit_ref", side_effect=exc):
            result = flow.launch_preflight(args)
        errors = [row for row in result["errors"] if row["pointer"] in ("/base", "/head")]
        self.assertTrue(errors)
        self.assertEqual({"launch.git-ownership"}, {row["code"] for row in errors})
        self.assertNotIn("--global", str(errors))

    def test_eighteen_unresolved_packages_keep_individual_evidence_and_one_shared_question(self):
        def project(version):
            packages = "".join(f'<PackageReference Include="Client.{i}" Version="{version}" />\n' for i in range(18))
            return ('<Project Sdk="Microsoft.NET.Sdk">\n<PropertyGroup><TargetFramework>net8.0</TargetFramework>'
                    '</PropertyGroup>\n<ItemGroup>\n' + packages + '</ItemGroup>\n</Project>\n')
        git(self.repo, "switch", "main")
        write_text(self.repo / ".gitlab-ci.yml", "script: dotnet restore\n")
        self.commit(project("1.0.0"), "app.csproj")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit(project("2.0.0"), "app.csproj")
        started = flow.start(flow.parser().parse_args(["start", "--workspace", str(self.repo),
            "--project", str(self.repo), "--base", "main", "--head", "feature",
            "--runtime-root", str(self.root / "r"), "--no-fetch"]))
        candidates = started["dependency_candidates"]
        self.assertEqual(18, len(candidates))
        self.assertIn(".gitlab-ci.yml", str(started["nuget_restore"]["fixed_inputs"]))
        context = Path(started["context_dir"])
        draft = self.draft(context, workspace.load(context))
        draft.update(report_layout="engineering-review/v1", dependency_reviews=[], pending_confirmations=[])
        for n, candidate in enumerate(candidates, 1):
            draft["dependency_reviews"].append({"candidate_id": candidate["id"], "status": "pending",
                "reason": "Missing restore output.", "assessment": {"origin": "unknown"}})
            draft["pending_confirmations"].append({"id": f"Q-{n:03}", "title": "Confirm " + candidate["package"],
                "reason": "Declarations specify minimum versions.", "owner": "開發",
                "missing_evidence": "Resolved assets for both revisions",
                "verification": "Compare the two restored dependency graphs.",
                "dependency_candidate_id": candidate["id"], "related_changes": candidate["related_changes"]})
        flow.coordination.atomic(context / "draft.json", draft)
        published, code = flow.finish(Path(started["runtime_root"]), started["request_id"])
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])
        self.assertEqual(18, published["review_outcome"]["pending_confirmation_count"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        self.assertEqual(1, report.count("Compare the two restored dependency graphs."))
        self.assertEqual(17, report.count("同 [Q-001](#pending-Q-001)"))
        for candidate in candidates:
            self.assertIn(f"(#dependency-{candidate['id']})", report)


class HelperTests(unittest.TestCase):
    def test_pack_failure_is_actionable_and_removes_temporary_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            directory = dest / "objects/pack"
            directory.mkdir(parents=True)
            for number, category in ((errno.EXDEV, "cross-device"), (errno.EACCES, "permission-denied"),
                                     (errno.ENAMETOOLONG, "path-too-long")):
                with mock.patch.object(api, "run_git", side_effect=OSError(number, "error")):
                    with self.assertRaisesRegex(api.ReviewContextError, category):
                        workspace._write_pack(api, dest, dest, {"a" * 40}, "sha1", {})
                self.assertEqual([], list(directory.iterdir()))

    def test_group_restore_sources_preserves_every_candidate(self):
        paths = ["build/packages.lock.json", ".gitlab-ci.yml", "NuGet.Config", "Directory.Packages.props", "app.py"]
        repo = {"sources": {"head": {"ref": "a" * 40, "files": [{"kind": "blob", "path": p} for p in paths]}}}
        candidates = [{"id": f"dep-{i}", "ecosystem": "nuget", "package": "Library", "sources": ["head"],
                       "before": {"version": "1.0"}, "after": {"version": "2.0"}} for i in range(18)]
        guide = review_dependencies.restore_guide(repo, candidates)["nuget_restore"]
        self.assertEqual(sorted(paths[:-1]), guide["fixed_inputs"]["head"]["paths"])
        self.assertEqual(2, len(guide["upstream_lookups"]))
        for lookup in guide["upstream_lookups"]:
            self.assertEqual([row["id"] for row in candidates], lookup["candidate_ids"])
