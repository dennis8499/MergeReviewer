"""Exercise v5 from captured objects through cleanup and a new comparison."""
from pathlib import Path
import unittest
from unittest.mock import patch

from tests.fixtures import ReviewFixture, workspace, workspace_report, review_session, api, git
import review_coordinator as coordination
import review_flow as flow
import review_outcomes
import review_search
import report_receipt


class SummaryCounts(unittest.TestCase):
    def test_conflict_tree_cannot_confirm_fix_and_rename_can_cite_both_sides(self):
        previous = {"id": "F-005", "key": "old", "path": "new.py", "title": "old issue"}
        prev = {"request_id": "prev", "complete": True, "available": True, "findings": [previous]}
        root = dict(repo="R", path="old.py", source="head")
        repo = dict(id="R", path="project", name="service", native={"merge_preview": {"status": "conflicts"}},
                    sources={k: {"ref": k} for k in ("merge-preview", "head", "merge-base", "base")},
                    changed_files=[dict(source="head", path="new.py", old_path="old.py", old_blob="a", new_blob="b")])
        m = dict(selected_repo="R", repositories=[repo], required_coverage=[root], comparison_base=prev,
                 review_policy={"version": "review-agent/v5"})
        left = dict(root, source="merge-base", line_start=1, line_end=1)
        right = dict(left, source="head", path="new.py")
        d = dict(coverage=[dict(root, behavior_required=True, status="reviewed")], impact_coverage=[],
                 findings=[], repository_coverage=[], behavior_checks=[dict(
                     change_id="CH-0001", input="valid", before="off", after="on", verdict="changed",
                     counterevidence="no other case", scenario_source="code-derived", evidence=[left, right])],
                 comparison_reviews=[dict(previous_key="old", verification="confirmed", evidence=[right])])
        errors = []
        def assess():
            return review_outcomes.assess(d, m, lambda entries, _: map(review_outcomes._key, entries),
                {"R"}, lambda *args: errors.append(args), anchors=[])
        derived, gaps = assess()
        self.assertFalse(errors or gaps)
        self.assertEqual(1, derived["comparison_summary"]["counts"]["confirmed_fixed"])
        for empty in review_outcomes.EMPTY_BLOBS:
            repo["changed_files"][0]["old_blob"] = empty
            d["behavior_checks"][0]["evidence"] = [right]
            _, gaps = assess()
            self.assertFalse(errors or gaps)
        d["comparison_reviews"][0]["evidence"] = [dict(right, source="merge-preview")]
        assess()
        self.assertEqual(1, len(errors))
        self.assertIn("current final", errors[0][1])

    def test_follow_up_uses_stable_identity_and_disallows_conflicting_verdicts(self):
        previous = {"id": "F-005", "key": "key", "path": "a", "title": "same issue"}
        prior = dict(request_id="prev", available=True, complete=True, findings=[previous])
        errors = []
        val = review_outcomes._compare(prior, [dict(previous, id="F-001"), dict(previous, id="F-002", key="new")],
                                       {"key": ("review", {})}, lambda *a: errors.append(a))
        self.assertTrue(errors)
        self.assertEqual(1, val["counts"]["still_present"])
        self.assertEqual(1, val["counts"]["added"])
        self.assertEqual("F-001", val["items"][0]["current_id"])

    def test_pending_and_unanswered_dependencies_are_both_visible(self):
        summary = review_outcomes.summary(dict(dependency_reviews=[dict(status="pending")],
            priority_counts={}, observation={}, coverage=[], limitations=[], dependency_count=2,
            remaining_dependencies=[dict(id="D-0002")], affected_repositories=[], comparison_summary=None,
            comparison_index={}))
        self.assertEqual(2, review_outcomes.compact(summary)["dependency_summary"]["pending"])


class Outcomes(ReviewFixture):
    def start(self, previous=None):
        args = flow.parser().parse_args(["start", "--workspace", str(self.repo), "--project", str(self.repo),
            "--runtime-root", str(self.root / "runtime"), "--base", "main", "--head", "feature", "--no-fetch",
            *(["--compare-with", previous] if previous else [])])
        guide = flow.start(args)
        ctx = Path(guide["context_dir"])
        self.addCleanup(review_session.cleanup_session, ctx)
        manifest = workspace.load(ctx)
        draft = self.draft(ctx, manifest)
        draft["schema"] = "merge-reviewer-authoring/v1"
        return guide, ctx, manifest, draft

    def publish(self, guide, ctx, draft):
        root = Path(guide["runtime_root"])
        coordination.atomic(ctx / "draft.json", draft)
        published, code = flow.finish(root, guide["request_id"])
        self.assertEqual(0, code, published)
        self.assertFalse(ctx.exists())
        self.assertEqual(published["review_outcome"], flow.status(root, guide["request_id"])["review_outcome"])
        brief = flow.status_summary(published)["review_outcome"]
        self.assertNotIn("comparison_index", brief)
        self.assertTrue(brief["review_complete"], published["review_outcome"]["gaps"])
        self.assertEqual(1, brief["coverage_summary"]["reviewed"])
        return published

    def test_verified_comparison_survives_cleanup_and_needs_explicit_recheck(self):
        self.commit()
        guide, ctx, m, draft = self.start()
        finding = self.finding(draft, "P2")
        finding.update(symbol="contract", root_cause="removed fallback", scenario="legacy client",
                       explanation="old key is unavailable", fix=finding["recommendation"])
        draft["findings"] = [finding]
        published = self.publish(guide, ctx, draft)
        outcome = published["review_outcome"]
        self.assertEqual(1, outcome["priority_counts"]["P2"])
        self.assertEqual("可以合併", outcome["recommendation"])
        self.assertEqual(0, outcome["dependency_summary"]["pending"])
        index = outcome["comparison_index"]
        self.assertEqual(outcome["comparison_sha256"], coordination.digest(index))
        prior = guide["request_id"]
        key = index["findings"][0]["key"]
        self.assertTrue(key)
        (self.repo / "app.py").write_text("contract = 'old or new'\n", encoding="utf-8")
        git(self.repo, "commit", "-m", "restore compatibility", "--", "app.py")
        guide, ctx, m, draft = self.start(prior)
        self.assertEqual(key, guide["previous_review"]["findings"][0]["key"])
        preview = workspace_report.validate(draft, m, ctx)
        self.assertEqual(1, preview["comparison_summary"]["counts"]["uncertain"])
        seed = workspace.repository(m, m["selected_repo"])
        final = "merge-preview" if "merge-preview" in seed["sources"] else "head"
        evidence = dict(draft["coverage"][0]["evidence"][0], source=final, ref=seed["sources"][final]["ref"])
        draft["comparison_reviews"] = [{"previous_key": key, "verification": "Both keys accepted", "evidence": [evidence]}]
        evidence.update(source="base", ref=seed["sources"]["base"]["ref"])
        self.assertTrue(flow.diagnostics(draft, m, ctx)["errors"])
        evidence.update(source=final, ref=seed["sources"][final]["ref"])
        published = self.publish(guide, ctx, draft)
        self.assertEqual(1, published["review_outcome"]["comparison_summary"]["counts"]["confirmed_fixed"])
        self.assertIn("已複查修正", Path(published["report_path"]).read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            report_receipt.saved_review({"review_outcome": dict(outcome, comparison_index={})})

    def test_behavior_is_required_only_when_identified_and_both_sides_are_fixed(self):
        self.commit()
        guide, ctx, m, draft = self.start()
        row = draft["coverage"][0]
        row["behavior_required"] = True
        self.assertFalse(flow.diagnostics(draft, m, ctx)["ready_for_finish"])
        self.assertFalse(workspace_report.validate(draft, m, ctx)["review_complete"])
        repo = workspace.repository(m, m["selected_repo"])
        example = dict(change_id="CH-0001", input="old client", before="old", after="new",
                       verdict="changed", counterevidence="no other branch", scenario_source="reproduced",
                       evidence=list(row["evidence"]))
        draft["behavior_checks"] = [example]
        self.assertTrue(flow.diagnostics(draft, m, ctx)["errors"])
        example["evidence"].append(dict(row["evidence"][0], source="base", ref=repo["sources"]["base"]["ref"]))
        self.assertTrue(flow.diagnostics(draft, m, ctx)["errors"])
        example["scenario_source"] = "code-derived"
        self.assertTrue(flow.diagnostics(draft, m, ctx)["ready_for_finish"])
        published = self.publish(guide, ctx, draft)
        self.assertEqual(1, published["review_outcome"]["coverage_summary"]["behavior_checks"])
        self.assertIn("業務行為對照", Path(published["report_path"]).read_text(encoding="utf-8"))

    def test_frozen_negative_can_be_reused_but_publication_replays(self):
        self.commit()
        ctx, m = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        repo = workspace.repository(m, m["selected_repo"])
        def search():
            return workspace.search(ctx, m, "never_present", [repo["id"]], api, source_name="head",
                                    change_id="CH-0001", cache=workspace.FixedSearchCache(ctx, api, persistent=True))
        with patch.object(review_search, "_scan", wraps=review_search._scan) as scan:
            first = search()["searches"][0]
            self.assertEqual("complete", first["status"], first)
            search()
            self.assertEqual(1, scan.call_count)
            review_search.evaluate(workspace.FixedSearchCache(ctx, api), m, repo, "head", first["query"], replay=True)
            self.assertEqual(2, scan.call_count)

    def test_related_graph_distinguishes_indirect_and_unverified(self):
        nodes = []
        for i, rid in enumerate(("seed", "billing", "audit")):
            node = dict(id=str(i), repo=rid, source="head", path="x", related_to=[str(i-1)] if i else [],
                        status="reviewed", effect=["related", "affected", "unknown"][i])
            nodes.append(dict(node, evidence=[node]))
        d = dict(impact_coverage=nodes, coverage=[dict(impact_ids=["0"])], findings=[dict(evidence=[nodes[1]])],
                 repository_coverage=[dict(repo=n["repo"], status="related") for n in nodes])
        errors, gaps = [], []
        result = review_outcomes._effects(d, "seed", lambda *a: errors.append(a), gaps)
        self.assertFalse(errors)
        self.assertTrue(gaps)
        self.assertEqual([("direct", "affected"), ("indirect", "unknown")],
                         [(r["relation"], r["effect"]) for r in result])
        d["findings"] = []
        review_outcomes._effects(d, "seed", lambda *a: errors.append(a), [])
        self.assertTrue(errors)
