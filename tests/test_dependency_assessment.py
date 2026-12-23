"""Versioned dependency evidence through the shared validator and native entry points."""
from __future__ import annotations

from pathlib import Path
import unittest
from unittest import mock

from tests.fixtures import ReviewFixture, review_report, workspace
from tests.support import run_git as git

import review_author_operation as author
import review_authoring
import review_coordinator as coordinator
import review_flow
import review_policy
from review_validation import (dependency_assessment_evidence_errors, dependency_review_status, dependency_usage_sources,
                               exact_package_version)


ISSUE = "https://github.com/encode/httpx/releases/tag/0.28.0"
NUGET = "https://www.nuget.org/packages/Example.Package/2.0.0"


class DependencyAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.anchor = {"repo": "repo-000", "source": "merge-preview", "path": "requirements.txt"}
        self.candidate = {"id": "D-0001", "kind": "package", "ecosystem": "python", "package": "httpx",
                          "before": {"version": "0.27.2", "basis": "pinned"},
                          "after": {"version": "0.28.0", "basis": "pinned"}, "paths": [self.anchor["path"]],
                          "sources": ["base", "merge-preview"], "related_changes": [self.anchor]}
        self.row = {"candidate_id": "D-0001", "status": "reviewed", "method": "upstream",
                    "evidence": [self.anchor], "reason": "The fixed test calls a compatible client.",
                    "assessment": {"origin": "public", "outcome": "not-affected", "trigger": "TestClient initialization in CI",
                                   "usage_evidence": [{**self.anchor, "path": "test_app.py", "line_start": 4, "line_end": 5}],
                                   "sources": [{"kind": "release-notes", "url": ISSUE, "scope": "0.27.2 to 0.28.0; app argument"}]}}
        self.draft = {"dependency_reviews": [self.row], "findings": []}
        self.manifest = {"review_policy": {"version": review_policy.ASSESSMENT_VERSION},
                         "dependency_candidates": [self.candidate], "dependency_no_fetch": False}

    def errors(self):
        return dict(dependency_review_status(self.draft, self.manifest)[0])

    def test_package_usage_selects_clean_preview_and_keeps_head_on_conflict(self):
        native = {"merge_preview": {"status": "clean"}}
        repos = {"repo-000": {"review_source": "head", "native": native, "sources": {
            "head": {"tree_sha": "a"}, "merge-preview": {"tree_sha": "b"}}}, "repo-001": {"review_source": "head"}}
        self.assertEqual({"repo-000": {"merge-preview"}, "repo-001": {"head"}},
                         dependency_usage_sources(repos, "repo-000"))
        repos["repo-000"]["sources"]["merge-preview"]["tree_sha"] = "a"
        self.assertEqual({"head", "merge-preview"}, dependency_usage_sources(repos, "repo-000")["repo-000"])
        native["merge_preview"]["status"] = "conflicts"
        self.assertEqual({"head"}, dependency_usage_sources(repos, "repo-000")["repo-000"])

    def test_registry_metadata_alone_needs_repair_but_legacy_review_still_reads(self):
        self.row.pop("assessment")
        self.row["upstream_urls"] = [NUGET]
        self.assertIn("draft.dependency_reviews[0].assessment", self.errors())
        for version in (review_policy.LEGACY_VERSION, review_policy.OVERRIDE_VERSION):
            with self.subTest(version=version):
                self.manifest["review_policy"]["version"] = version
                self.assertEqual({}, self.errors())
        self.assertEqual(("AGENTS.md",), workspace.instruction_names(review_policy.LEGACY_VERSION))
        self.assertEqual(("AGENTS.override.md", "AGENTS.md"), workspace.instruction_names(review_policy.OVERRIDE_VERSION))
        self.assertEqual(workspace.instruction_names(review_policy.OVERRIDE_VERSION), workspace.instruction_names(review_policy.VERSION))

    def test_online_public_review_requires_applicable_upstream_and_fixed_usage(self):
        self.assertEqual({}, self.errors())
        assessment = self.row["assessment"]
        listings = (NUGET, "https://pypi.org/simple/httpx/", "https://registry.npmjs.org/axios")
        for index, url in enumerate(listings):
            with self.subTest(listing=index):
                assessment["sources"] = [{"kind": "issue", "url": url, "scope": "Version metadata"}]
                self.assertIn("draft.dependency_reviews[0].assessment.sources", self.errors())
        assessment["sources"] = [{"kind": "release-notes", "url": ISSUE, "scope": "0.28.0"}]
        assessment.pop("usage_evidence")
        self.assertIn("draft.dependency_reviews[0].assessment.usage_evidence", self.errors())
        assessment["search_ids"] = ["S-0001"]
        self.row["method"] = "local"
        self.assertIn("draft.dependency_reviews[0].method", self.errors())

    def test_python_exact_public_pin_can_be_checked_without_claiming_a_local_build(self):
        self.candidate["after"]["basis"] = "declared"
        self.assertEqual({}, self.errors())
        self.row["after_version"] = "0.28.0+internal"
        self.assertIn("draft.dependency_reviews[0].after_version", self.errors())

    def test_unresolved_declared_minimum_is_not_effective_version_and_can_remain_pending(self):
        self.candidate.update(ecosystem="nuget", after={"version": "0.28.0", "basis": "unresolved"})
        self.row["after_version"] = "0.28.0"
        self.assertTrue(any("fixed effective versions" in value for value in self.errors().values()))
        assessment = self.row["assessment"]
        assessment["version_independent"] = True
        self.row["after_version"] = "9.0.0"
        self.assertIn("draft.dependency_reviews[0].after_version", self.errors())
        del self.row["after_version"]
        self.assertEqual({}, self.errors())
        assessment.update(outcome="no-relevant-issue")
        self.assertIn("draft.dependency_reviews[0].assessment.version_independent", self.errors())
        self.row.update(status="pending", reason="The deployment graph has not been captured.",
                        assessment={"origin": "public", "sources": assessment["sources"]})
        self.draft["pending_confirmations"] = [{"dependency_candidate_id": "D-0001", "related_changes": [self.anchor]}]
        self.assertEqual({}, self.errors())

    def test_maven_soft_requirements_and_changing_snapshots_need_resolved_versions(self):
        for ecosystem, version, basis in (("maven", "2.0.0", "declared"),
                                        ("maven", "2.0.0-SNAPSHOT", "pinned"),
                                        ("gradle", "2.0.0-SNAPSHOT", "locked")):
            with self.subTest(ecosystem=ecosystem, version=version):
                self.candidate.update(ecosystem=ecosystem, after={"version": version, "basis": basis})
                self.assertIn("draft.dependency_reviews[0].assessment", self.errors())
        self.candidate.update(ecosystem="maven", after={"version": "2.0.0-20261210.123456-1", "basis": "pinned"})
        self.assertEqual({}, self.errors())
        self.assertFalse(exact_package_version("maven", "2.0.0-SNAPSHOT"))
        self.assertTrue(exact_package_version("maven", "2.0.0-20261210.123456-1"))

    def test_offline_and_private_assessments_use_evidence_and_never_claim_upstream(self):
        assessment = self.row["assessment"]
        self.manifest["dependency_no_fetch"] = True
        self.assertIn("draft.dependency_reviews[0].assessment.sources", self.errors())
        self.row["method"] = "local"
        assessment.pop("sources")
        self.assertEqual({}, self.errors())
        self.manifest["dependency_no_fetch"] = False
        assessment["origin"] = "private"
        self.assertIn("draft.dependency_reviews[0].assessment.origin_evidence", self.errors())
        assessment["origin_evidence"] = [self.anchor]
        self.assertEqual({}, self.errors())

    def test_unavailable_web_search_needs_a_reason_and_a_local_conclusion(self):
        self.row["method"] = "local"
        assessment = self.row["assessment"]
        sources = assessment.pop("sources")
        assessment["web_search_unavailable_reason"] = "Web Search was not available."
        self.assertEqual({}, self.errors())

        assessment["sources"] = sources
        self.assertIn("draft.dependency_reviews[0].assessment.sources", self.errors())
        assessment.pop("sources")
        assessment["outcome"] = "no-relevant-issue"
        self.assertIn("draft.dependency_reviews[0].assessment.outcome", self.errors())
        assessment["outcome"] = "not-affected"
        assessment["web_search_unavailable_reason"] = " "
        self.assertIn("draft.dependency_reviews[0].assessment.web_search_unavailable_reason", self.errors())

        self.row["status"] = "pending"
        assessment.pop("outcome")
        assessment.update(web_search_unavailable_reason="The next lookup failed.", sources=sources)
        self.draft["pending_confirmations"] = [{"dependency_candidate_id": "D-0001", "related_changes": [self.anchor]}]
        self.assertEqual({}, self.errors())

    def test_a_declaration_by_itself_cannot_prove_private_origin_or_package_usage(self):
        anchor = {**self.anchor, "line_start": 8, "line_end": 8}
        self.row.update(method="local", evidence=[anchor], assessment={
            "origin": "private", "outcome": "not-affected", "version_independent": True,
            "trigger": "Source and compatibility were checked.", "origin_evidence": [anchor], "usage_evidence": [anchor],
        })

        def evidence_errors():
            return dict(dependency_assessment_evidence_errors(
                self.row, "draft.dependency_reviews[0]",
                evidence=lambda items, _path: [(item["repo"], item["source"], item["path"]) for item in items],
                searches={}, involved={"repo-000"}, candidate=self.candidate, selected="repo-000",
                review_sources={"repo-000": {"merge-preview"}},
            ))

        self.assertEqual({"draft.dependency_reviews[0].assessment.origin_evidence",
                          "draft.dependency_reviews[0].assessment.usage_evidence"}, set(evidence_errors()))
        self.row["assessment"].update(origin_evidence=[{**anchor, "path": "NuGet.Config"}],
                                      usage_evidence=[{**anchor, "line_start": 12, "line_end": 13}])
        self.assertEqual({}, evidence_errors())

    def test_reviewed_file_needs_each_package_and_affected_conclusion_needs_saved_finding(self):
        self.candidate.update(kind="file")
        assessment = self.row.pop("assessment")
        assessment.update(outcome="affected", finding_id="F-001", version_evidence=[self.anchor])
        package = {"package": "httpx", "after_version": "0.28.0", "reason": "Client signature differs.",
                   "assessment": assessment}
        self.row["package_changes"] = [package, {"package": "other", "after_version": "2.0", "reason": "Second changed input"}]
        self.assertIn("draft.dependency_reviews[0].package_changes[0].assessment.finding_id", self.errors())
        self.assertIn("draft.dependency_reviews[0].package_changes[1].assessment", self.errors())
        self.draft["findings"] = [{"id": "F-001"}]
        local = {"origin": "private", "outcome": "not-affected", "trigger": "The fixed internal asset remains compatible.",
                 "usage_evidence": [self.anchor], "origin_evidence": [self.anchor], "version_evidence": [self.anchor]}
        self.row["package_changes"][1]["assessment"] = local
        self.assertEqual({}, self.errors())
        self.candidate["ecosystem"] = "npm"
        keys = self.errors()
        self.assertIn("draft.dependency_reviews[0].package_changes[1].after_version", keys)
        self.row["package_changes"][1]["after_version"] = "2.0.0"
        self.assertEqual({}, self.errors())
        self.row["package_changes"][0]["after_version"] = "^0.28.0"
        self.assertIn("draft.dependency_reviews[0].package_changes[0].after_version", self.errors())


@mock.patch.object(review_policy, "VERSION", review_policy.COVERAGE_VERSION)
class DependencyAssessmentPublicationTests(ReviewFixture):
    """Requests captured under v5 still allow pre-event upstream and local conclusions."""
    def test_local_public_dependency_can_publish_when_web_search_is_unavailable(self):
        git(self.repo, "switch", "main")
        self.commit("httpx==0.27.2\n", "requirements-dev.txt")
        self.commit("jobs:\n  unit:\n    steps:\n      - run: python -m unittest discover\n", ".github/workflows/test.yml")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit("httpx==0.28.0\n", "requirements-dev.txt")
        started = review_flow.start(review_flow.parser().parse_args([
            "start", "--workspace", str(self.repo), "--project", str(self.repo), "--base", "main", "--head", "feature",
            "--runtime-root", str(self.root / "r"), "--draft-format", "compact",
        ]))
        runtime, request = Path(started["runtime_root"]), started["request_id"]
        context = Path(started["context_dir"])
        manifest = workspace.load(context)
        selected = workspace.repository(manifest, manifest["selected_repo"])
        draft = self.draft(context, manifest)
        draft["schema"] = review_authoring.SCHEMA
        draft_path = context / "draft.json"
        coordinator.atomic(draft_path, draft)

        def citation(path, line):
            return {"repo": selected["id"], "source": "merge-preview", "ref": selected["sources"]["merge-preview"]["ref"],
                    "path": path, "line_start": line, "line_end": line}

        reason = "Web Search was unavailable for this request."
        row = {"candidate_id": started["dependency_candidates"][0]["id"], "status": "reviewed", "method": "local",
               "reason": "This fixed CI job does not install the development requirements.",
               "evidence": [citation("requirements-dev.txt", 1)],
               "assessment": {"origin": "public", "outcome": "not-affected", "version_independent": True,
                              "trigger": "The CI job uses the standard-library test runner.",
                              "web_search_unavailable_reason": reason,
                              "usage_evidence": [citation(".github/workflows/test.yml", 4)]}}
        authored = review_flow.step(runtime, request, [{"id": "local-assessment", "op": "author",
            "expected_draft_sha256": coordinator.file_digest(draft_path), "updates": {"dependency_reviews": [row]}}])
        self.assertTrue(authored["complete"], authored)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(0, code, checked)
        published, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, published)
        self.assertTrue(published["review_outcome"]["review_complete"])
        self.assertIn(reason, Path(published["report_path"]).read_text(encoding="utf-8"))

    def test_pending_dependency_publishes_without_promoting_provisional_versions(self):
        project = (
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            '<PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n'
            '<ItemGroup><PackageReference Include="Fixture.Client" Version="{}" /></ItemGroup>\n'
            '</Project>\n'
        )
        git(self.repo, "switch", "main")
        self.commit(project.format("1.0.0"), "app.csproj")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit(project.format("2.0.0"), "app.csproj")
        started = review_flow.start(review_flow.parser().parse_args([
            "start", "--workspace", str(self.repo), "--project", str(self.repo), "--base", "main", "--head", "feature",
            "--runtime-root", str(self.root / "r"), "--no-fetch",
        ]))
        context = Path(started["context_dir"])
        manifest = workspace.load(context)
        candidate, = started["dependency_candidates"]
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        draft["dependency_reviews"] = [{"candidate_id": candidate["id"], "status": "pending",
                                        "reason": "Restore output is unavailable.", "before_version": "8.0.0",
                                        "after_version": "9.0.0", "assessment": {"origin": "unknown"}}]
        draft["pending_confirmations"] = [{"id": "Q-001", "title": "Confirm restore result",
                                           "reason": "The manifests declare minimum versions.", "owner": "開發",
                                           "missing_evidence": "Resolved assets for both revisions",
                                           "verification": "Compare the restored dependency graphs.",
                                           "dependency_candidate_id": candidate["id"], "related_changes": candidate["related_changes"]}]
        coordinator.atomic(context / "draft.json", draft)
        published, code = review_flow.finish(Path(started["runtime_root"]), started["request_id"])
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])
        self.assertEqual(1, published["review_outcome"]["pending_confirmation_count"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        self.assertIn("生效版本待確認（宣告 `1.0.0`） → 生效版本待確認（宣告 `2.0.0`）", report)
        self.assertNotIn("`8.0.0`", report)
        self.assertNotIn("`9.0.0`", report)

    def test_native_author_check_and_finish_use_one_assessment_contract(self):
        git(self.repo, "switch", "main")
        self.commit("httpx==0.27.2\nstarlette==0.37.2\n", "requirements.txt")
        self.commit("from starlette.testclient import TestClient\n\ndef make_client(app):\n    return TestClient(app)\n", "test_api.py")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit("httpx==0.28.0\nstarlette==0.37.2\n", "requirements.txt")
        started = review_flow.start(review_flow.parser().parse_args([
            "start", "--workspace", str(self.repo), "--project", str(self.repo), "--base", "main", "--head", "feature",
            "--runtime-root", str(self.root / "r"), "--draft-format", "compact",
        ]))
        self.assertEqual(review_policy.VERSION, started["review_policy"]["version"])
        runtime, request = Path(started["runtime_root"]), started["request_id"]
        context = Path(started["context_dir"])
        manifest = workspace.load(context)
        seed = manifest["selected_repo"]
        candidate, = started["dependency_candidates"]
        coordinator.atomic(context / "draft.json", self.draft(context, manifest))
        completed = review_flow.step(runtime, request, [
            {"id": "dependency", "op": "read", "repo": seed, "source": "merge-preview", "path": "requirements.txt"},
            {"id": "consumer", "op": "read", "repo": seed, "source": "merge-preview", "path": "test_api.py"},
        ])
        self.assertTrue(completed["complete"], completed)
        draft_path = context / "draft.json"
        draft = coordinator.read_json(draft_path)
        # Exercise the compact author operation over the complete coverage prepared by the fixture.
        draft["schema"] = "merge-reviewer-authoring/v1"
        draft["coverage"][0]["evidence"].append({"read_id": "consumer", "line_start": 3, "line_end": 4})
        coordinator.atomic(draft_path, draft)
        row = {"candidate_id": candidate["id"], "status": "reviewed", "method": "upstream",
               "reason": "Registry metadata lists the target framework.", "upstream_urls": [NUGET],
               "evidence": [{"read_id": "dependency", "line_start": 1, "line_end": 1}]}
        invalid = {"id": "metadata", "op": "author", "expected_draft_sha256": coordinator.file_digest(draft_path),
                   "updates": {"dependency_reviews": [row]}}
        self.assertFalse(review_flow.step(runtime, request, [invalid])["complete"])
        edited = author.draft_candidate(draft, invalid["updates"])
        coordinator.atomic(draft_path, edited)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(3, code, checked)
        self.assertEqual("repair-draft", checked["publication_readiness"])
        self.assertIn("/dependency_reviews/0/assessment", {error["pointer"] for error in checked["errors"]})
        failed, code = review_flow.finish(runtime, request)
        self.assertEqual(3, code, failed)
        self.assertTrue(failed["context_retained"])
        pending = {"candidate_id": candidate["id"], "status": "pending", "reason": "The upstream condition still needs checking.",
                   "upstream_urls": [], "assessment": {"origin": "public", "sources": [{
                       "kind": "metadata", "url": NUGET, "scope": "version listing"}]}}
        confirmation = {"id": "Q-001", "title": "Confirm version behavior", "reason": pending["reason"],
                        "missing_evidence": "Upstream release notes", "verification": "Compare the fixed call with release changes.",
                        "owner": "開發", "dependency_candidate_id": candidate["id"], "related_changes": candidate["related_changes"]}
        saved = review_flow.step(runtime, request, [{**invalid, "id": "pending",
            "expected_draft_sha256": coordinator.file_digest(draft_path),
            "updates": {"dependency_reviews": [pending], "pending_confirmations": [confirmation]}}])
        self.assertTrue(saved["complete"], saved)
        pending_check, code = review_flow.check(runtime, request)
        self.assertEqual(3, code)
        self.assertEqual("待人工確認", pending_check["expected_outcome"]["review_status"])
        self.assertFalse(pending_check["expected_outcome"]["review_complete"])
        row.update(upstream_urls=[], reason="The clients in this fixture use a compatible transport.",
                   assessment={"origin": "public", "outcome": "not-affected", "trigger": "Client initialization",
                               "usage_evidence": [{"read_id": "consumer", "line_start": 3, "line_end": 4}],
                               "sources": [{"kind": "release-notes", "url": ISSUE, "scope": "HTTPX 0.28.0 client options"}]})
        corrected = {**invalid, "id": "verified", "expected_draft_sha256": coordinator.file_digest(draft_path),
                     "updates": {"dependency_reviews": [row], "pending_confirmations": []}}
        applied = review_flow.step(runtime, request, [corrected])
        self.assertTrue(applied["complete"], applied)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(0, code, checked)
        current_manifest = workspace.load(context)
        expanded = review_authoring.expand(coordinator.read_json(draft_path), current_manifest, context)
        manual_context, manual_manifest = self.capture(workspace_root=self.repo, policy="boundary-contracts/v2")
        self.assertEqual([candidate], manual_manifest["dependency_candidates"])
        manual_path = manual_context / "draft.json"
        coordinator.atomic(manual_path, expanded)
        manual_report = review_report.publish_report(manual_context, manual_path, self.root / "manual")
        published, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, published)
        self.assertTrue(published["review_outcome"]["review_complete"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        for text in (ISSUE, "test_api.py:3–4", "test_api.py merge-preview@", "Client initialization", "HTTPX 0.28.0 client options"):
            self.assertIn(text, report)
            self.assertIn(text, manual_report.read_text(encoding="utf-8"))
