"""Publication regressions from the review of the first v5 build."""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase, mock

from tests.test_v5_coverage import CoverageFixture
from tests.fixtures import api, git, workspace, workspace_report
import review_coverage
import review_flow
import review_hunks
import review_outcomes
import review_policy
import review_search


def yarn(version, registry):
    return (f'"a@^1":\n  version "{version}"\n\n"b@^1":\n  version "1.1.0"\n'
            f'  resolved "https://{registry}/b.tgz"\n').encode()


class FrozenReviews(CoverageFixture):
    def cite(self, name, path, line):
        repo = workspace.repository(self.m, self.repo_id)
        return dict(repo=self.repo_id, source=name, ref=repo["sources"][name]["ref"], path=path,
                    line_start=line, line_end=line)

    def add_finding(self, evidence):
        f = self.finding(self.d, "P2")
        f.update(symbol="calculate", root_cause="incompatible input", scenario="import",
                 explanation="the client fails", fix=f["recommendation"], evidence=evidence)
        self.d.update(schema="merge-reviewer-authoring/v1", findings=[f])
        return f

    def test_encoding_only_requires_both_sides_and_allows_first_line_finding(self):
        text = "print(1)\nprint(2)\n"
        self.change({"app.py": (text.encode(), text.encode("utf-16"))})
        row, = self.d["coverage"]
        head = self.cite("head", "app.py", 1)
        row.update(status="reviewed", evidence=[{k: v for k, v in head.items() if not k.startswith("line_")}])
        self.assertFalse(self.check()["ready_for_finish"])
        self.assertFalse(self.finish()["review_complete"])
        row["evidence"] = [head]
        self.assertFalse(self.finish()["review_complete"])
        row["evidence"].append(self.cite("merge-base", "app.py", 1))
        f = self.add_finding([head])
        self.assertTrue(self.check()["ready_for_finish"])
        self.assertTrue(self.finish()["review_complete"])
        f["evidence"] = [self.cite("head", "app.py", 2)]
        with self.assertRaisesRegex(ValueError, "changed line"):
            self.finish()

    def test_version_change_does_not_hide_another_resolution_change(self):
        self.change({"yarn.lock": (yarn("1.0.0", "one.invalid"), yarn("1.1.0", "two.invalid"))})
        package, residual = self.m["dependency_candidates"]
        self.assertEqual(("package", "a"), (package["kind"], package["package"]))
        self.assertEqual(("file", ["yarn.lock"]), (residual["kind"], residual["paths"]))
        self.assertEqual(2, len(self.finish()["remaining_dependencies"]))

    def test_validated_dependency_line_counts_once_without_duplicate_citation(self):
        self.change({"yarn.lock": (yarn("1.1.0", "one.invalid"), yarn("1.1.0", "two.invalid"))})
        c, = self.m["dependency_candidates"]
        item = self.cite(c["sources"][1], "yarn.lock", 6)
        self.d["dependency_reviews"] = [dict(candidate_id=c["id"], status="unchanged",
            reason="The mirror serves the same fixed package", evidence=[item])]
        self.assertTrue(self.check()["ready_for_finish"])
        self.assertTrue(self.finish()["review_complete"])
        item.update(line_start=5, line_end=5)
        self.assertFalse(self.finish()["review_complete"])
        item.update(line_start=6, line_end=6, ref="0"*40)
        self.assertFalse(self.check()["ready_for_finish"])
        with self.assertRaisesRegex(ValueError, "ref"):
            self.finish()

    def test_independent_effective_go_versions_are_not_minimums_or_checksums(self):
        module = "example.org/m"
        self.change({"go.mod": (b"module example.org/root\nrequire example.org/m v1.0.0\n",
                                b"module example.org/root\nrequire example.org/m v1.5.0\n"),
                     "go.sum": (b"example.org/m v1.0.0 h1:abc=\n", b"example.org/m v1.5.0 h1:abc=\n"),
                     "vendor/modules.txt": (b"# example.org/m v1.1.0\n", b"# example.org/m v1.7.0\n"),
                     "vendor/example.org/m/lib.go": (b"func Old() {}\n", b"func New() {}\n")})
        self.assertEqual(2, len(self.m["dependency_candidates"]))
        self.add_finding([self.cite("head", "go.mod", 2)])
        rows = self.d["dependency_reviews"] = []
        for c in self.m["dependency_candidates"]:
            self.assertEqual(module, c["package"])
            before, after = c["sources"]
            dep = self.cite(after, c["target"], 2 if c["target"] == "go.mod" else 1)
            rows.append(dict(candidate_id=c["id"], status="reviewed", reason="vendor selected", method="local",
                evidence=[dep], before_version="v1.1.0", after_version="v1.7.0",
                assessment=dict(origin="public", trigger="Old removed", outcome="affected", finding_id="F-001",
                    usage_evidence=[self.cite(after, "app.py", 1)],
                    behavior_evidence=[self.cite(after, "vendor/example.org/m/lib.go", 1)],
                    version_evidence=[self.cite(s, "vendor/modules.txt", 1) for s in (before, after)])))
        self.assertTrue(self.check()["ready_for_finish"], self.check()["errors"])
        result = self.finish()
        self.assertTrue(result["review_complete"])
        self.assertIn("v1.7.0", workspace_report.render(result, self.m))
        original = deepcopy(rows[0])
        for field, version in (("before_version", "v1.0.0"), ("after_version", "v1.7.x")):
            rows[0] = {**original, field: version}
            with self.assertRaisesRegex(ValueError, "version"):
                self.finish()
        for evidence in ([], [self.cite(before, "vendor/modules.txt", 1)],
                         [self.cite(s, "go.mod", 2) for s in (before, after)],
                         [self.cite(s, "go.sum", 1) for s in (before, after)]):
            rows[0] = deepcopy(original)
            rows[0]["assessment"]["version_evidence"] = evidence
            self.assertFalse(self.check()["ready_for_finish"])
            with self.assertRaisesRegex(ValueError, "version"):
                self.finish()

    def test_v4_negative_search_replays_with_original_decoder(self):
        self.change({"mz.txt": (b"old\n", "MZOrder 金額\n".encode("cp950"))})
        repo = workspace.repository(self.m, self.repo_id)
        v4 = dict(self.m, review_policy=dict(self.m["review_policy"], version=review_policy.EVIDENCE_VERSION))
        ref, query = repo["sources"]["head"]["ref"], "金額"
        digest, _ = review_search.native_digest((), ref, query, ())
        record = dict(source="head", query=query, ref=ref, repo=self.repo_id,
                      output="", matches=[], native_sha256=digest)
        cache = workspace.FixedSearchCache(self.ctx, api)
        review_search.verify(cache, v4, repo, record)
        self.assertTrue(review_search.evaluate(cache, self.m, repo, "head", query)[0]["matches"])
        with self.assertRaisesRegex(ValueError, "ledger differs"):
            review_search.verify(cache, self.m, repo, record)

    def test_comparison_identity_ignores_order_of_changed_citations(self):
        self.change({"app.py": (b"a\n", b"b\n"), "util.py": (b"x\n", b"y\n")})
        f = self.add_finding([self.cite("head", name, 1) for name in ("util.py", "app.py")])
        first = self.finish()["comparison_index"]["findings"]
        f["evidence"].reverse()
        second = self.finish()["comparison_index"]["findings"]
        self.assertEqual(first, second)
        prior = dict(request_id="prior", available=True, complete=True, findings=first)
        self.assertEqual(1, review_outcomes._compare(prior, second, {}, self.fail)["counts"]["still_present"])

    def test_hunks_for_quoted_non_ascii_path_with_space(self):
        git(self.repo, "config", "core.quotePath", "true")
        name = "金額 1.txt"
        before = b"".join(b"line %d\n" % i for i in range(120))
        self.change({name: (before, before.replace(b"line 60\n", b"changed\n"))})
        full = review_flow.initial_read_requests(self.m)
        planned = review_hunks.initial_read_requests(self.ctx, self.m, full)
        self.assertTrue(planned)
        reads = [r for r in planned if r["op"] == "read"]
        self.assertTrue(reads)
        self.assertTrue(all(1 < r["hunk"]["line_start"] <= 61 <= r["hunk"]["line_end"] < 120 for r in reads))

    def test_snapshot_passes_verified_sizes_and_skips_known_binary_reads(self):
        seen = {}
        capture = review_coverage.capture
        def observe(*args, **kwargs):
            seen.update(kwargs["blob_sizes"])
            return capture(*args, **kwargs)
        with mock.patch.object(review_coverage, "capture", side_effect=observe):
            self.change({"image.png": (b"abc", b"defgh"), "story.txt": (b"first\n", b"second\n")})
        repo = workspace.repository(self.m, self.repo_id)
        changes = {c["path"]: c for c in repo["changed_files"] if c["source"] == "head"}
        for name, expected in (("image.png", [3, 5]), ("story.txt", [6, 7])):
            self.assertEqual(expected, [seen[changes[name][side]] for side in ("old_blob", "new_blob")])
        rules = {rule["path"]: rule for rule in self.m["coverage_requirements"]}
        self.assertIn("gap", rules["image.png"])
        self.assertTrue(rules["story.txt"]["ranges"])


class IsolatedRules(TestCase):
    def test_each_consumer_matches_only_its_own_lines(self):
        nodes = []
        for i, (rid, n, effect) in enumerate((("seed", 1, "related"), ("peer", 12, "affected"),
                                               ("peer", 200, "compatible"))):
            key = dict(repo=rid, source="head", path="x.py")
            nodes.append(dict(**key, id=str(i), status="reviewed", effect=effect,
                              related_to=["0"] if i else [], evidence=[dict(key, line_start=n, line_end=n+2)]))
        draft = dict(impact_coverage=nodes, coverage=[dict(impact_ids=["0"])],
                     repository_coverage=[dict(repo=name, status="related") for name in ("seed", "peer")],
                     findings=[dict(evidence=[dict(nodes[1]["evidence"][0], line_start=14, line_end=15)])])
        def errors():
            result = []
            review_outcomes._effects(draft, "seed", lambda *a: result.append(a), [])
            return result
        self.assertFalse(errors())
        nodes[2]["effect"] = "affected"
        self.assertTrue(errors())
        nodes[2]["evidence"] = [dict(repo="peer", source="head", path="x.py")]
        self.assertTrue(errors())

    def test_binary_changes_never_load_bodies(self):
        changes = [dict(source="head", path=f"asset_{i}.png", old_blob=f"{i+1:040x}",
                        new_blob=f"{i+101:040x}", binary=True) for i in range(64)]
        m = dict(selected_repo="seed", required_coverage=[True],
                 repositories=[dict(id="seed", patches=[], changed_files=changes)])
        with mock.patch.object(workspace.FixedSourceCache, "prefetch") as fetch, \
                mock.patch.object(workspace.FixedSourceCache, "read", return_value=b"") as read:
            rules = review_coverage.capture(Path.cwd(), m, None)
        self.assertEqual(64, len(rules))
        self.assertTrue(all(rule.get("gap") for rule in rules))
        fetch.assert_not_called()
        read.assert_not_called()

    def test_prefetch_is_byte_bounded_and_large_files_remain_reviewable(self):
        changes = [dict(source="head", path=f"file{i}.txt", old_blob=f"{i+1:040x}",
                        new_blob=f"{i+101:040x}", binary=False) for i in range(5)]
        sizes = {c[side]: (10 if i == 2 else 2)*1024**2 for i, c in enumerate(changes)
                 for side in ("old_blob", "new_blob")}
        m = dict(selected_repo="seed", required_coverage=[True],
                 repositories=[dict(id="seed", patches=[], changed_files=changes)])
        with mock.patch.object(workspace.FixedSourceCache, "prefetch") as fetch, \
                mock.patch.object(workspace.FixedSourceCache, "read", side_effect=[b"a", b"b"]*5):
            rules = review_coverage.capture(Path.cwd(), m, None, blob_sizes=sizes)
        self.assertEqual([c["path"] for c in changes], [r["path"] for r in rules])
        self.assertTrue(all(r["ranges"] for r in rules))
        self.assertEqual([4, 4], [len(call.args[1]) for call in fetch.call_args_list])
        self.assertFalse(any(req["path"] == "file2.txt" for call in fetch.call_args_list for req in call.args[1]))

    def test_pre_fix_v5_capture_requires_its_bound_helper(self):
        old = {"review_policy": {"version": review_policy.COVERAGE_VERSION,
                                 "search_format": review_policy.SEARCH_FORMAT}}
        with self.assertRaisesRegex(review_policy.EvidenceVersionError, "original"):
            review_policy.require_supported_evidence(old)
