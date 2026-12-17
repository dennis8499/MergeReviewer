"""Second-round review regressions against isolated Git snapshots."""
from __future__ import annotations

from copy import deepcopy
import io
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.fixtures import ReviewFixture, api, git, workspace, workspace_report as report
import review_content
import review_diagnostics
import review_finding
import review_hunks
import review_policy
import review_runtime
import review_search


class EvidenceFollowupTests(ReviewFixture):
    def setUp(self):
        super().setUp()
        git(self.repo, "config", "core.autocrlf", "false")

    def files(self, contents):
        for path, raw in contents.items():
            (self.repo / path).write_bytes(raw)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "fixture")

    def change(self, original, updated):
        git(self.repo, "switch", "main")
        self.files(original)
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.files(updated)

    def local(self):
        context, manifest = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        return context, manifest, workspace.repository(manifest, manifest["selected_repo"])

    def render(self, context, manifest, repo, identifier, *, prefix=(), path=None, **bounds):
        request = dict(id=identifier, op="patch", repo=repo["id"], path=path or repo["patches"][0], **bounds)
        response = workspace.ordered_step(context, manifest, [*prefix, request], api)
        self.assertTrue(response["complete"], response.get("error"))
        return response["operations"][-1]["result"]

    def test_r01_partial_hit_and_verified_miss_cannot_complete_a_related_repo(self):
        consumer = self.make_repo("consumer", {"app.py": "use(contract)\n", "skipped.dat": "contract\n"})
        self.commit()
        context, manifest = self.capture("--no-fetch", policy="boundary-contracts/v2")
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        self.attach_consumer(draft, manifest, consumer)
        related = next(row for row in draft["repository_coverage"] if row["status"] == "related")
        partial, negative = manifest["searches"]
        self.assertEqual(("unresolved", 1), (partial["status"], len(partial["matches"])))
        self.assertEqual(("complete", []), (negative["status"], negative["matches"]))
        with self.subTest(stage="check"):
            status = review_diagnostics.inspect(draft, manifest)
            self.assertEqual(0, status["git_commands"])
            self.assertTrue(any(e["pointer"].endswith("/search_ids") for e in status["errors"]), status)
        with self.subTest(stage="finish"):
            with self.assertRaisesRegex(report.DraftValidationError, "related Repo"):
                report.validate(draft, manifest, context)
        related["status"] = "unresolved"
        self.assertFalse(report.validate(draft, manifest, context)["review_complete"])
        related["status"] = "related"
        for wrong in ({"source": "base"}, {"contract_id": "C-other"}, {"ref": "f" * 40}):
            with self.subTest(wrong=wrong):
                altered = deepcopy(manifest)
                altered["searches"][0].update(status="complete", **wrong)
                errors = review_diagnostics.inspect(draft, altered)["errors"]
                self.assertTrue(any(e["pointer"].endswith("/search_ids") for e in errors))

    def test_r01_cited_positive_and_partial_hit_can_coexist_but_replay_is_required(self):
        consumer = self.make_repo("consumer", {"app.py": "contract = 'new'\n", "skipped.dat": "contract\n"})
        self.commit()
        context, manifest = self.capture("--no-fetch", policy="boundary-contracts/v2")
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        self.attach_consumer(draft, manifest, consumer)
        self.assertEqual(["unresolved", "complete"], [s["status"] for s in manifest["searches"]])
        self.assertTrue(review_diagnostics.inspect(draft, manifest)["ready_for_finish"])
        self.assertTrue(report.validate(draft, manifest, context)["review_complete"])
        manifest["searches"][1]["native_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "ledger differs"):
            report.validate(draft, manifest, context)

    def test_r02_blank_context_in_both_hunk_consumers_and_mid_hunk_range(self):
        git(self.repo, "config", "diff.suppressBlankEmpty", "true")
        before = b"first\n\n\nunchanged\nbefore\n" + b"keep\n" * 80 + b"last"
        self.change({"app.py": before}, {"app.py": before.replace(b"before", b"NEW").replace(b"last", b"end")})
        context, manifest, repo = self.local()
        raw = (context / repo["patches"][0]).read_bytes()
        section = review_hunks.patch_sections(io.BytesIO(raw))[b"diff --git a/app.py b/app.py"][0]
        change = next(c for c in repo["changed_files"] if c["source"] == "head")
        with self.subTest(stage="initial"):
            self.assertIn(b"", section)
            self.assertIsNotNone(review_hunks.intervals(section, b"app.py", change))
            self.assertIsNone(review_hunks.intervals([*section, b""], b"app.py", change))
        result = self.render(context, manifest, repo, "full")
        text = [r["text"] for r in result["lines"]]
        self.assertIn("-before", text)
        self.assertIn("+NEW", text)
        self.assertIn("-last", text)
        self.assertIn("+end", text)
        index = text.index("-before")
        excerpt = self.render(context, manifest, repo, "excerpt", line_start=index + 1, line_end=index + 2)
        self.assertEqual(result["lines"][index:index + 2], excerpt["lines"])
        self.assertEqual(len(text), excerpt["total_lines"])

    def test_r03_colored_git_config_preserves_changed_line_and_paired_blob_diffs(self):
        body = b"".join(b"line %d\n" % i for i in range(1, 31))
        edited = body.replace(b"line 5\n", b"edited\n")
        git(self.repo, "switch", "main")
        self.files({"app.py": body, "old.py": body.replace(b"line", b"rename")})
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        git(self.repo, "mv", "old.py", "new.py")
        self.files({"app.py": edited, "new.py": edited.replace(b"line", b"rename"),
                    "copy.py": edited.replace(b"edited", b"copied")})
        context, manifest, repo = self.local()
        settings = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
                    "GIT_CONFIG_KEY_1": "color.diff", "GIT_CONFIG_VALUE_1": "always"}
        with patch.dict(os.environ, settings):
            cache = workspace.FixedSourceCache(context, api)
            for path in ("app.py", "new.py", "copy.py"):
                with self.subTest(path=path):
                    key = repo["id"], "head", path
                    item = dict(repo=key[0], source=key[1], path=path, line_start=5, line_end=5)
                    self.assertTrue(review_finding.overlaps(item, repo, {key}, cache, False))
                    item.update(line_start=4, line_end=4)
                    self.assertFalse(review_finding.overlaps(item, repo, {key}, cache, False))

    def test_r04_parent_patch_uses_intermediate_blob_after_original_repo_moves(self):
        git(self.repo, "switch", "-c", "topic", "main")
        self.commit("topic\n")
        git(self.repo, "switch", "feature")
        self.commit("other\n", "feature.py")
        git(self.repo, "merge", "--no-ff", "--no-commit", "topic")
        self.commit("intermediate\n-----BEGIN PRIVATE KEY-----\nEXAMPLE_LINE\n-----END PRIVATE KEY-----\n")
        self.commit("later\n")
        context, manifest, repo = self.local()
        merge = repo["native"]["merge_commits"][0]
        path = f"repos/{repo['id']}/native/merge-{merge['sha'][:12]}-parent-1.patch"
        self.assertIn(b"+intermediate", (context / path).read_bytes())
        self.assertFalse(any(s["ref"] == merge["sha"] for s in repo["sources"].values()))
        self.repo.rename(self.root / "moved")
        result = self.render(context, manifest, repo, "parent", path=path)
        text = [r["text"] for r in result["lines"]]
        self.assertIn("+intermediate", text)
        self.assertNotIn("+later", text)
        self.assertNotIn("EXAMPLE_LINE", str(result))
        line = next(i for i, row in enumerate((context / path).read_bytes().splitlines(), 1)
                    if row == b"+EXAMPLE_LINE")
        part = self.render(context, manifest, repo, "part", path=path, line_start=line, line_end=line)
        self.assertEqual([result["lines"][line - 1]], part["lines"])
        self.assertNotIn("EXAMPLE_LINE", str(part))
        report.validate_captured_evidence(manifest, context)
        legacy = {k: v for k, v in repo.items() if k != "parent_patch_blobs"}
        raw = (context / path).read_text(encoding="utf-8").splitlines()
        old, _ = review_search.display_patch(raw, legacy, workspace.FixedSourceCache(context, api), patch_path=path)
        self.assertIn("+[已省略]", old)
        self.assertNotIn("+intermediate", old)
        repo["parent_patch_blobs"][path][0][2] = "0" * 40
        with self.assertRaisesRegex(ValueError, "parent patch inventory"):
            report.validate_captured_evidence(manifest, context)

    def test_r05_terminators_in_findings_and_contracts_use_read_coordinates(self):
        self.change({"app.py": b"first\rsecond\rthird\r"}, {"app.py": b"first\rsecond\rthird"})
        context, manifest, repo = self.local()
        draft = self.draft(context, manifest)
        self.make_repo("consumer")
        group_context, group = self.capture("--no-fetch", policy="boundary-contracts/v2")
        root = next(c for c in group["required_coverage"] if c["source"] == "head")
        finding = self.finding(draft)
        draft["findings"] = [finding]
        for source in ("head", "merge-base"):
            for line, symbol in ((1, "first"), (3, "third")):
                evidence = dict(repo=repo["id"], source=source, path="app.py", line_start=line, line_end=line,
                                ref=repo["sources"][source]["ref"])
                finding["evidence"] = [evidence]
                with self.subTest(source=source, line=line, kind="finding"):
                    if line == 1:
                        with self.assertRaisesRegex(report.DraftValidationError, "changed line"):
                            report.validate(draft, manifest, context)
                    else:
                        report.validate(draft, manifest, context)
                item = {"id": "C-1", "root": root, "kind": "behavior", "symbol": symbol,
                        "search_scope": "workspace", "evidence": {**evidence, "repo": root["repo"]},
                        "search_terms": [{"query": symbol, "reason": "fixed symbol"}]}
                with self.subTest(source=source, line=line, kind="contract"):
                    if line == 1:
                        with self.assertRaisesRegex(ValueError, "changed lines|removed lines"):
                            workspace.validate_contract(group_context, group, item, api)
                    else:
                        workspace.validate_contract(group_context, group, item, api)

    def test_r06_bounded_patch_reads_and_alias_prefetch(self):
        paths = ["app.py", *(f"b{i}.py" for i in range(1, 6))]
        before = {path: f"first {i}\nbefore\n".encode() for i, path in enumerate(paths)}
        self.change(before, {path: data.replace(b"before", b"NEW") for path, data in before.items()})
        context, manifest, repo = self.local()
        reads = [dict(op="read", repo=repo["id"], source=source, path=path, id=source + str(i))
                 for source in ("head", "base") for i, path in enumerate(paths)]
        for name, prefix, bounds, sizes in (("prefetch", reads, {}, [12]), ("cold", [], {}, [12]),
                                          ("header", [], {"line_start": 1, "line_end": 2}, []),
                                          ("line", [], {"line_start": 8, "line_end": 8}, [1])):
            with self.subTest(name=name):
                with patch.object(api, "run_git", wraps=api.run_git) as spy:
                    result = self.render(context, manifest, repo, name, prefix=prefix, **bounds)
                calls = [c for c in spy.call_args_list if c.args[1][0] == "cat-file"]
                if name == "line":
                    self.assertEqual([{"line": 8, "text": "+NEW"}], result["lines"])
                self.assertEqual(sizes, [len(c.kwargs.get("input_bytes", b"").splitlines()) for c in calls])
                self.assertTrue(all(c.args[1] == ["cat-file", "--batch"] for c in calls))
                if name == "line":
                    self.assertIn(b":app.py\n", calls[0].kwargs["input_bytes"])

    def test_r06_prefetched_executable_mode_survives_another_alias_with_the_same_blob(self):
        git(self.repo, "config", "core.filemode", "false")
        git(self.repo, "switch", "main")
        # The initial checkout may have used the host's core.autocrlf=true.
        # Recreate its bytes under the fixture's explicit config before changing mode.
        git(self.repo, "checkout-index", "-f", "--", "app.py")
        git(self.repo, "update-index", "--chmod=+x", "app.py")
        git(self.repo, "commit", "-m", "executable ancestor")
        git(self.repo, "branch", "-f", "feature", "HEAD")
        git(self.repo, "update-index", "--chmod=-x", "app.py")
        git(self.repo, "commit", "-m", "mode change on target")
        git(self.repo, "switch", "feature")
        self.commit()
        context, manifest, repo = self.local()
        base, ancestor = (repo["sources"][s]["files"][0] for s in ("base", "merge-base"))
        self.assertEqual(base["blob_sha"], ancestor["blob_sha"])
        self.assertNotEqual(base["mode"], ancestor["mode"])
        reads = [dict(op="read", repo=repo["id"], source=name, path="app.py", id=name)
                 for name in ("merge-base", "head")]
        with patch.object(api, "run_git", wraps=api.run_git) as spy:
            result = self.render(context, manifest, repo, "mixed-mode", prefix=reads)
        self.assertIn("-contract = 'old'", [row["text"] for row in result["lines"]])
        self.assertEqual(1, sum(c.args[1][0] == "cat-file" for c in spy.call_args_list))

    def test_r07_filename_that_looks_like_a_line_number_cannot_retarget_native_hit(self):
        # Construct a Git tree without checking out the POSIX-only path on Windows.
        term = "付款"
        paths = ["one", "one:1:two.dat"]
        def plumbing(command, data):
            return subprocess.run(["git", "-C", str(self.repo), *command], input=data,
                                  capture_output=True, check=True).stdout.strip().decode("ascii")
        ids = [plumbing(["hash-object", "-w", "--stdin"], term.encode(enc)) for enc in ("cp950", "utf-8")]
        listing = "".join(f"100644 blob {oid}\t{path}\n" for path, oid in zip(paths, ids))
        tree = plumbing(["mktree"], listing.encode())
        source = {"ref": tree, "tree_sha": tree, "files": [
            dict(path=path, mode="100644", kind="blob", blob_sha=oid) for path, oid in zip(paths, ids)]}
        repo = {"id": "peer", "path": str(self.repo), "sources": {"head": source}}
        for version in review_policy.LEGACY_SEARCH_VERSIONS:
            with self.subTest(version=version):
                cache = workspace.FixedSearchCache(self.root, api, legacy=True)
                original, public = review_search.evaluate(
                    cache, {"review_policy": {"version": version}}, repo, "head", term)
                self.assertEqual([f"{tree}:one:1:two.dat:1:{term}"], original["matches"])
                self.assertEqual([], public["matches"])
                self.assertTrue(public["incomplete"])

    def test_r07_legacy_display_binds_only_native_hits_and_flags_divergence(self):
        self.files({"wide.txt": "UTF16Only shared\n".encode("utf-16"),
                    "some name.txt": "shared plain\n".encode(), "價格.txt": "付款 needle\n".encode("cp950"),
                    "skipped.dat": b"skippedOnly\n"})
        context, manifest, repo = self.local()
        old = deepcopy(manifest)
        for version in review_policy.LEGACY_SEARCH_VERSIONS:
            old.update(review_policy={"version": version}, searches=[])
            for term, status, count in (("UTF16Only", "unresolved", 0), ("shared", "unresolved", 1),
                                        ("plain", "complete", 1), ("needle", "complete", 1),
                                        ("skippedOnly", "unresolved", 0)):
                with self.subTest(version=version, term=term):
                    shown = workspace.search(context, old, term, [repo["id"]], api)["searches"][0]
                    record = old["searches"][-1]
                    self.assertEqual((status, status, count), (shown["status"], record["status"], len(shown["matches"])))
                    self.assertNotIn("wide.txt", shown["output"])
                    if status == "complete":
                        self.assertEqual(len(record["matches"]), len(shown["matches"]))
                        review_search.verify(workspace.FixedSearchCache(context, api, legacy=True), old, repo, record)
        old.update(review_policy=manifest["review_policy"], searches=[])
        fresh = workspace.search(context, old, "UTF16Only", [repo["id"]], api)["searches"][0]
        self.assertEqual(("complete", 1), (fresh["status"], len(fresh["matches"])))


class CoordinateAndDisplayTests(unittest.TestCase):
    def test_r05_mixed_physical_terminators_and_utf16_preserve_positions_in_both_directions(self):
        for encoding in ("utf-8", "utf-16", "cp950"):
            for before, after in (("a\rb\nc\r", "a\rb\nc"), ("a\rb\nc\r\n", "a\rb\nc\n")):
                with self.subTest(encoding=encoding, before=before):
                    first = "a\u2028a" if encoding != "cp950" else "價格"
                    data = {k: text.replace("a", first).encode(encoding)
                            for k, text in (("old", before), ("new", after))}
                    repo = {"sources": {name: {"files": [{"path": "x", "kind": "blob"}]} for name in data}}
                    cache = SimpleNamespace(index=workspace.FixedSourceIndex(),
                                            read=lambda repo, name, path: data[name])
                    for left, right in (("old", "new"), ("new", "old")):
                        self.assertEqual([first, "b", "c"], review_content.decode_source(data[left])[0])
                        self.assertEqual([(3, 1, 3, 1)], review_finding.change_spans(cache, repo, left, right, "x", "x"))

    def test_r07_previous_checkpoint_cannot_replay_stale_search_or_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for old in ({"matches": ["hit"], "status": "complete"},
                        {"path": "diff.patch", "sensitive_values_redacted": False, "lines": ["+old"]}):
                key = review_runtime.store_view(root, dict(old, display_policy="fixed-source/v2"))
                with self.assertRaisesRegex(ValueError, "new operation"):
                    review_runtime.load_view(root, key)
