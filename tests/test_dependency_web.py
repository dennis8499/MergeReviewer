"""Synthetic native CLI events for offline CI. Real CLI runs live in web_search_acceptance."""
import copy
import json
from pathlib import Path
import unittest
from unittest import mock

from tests.fixtures import ReviewFixture, api, workspace, workspace_report
from tests.support import run_git as git
import dependency_public as public
import dependency_web_cli as cli
import report_receipt
import review_authoring
import review_coordinator as coordination
import review_flow as flow
import review_policy
import review_runtime
import review_web


INDEX = "--index-url https://pypi.org/simple\n"
URL = "https://github.com/encode/httpx/releases/tag/"


def event(kind, results, **action):
    return {"type": "item.completed", "item": {"type": "web_search", "id": kind,
            "action": {"type": kind, **action}, "results": results}}


def hit(url):
    return {"type": "text_result", "url": url, "title": "Release"}


def stream(*events):
    return "\n".join(json.dumps(e) for e in (*events, {"type": "turn.completed"})).encode()


def fake(targets):
    versions = [t["version"] for t in targets]
    return stream(event("search", [hit(URL + versions[0])], queries=["httpx " + v for v in versions]),
                  event("open_page", [hit(URL + v) for v in versions], url=URL + versions[0]))


class NativeEvents(unittest.TestCase):
    def test_completed_search_and_successful_matching_page_are_both_required(self):
        target = {"package": "httpx", "ecosystem": "python", "version": "0.28.0"}
        good = event("search", [hit(URL + "0.28.0")], query="httpx 0.28.0")
        page = event("open_page", [hit(URL + "0.28.0")], url=URL + "0.28.0")
        for events in ([], [page], [good], [page, good], [{**good, "type": "item.started"}, page],
                       [event("search", [], query="httpx 0.28.0"), page],
                       [event("search", [hit(URL)], query="other 0.28.0"), page],
                       [event("search", [hit(URL)], query="httpx 0.28.01"), page],
                       [good, event("open_page", [{"title": "Internal Error", "url": URL + "0.28.0",
                                                 "type": "text_result"}])],
                       [good, event("open_page", [hit(URL + "0.27.2"), hit("https://pypi.org/project/httpx/0.28.0/"),
                                                  hit("https://github.com/unrelated/httpx/releases/tag/0.28.0")])]):
            self.assertTrue(cli.parse(stream(*events), [target])[0]["reason"], events)
        self.assertFalse(cli.parse(stream(good, page), [target])[0]["reason"])
        for raw in (b"{}", b"broken", stream({"type": "turn.failed"})):
            with self.assertRaises(ValueError):
                cli.parse(raw, [target])

    def test_no_free_form_input_or_sensitive_values(self):
        self.assertNotIn("PRIVATE", cli._prompt([{"ecosystem": "python", "package": "httpx",
                          "version": "0.28.0", "path": "PRIVATE", "query": "PRIVATE"}]))
        for url in ("http://github.com", "https://user:token@github.com/a", "https://127.0.0.1/x",
                    "https://server.internal/a", "https://github.com/encode/httpx/../fake"):
            self.assertFalse(cli.canonical_url(url))
        self.assertFalse(public._pypi_source(INDEX + "--extra-index-url https://private.example\n"))
        self.assertFalse(public._nuget_source('<configuration><packageSources><clear/>'
                        '<add value="https://api.nuget.org/v3/index.json"/><add value="x"/></packageSources></configuration>'))

    def test_legacy_versions_keep_their_policy(self):
        for version in review_policy.SUPPORTED_VERSIONS[:-1]:
            self.assertFalse(review_policy.requires_web_evidence({"review_policy": {"version": version}}))

    def test_explicit_public_sources_require_consistent_fixed_inputs(self):
        body = '[[package]]\nname = "httpx"\nversion = "0.28.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        self.assertTrue(public._registry_lock(body, "uv.lock", "httpx", "0.28.0"))
        self.assertFalse(public._registry_lock(body.replace("pypi.org", "internal"), "uv.lock", "httpx", "0.28.0"))
        self.assertFalse(public._pypi_source(INDEX + "-r other.txt\n"))
        base = {"version": "1.0.0", "resolved": "https://registry.npmjs.org/abc/-/abc-1.0.0.tgz"}
        for edit in ({"link": True}, {"name": "other"}, {"resolved": "https://registry.npmjs.org/abc/-/other.tgz"}):
            self.assertFalse(public._npm_source({"packages": {"node_modules/abc": {**base, **edit}}}, "abc", "1.0.0"))
        data = public.PublicInputs({}, None)
        data.paths["base"] = {public.MAP}
        data.paths["head"] = {public.MAP}
        data.texts["head", public.MAP] = '{"python":{"httpx":{"repository":"encode/httpx"}}}'
        data.texts["base", public.MAP] = "{}"
        self.assertIsNone(data.mapped("head", "python", "httpx"))
        data.texts["base", public.MAP] = data.texts["head", public.MAP]
        self.assertEqual("encode/httpx", data.mapped("head", "python", "httpx")["publisher"])
        data.paths["head"].add(".gitlab-ci.yml")
        data.texts["head", ".gitlab-ci.yml"] = "PIP_EXTRA_INDEX_URL: https://private.example"
        self.assertTrue(data.overridden("head", "python"))

    def test_lookup_inputs_bind_package_and_version_and_do_not_promote_nuget_minimum(self):
        data = public.PublicInputs({}, None)
        data.paths["base"] = {"package.json", "App.csproj"}
        data.texts["base", "package.json"] = '{"dependencies":{"axios":"1.7.8","other":"1.7.9"}}'
        data.texts["base", "App.csproj"] = '<Project><PackageReference Include="X" Version="1.2.3"/></Project>'
        for eco in ("npm", "python"):
            with self.assertRaises(ValueError):
                review_web._declaration(data, eco, "axios", "1.7.9", "base", "package.json")
        self.assertEqual("pinned", review_web._declaration(data, "npm", "axios", "1.7.8", "base", "package.json")["basis"])
        self.assertEqual("unresolved", review_web._declaration(data, "nuget", "X", "1.2.3", "base", "App.csproj")["basis"])

    def test_failed_or_empty_page_and_cross_publisher_metadata_do_not_count(self):
        target = {"package": "httpx", "ecosystem": "python", "version": "0.28.0", "docs_host": "pypi.org"}
        good = event("search", [hit(URL + "0.28.0")], query="httpx 0.28.0")
        for page in (dict(hit(URL + "0.28.0"), status="failed"), dict(hit(URL + "0.28.0"), title=" "),
                     hit("https://pypi.org/project/httpx/0.28.0/")):
            self.assertEqual("missing-original", cli.parse(stream(good, event("open_page", [page])), [target])[0]["reason"])
        page = event("find_in_page", [hit(URL + "0.28.0")])
        self.assertFalse(cli.parse(stream(good, page), [target])[0]["reason"])

    def test_file_registration_and_citations_bind_each_side_to_the_declaration(self):
        data = public.PublicInputs({}, None)
        candidate = {"id": "D-0001", "kind": "file", "ecosystem": "python", "sources": ["base", "head"],
                     "paths": ["requirements.txt"]}
        for source, version in zip(candidate["sources"], ("0.27.2", "0.28.0")):
            data.paths[source] = {"requirements.txt"}
            data.texts[source, "requirements.txt"] = INDEX + "httpx==" + version
        manifest = {"dependency_candidates": [candidate], "dependency_no_fetch": False,
                    "review_policy": {"version": review_policy.WEB_VERSION}}
        item = {"candidate_id": "D-0001", "package": "httpx", "before_version": "0.27.2", "after_version": "0.28.0"}
        tasks, usage = review_web._extra(data, manifest, item)
        self.assertIsNone(usage)
        self.assertEqual(["public", "public"], [t["state"] for t in tasks])
        for bad in ({"path": "other.txt"}, {"before_version": "0.28.0"}, {"query": "free text"}):
            with self.assertRaises(ValueError):
                review_web._extra(data, manifest, {**item, **bad})
        records = {public.identity(t): {"id": "W-" + t["version"], "attempts": [a]}
                   for t, a in zip(tasks, cli.parse(fake(tasks), tasks))}
        web = review_web.describe(tasks, records)
        manifest["web_search_evidence"] = web
        assessment = {"origin": "public", "web_evidence_ids": [r["web_evidence_id"] for r in web],
                      "sources": [{"url": URL + t["version"]} for t in tasks]}
        detail = {**item, "assessment": assessment}
        row = {"status": "reviewed", "package_changes": [detail]}
        self.assertEqual([], list(review_web.validation_errors(row, candidate, manifest, "review")))
        detail.pop("before_version")
        self.assertTrue(list(review_web.validation_errors(row, candidate, manifest, "review")))


class WebFixture(ReviewFixture):
    def draft(self, context, manifest):
        return {**super().draft(context, manifest), "report_layout": "engineering-review/v1"}

    def begin(self, before=None, after=None, offline=False):
        before = before or {"requirements.txt": INDEX + "httpx==0.27.2\n", "app.py": "import httpx\n"}
        after = after or {"requirements.txt": INDEX + "httpx==0.28.0\n"}
        git(self.repo, "switch", "main")
        for path, body in before.items():
            self.commit(body, path)
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        for path, body in after.items():
            self.commit(body, path)
        args = ["start", "--workspace", str(self.repo), "--project", str(self.repo), "--base", "main",
                "--head", "feature", "--runtime-root", str(self.root / "r")]
        self.started = flow.start(flow.parser().parse_args(args + (["--no-fetch"] if offline else [])))
        self.context = Path(self.started["context_dir"])
        self.runtime = Path(self.started["runtime_root"])
        self.request = self.started["request_id"]
        self.seed = self.started.get("initial_hunk_reads_file", self.started["initial_reads_file"])
        return self.started["web_search_plan"]

    def run_seed(self):
        result = flow.step(self.runtime, self.request, None, requests_file=Path(self.seed))
        self.assertTrue(result["complete"], result.get("error"))
        self.manifest = workspace.load(self.context)
        self.ledger = review_web._load(self.context, self.manifest)
        return self.ledger["records"]

    def ref(self, path, line):
        repo = self.manifest["repositories"][0]
        return {"repo": repo["id"], "source": "merge-preview", "ref": repo["sources"]["merge-preview"]["ref"],
                "path": path, "line_start": line, "line_end": line}

    def reviewed(self):
        records = self.ledger["records"]
        draft = self.draft(self.context, self.manifest)
        draft["dependency_reviews"] = [{"candidate_id": "D-0001", "status": "reviewed", "method": "upstream",
            "reason": "Fixture imports the package only.", "evidence": [self.ref("requirements.txt", 2)],
            "assessment": {"origin": "public", "outcome": "not-affected", "trigger": "import httpx",
                           "usage_evidence": [self.ref("app.py", 1)],
                           "web_evidence_ids": [r["id"] for r in records.values()],
                           "sources": [{"url": r["attempts"][-1]["pages"][0]["url"],
                                        "kind": "release-notes", "scope": "import usage"}
                                       for r in records.values()]}}]
        return draft


class WebFlow(WebFixture):
    def test_batch_bound_and_deduplication_across_projects_and_repeat_steps(self):
        before = {f"{i}/requirements.txt": INDEX + f"httpx==0.2{i}.0\n" for i in range(6)}
        after = {path: INDEX + "httpx==0.28.0\n" for path in before}
        self.assertEqual(12, len(self.begin(before, after)))
        with mock.patch.object(cli, "_invoke", side_effect=fake) as invoke:
            self.assertEqual(7, len(self.run_seed()))
            self.assertEqual([5, 2], [len(c.args[0]) for c in invoke.call_args_list])
            view = review_web.execute(self.context, self.manifest, [], api)
            self.assertEqual(2, invoke.call_count)
            self.assertEqual({"required": 7, "verified": 7, "pending": 0},
                             review_web.summary(view["web_search_evidence"]))

    def test_skipping_seed_cannot_be_disguised_as_local_or_satisfied_by_draft_events(self):
        self.begin()
        self.manifest = workspace.load(self.context)
        self.ledger = {"records": {}}
        draft = self.reviewed()
        row = draft["dependency_reviews"][0]
        draft["web_search_evidence"] = [{**r, "verified": True} for r in self.started["web_search_plan"]]
        row["assessment"].update(web_search_unavailable_reason="unavailable", version_independent=True)
        row["method"] = "local"
        coordination.atomic(self.context / "draft.json", draft)
        with mock.patch.object(cli, "_invoke") as invoke:
            checked, code = flow.check(self.runtime, self.request)
            self.assertEqual(3, code)
            self.assertTrue(any("web_evidence_ids" in e["pointer"] for e in checked["errors"]))
            with self.assertRaises(ValueError):
                workspace_report.validate(draft, self.manifest, self.context)
            self.assertNotEqual(0, flow.finish(self.runtime, self.request)[1])
            invoke.assert_not_called()

    def test_manual_lookup_uses_same_ledger_and_rejects_an_unrelated_version_at_author(self):
        self.begin()
        self.manifest = workspace.load(self.context)
        with mock.patch.object(cli, "_invoke", side_effect=fake) as run:
            review_web.execute(self.context, self.manifest, [], api)
            self.run_seed()
            run.assert_called_once()
        draft = self.reviewed()
        rows = draft.pop("dependency_reviews")
        draft["schema"] = review_authoring.SCHEMA
        path = self.context / "draft.json"
        coordination.atomic(path, draft)
        operation = {"id": "bad-web", "op": "author", "expected_draft_sha256": coordination.file_digest(path),
                     "updates": {"dependency_reviews": rows}}
        other = rows[0]["assessment"]["web_evidence_ids"].pop()
        rejected = flow.step(self.runtime, self.request, [operation])
        self.assertFalse(rejected["complete"])
        self.assertIn("web_evidence_ids", rejected["error"])
        rows[0]["assessment"]["web_evidence_ids"].append(other)
        accepted = flow.step(self.runtime, self.request, [{**operation, "id": "good-web"}])
        self.assertTrue(accepted["complete"], accepted.get("error"))

    def test_automatic_batch_and_native_manual_publication(self):
        with mock.patch.object(cli, "_invoke", side_effect=fake) as run:
            plan = self.begin()
            self.assertEqual(["public", "public"], [r["state"] for r in plan])
            run.assert_not_called()
            self.assertEqual(2, len(self.run_seed()))
            self.run_seed()
            self.assertEqual(1, run.call_count)
            draft = self.reviewed()
            for key, bad in (("web_evidence_ids", []), ("web_evidence_ids", ["W-other-request"]),
                             ("sources", [{"kind": "release-notes", "scope": "fake", "url": URL + "0.10.0"}])):
                modified = copy.deepcopy(draft)
                modified["dependency_reviews"][0]["assessment"][key] = bad
                coordination.atomic(self.context / "draft.json", modified)
                self.assertEqual(3, flow.check(self.runtime, self.request)[1])
                with self.assertRaises(ValueError):
                    workspace_report.validate(modified, self.manifest, self.context)
            coordination.atomic(self.context / "draft.json", draft)
            checked, code = flow.check(self.runtime, self.request)
            self.assertEqual(0, code, checked.get("errors"))
            result, code = flow.finish(self.runtime, self.request)
            self.assertEqual(0, code, result)
            self.assertTrue(result["review_outcome"]["review_complete"])
            report = Path(result["report_path"]).read_text(encoding="utf-8")
            self.assertIn("套件 Web Search 查核", report)
            self.assertIn("httpx 0.28.0", report)
            status = flow.status(self.runtime, self.request, summary=True)
            self.assertEqual(2, status["review_outcome"]["dependency_summary"]["web_search"]["verified"])
            tampered = copy.deepcopy(result["review_outcome"])
            tampered["web_search_evidence"][0]["attempts"][0]["pages"].clear()
            with self.assertRaises(ValueError):
                report_receipt.saved_review({"review_outcome": tampered})
            self.assertEqual(1, run.call_count)

    def test_only_retry_unverified_version_then_publish_pending(self):
        self.begin()
        with mock.patch.object(cli, "_invoke", side_effect=[fake([{"version": "0.27.2"}]), TimeoutError()]) as run:
            self.run_seed()
            self.assertEqual([2, 1], [len(call.args[0]) for call in run.call_args_list])
            self.assertEqual("0.28.0", run.call_args_list[1].args[0][0]["version"])
            self.run_seed()
            self.assertEqual(2, run.call_count)
        coordination.atomic(self.context / "draft.json", self.draft(self.context, self.manifest))
        checked, code = flow.check(self.runtime, self.request)
        self.assertEqual(3, code)
        self.assertFalse(checked["expected_outcome"]["review_complete"])
        self.assertEqual(1, checked["remaining_counts"]["pending_confirmation_count"])
        result, code = flow.finish(self.runtime, self.request)
        self.assertEqual(0, code, result)
        outcome = result["review_outcome"]
        self.assertEqual(1, outcome["pending_confirmation_count"])
        self.assertNotEqual("可以合併", outcome["recommendation"])
        self.assertEqual(1, outcome["dependency_summary"]["web_search"]["pending"])

    def test_ledger_tampering_and_replay_are_rejected(self):
        self.begin()
        with mock.patch.object(cli, "_invoke", side_effect=fake):
            self.run_seed()
        owner_path = review_policy._owner_path(self.context)
        owner = coordination.read_json(owner_path)
        first = next(iter(self.ledger["records"].values()))
        first["attempts"][0]["pages"].clear()
        coordination.atomic(owner_path, {**owner, "web_search_artifact": review_runtime.store_view(self.context, self.ledger)})
        with self.assertRaisesRegex(ValueError, "hash"):
            review_web._load(self.context, self.manifest)
        coordination.atomic(owner_path, {**owner, "token": "new-session"})
        with self.assertRaisesRegex(ValueError, "different request"):
            review_web._load(self.context, self.manifest)
        coordination.atomic(owner_path, owner)

    def test_offline_cannot_force_web(self):
        with mock.patch.object(cli, "_invoke") as run:
            self.assertEqual([], self.begin(offline=True))
            self.run_seed()
            with self.assertRaisesRegex(ValueError, "disabled"):
                review_web.execute(self.context, self.manifest, [], api)
            run.assert_not_called()

    def test_unproven_origin_never_contacts_cli_or_accepts_url(self):
        self.begin({"requirements.txt": "httpx==0.27.2\n"}, {"requirements.txt": "httpx==0.28.0\n"})
        with mock.patch.object(cli, "_invoke") as run:
            self.run_seed()
            review_web.execute(self.context, self.manifest, [], api)
            run.assert_not_called()
        draft = self.reviewed()
        draft["dependency_reviews"][0]["assessment"]["sources"] = [
            {"kind": "release-notes", "scope": "httpx", "url": URL + "0.28.0"}]
        self.assertTrue(flow.diagnostics(draft, self.manifest, self.context)["errors"])

    def test_usage_registers_new_obligation(self):
        self.begin({"requirements.txt": INDEX + "httpx==0.28.0\n"}, {"app.py": "import httpx\n"})
        self.run_seed()
        item = {"change_id": "CH-0001", "line": 1, "path": "requirements.txt", "ecosystem": "python",
                "package": "httpx", "version": "0.28.0"}
        with mock.patch.object(cli, "_invoke", side_effect=fake) as run:
            result = flow.step(self.runtime, self.request, [{"id": "use", "op": "dependency-web-search", "items": [item]}])
            self.assertTrue(result["complete"], result.get("error"))
            run.assert_called_once()
            with self.assertRaises(ValueError):
                review_web.execute(self.context, self.manifest, [{**item, "package": "internal"}], api)
        self.manifest = workspace.load(self.context)
        draft = self.draft(self.context, self.manifest)
        validated = workspace_report.validate(draft, self.manifest, self.context)
        self.assertFalse(validated["review_complete"])
        self.assertTrue(validated["remaining_dependencies"][0]["id"].startswith("U-"))
        self.ledger = review_web._load(self.context, self.manifest)
        draft = self.reviewed()
        draft["dependency_reviews"][0]["candidate_id"] = validated["remaining_dependencies"][0]["id"]
        self.assertTrue(workspace_report.validate(draft, self.manifest, self.context)["review_complete"])
