"""Exercise the installed compact/v3 validation path using isolated Git objects."""
from copy import deepcopy
from unittest.mock import patch
import unittest

from tests.fixtures import ReviewFixture, api, git, workspace, workspace_report
import review_author_operation as author
import review_content
import review_flow as flow
import review_hunks
import review_policy
import review_search


class ConsistencyTests(unittest.TestCase):
    def test_deleted_lines_need_the_real_left_source_when_the_mode_differs(self):
        entry = dict(path="x.sh", kind="blob", blob_sha="f" * 40, mode="100644")
        base = dict(entry, mode="100755")
        repo = dict(id="R", sources={"base": {"files": [base]}, "merge-base": {"files": [entry]}})
        m = dict(selected_repo="R", repositories=[repo],
                 required_coverage=[dict(repo="R", source="head", path="x.sh")],
                 coverage_requirements=[dict(ranges=[["merge-base", "x.sh", entry["blob_sha"], 2, 2]])])
        self.assertEqual(["base", "merge-base"], [item["source"] for item in flow.initial_read_requests(m)
                                                 if item["op"] == "read"])
        base["mode"] = entry["mode"]
        self.assertEqual(["base"], [item["source"] for item in flow.initial_read_requests(m)
                                    if item["op"] == "read"])

    def test_cached_patch_preserves_git_lines_for_bare_cr(self):
        cache = review_content.DisplayCache()
        raw = b"first\rsecond\nthird\n"
        for attempt in range(2):
            self.assertEqual([r"first\rsecond", "third"], review_search._patch_text(raw, "x.txt", cache))
        self.assertEqual(1, len(cache.items))

    def test_linked_edit_requires_reconfirmation_for_both_update_modes(self):
        link = {"finding_id": "F-001"}
        for field, value in (("assessment", link), ("package_changes", [{"assessment": link}])):
            draft = {"schema": "merge-reviewer-authoring/v1", "findings": [{"id": "F-001", "title": "old"}],
                     "dependency_reviews": [{"candidate_id": "D-0001", field: value}]}
            original = deepcopy(draft)
            for key in ("findings", "replace_findings"):
                updates = {key: [{"id": "F-001", "title": "new"}]}
                with self.assertRaisesRegex(ValueError, "explicit"):
                    author.draft_candidate(draft, updates)
                self.assertEqual(draft, original)
                self.assertEqual("new", author.draft_candidate(draft, {
                    **updates, "dependency_reviews": draft["dependency_reviews"]})["findings"][0]["title"])
            self.assertEqual(original, author.draft_candidate(draft, {"findings": [{"id": "F-001"}]}))

    def test_plain_mz_identifier_is_text(self):
        self.assertEqual(["MZOrder.submit();"], review_content.decode_source(b"MZOrder.submit();\n", "order.ts")[0])
        self.assertIsNone(review_content.decode_source(b"MZ\x00\x01", "binary")[0])
        for binary in ("new\n".encode("utf-32"), "a\0b".encode("utf-16"), "\x07\x08".encode("utf-16")):
            self.assertIsNone(review_content.decode_source(binary, "source.txt")[0])

    def test_previous_policy_does_not_require_v5(self):
        old = {"review_policy": {"version": "review-agent/v4", "search_format": review_policy.SEARCH_FORMAT}}
        self.assertTrue(review_policy.requires_verified_evidence(old))
        self.assertFalse(review_policy.requires_coverage(old))
        self.assertTrue(review_policy.requires_coverage({"review_policy": {"version": "review-agent/v5"}}))
        self.assertEqual("review-agent/v6", review_policy.VERSION)


class CoverageFixture(ReviewFixture):
    def change(self, pairs):
        git(self.repo, "config", "core.autocrlf", "false")
        git(self.repo, "switch", "main")
        for i in range(2):
            for name, pair in pairs.items():
                (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / name).write_bytes(pair[i])
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-m", "revision")
            if not i:
                git(self.repo, "switch", "feature")
                git(self.repo, "merge", "--ff-only", "main")
        self.ctx, self.m = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        self.repo_id = self.m["selected_repo"]
        self.d = self.draft(self.ctx, self.m)
        self.d["report_layout"] = "engineering-review/v1"

    def check(self):
        return flow.diagnostics(self.d, self.m, self.ctx)

    def finish(self):
        return workspace_report.validate(self.d, self.m, self.ctx)

    def read(self, name, **kw):
        return dict(op="read", id="sample", path=name, repo=self.repo_id, source="head", **kw)


class CoverageTests(CoverageFixture):
    def test_unknown_bytes_or_binary_metadata_never_approve(self):
        self.change({"some.txt": (b"old\n", b"new\xff\n"), "payload.bin": (b"one\n", b"two\n")})
        for schema in ("merge-reviewer-authoring/v1", "merge-reviewer-workspace-result/v3"):
            self.d["schema"] = schema
            for row in self.d["coverage"]:
                row["evidence"][0].pop("line_start", None)
                row["evidence"][0].pop("line_end", None)
            self.assertFalse(self.check()["ready_for_finish"])
            self.assertFalse(self.finish()["review_complete"])

    def test_utf16_is_valid_text_for_review_and_finding(self):
        self.change({"wide.txt": ("one\n".encode("utf-16"), "two\n".encode("utf-16"))})
        row, = self.d["coverage"]
        repo = workspace.repository(self.m, self.repo_id)
        row.update(status="reviewed", evidence=[dict(repo=self.repo_id, source="head",
                   ref=repo["sources"]["head"]["ref"], path="wide.txt", line_start=1, line_end=1)])
        finding = self.finding(self.d)
        self.d.update(schema="merge-reviewer-authoring/v1", findings=[dict(finding, scenario="case",
                      explanation="reason", fix=finding["recommendation"])])
        self.assertTrue(self.check()["ready_for_finish"])
        self.assertTrue(self.finish()["review_complete"])

    def test_each_changed_window_needs_observation(self):
        body = b"header\n" + b"unused\n" * 90 + b"total = x * .75\n"
        self.change({"app.py": (body, body.replace(b"x * .75", b"x - 25"))})
        self.assertFalse(self.check()["ready_for_finish"])
        self.assertFalse(self.finish()["review_complete"])
        self.assertTrue(workspace.ordered_step(self.ctx, self.m, [
            self.read("app.py", line_start=92, line_end=92)], api)["complete"])
        self.assertTrue(self.check()["ready_for_finish"])
        self.assertTrue(self.finish()["review_complete"])

    def test_duplicate_detected_without_git(self):
        self.change({"app.py": (b"old\n", b"new\n")})
        f = self.finding(self.d)
        f.update(scenario="test", explanation="test", fix=f["recommendation"])
        self.d.update(schema="merge-reviewer-authoring/v1", findings=[f, dict(f, id="F-002")])
        status = self.check()
        self.assertEqual(0, status["git_commands"])
        self.assertTrue(any("duplicate finding" in e["message"] for e in status["errors"]))

    def test_chinese_and_space_paths_and_repeated_windows(self):
        before = b"".join(b"line %d\n" % i for i in range(1, 1001))
        after = before
        for n in range(50, 1001, 100):
            after = after.replace(b"line %d\n" % n, b"changed %d\n" % n)
        self.change({path: (before, after) for path in ("a file.txt", "金額.txt", "app.py")})
        expected = flow.initial_read_requests(self.m)
        requests = review_hunks.initial_read_requests(self.ctx, self.m, expected)
        reads = [row for row in requests if row["op"] == "read"]
        self.assertEqual(90, len(reads))
        with patch.object(review_content, "redact_lines", wraps=review_content.redact_lines) as redact:
            result = workspace.ordered_step(self.ctx, self.m, reads, api)
            self.assertTrue(result["complete"], result.get("error"))
            self.assertEqual(6, redact.call_count)
            self.assertTrue(all(len(op["result"]["lines"]) == 47 for op in result["operations"]))
