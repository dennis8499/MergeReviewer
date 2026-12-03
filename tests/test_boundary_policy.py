"""Containment is explicit; exported effects retain ordinary consumer obligations."""
from __future__ import annotations

import copy
from unittest import mock

from tests.fixtures import ReviewFixture, api, workspace, workspace_report
import contract_boundary
import review_diagnostics


class BoundaryTests(ReviewFixture):
    def setUp(self):
        super().setUp()
        self.consumer = self.make_repo("consumer")
        self.commit()

    def local(self):
        context, manifest = self.capture()
        draft = self.draft(context, manifest)
        contract = manifest["changed_contracts"][0]
        contract["search_scope"] = "repo-local"
        manifest["searches"] = []
        for row in draft["repository_coverage"]:
            row["search_ids"] = []
        workspace.save(context, manifest)
        search = workspace.search(context, manifest, contract["symbol"], None, api,
                                  source_name=contract["evidence"]["source"], contract_id=contract["id"])
        draft["boundary_reviews"] = [{"contract_id": contract["id"], "outcome": "contained",
            "reason": "Reviewed local uses and the operation's output; this value remains inside the operation.",
            "evidence": [copy.deepcopy(contract["evidence"])],
            "search_ids": [row["id"] for row in search["searches"]], "boundary_contract_ids": []}]
        return context, manifest, draft

    def test_local_change_completes_without_peer_searches(self):
        context, manifest, draft = self.local()
        self.assertEqual(contract_boundary.POLICY, manifest["contract_scope_policy"])
        self.assertEqual([manifest["selected_repo"]], [s["repo"] for s in manifest["searches"]])
        result = workspace_report.validate(draft, manifest, context)
        self.assertTrue(result["review_complete"])
        self.assertEqual("contained", result["boundary_reviews"][0]["outcome"])

    def test_missing_review_search_or_evidence_cannot_claim_containment(self):
        context, manifest, draft = self.local()
        variants = [("boundary_reviews", []), ("search_ids", []), ("evidence", [])]
        for field, value in variants:
            with self.subTest(field=field):
                bad = copy.deepcopy(draft)
                if field == "boundary_reviews":
                    bad[field] = value
                else:
                    bad["boundary_reviews"][0][field] = value
                with self.assertRaises(workspace_report.DraftValidationError):
                    workspace_report.validate(bad, manifest, context)

    def test_unresolved_local_boundary_preserves_incomplete_result(self):
        context, manifest, draft = self.local()
        draft["boundary_reviews"][0].update(outcome="unresolved", evidence=[], search_ids=[],
                                            reason="The output mapping is still unavailable.")
        result = workspace_report.validate(draft, manifest, context)
        self.assertFalse(result["review_complete"])
        self.assertEqual("incomplete", result["extension_status"])

    def test_new_v2_contracts_must_choose_a_scope(self):
        context, manifest = self.capture(policy="boundary-contracts/v2")
        draft = self.draft(context, manifest)
        parent = manifest["changed_contracts"][0]
        child = copy.deepcopy(parent)
        child.update(id="C-missing-scope", parent_ids=[parent["id"]])
        child.pop("search_scope", None)
        with self.assertRaisesRegex(ValueError, "declare search_scope explicitly"):
            workspace.register_contract(context, manifest, child, api)

    def test_legacy_v2_contract_without_scope_replays_as_workspace(self):
        context, manifest = self.capture(policy="boundary-contracts/v2")
        self.draft(context, manifest)
        contract = copy.deepcopy(manifest["changed_contracts"][0])
        contract.pop("search_scope")
        prefix = {**manifest, "changed_contracts": []}
        checked = workspace.validate_contract(context, prefix, contract, api)
        self.assertNotIn("search_scope", checked)
        self.assertEqual("workspace", contract_boundary.scope(manifest, checked))

    def test_identified_repo_contract_searches_only_named_consumers(self):
        unrelated = self.make_repo("unrelated")
        self.commit("contract = 'new'\n", repository=self.consumer)
        context, manifest = self.capture(policy="boundary-contracts/v2")
        draft = self.draft(context, manifest)
        consumer_id = next(row["id"] for row in manifest["repositories"]
                           if row["path"] == str(self.consumer))
        unrelated_id = next(row["id"] for row in manifest["repositories"]
                            if row["path"] == str(unrelated))
        contract = manifest["changed_contracts"][0]
        contract.update(search_scope="identified-repos", candidate_repos=[consumer_id])
        self.attach_consumer(draft, manifest, self.consumer)
        consumer_searches = [row for row in manifest["searches"] if row["repo"] == consumer_id]
        self.assertGreaterEqual(len({row["query"] for row in consumer_searches}), 2)
        manifest["searches"] = consumer_searches
        for row in draft["repository_coverage"]:
            if row["repo"] == consumer_id:
                row["search_ids"] = [search["id"] for search in consumer_searches]
            elif row["repo"] == unrelated_id:
                row["search_ids"] = []
        workspace.save(context, manifest)
        with self.assertRaisesRegex(ValueError, "identified-repos search is limited"):
            workspace.search(context, manifest, contract["symbol"], [unrelated_id], api,
                             contract_id=contract["id"])
        result = workspace_report.validate(draft, manifest, context)
        self.assertTrue(result["review_complete"])
        self.assertEqual("complete", result["extension_status"])
        self.assertFalse(any(row["repo"] == unrelated_id for row in manifest["searches"]))

    def test_workspace_discovery_connects_indirect_consumer_and_excludes_same_name_notes(self):
        self.commit("publish('orders.created', amountCents)\n")
        self.commit("subscribe('orders.created', totalCents); publish('invoice.ready', recordId)\n",
                    repository=self.consumer)
        downstream = self.make_repo("settlement", {"app.py": "subscribe('invoice.ready', recordId)\n"})
        unrelated = self.make_repo("notes", {"schema.txt": "Historical examples: orders.created amountCents\n"})
        context, manifest = self.capture(policy=contract_boundary.V2_POLICY)
        draft = self.draft(context, manifest)
        parent = manifest["changed_contracts"][0]
        manifest.update(changed_contracts=[], searches=[])
        parent.update(kind="event", symbol="orders.created", search_terms=[
            {"query": "orders.created", "reason": "Changed event payload."},
            {"query": "amountCents", "reason": "New field in the changed payload."},
        ])
        workspace.register_contract(context, manifest, parent, api)
        relay = self.attach_consumer(draft, manifest, self.consumer)
        child = workspace.register_contract(context, manifest, {
            "id": "C-invoice", "parent_ids": [parent["id"]], "root": parent["root"], "kind": "event",
            "symbol": "invoice.ready", "evidence": relay["evidence"][0], "search_scope": "workspace",
            "search_terms": [{"query": "invoice.ready", "reason": "Relay output event."},
                             {"query": "recordId", "reason": "Relay output field."}],
        }, api)
        relay["contract_ids"].append(child["id"])
        consumer = self.attach_consumer(draft, manifest, downstream)
        consumer.update(id="I-settlement", related_to=[relay["id"]], contract_ids=[child["id"]])
        draft["boundary_reviews"][0]["boundary_contract_ids"].append(child["id"])

        unrelated_id = next(row["id"] for row in manifest["repositories"] if row["path"] == str(unrelated))
        for row in draft["repository_coverage"]:
            row["search_ids"] = []
            for contract in manifest["changed_contracts"]:
                if row["repo"] == contract["evidence"]["repo"]:
                    continue
                for term in contract["search_terms"]:
                    found = workspace.search(context, manifest, term["query"], [row["repo"]], api,
                                             contract_id=contract["id"])["searches"][0]
                    row["search_ids"].append(found["id"])
            if row["repo"] == unrelated_id:
                row["reason"] = "Matches are historical notes; no subscription or data flow."
        self.assertTrue(any(row["repo"] == unrelated_id and row["matches"] for row in manifest["searches"]))
        self.assertNotIn(unrelated_id, [node["repo"] for node in draft["impact_coverage"]])

        result = workspace_report.validate(draft, manifest, context)
        self.assertTrue(result["review_complete"])
        states = {row["repo"]: row["status"] for row in result["repository_coverage"]}
        self.assertEqual("related", states[relay["repo"]])
        self.assertEqual("related", states[consumer["repo"]])
        self.assertEqual("not-related", states[unrelated_id])
        consumer["related_to"] = []
        with self.assertRaisesRegex(workspace_report.DraftValidationError, "disconnected"):
            workspace_report.validate(draft, manifest, context)

    def test_missing_identified_consumer_remains_an_explicit_gap(self):
        unrelated = self.make_repo("unrelated")
        context, manifest = self.capture(policy="boundary-contracts/v2")
        draft = self.draft(context, manifest)
        unrelated_id = next(row["id"] for row in manifest["repositories"]
                            if row["path"] == str(unrelated))
        contract = manifest["changed_contracts"][0]
        contract.update(search_scope="identified-repos", candidate_repos=[])
        manifest["searches"] = []
        for row in draft["repository_coverage"]:
            row["search_ids"] = []
        review = draft["boundary_reviews"][0]
        review.update(outcome="unresolved",
                      reason="A required consumer is identified, but its implementation was not supplied.",
                      evidence=[], search_ids=[], boundary_contract_ids=[contract["id"]])
        workspace.save(context, manifest)
        result = workspace_report.validate(draft, manifest, context)
        self.assertFalse(result["review_complete"])
        self.assertEqual("incomplete", result["extension_status"])
        self.assertIn("required consumer", " ".join(result["limitations"]))
        self.assertFalse(any(row["repo"] == unrelated_id for row in manifest["searches"]))

    def export(self, context, manifest, draft):
        parent = manifest["changed_contracts"][0]
        child = workspace.register_contract(context, manifest, {
            "id": "C-output", "root": parent["root"], "kind": "data", "symbol": "new",
            "parent_ids": [parent["id"]], "search_scope": "workspace",
            "evidence": copy.deepcopy(parent["evidence"]),
            "search_terms": [{"query": "new", "reason": "Serialized output value."},
                             {"query": "contract = 'new'", "reason": "Output mapping."}]}, api)
        draft["impact_coverage"][0]["contract_ids"].append(child["id"])
        for row in draft["repository_coverage"]:
            if row["repo"] == parent["evidence"]["repo"]:
                continue
            for term in child["search_terms"]:
                result = workspace.search(context, manifest, term["query"], [row["repo"]], api, contract_id=child["id"])
                row["search_ids"].extend(s["id"] for s in result["searches"])
        return child

    def test_internal_change_exported_as_payload_keeps_workspace_obligations(self):
        context, manifest, draft = self.local()
        child = self.export(context, manifest, draft)
        with self.assertRaisesRegex(ValueError, "hide workspace descendants"):
            workspace_report.validate(draft, manifest, context)
        draft["boundary_reviews"][0].update(outcome="propagates", boundary_contract_ids=[child["id"]],
                                            reason="The local value determines the serialized payload.")
        self.assertTrue(workspace_report.validate(draft, manifest, context)["review_complete"])
        draft["repository_coverage"][1]["search_ids"] = []
        with self.assertRaisesRegex(ValueError, "completed searches"):
            workspace_report.validate(draft, manifest, context)

    def test_propagation_requires_workspace_descendant(self):
        context, manifest, draft = self.local()
        draft["boundary_reviews"][0].update(outcome="propagates", boundary_contract_ids=["missing"])
        with self.assertRaisesRegex(ValueError, "workspace descendant"):
            workspace_report.validate(draft, manifest, context)

    def test_legacy_context_retains_matrix_and_unknown_policy_is_rejected(self):
        context, manifest, draft = self.local()
        manifest.pop("contract_scope_policy")
        draft.pop("boundary_reviews")
        with self.assertRaisesRegex(ValueError, "completed searches"):
            workspace_report.validate(draft, manifest, context)
        manifest["contract_scope_policy"] = "future-policy"
        workspace.save(context, manifest)
        with self.assertRaisesRegex(ValueError, "unsupported contract scope policy"):
            workspace.load(context)

    def test_local_search_cannot_be_spread_to_peers(self):
        context, manifest, _ = self.local()
        peer = next(r["id"] for r in manifest["repositories"] if r["id"] != manifest["selected_repo"])
        with self.assertRaisesRegex(ValueError, "only their evidence Repo"):
            workspace.search(context, manifest, "contract", [peer], api, contract_id="C-001")

    def test_diagnostics_collects_independent_errors_without_git(self):
        _, manifest, draft = self.local()
        draft["report_layout"] = "engineering-review/v1"
        draft["summary"] = ""
        draft["boundary_reviews"][0]["search_ids"] = []
        draft["repository_coverage"].pop()
        with mock.patch.object(api, "run_git", side_effect=AssertionError("check ran Git")), \
             mock.patch.object(api, "run_git_capture", side_effect=AssertionError("check ran Git")):
            result = review_diagnostics.inspect(draft, manifest)
        self.assertEqual(0, result["git_commands"])
        self.assertGreaterEqual(len(result["errors"]), 3)
        self.assertFalse(result["ready_for_finish"])
