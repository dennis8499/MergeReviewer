"""Regression cases for the frozen v4 evidence and publication contracts."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

from tests.fixtures import ReviewFixture, api, git, workspace, workspace_report as report
from tests.test_readable_report import readable_fixture
import contract_boundary
import report_publication
import report_receipt as receipt
import review_author_operation as author
import review_content
import review_coordinator as coordination
import review_diagnostics
import review_flow
import review_policy
import review_runtime


class EvidenceTests(ReviewFixture):
    def test_publication_preflight_rejects_repository_report_junction(self):
        directory = self.repo / "review-reports"
        outside = self.root / "outside-reports"
        outside.mkdir()
        if os.name == "nt":
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(outside)],
                                    capture_output=True, text=True, check=False)
            if result.returncode:
                self.skipTest(f"could not create a junction: {result.stderr or result.stdout}")
        else:
            try:
                directory.symlink_to(outside, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"could not create a directory symlink: {error}")
        self.addCleanup(directory.rmdir)

        with self.assertRaisesRegex(ValueError, "symlink or reparse point"):
            report_publication.preflight(directory, allowed_root=self.repo)
        self.assertEqual([], list(outside.iterdir()))

    def test_concurrent_publication_probe_does_not_invalidate_snapshot(self):
        directory = self.repo / "review-reports"
        before = api.snapshot(self.repo)
        commit = report_publication.commit_report

        def during(stage, output):
            self.assertEqual(before, api.snapshot(self.repo))
            commit(stage, output)
            self.assertEqual(before, api.snapshot(self.repo))

        with patch.object(report_publication, "commit_report", side_effect=during):
            report_publication.preflight(directory)
        (directory / "ordinary.md").write_bytes(b"actual user file")
        self.assertNotEqual(before, api.snapshot(self.repo))
        tracked = directory / (".review-publish-probe-" + uuid.uuid4().hex)
        tracked.write_bytes(b"tracked")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "tracked file")
        before = api.snapshot(self.repo)
        tracked.write_bytes(b"tracked change")
        self.assertNotEqual(before, api.snapshot(self.repo))

    def test_mixed_search_and_path_sensitive_display(self):
        query = "測試名稱"
        for name, encoding in (("doc.txt", "utf-8"), ("consumer.txt", "utf-16"), ("other.txt", "cp950")):
            (self.repo / name).write_bytes((query + "\r\n").encode(encoding))
        (self.repo / "binary.dat").write_bytes(b"unexpected_native_match\n")
        (self.repo / "fixture.key").write_bytes(b"EXAMPLE_ONLY\n")
        (self.repo / "auth.py").write_bytes(b'Authorization(\n    "EXAMPLE_ONLY"\n)\n')
        self.commit()
        ctx, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        rid = manifest["selected_repo"]
        result = workspace.search(ctx, manifest, query, [rid], api)["searches"][0]
        self.assertEqual("complete", result["status"])
        self.assertEqual(3, len(result["matches"]))
        self.assertIn("consumer.txt:1:", result["output"])
        self.assertIn("other.txt:1:", result["output"])
        operations = [{"id": "masked", "op": "search", "query": "EXAMPLE"},
                      {"id": "unicode", "op": "search", "query": query}]
        for repeat in (False, True):
            steps = workspace.ordered_step(ctx, manifest, operations, api)["operations"]
            self.assertEqual(repeat, steps[0].get("reused", False))
            masked = steps[0]["result"]["searches"][0]
            self.assertTrue(masked["sensitive_values_redacted"])
            self.assertNotIn("EXAMPLE_ONLY", str(masked))
            self.assertEqual(result["matches"], steps[1]["result"]["searches"][0]["matches"])
        patch = workspace.repository(manifest, rid)["patches"][0]
        diff = workspace.ordered_step(ctx, manifest, [{"id": "patch", "op": "patch",
                                      "repo": rid, "path": patch}], api)["operations"][0]["result"]
        self.assertNotIn("EXAMPLE_ONLY", str(diff))
        skipped = workspace.search(ctx, manifest, "unexpected_native_match", [rid], api)["searches"][0]
        self.assertEqual("unresolved", skipped["status"])
        report.validate_captured_evidence(manifest, ctx)
        manifest["searches"][0]["matches"].pop()
        with self.assertRaisesRegex(ValueError, "ledger differs"):
            report.validate_captured_evidence(manifest, ctx)

    def test_author_replacement_validates_before_changing_draft_or_checkpoint(self):
        self.commit()
        context, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        draft = self.draft(context, manifest)
        draft["schema"] = "merge-reviewer-authoring/v1"
        draft_path = context / "draft.json"
        checkpoint_path = context / "checkpoint.json"
        coordination.atomic(draft_path, draft)
        finding = self.finding(draft)
        finding.update(scenario="Call the consumer", explanation="The contract changed.",
                       fix=finding["recommendation"])

        def request(name, expected, revision, rows):
            return {"id": name, "op": "author", "expected_draft_sha256": expected,
                    "expected_checkpoint_revision": revision, "updates": {"replace_findings": rows},
                    "checkpoint": {"next_action": "Check coverage"}}

        def step(operation):
            return workspace.ordered_step(context, manifest, [operation], api)

        create = request("create", coordination.file_digest(draft_path), 0, [finding])
        result = step(create)
        self.assertTrue(result["complete"], result.get("error"))
        self.assertEqual([finding], coordination.read_json(draft_path)["findings"])
        saved = draft_path.read_bytes(), checkpoint_path.read_bytes()
        current = coordination.file_digest(draft_path)
        for invalid in (request("incomplete", current, 1, [{"id": "F-001"}]),
                        request("stale", create["expected_draft_sha256"], 1, [])):
            self.assertFalse(step(invalid)["complete"])
            self.assertEqual(saved, (draft_path.read_bytes(), checkpoint_path.read_bytes()))
        clear = request("clear", current, 1, [])
        self.assertTrue(step(clear)["complete"])
        self.assertTrue(step(clear)["operations"][0]["reused"])
        self.assertEqual([], coordination.read_json(draft_path)["findings"])
        self.assertEqual(2, coordination.read_json(checkpoint_path)["checkpoint_revision"])

    def test_lossless_cp950_finding_does_not_report_replacement_characters(self):
        (self.repo / "app.py").write_bytes('name = "測試名稱"\n'.encode("cp950"))
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-m", "CP950 source")
        context, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        draft = self.draft(context, manifest)
        draft["findings"] = [self.finding(draft)]
        result = report.validate(draft, manifest, context)
        item = result["findings"][0]["evidence"][0]
        self.assertEqual('name = "測試名稱"', item["excerpt"])
        self.assertIn("cp950", item["snapshot_note"])
        self.assertFalse(item["excerpt_replaced_bytes"])
        self.assertNotIn("無法解碼的位元組", report.render(result, manifest))

    def test_actual_lines_reproduction_and_deletion(self):
        git(self.repo, "switch", "main")
        self.commit("unchanged\nremoved\nlast\n")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit("unchanged\nlast\n")
        ctx, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
            report.validate(draft, manifest, ctx)
        seed = workspace.repository(manifest, manifest["selected_repo"])
        finding["evidence"][0].update(source="base", ref=seed["sources"]["base"]["ref"],
                                      line_start=2, line_end=2)
        finding["scenario_source"] = "reproduced"
        with self.assertRaisesRegex(report.DraftValidationError, "reproduction"):
            report.validate(draft, manifest, ctx)
        finding["reproduction"] = {"steps": "Run the fixture", "environment": "isolated Git",
                                   "observed": "Line removed"}
        result = report.validate(draft, manifest, ctx)
        self.assertIn("Run the fixture", report.render(result, manifest))
        self.assertEqual("removed", result["findings"][0]["evidence"][0]["excerpt"])


class ReceiptAndAuthorTests(unittest.TestCase):
    def test_manual_markers_inside_evidence_are_fixed(self):
        result, manifest = readable_fixture()
        item = result["findings"][0]["evidence"][0]
        for marker in (receipt.START, receipt.START + "\nbody\n" + receipt.END):
            item["excerpt"] = marker
            body = report.render(result, manifest)
            value = receipt.create(body, review_outcome=receipt.summarize_review(result))
            self.assertEqual("merge-report-static-body/v2", value["policy"])
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "report.md"
                path.write_bytes(body.encode())
                job = {"report_path": str(path), "report_receipt": value}
                self.assertTrue(receipt.verify(job)["verified"])
                path.write_bytes(body.replace("merge-confirmations", "edited").encode())
                with self.assertRaisesRegex(ValueError, "fixed body changed"):
                    receipt.verify(job)

    def test_diagnostics_build_boundary_index_once_and_preserve_each_error(self):
        changes = [{"repo": "r", "source": "head", "path": f"{i}.py"} for i in range(100)]
        source = {"ref": "a" * 40, "files": [dict(path=c["path"], kind="blob", blob_sha="e" * 40)
                                              for c in changes]}
        manifest = {"contract_scope_policy": contract_boundary.V2_POLICY, "required_coverage": changes,
                    "extension_enabled": True, "selected_repo": "r", "seed_repos": ["r"],
                    "repositories": [{"id": name, "review_source": "head", "state": "captured",
                                      "sources": {"head": source}} for name in ("r", "peer")]}
        manifest["boundary_changes"] = contract_boundary.changes(manifest)
        draft = review_flow.draft_template(manifest)
        draft["summary"] = "checked"
        for i, row in enumerate(draft["coverage"]):
            ev = [dict(changes[i], ref="a" * 40, line_start=1, line_end=1)]
            row.update(status="reviewed", evidence=ev)
            draft["boundary_reviews"][i].update(outcome="contained", reason="local", evidence=ev)
        draft["repository_coverage"][1].update(status="not-related", reason="contained")
        with patch.object(contract_boundary, "changes", wraps=contract_boundary.changes) as calls:
            result = review_diagnostics.inspect(draft, manifest)
            self.assertTrue(result["ready_for_finish"], result["errors"])
            self.assertLessEqual(calls.call_count, 2)
        for index in (5, 83):
            draft["boundary_reviews"][index]["reason"] = ""
        errors = review_diagnostics.inspect(draft, manifest)["errors"]
        self.assertEqual({"/boundary_reviews/5", "/boundary_reviews/83"}, {e["pointer"] for e in errors})

    def test_malformed_boundary_is_repairable(self):
        draft = {"coverage": None, "boundary_reviews": [{"change_id": []}]}
        result = review_diagnostics.inspect(draft, {"contract_scope_policy": "boundary-contracts/v2",
                "extension_enabled": True, "repositories": [], "boundary_changes": [], "required_coverage": []})
        pointers = {error["pointer"] for error in result["errors"]}
        self.assertTrue({"/coverage", "/boundary_reviews/0/change_id"} <= pointers)
        self.assertEqual(0, result["git_commands"])
        self.assertIsNone(draft["coverage"])

    def test_unknown_encoding_and_physical_lines(self):
        self.assertTrue(review_content.has_trailing_newline(b"bad\xff\n", "unknown"))
        self.assertEqual(2, review_content.line_count("one\r\ntwo\r\n".encode("utf-16"), "t"))

    def test_legacy_receipts_and_v2_manual_area(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            body = "原始判斷\n" + receipt.START + "\n- [ ] Q-001\n" + receipt.END + "\n固定內容\n"
            legacy = {"policy": receipt.LEGACY_POLICY, "report_sha256": hashlib.sha256(body.encode()).hexdigest(),
                      "static_body_sha256": hashlib.sha256(receipt.static_body(body).encode()).hexdigest()}
            new = receipt.create(body, review_outcome={"pending_confirmation_count": 1})
            for value in (legacy, new):
                job = {"report_path": str(path), "report_receipt": value}
                path.write_bytes(body.replace("[ ]", "[x] 已確認").encode())
                self.assertTrue(receipt.verify(job)["manual_record_changed"])
                path.write_bytes(body.replace("固定內容", "其他文字").encode())
                with self.assertRaises(ValueError):
                    receipt.verify(job)
            for edit in (body.replace(receipt.START, receipt.START + " tampered"),
                         body.replace(receipt.END, receipt.END + "\n" + receipt.END)):
                path.write_bytes(edit.encode())
                with self.assertRaises(ValueError):
                    receipt.verify(job)

    def test_v4_inherits_v3_and_rejects_local_claims_without_behavior(self):
        from tests.test_dependency_assessment import DependencyAssessmentTests
        fixture = DependencyAssessmentTests()
        fixture.setUp()
        row = fixture.row
        fixture.manifest["dependency_no_fetch"] = True
        row["method"] = "local"
        assessment = row["assessment"]
        assessment.pop("sources")
        assessment.update(outcome="affected", finding_id="F-001")
        fixture.draft["findings"] = [{"id": "F-001"}]
        self.assertFalse(fixture.errors())
        fixture.manifest["review_policy"]["version"] = review_policy.VERSION
        self.assertTrue(review_policy.requires_dependency_assessment(fixture.manifest))
        target = "draft.dependency_reviews[0].assessment."
        self.assertIn(target + "behavior_evidence", fixture.errors())
        assessment["behavior_evidence"] = deepcopy(assessment["usage_evidence"])
        self.assertIn(target + "behavior_evidence", fixture.errors())
        assessment["behavior_evidence"] = [dict(assessment["usage_evidence"][0], path="vendor/source.py",
                                                line_start=2, line_end=3)]
        self.assertFalse(fixture.errors())
        assessment["search_ids"] = ["S-0001"]
        assessment.pop("usage_evidence")
        self.assertIn(target + "usage_evidence", fixture.errors())
        row.pop("assessment")
        self.assertIn(target[:-1], fixture.errors())

    def test_old_saved_artifacts_require_a_new_safe_display(self):
        old = {"searches": [{"id": "S-0001", "query": "EXAMPLE", "status": "complete",
                             "output": "fixture.key:1:EXAMPLE_ONLY", "matches": ["fixture.key:1:EXAMPLE_ONLY"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            key = review_runtime.store_view(directory, old)
            with self.assertRaisesRegex(ValueError, "new operation"):
                review_runtime.load_view(directory, key)
            projected = deepcopy(old)
            projected["query"] = projected["searches"][0].pop("query")
            projection = review_runtime.store_view(directory, projected)
            page = review_runtime.store_view(directory, {"artifact": projection, "pointer": "/searches/0/matches",
                                                        "items": ["EXAMPLE_ONLY"], "view_complete": True})
            for artifact in (projection, page):
                with self.assertRaisesRegex(ValueError, "new operation"):
                    review_runtime.load_view(directory, artifact)
            self.assertEqual(review_runtime.canonical(old), (directory / "views" / (key + ".json")).read_bytes())

    def test_replacement_cannot_retarget_saved_references(self):
        draft = {"schema": "merge-reviewer-authoring/v1", "findings": [{"id": "F-001", "title": "a"},
                 {"id": "F-002", "title": "b"}], "dependency_reviews": [
                     {"candidate_id": "D-0001", "assessment": {"finding_id": "F-001"}},
                     {"candidate_id": "D-0002", "package_changes": [{"assessment": {"finding_id": "F-002"}}]}]}
        original = deepcopy(draft)
        self.assertEqual(original, author.draft_candidate(draft, {"findings": []}))
        updates = {"replace_findings": [{"id": "F-001", "title": "b"}]}
        with self.assertRaisesRegex(ValueError, "explicit"):
            author.draft_candidate(draft, updates)
        updates["dependency_reviews"] = [{"candidate_id": "D-0001", "assessment": None},
                                         {"candidate_id": "D-0002", "package_changes": [
                                             {"assessment": {"finding_id": "F-001"}}]}]
        saved = author.draft_candidate(draft, updates)
        self.assertEqual(updates["replace_findings"], saved["findings"])
        self.assertEqual(original, draft)
        with self.assertRaises(ValueError):
            author.draft_candidate(draft, {**updates, "findings": []})
