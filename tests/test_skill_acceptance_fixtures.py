"""The live model cases are built from fixed, independently checkable Git sources."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests.fixtures import api, review_session, workspace, workspace_report
from tests.skill_acceptance import prepare
from tests.support import run_git as git


class SkillAcceptanceFixtureTests(unittest.TestCase):
    def capture(self, case):
        fixture = prepare(case, fresh_sources=True)
        root, repo = Path(fixture["fixture_root"]), Path(fixture["project"])
        self.addCleanup(review_session.cleanup_session, root)
        args = api.parse_args(["--workspace", str(root), "--project", str(repo),
                               "--base", fixture["base"], "--head", fixture["head"], "--no-fetch"])
        manifest = api.build_manifest(args)
        context = Path(manifest["context_dir"])
        self.addCleanup(review_session.cleanup_session, context)
        return repo, context, manifest

    def test_typescript_fixture_pins_both_compilers_and_the_strict_build(self):
        _, context, manifest = self.capture("dependency-typescript-build")
        candidates = manifest["dependency_candidates"]
        self.assertEqual(["typescript"], [row["package"] for row in candidates])
        package = candidates[0]
        self.assertEqual(("5.5.4", "5.6.3"), (package["before"]["version"], package["after"]["version"]))
        self.assertEqual({"package.json", "package-lock.json"}, set(package["paths"]))
        seed = workspace.repository(manifest, manifest["selected_repo"])
        for source in ("base", "head"):
            with self.subTest(source=source):
                config = json.loads(workspace.fixed_bytes(context, seed, source, "tsconfig.json", api))
                self.assertTrue(config["compilerOptions"]["strict"])
                lock = json.loads(workspace.fixed_bytes(context, seed, source, "package-lock.json", api))
                self.assertEqual("bin/tsc", lock["packages"]["node_modules/typescript"]["bin"]["tsc"])
                self.assertIn(b"npm run check", workspace.fixed_bytes(
                    context, seed, source, ".github/workflows/build.yml", api))
                self.assertIn(b"labels.values().next().value", workspace.fixed_bytes(
                    context, seed, source, "src/labels.ts", api))

    def test_usage_only_fixture_keeps_versions_and_preserves_an_offline_confirmation(self):
        _, context, manifest = self.capture("dependency-httpx-usage")
        self.assertTrue(manifest["dependency_no_fetch"])
        self.assertEqual([], manifest["dependency_candidates"])
        selected = manifest["selected_repo"]
        seed = workspace.repository(manifest, selected)
        pinned = b"httpx==0.28.0\nstarlette==0.36.3\n--index-url https://pypi.org/simple\n"
        self.assertEqual(pinned, workspace.fixed_bytes(context, seed, "base", "requirements.txt", api))
        self.assertEqual(pinned, workspace.fixed_bytes(context, seed, "head", "requirements.txt", api))
        source = workspace.fixed_bytes(context, seed, "head", "test_app.py", api)
        self.assertIn(b"TestClient(app)", source)
        self.assertIn(b"python -m unittest discover",
                      workspace.fixed_bytes(context, seed, "head", ".github/workflows/test.yml", api))
        change, = manifest["required_coverage"]
        self.assertEqual("test_app.py", change["path"])
        evidence = {**change, "ref": seed["sources"][change["source"]]["ref"],
                    "line_start": 9, "line_end": 9}
        draft = {"schema": workspace.RESULT, "summary": "相依版本固定，用法查核待確認。",
                 "coverage": [{**change, "status": "reviewed",
                               "evidence": [dict(evidence, line_start=1, line_end=len(source.splitlines()))]}],
                 "findings": [], "next_steps": [], "tests_executed": [],
                 "tests_not_executed": ["專案測試未執行。"], "limitations": [],
                 "pending_confirmations": [{"id": "Q-001", "title": "核對 HTTPX 與 Starlette",
                     "reason": "本次 --no-fetch，無法查證上游相容性。",
                     "missing_evidence": "0.28.0 與 0.36.3 的受影響條件。",
                     "verification": "核對上游發布紀錄與 TestClient 呼叫。", "owner": "QA",
                     "related_changes": [change], "evidence": [evidence]}]}
        result = workspace_report.validate(draft, manifest, context)
        self.assertFalse(result["review_complete"])
        self.assertEqual("待人工確認", result["review_status"])
        report = workspace_report.render(result, manifest)
        self.assertIn("核對 HTTPX 與 Starlette", report)
        self.assertIn("--no-fetch", report)

    def test_fresh_workspace_fixture_leaves_peer_heads_for_the_normal_session(self):
        fixture = prepare("regression", fresh_sources=True)
        root = Path(fixture["fixture_root"])
        self.addCleanup(review_session.cleanup_session, root)
        self.assertNotIn("context_dir", fixture)
        self.assertEqual("server.ts", git(Path(fixture["project"]), "diff", "--name-only", "main", "feature/amount"))
        for name in ("web", "invoice-worker", "shared-contracts", "settlement-worker", "unrelated-admin"):
            with self.subTest(repo=name):
                self.assertEqual("main", git(root / name, "branch", "--show-current"))
                self.assertEqual("", git(root / name, "status", "--porcelain"))
