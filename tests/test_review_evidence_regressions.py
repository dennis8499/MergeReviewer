"""End-to-end regressions for the frozen v4 review and publication rules."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.fixtures import ReviewFixture, api, git, review_session, workspace, workspace_report as report
import report_receipt as receipt
import review_coordinator as coordination
import review_flow as flow
import review_policy
import review_search


class ReviewEvidenceTests(ReviewFixture):
    def capture_local(self):
        return self.capture("--no-fetch", workspace_root=self.repo)

    def record(self, manifest):
        return workspace.repository(manifest, manifest["selected_repo"])

    def cite(self, manifest, source, path, line):
        repo = self.record(manifest)
        return {"repo": repo["id"], "source": source, "ref": repo["sources"][source]["ref"],
                "path": path, "line_start": line, "line_end": line}

    def save_files(self, files):
        for path, data in files.items():
            (self.repo / path).write_bytes(data)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "fixture")

    def branch_from_main(self):
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")

    def test_r01_patch_displays_both_public_sides_and_masks_private_source(self):
        git(self.repo, "config", "diff.noprefix", "true")
        self.save_files({"app.py": b"contract = 'new'\n", "fixture.key": b"PRIVATE_EXAMPLE\n"})
        ctx, manifest = self.capture_local()
        repo = self.record(manifest)
        op = {"id": "diff", "op": "patch", "repo": repo["id"], "path": repo["patches"][0]}
        value = workspace.ordered_step(ctx, manifest, [op], api)
        lines = [row["text"] for row in value["operations"][0]["result"]["lines"]]
        self.assertIn("-contract = 'old'", lines)
        self.assertIn("+contract = 'new'", lines)
        self.assertNotIn("PRIVATE_EXAMPLE", str(lines))
        for row in lines:
            if row.startswith("index "):
                ids = row.split()[1].split("..")
                self.assertTrue(all(len(oid) == len(repo["sources"]["head"]["ref"]) for oid in ids))

    def test_r02_replay_when_only_one_of_two_queries_can_be_verified(self):
        self.save_files({"some name.txt": b"other_hit needle here\n", "skipped.dat": b"other_hit\n"})
        ctx, manifest = self.capture_local()
        rid = manifest["selected_repo"]
        queries = [{"query": query, "repo": [rid]} for query in ("needle", "other_hit")]
        settings = {"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
                    "GIT_CONFIG_KEY_1": "grep.column", "GIT_CONFIG_VALUE_1": "true",
                    "GIT_CONFIG_KEY_2": "color.grep", "GIT_CONFIG_VALUE_2": "always"}
        with patch.dict("os.environ", settings):
            value = workspace.batch_search(ctx, manifest, queries, api)["searches"]
        self.assertEqual(["complete", "unresolved"], [r["status"] for r in value])
        report.validate_captured_evidence(manifest, ctx)
        single = workspace.search(ctx, manifest, "needle", [rid], api)["searches"][0]
        self.assertEqual(single["native_sha256"], value[0]["native_sha256"])
        manifest["searches"][0]["native_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "ledger differs"):
            report.validate_captured_evidence(manifest, ctx)

    def test_r03_preexisting_change_is_not_an_effective_finding(self):
        git(self.repo, "switch", "main")
        self.save_files({"app.py": b"shared = 1\n"})
        git(self.repo, "switch", "feature")
        self.commit("shared = 1\n")
        self.commit("real = 1\n", "real.py")
        ctx, manifest = self.capture_local()
        self.assertIn("app.py", {row["path"] for row in manifest["required_coverage"]})
        self.assertEqual("clean", self.record(manifest)["native"]["merge_preview"]["status"])
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        for source in ("head", "merge-preview"):
            with self.subTest(source=source):
                finding["evidence"] = [self.cite(manifest, source, "app.py", 1)]
                with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
                    report.validate(draft, manifest, ctx)
                finding["evidence"].append(self.cite(manifest, source, "real.py", 1))
                self.assertTrue(report.validate(draft, manifest, ctx)["review_complete"])

    def test_r04_binary_data_does_not_make_an_unrelated_source_uncertain(self):
        self.save_files({"scan.tif": b"\xff\0\x81\xff\x89", "app.py": b"needle = 42\n"})
        ctx, manifest = self.capture_local()
        rid = manifest["selected_repo"]
        self.assertTrue(workspace.read(ctx, manifest, rid, "scan.tif", api)["binary"])
        value = workspace.batch_search(ctx, manifest, [{"query": query, "repo": [rid]}
                                                      for query in ("needle", "absent")], api)["searches"]
        self.assertEqual(["complete", "complete"], [row["status"] for row in value])
        self.assertEqual([1, 0], [len(row["matches"]) for row in value])

    def test_r05_modified_file_is_not_shadowed_by_a_copy(self):
        self.save_files({"app.py": b"modified = 1\n", "duplicate.py": b"contract = 'old'\n",
                         "another.py": b"contract = 'old'\n"})
        ctx, manifest = self.capture_local()
        changes = self.record(manifest)["changed_files"]
        self.assertTrue(any(change["status"].startswith("C") for change in changes))
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        for path in ("app.py", "duplicate.py", "another.py"):
            for source in ("head", "merge-preview"):
                with self.subTest(path=path, source=source):
                    finding["evidence"] = [self.cite(manifest, source, path, 1)]
                    report.validate(draft, manifest, ctx)

    def test_r06_local_behavior_requires_losslessly_readable_lines(self):
        git(self.repo, "switch", "main")
        self.save_files({"requirements.txt": b"httpx==0.27.2\n", "vendor.dll": b"MZfixture\n",
                         "unknown.txt": b"unknown\xff\n", "app.py": b"httpx.Client(app=app)\n",
                         "vendor.py": b"def client(transport): pass\n"})
        self.branch_from_main()
        self.commit("httpx==0.28.0\n", "requirements.txt")
        ctx, manifest = self.capture_local()
        draft = self.draft(ctx, manifest)
        candidate, = manifest["dependency_candidates"]
        def cite(path):
            return self.cite(manifest, "merge-preview", path, 1)
        assessment = {"origin": "public", "outcome": "affected", "trigger": "Call uses app.",
                      "usage_evidence": [cite("app.py")], "finding_id": "F-001"}
        draft["findings"] = [self.finding(draft)]
        draft["dependency_reviews"] = [{"candidate_id": candidate["id"], "status": "reviewed",
                                         "method": "local", "reason": "The parameter was removed.",
                                         "evidence": [cite("requirements.txt")], "assessment": assessment}]
        for path in ("vendor.dll", "unknown.txt"):
            with self.subTest(path=path):
                assessment["behavior_evidence"] = [cite(path)]
                with self.assertRaisesRegex(report.DraftValidationError, "behavior_evidence"):
                    report.validate(draft, manifest, ctx)
        assessment["behavior_evidence"] = [cite("vendor.py")]
        self.assertTrue(report.validate(draft, manifest, ctx)["review_complete"])

    def test_r07_bare_cr_uses_the_same_coordinates_as_frozen_reads(self):
        git(self.repo, "switch", "main")
        self.save_files({"app.py": b"a\rbb\rcc\n"})
        self.branch_from_main()
        self.save_files({"app.py": b"a\rbb\rchange\n"})
        ctx, manifest = self.capture_local()
        rid = manifest["selected_repo"]
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        for source in ("base", "head", "merge-preview"):
            with self.subTest(source=source):
                finding["evidence"] = [self.cite(manifest, source, "app.py", 1)]
                with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
                    report.validate(draft, manifest, ctx)
                finding["evidence"] = [self.cite(manifest, source, "app.py", 3)]
                report.validate(draft, manifest, ctx)
        row = workspace.search(ctx, manifest, "change", [rid], api)["searches"][0]
        self.assertEqual("complete", row["status"])
        self.assertIn("app.py:3:change", row["output"])

    def test_legacy_v4_is_rejected_before_new_searches_write_any_record(self):
        self.commit()
        ctx, manifest = self.capture_local()
        manifest["review_policy"].pop("search_format", None)
        workspace.save(ctx, manifest)
        original = (ctx / "manifest.json").read_bytes()
        with self.assertRaises(review_policy.EvidenceVersionError):
            workspace.search(ctx, manifest, "contract", [manifest["selected_repo"]], api)
        self.assertEqual(original, (ctx / "manifest.json").read_bytes())
        self.assertEqual([], manifest["searches"])
        for function in (workspace.batch_search, workspace.batch_register_contract, workspace.ordered_step):
            with self.assertRaises(review_policy.SearchFormatError):
                function(ctx, manifest, [], api)
        with self.assertRaises(review_policy.SearchFormatError):
            workspace.register_contract(ctx, manifest, {}, api)
        self.assertEqual(original, (ctx / "manifest.json").read_bytes())


    def test_clean_merge_rejects_shifted_head_and_reuses_one_effective_index(self):
        git(self.repo, "switch", "main")
        self.commit("top\none\ntwo\nthree\nfour\nbottom\n")
        self.branch_from_main()
        self.commit("top\none\ntwo\nthree\nfour\nchanged\n")
        git(self.repo, "switch", "main")
        self.commit("inserted\ntop\none\ntwo\nthree\nfour\nbottom\n")
        git(self.repo, "switch", "feature")
        ctx, manifest = self.capture_local()
        repo = self.record(manifest)
        self.assertEqual("clean", repo["native"]["merge_preview"]["status"])
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        finding["evidence"] = [self.cite(manifest, "head", "app.py", 6)]
        with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
            report.validate(draft, manifest, ctx)
        finding["evidence"].extend(self.cite(manifest, "merge-preview", "app.py", i) for i in (6, 7))
        with patch.object(api, "run_git", wraps=api.run_git) as calls:
            report.validate(draft, manifest, ctx)
        compared = [call.args[1] for call in calls.call_args_list if "--name-status" in call.args[1]]
        self.assertEqual(1, len(compared))
        self.assertEqual([repo["sources"][k]["ref"] for k in ("base", "merge-preview")], compared[0][-3:-1])
        del repo["sources"]["merge-preview"]
        with self.assertRaisesRegex(ValueError, "preview"):
            report.validate_captured_evidence(manifest, ctx)

    def test_bare_cr_contract_must_overlap_the_symbol_on_the_correct_side(self):
        self.make_repo("consumer")
        git(self.repo, "switch", "main")
        self.save_files({"app.py": b"same\rmiddle\rold\n"})
        self.branch_from_main()
        self.save_files({"app.py": b"same\rmiddle\rnew\n"})
        ctx, manifest = self.capture("--no-fetch")
        root = next(row for row in manifest["required_coverage"] if row["source"] == "head")
        for source, symbol in (("head", "new"), ("merge-base", "old")):
            for word, line in (("same", 1), (symbol, 3)):
                item = {"root": root, "kind": "behavior", "id": "C-1", "symbol": word,
                        "evidence": self.cite(manifest, source, "app.py", line),
                        "search_terms": [{"query": word, "reason": "frozen name"}]}
                with self.subTest(source=source, symbol=word):
                    if line == 1:
                        with self.assertRaisesRegex(ValueError, "changed lines|removed lines"):
                            workspace.validate_contract(ctx, manifest, item, api)
                        for version in review_policy.LEGACY_SEARCH_VERSIONS:
                            legacy = {**manifest, "review_policy": {"version": version}}
                            workspace.validate_contract(ctx, legacy, item, api)
                    else:
                        workspace.validate_contract(ctx, manifest, item, api)

    def test_legacy_batch_and_single_outputs_must_each_match_as_a_whole(self):
        self.save_files({"some name.txt": b"needle term\n"})
        ctx, manifest = self.capture_local()
        repo = self.record(manifest)
        ref = repo["sources"]["head"]["ref"]
        cache = workspace.FixedSearchCache(ctx, api, legacy=True)
        for version in review_policy.LEGACY_SEARCH_VERSIONS:
            with self.subTest(version=version):
                legacy = {"review_policy": {"version": version}}
                for query in ("needle", "term"):
                    record = {"query": query, "source": "head"}
                    for name in ('some name.txt', '"some name.txt"'):
                        line = f"{ref}:{name}:1:needle term"
                        record.update(output=line + "\n", matches=[line])
                        review_search.verify(cache, legacy, repo, record)
                    record["matches"] = [line.replace('"', '')]
                    with self.assertRaisesRegex(ValueError, "ledger differs"):
                        review_search.verify(cache, legacy, repo, record)
                    record.update(output=line + " changed\n", matches=[line + " changed"])
                    with self.assertRaisesRegex(ValueError, "ledger differs"):
                        review_search.verify(cache, legacy, repo, record)

    def test_cp950_native_evidence_and_cache_are_lossless(self):
        self.save_files({"表 格.txt": "needle 付款\nneedle data".encode("cp950")})
        ctx, manifest = self.capture_local()
        repo = self.record(manifest)
        requests = [{"repo": repo["id"], "source": "head", "query": q} for q in ("needle", "付款", "data")]
        cache = workspace.FixedSearchCache(ctx, api, persistent=True)
        cache.prefetch(manifest, requests)
        for request in reversed(requests):
            query = request["query"]
            with self.subTest(query=query):
                single = workspace.FixedSearchCache(ctx, api)
                expected = review_search.evaluate(single, manifest, repo, "head", query)
                cached = workspace.FixedSearchCache(ctx, api, persistent=True)
                with patch.object(api, "run_git_capture", side_effect=AssertionError("cache missed")):
                    actual = review_search.evaluate(cached, manifest, repo, "head", query)
                self.assertEqual(expected, actual)
                self.assertNotIn("\ufffd", actual[0]["output"])
                self.assertFalse(actual[1].get("incomplete"))
        raw = cache.run(repo, "head", "needle")[1].encode("utf-8", "surrogateescape")
        self.assertIn("付款".encode("cp950"), raw)

    def test_conflict_and_unavailable_preview_use_only_branch_changes_and_keep_gap(self):
        git(self.repo, "switch", "main")
        self.commit("target\n")
        git(self.repo, "switch", "feature")
        self.commit("feature\n")
        original = api.run_git_capture

        def unavailable(repo, arguments, **kwargs):
            if arguments[0] == "merge-tree":
                return 128, "", "preview unavailable for fixture"
            return original(repo, arguments, **kwargs)

        for status, run in (("conflicts", original), ("unavailable", unavailable)):
            with self.subTest(status=status), patch.object(api, "run_git_capture", side_effect=run):
                ctx, manifest = self.capture_local()
                self.assertEqual(status, self.record(manifest)["native"]["merge_preview"]["status"])
                draft = self.draft(ctx, manifest)
                finding = self.finding(draft)
                draft["findings"] = [finding]
                finding["evidence"] = [self.cite(manifest, "head", "app.py", 1)]
                value = report.validate(draft, manifest, ctx)
                self.assertFalse(value["review_complete"])
                self.assertEqual("feature", value["findings"][0]["evidence"][0]["excerpt"])

    def test_edited_rename_uses_paired_blobs_and_does_not_mark_all_lines_changed(self):
        git(self.repo, "switch", "main")
        self.commit("first\nsecond\nthird\nfourth\nfifth\n")
        self.branch_from_main()
        git(self.repo, "mv", "app.py", "renamed.py")
        self.commit("first\nsecond\nupdated\nfourth\nfifth\n", "renamed.py")
        ctx, manifest = self.capture_local()
        self.assertTrue(self.record(manifest)["changed_files"][0]["status"].startswith("R"))
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        for source, path in (("head", "renamed.py"), ("base", "app.py")):
            with self.subTest(source=source):
                finding["evidence"] = [self.cite(manifest, source, path, 2)]
                with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
                    report.validate(draft, manifest, ctx)
                finding["evidence"] = [self.cite(manifest, source, path, 3)]
                report.validate(draft, manifest, ctx)

    def test_lossy_opposite_side_cannot_align_cr_but_other_anchors_remain_valid(self):
        git(self.repo, "switch", "main")
        self.save_files({"app.py": b"one\rold\xff\n"})
        self.branch_from_main()
        self.save_files({"app.py": b"one\rnew\n", "other.py": b"added\n"})
        ctx, manifest = self.capture_local()
        draft = self.draft(ctx, manifest)
        finding = self.finding(draft)
        draft["findings"] = [finding]
        finding["evidence"] = [self.cite(manifest, "head", "app.py", 2)]
        with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
            report.validate(draft, manifest, ctx)
        finding["evidence"].append(self.cite(manifest, "head", "other.py", 1))
        report.validate(draft, manifest, ctx)

    def test_read_coordinates_and_unreadable_text_do_not_fabricate_negatives(self):
        self.save_files({"app.py": b"ok\n", "unrecognized.txt": b"abc\xff\n",
                         "utf16.txt": "alpha\rbravo\r\ncharlie".encode("utf-16")})
        ctx, manifest = self.capture_local()
        rid = manifest["selected_repo"]
        lines = workspace.read(ctx, manifest, rid, "utf16.txt", api)["lines"]
        self.assertEqual(["alpha", "bravo", "charlie"], [line["text"] for line in lines])
        result = workspace.search(ctx, manifest, "charlie", [rid], api)["searches"][0]
        self.assertIn("utf16.txt:3:charlie", result["output"])
        self.assertTrue(result["lossy"])
        self.assertEqual("unresolved", result["status"])

    def test_old_v4_cli_does_not_mutate_active_session(self):
        self.commit()
        args = flow.parser().parse_args(["start", "--workspace", str(self.repo), "--project", str(self.repo),
                                        "--base", "main", "--head", "feature", "--no-fetch",
                                        "--runtime-root", str(self.root / "runtime")])
        with redirect_stderr(io.StringIO()):
            started = flow.start(args)
        context = Path(started["context_dir"])
        self.addCleanup(review_session.cleanup_session, context)
        root, identifier = Path(started["runtime_root"]), started["request_id"]
        manifest = workspace.load(context)
        manifest["review_policy"].pop("search_format")
        coordination.atomic(context / "manifest.json", manifest)
        originals = {path: path.read_bytes() for path in (flow.job_path(root, identifier),
                     context / "manifest.json", context / "draft.json", context / review_session.OWNER_FILE)}
        for command in ("step", "check", "finish"):
            with self.subTest(command=command), redirect_stderr(io.StringIO()) as errors, \
                    patch.object(api, "run_git", side_effect=AssertionError("unexpected Git")):
                code = flow.main([command, "--runtime-root", str(root), "--request-id", identifier])
                self.assertEqual(3, code, errors.getvalue())
                diagnostic = json.loads(errors.getvalue())
                self.assertTrue(diagnostic["recoverable"] and diagnostic["context_retained"])
                self.assertFalse(diagnostic["terminal"])
                self.assertEqual("use-original-helper", diagnostic["next_action"])
                self.assertEqual(originals, {path: path.read_bytes() for path in originals})


class MarkerTests(unittest.TestCase):

    def test_only_unambiguous_blob_ids_and_matching_headers_can_show_patch_text(self):
        from unittest.mock import Mock
        for width in (40, 64):
            oid = "abcd1" + "1" * (width - 5)
            items = [{"kind": "blob", "blob_sha": oid, "path": name} for name in ("a b.txt", "x.key", "測試.txt")]
            items.append({"kind": "blob", "blob_sha": "abcd2" + "2" * (width - 5), "path": "other.txt"})
            repo = {"sources": {"head": {"files": items}}}
            cache = Mock()
            cache.read.return_value = b"safe\n"
            def shown(prefix, path):
                patch_lines = ["diff --git a/name b/name", f"index 0000000..{prefix}",
                               "--- /dev/null", "+++ " + path, "@@ -0,0 +1 @@", "+never display inline"]
                return review_search.display_patch(patch_lines, repo, cache)[0][-1]
            with self.subTest(width=width):
                self.assertEqual("+safe", shown("abcd1", "b/a b.txt\t"))
                self.assertEqual("+safe", shown(oid, workspace.FixedSearchCache._quoted_path("b/測試.txt", True)))
                self.assertEqual("+[私鑰內容已省略]", shown(oid, "b/x.key"))
                for prefix, path in (("abcd", "b/a b.txt"), ("0000000", "b/a b.txt"),
                                     ("fffffff", "b/a b.txt"), (oid, "b/wrong.txt"), (oid, "a/a b.txt")):
                    self.assertEqual("+[已省略]", shown(prefix, path))

    def test_digest_uses_original_bytes_and_does_not_depend_on_path_display(self):
        ref = "a" * 40
        path = b"a:2:\nweird.txt"
        def digest(body, query="term"):
            value = ref.encode() + b":" + path + b"\0" + b"2\0term" + body + b"\n"
            rows = review_search.native_rows(value.decode("utf-8", "surrogateescape"), ref, 0)
            return review_search.native_digest(rows, ref, query, {(path, 2)})
        self.assertFalse(digest(b"\xff")[1])
        self.assertNotEqual(digest(b"\xff")[0], digest(b"\xfe")[0])
        self.assertNotEqual(digest(b"\r")[0], digest(b"")[0])
        self.assertNotEqual(digest(b"")[0], digest(b"", "ter")[0])
        self.assertNotEqual(review_search.native_digest([], ref, "a", set())[0],
                            review_search.native_digest([], ref, "b", set())[0])
        for output in ("malformed\n", ref + ":p\x000\x00body\n", ref + ":p\x001\x00tail"):
            with self.assertRaisesRegex(ValueError, "ledger differs"):
                list(review_search.native_rows(output, ref, 0))

    def test_format_guard_applies_to_verified_evidence_policies(self):
        for version in review_policy.SUPPORTED_VERSIONS:
            manifest = {"review_policy": {"version": version, "search_format": "unknown"}}
            if version in (review_policy.EVIDENCE_VERSION, review_policy.COVERAGE_VERSION, review_policy.WEB_VERSION):
                with self.assertRaises(review_policy.SearchFormatError):
                    review_policy.require_supported_evidence(manifest)
            else:
                review_policy.require_supported_evidence(manifest)

    def test_r08_empty_confirmation_preserves_both_markers_and_body(self):
        body = "before\n" + receipt.START + "\ncheck\n" + receipt.END + "\nafter\n"
        value = receipt.create(body, review_outcome={"pending_confirmation_count": 1})
        empty = body.replace("check\n", "")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            job = {"report_path": str(path), "report_receipt": value}
            path.write_bytes(empty.encode())
            self.assertTrue(receipt.verify(job)["manual_record_changed"])
            self.assertEqual(value["static_body_sha256"], receipt.create(
                empty, review_outcome={"pending_confirmation_count": 1})["static_body_sha256"])
            for bad in (empty.replace("\n" + receipt.END, receipt.END), empty.replace("after", "edited"),
                        empty.replace(receipt.START, receipt.START + "\n" + receipt.START)):
                path.write_bytes(bad.encode())
                with self.assertRaises(ValueError):
                    receipt.verify(job)
