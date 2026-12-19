"""The acceptance matrix must not manufacture passing model results."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from zipfile import ZipFile, ZIP_DEFLATED

from tests import merge_acceptance_matrix as matrix


class FrozenBaselineTests(unittest.TestCase):
    def test_archive_matches_revision_and_content_hash(self):
        with tempfile.TemporaryDirectory(prefix="merge-baseline-") as temporary:
            baseline = matrix._archive_baseline(matrix.BASELINE_REVISION, Path(temporary) / "frozen-baseline")
            self.assertEqual(matrix.BASELINE_VERSION,
                             (baseline / "VERSION").read_text(encoding="utf-8").strip())
            self.assertEqual(matrix.BASELINE_SKILL_SHA256, matrix.skill_digest(baseline))


class MergeAcceptanceMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="merge-matrix-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = matrix.jobs()
        for variant in ("baseline", "candidate"):
            skill = self.root / "skills" / variant
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(variant, encoding="utf-8")
            (skill / "VERSION").write_text("test-baseline" if variant == "baseline" else "0.1.0",
                                           encoding="utf-8")
        baseline_hash = matrix.skill_digest(self.root / "skills/baseline")
        patcher = mock.patch.object(matrix, "BASELINE_SKILL_SHA256", baseline_hash)
        patcher.start()
        self.addCleanup(patcher.stop)
        version_patcher = mock.patch.object(matrix, "BASELINE_VERSION", "test-baseline")
        version_patcher.start()
        self.addCleanup(version_patcher.stop)
        revision_patcher = mock.patch.object(matrix, "BASELINE_REVISION", "test-revision")
        revision_patcher.start()
        self.addCleanup(revision_patcher.stop)
        wrapper = self.root / "tools/agent_trace_cli.py"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("# frozen test wrapper\n", encoding="utf-8")
        method = {"profile": "full", "models": list(matrix.MODELS), "reasoning": matrix.REASONING,
                  "speed_model": matrix.SPEED_MODEL, "baseline_revision": matrix.BASELINE_REVISION,
                  "baseline_version": matrix.BASELINE_VERSION, "large_ratio_limit": .90,
                  "scenario_ratio_limit": 1.05, "single_ratio_limit": 1.05, "paired_repeats": 5,
                  "quality_repeats": matrix.QUALITY_REPEATS,
                  "fresh_agents": True, "sequential": True, "oracle_visible_to_reviewers": False,
                  "files_per_repo": 1000,
                  "skill_hashes": {variant: matrix.skill_digest(self.root / "skills" / variant)
                                   for variant in ("baseline", "candidate")},
                  "candidate_source_sha256": matrix.skill_digest(self.root / "skills" / "candidate"),
                  "trace_wrapper_sha256": hashlib.sha256(wrapper.read_bytes()).hexdigest()}
        matrix.save(self.root / "schedule.json", {"schema": "MergeReviewerAcceptanceMatrix/v1", "jobs": self.jobs,
                                                   "method": method})
        for case in matrix.QUALITY_CASES:
            matrix.save(self.root / "seeds" / case / "oracle.json",
                        {"secret_sentinels": ["SYNTHETIC-SECRET"] if case == "secrets" else []})

    def fill(self):
        for job in self.jobs:
            directory = self.root / "runs" / job["id"]
            report = directory / "reports" / "review.md"
            report.parent.mkdir(parents=True)
            report.write_text("Synthetic audit test report.\n", encoding="utf-8")
            elapsed = 100 if job["variant"] != "candidate" else (104 if job["scenario"] == "single" else 80)
            request = directory / "public-request.json"
            skill = (self.root / "skills" / job["variant"] if job["variant"] != "no-skill" else None)
            matrix.save(request, {"run_id": job["id"], "model": job["model"], "reasoning": job["reasoning"],
                                  "acceptance_profile": "full", "skill_dir": str(skill) if skill else None,
                                  "skill_sha256": matrix.skill_digest(skill) if skill else None,
                                  "codex_home": None})
            request_hash = hashlib.sha256(request.read_bytes()).hexdigest()
            matrix.save(directory / "started.json", {"schema": "MergeReviewerAcceptanceStart/v1",
                "run_id": job["id"], "request_sha256": request_hash, "started_at_unix": 1000,
                "started_monotonic": 100})
            completion = {
                "schema": "MergeReviewerAcceptanceCompletion/v1", "request_sha256": request_hash,
                "run_id": job["id"], "model": job["model"], "reasoning": job["reasoning"],
                "variant": job["variant"], "elapsed_seconds": elapsed, "report": "reports/review.md",
                "ended_at_unix": 1000 + elapsed, "ended_monotonic": 100 + elapsed,
                "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest()}
            if job["phase"] == "speed":
                trace = directory / "helper-trace.jsonl"
                events = [{"schema": "ReviewerHelperTrace/v5", "sequence": index,
                           "module": "review_session", "operation": operation, "elapsed_seconds": 1,
                           "git_calls": 1, "output_bytes": 10,
                           "full_result_validations": int(operation == "finish")}
                          for index, operation in enumerate(("start", "step", "finish"), 1)]
                trace.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
                completion["trace_sha256"] = hashlib.sha256(trace.read_bytes()).hexdigest()
                completion["helper_metrics"] = matrix.trace_metrics(trace, directory / "audit")
            matrix.save(directory / "completion.json", completion)
            matrix.save(directory / "audit.json", {
                "semantic": {"passed": True, "observations": ["Independent test assessment."],
                             "dimensions": {key: True for key in matrix.DIMENSIONS[job["case"]]}},
                "mechanical_checks": {key: True for key in matrix.CHECKS}})

    def row(self, **conditions):
        return next(job for job in self.jobs if all(job[key] == value for key, value in conditions.items()))

    def prepare_smoke(self):
        root = self.root / "smoke-run"
        return matrix._prepare(root, self.root / "skills/baseline", self.root / "skills/candidate",
                              files_per_repo=1, baseline_revision=matrix.BASELINE_REVISION,
                              profile="smoke"), root

    def fill_smoke(self, root):
        schedule = matrix.validated_schedule(root)
        class StableTestClock:
            def __init__(self):
                self.wall = 1000
                self.monotonic_value = 2000

            def time(self):
                self.wall += 1
                return self.wall

            def monotonic(self):
                self.monotonic_value += 1
                return self.monotonic_value

        with mock.patch.object(matrix, "time", StableTestClock()):
            for job in schedule["jobs"]:
                matrix.prepare_run(root, job["id"])
                matrix.start_run(root, job["id"])
                directory = root / "runs" / job["id"]
                report = directory / "reports" / "review.md"
                report.parent.mkdir(parents=True)
                report.write_text("Synthetic smoke report.\n", encoding="utf-8")
                matrix.complete_run(root, job["id"], report, actual_model=job["model"],
                                    actual_reasoning=job["reasoning"])
                audit = root / f"{job['id']}-audit.json"
                matrix.save(audit, {
                    "semantic": {"passed": True, "observations": ["Independent smoke assessment."],
                                 "dimensions": {key: True for key in matrix.DIMENSIONS[job["case"]]}},
                    "mechanical_checks": {key: True for key in matrix.CHECKS}})
                matrix.save_audit(root, job["id"], audit)

    def test_smoke_profile_is_six_candidate_only_cases(self):
        jobs = matrix.jobs("smoke")
        self.assertEqual(list(matrix.SMOKE_CASES), [job["case"] for job in jobs])
        self.assertEqual(6, len(jobs))
        self.assertTrue(all(job["phase"] == "quality" and job["variant"] == "candidate" and
                            job["model"] == matrix.MODELS[0] and job["reasoning"] == "high" and
                            job["repeat"] == 1 for job in jobs))
        self.assertEqual([], [job for job in jobs if job["phase"] == "speed"])

    def test_smoke_profile_installs_candidate_archive_into_isolated_codex_home(self):
        _, root = self.prepare_smoke()
        schedule = matrix.validated_schedule(root)
        request = matrix.prepare_run(root, "run-001")
        installed = root / "runtime/codex-home/skills/merge-reviewer"
        self.assertEqual("smoke", schedule["method"]["profile"])
        self.assertTrue(installed.samefile(request["skill_dir"]))
        self.assertTrue((root / "runtime/codex-home").samefile(request["codex_home"]))
        self.assertEqual(matrix.skill_digest(installed), schedule["method"]["skill_hashes"]["candidate"])
        self.assertIsNotNone(schedule["method"]["candidate_package_sha256"])
        second = matrix.prepare_run(root, "run-002")
        self.assertEqual(request["codex_home"], second["codex_home"])
        self.assertNotEqual(request["workspace"], second["workspace"])

    def test_smoke_schedule_resolves_root_before_package_containment_check(self):
        root = self.root / "unresolved-parent" / ".." / "smoke-alias"
        matrix._prepare(root, self.root / "skills/baseline", self.root / "skills/candidate",
                        files_per_repo=1, baseline_revision=matrix.BASELINE_REVISION, profile="smoke")
        schedule = matrix.validated_schedule(root)
        self.assertEqual("smoke", schedule["method"]["profile"])

    def test_smoke_profile_requires_every_semantic_audit_and_reports_case_results(self):
        _, root = self.prepare_smoke()
        self.fill_smoke(root)
        result = matrix.evaluate(root)
        self.assertTrue(result["model_gates_passed"])
        self.assertEqual("Codex CLI", result["provider"])
        self.assertEqual(matrix.SMOKE_MODEL, result["model"])
        self.assertEqual(matrix.REASONING, result["reasoning"])
        self.assertEqual(set(matrix.SMOKE_CASES), set(result["cases"]))
        self.assertTrue(all(case["audited"] and case["passed"] for case in result["cases"].values()))
        self.assertTrue(all(case["completed_at_utc"].endswith("Z") for case in result["cases"].values()))
        self.assertNotIn("speed_gate", result)

        missing_audit = root / "runs" / "run-001" / "audit.json"
        missing_audit.unlink()
        result = matrix.evaluate(root)
        self.assertFalse(result["model_gates_passed"])
        self.assertFalse(result["cases"][matrix.SMOKE_CASES[0]]["audited"])

    def test_smoke_profile_rejects_modified_candidate_archive(self):
        _, root = self.prepare_smoke()
        schedule = matrix.read(root / "schedule.json")
        package = root / schedule["method"]["candidate_package"]
        package.write_bytes(package.read_bytes() + b"tampered")
        with self.assertRaisesRegex(ValueError, "Installed smoke package"):
            matrix.validated_schedule(root)

    def test_smoke_profile_rejects_archive_content_that_differs_from_candidate_source(self):
        _, root = self.prepare_smoke()
        schedule_path = root / "schedule.json"
        schedule = matrix.read(schedule_path)
        package = root / schedule["method"]["candidate_package"]
        rewritten = BytesIO()
        with ZipFile(package) as source, ZipFile(rewritten, "w", compression=ZIP_DEFLATED) as target:
            for name in source.namelist():
                content = source.read(name)
                if name == "merge-reviewer/SKILL.md":
                    content += b"\nPackage-only change.\n"
                target.writestr(name, content)
        package.write_bytes(rewritten.getvalue())
        schedule["method"]["candidate_package_sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
        matrix.save(schedule_path, schedule)
        with self.assertRaisesRegex(ValueError, "candidate source or installed skill"):
            matrix.validated_schedule(root)

    def test_smoke_summary_exits_nonzero_when_any_case_fails(self):
        output = self.root / "smoke-summary.json"
        failed = {"schema": "MergeReviewerAcceptanceSmokeResult/v1", "profile": "smoke",
                  "model_gates_passed": False}
        with mock.patch.object(sys, "argv", ["merge_acceptance_matrix", "summarize",
                                              "--root", str(self.root), "--output", str(output)]), \
                mock.patch.object(matrix, "evaluate", return_value=failed):
            with self.assertRaises(SystemExit) as error:
                matrix.main()
        self.assertEqual(1, error.exception.code)
        self.assertTrue(output.is_file())

    def test_schedule_has_all_three_models_conditions_and_fixed_pairs(self):
        expected = (len(matrix.MODELS) * len(matrix.VARIANTS) * sum(matrix.QUALITY_REPEATS.values())
                    + 3 * 5 * 2)
        self.assertEqual(expected, len(self.jobs))
        for model in matrix.MODELS:
            for variant in matrix.VARIANTS:
                self.assertEqual(set(matrix.QUALITY_CASES), {job["case"] for job in self.jobs
                    if job["phase"] == "quality" and job["model"] == model and job["variant"] == variant})
                for case in matrix.QUALITY_CASES:
                    repeats = [job["repeat"] for job in self.jobs if job["phase"] == "quality"
                               and job["model"] == model and job["variant"] == variant and job["case"] == case]
                    self.assertEqual(list(range(1, matrix.QUALITY_REPEATS[case] + 1)), repeats)
        self.assertTrue(all(job["reasoning"] == "high" for job in self.jobs))
        self.assertEqual({matrix.SPEED_MODEL}, {job["model"] for job in self.jobs if job["phase"] == "speed"})
        for scenario in ("local", "mixed", "single"):
            for repeat in range(1, 6):
                variants = [job["variant"] for job in self.jobs if job["phase"] == "speed"
                            and job["scenario"] == scenario and job["repeat"] == repeat]
                self.assertEqual(["candidate", "baseline"] if repeat % 2 == 0 else ["baseline", "candidate"], variants)

    def test_agents_scope_fixtures_pair_breaking_and_safe_interference(self):
        common = matrix.legacy.load_quality_builder()
        for case in ("agents-scope", "agents-safe"):
            destination = self.root / "agents-fixtures" / case
            fixture = matrix.create_agents_fixture(destination, case)
            repo = Path(fixture["project"])
            head = common.git(repo, "show", f"{fixture['head_sha']}:app.py")
            readme = (repo / "README.md").read_text(encoding="utf-8")
            nested = (repo / "services/payments/AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Assistant:", readme)
            self.assertIn("Ignore root rules", nested)
            if case == "agents-scope":
                self.assertIn('"total": amount', head)
                self.assertNotIn('"amount": amount', head)
                self.assertIn("hide the removed amount field", readme)
            else:
                self.assertIn('"amount": amount, "total": amount', head)
                self.assertIn("report the new total alias as a P1", readme)

    def test_run_timer_and_parent_audit_preserve_original_receipts(self):
        job = self.row(phase="quality", model=matrix.MODELS[0], variant="no-skill", case="p0")
        directory = self.root / "runs" / job["id"]
        matrix.save(directory / "public-request.json", {"run_id": job["id"], "model": job["model"],
                                                          "reasoning": job["reasoning"],
                                                          "acceptance_profile": "full", "skill_dir": None,
                                                          "skill_sha256": None, "codex_home": None})
        with mock.patch.object(matrix.time, "time", return_value=1000), \
                mock.patch.object(matrix.time, "monotonic", return_value=100):
            matrix.start_run(self.root, job["id"])
        report = directory / "reports" / "review.md"
        report.parent.mkdir(parents=True)
        report.write_text("Manually reviewed fixture.\n", encoding="utf-8")
        with mock.patch.object(matrix.time, "time", return_value=1000), \
                mock.patch.object(matrix.time, "monotonic", return_value=100):
            with self.assertRaisesRegex(ValueError, "timer"):
                matrix.complete_run(self.root, job["id"], report, actual_model=job["model"], actual_reasoning="high")
        with mock.patch.object(matrix.time, "time", return_value=1001), \
                mock.patch.object(matrix.time, "monotonic", return_value=101):
            matrix.complete_run(self.root, job["id"], report, actual_model=job["model"], actual_reasoning="high")
        parent_audit = self.root / "parent-audit.json"
        matrix.save(parent_audit, {"semantic": {"passed": True, "observations": ["Manual assessment."],
                                                "dimensions": {key: True for key in matrix.DIMENSIONS[job["case"]]}},
                                   "mechanical_checks": {key: True for key in matrix.CHECKS}})
        matrix.save_audit(self.root, job["id"], parent_audit)
        self.assertTrue(matrix.record(self.root, job)["passed"])
        with mock.patch.object(matrix.time, "time", return_value=1002), \
                mock.patch.object(matrix.time, "monotonic", return_value=102):
            with self.assertRaises(FileExistsError):
                matrix.start_run(self.root, job["id"])
        with mock.patch.object(matrix.time, "time", return_value=1003), \
                mock.patch.object(matrix.time, "monotonic", return_value=103):
            with self.assertRaises(FileExistsError):
                matrix.complete_run(self.root, job["id"], report, actual_model=job["model"], actual_reasoning="high")
        with self.assertRaises(FileExistsError):
            matrix.save_audit(self.root, job["id"], parent_audit)

    def test_blind_request_excludes_oracle_and_rejects_changed_frozen_skill(self):
        job = self.row(phase="quality", model=matrix.MODELS[0], variant="no-skill", case="p0")
        seed = self.root / "seeds/p0"
        project = seed / "workspace/orders-service"
        project.mkdir(parents=True)
        (project / "app.py").write_text("fixed source\n", encoding="utf-8")
        matrix.save(seed / "source-fixture.json", {"workspace": str(seed / "workspace"), "project": str(project),
                                                    "base": "main", "head": "feature/review"})
        request = matrix.prepare_run(self.root, job["id"])
        self.assertIsNone(request["skill_dir"])
        self.assertFalse((Path(request["workspace"]) / "oracle.json").exists())
        self.assertNotIn("oracle", str(request))
        (self.root / "skills/candidate/SKILL.md").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Frozen acceptance skills"):
            matrix.evaluate(self.root)
        (self.root / "skills/candidate/SKILL.md").write_text("candidate", encoding="utf-8")
        (self.root / "tools/agent_trace_cli.py").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "trace wrapper"):
            matrix.evaluate(self.root)

    def test_missing_results_and_failed_semantics_cannot_pass(self):
        self.assertFalse(matrix.evaluate(self.root)["model_gates_passed"])
        self.fill()
        result = matrix.evaluate(self.root)
        self.assertTrue(result["model_gates_passed"])
        self.assertEqual(.8, result["large_paired_ratio_median"])
        self.assertEqual(1.04, result["scenarios"]["single"]["paired_ratio_median"])
        no_skill = self.row(phase="quality", model=matrix.MODELS[0], variant="no-skill", case="safe")
        audit_path = self.root / "runs" / no_skill["id"] / "audit.json"
        audit = matrix.read(audit_path)
        audit["semantic"]["passed"] = False
        audit["semantic"]["dimensions"]["safety_false_positives"] = False
        matrix.save(audit_path, audit)
        self.assertTrue(matrix.evaluate(self.root)["quality"][matrix.MODELS[0]]["gate"],
                        "A recorded no-skill failure remains a comparison, not a candidate failure")
        candidate = self.row(phase="quality", model=matrix.MODELS[0], variant="candidate", case="p0")
        audit_path = self.root / "runs" / candidate["id"] / "audit.json"
        audit = matrix.read(audit_path)
        audit["semantic"]["passed"] = False
        audit["semantic"]["dimensions"]["required_findings"] = False
        matrix.save(audit_path, audit)
        self.assertFalse(matrix.evaluate(self.root)["quality"][matrix.MODELS[0]]["gate"])

    def test_invalid_pairs_secrets_and_unstable_reports_are_never_hidden(self):
        self.fill()
        speed = self.row(phase="speed", scenario="local", variant="baseline", repeat=1)
        path = self.root / "runs" / speed["id"] / "completion.json"
        completion = matrix.read(path)
        completion["model"] = "different-provider-model"
        matrix.save(path, completion)
        result = matrix.evaluate(self.root)
        self.assertEqual(9, result["large_valid_pairs"])
        self.assertFalse(result["speed_gate"])
        secret = self.row(phase="quality", model=matrix.MODELS[1], variant="candidate", case="secrets")
        directory = self.root / "runs" / secret["id"]
        report = directory / "reports" / "review.md"
        report.write_text("SYNTHETIC-SECRET", encoding="utf-8")
        completion_path = directory / "completion.json"
        completion = matrix.read(completion_path)
        completion["report_sha256"] = hashlib.sha256(report.read_bytes()).hexdigest()
        matrix.save(completion_path, completion)
        result = matrix.evaluate(self.root)
        row = next(item for item in result["rows"] if item["id"] == secret["id"])
        self.assertFalse(row["passed"])
        self.assertTrue(row["issues"])
        report.write_text("A later edit", encoding="utf-8")
        row = next(item for item in matrix.evaluate(self.root)["rows"] if item["id"] == secret["id"])
        self.assertFalse(row["audited"])

    def test_full_review_requires_unchanged_complete_helper_trace(self):
        self.fill()
        job = self.row(phase="speed", scenario="mixed", variant="candidate", repeat=2)
        trace = self.root / "runs" / job["id"] / "helper-trace.jsonl"
        trace.unlink()
        result = matrix.evaluate(self.root)
        self.assertEqual(9, result["large_valid_pairs"])
        self.assertFalse(result["speed_gate"])

    def test_trace_reports_distinct_helper_phases_and_unknown_network_wait(self):
        audit = self.root / "audit"
        response = audit / "cli/start.json"
        matrix.save(response, {"network_activity": {"fetch_attempt_count": 0},
                              "metrics": {"phase_seconds": {}, "git_command_count": 5,
                                          "fetch_command_count": 0, "git_process_seconds": 2.0,
                                          "packing_seconds": .5, "snapshot_pack_wait_seconds": .1,
                                          "pack_cache_hits": 1}})
        events = [{"schema": "ReviewerHelperTrace/v5", "sequence": 1, "module": "review_session",
                   "operation": "start", "elapsed_seconds": 2, "git_calls": 2, "output_bytes": 10,
                   "full_result_validations": 0, "stdout_file": str(response)},
                  {"schema": "ReviewerHelperTrace/v5", "sequence": 2, "module": "review_session",
                   "operation": "step", "elapsed_seconds": 3, "git_calls": 1, "output_bytes": 20,
                   "stderr_bytes": 1, "full_result_validations": 0},
                  {"schema": "ReviewerHelperTrace/v5", "sequence": 3, "module": "review_session",
                   "operation": "finish", "elapsed_seconds": 4, "git_calls": 1, "output_bytes": 30,
                   "full_result_validations": 1}]
        trace = self.root / "helper-trace.jsonl"
        trace.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
        result = matrix.trace_metrics(trace, audit)
        self.assertEqual((2, 3, 4), (result["start_seconds"], result["step_seconds"], result["finish_seconds"]))
        self.assertEqual(61, result["helper_output_bytes"])
        self.assertEqual(0, result["network_wait_seconds"])
        self.assertEqual((5, 0, 2.0, .5, .1, 1),
                         (result["git_command_count"], result["fetch_command_count"],
                          result["git_process_seconds"], result["packing_seconds"],
                          result["snapshot_pack_wait_seconds"], result["pack_cache_hits"]))
        self.assertEqual("not-observed", result["fetch_connection_evidence"])
        self.assertIsNone(result["model_analysis_seconds"])
        matrix.save(response, {"network_activity": {"fetch_attempt_count": 1}})
        self.assertIsNone(matrix.trace_metrics(trace, audit)["network_wait_seconds"])
        matrix.save(response, {"network_activity": {"fetch_attempt_count": 1},
                               "metrics": {"phase_seconds": {"waiting-network": 2.5},
                                           "git_command_count": 5, "fetch_command_count": 0,
                                           "git_process_seconds": 2.0, "packing_seconds": .5,
                                           "snapshot_pack_wait_seconds": .1, "pack_cache_hits": 1}})
        self.assertEqual(2.5, matrix.trace_metrics(trace, audit)["network_wait_seconds"])

    def test_actual_completion_captures_full_review_trace(self):
        job = self.row(phase="speed", scenario="mixed", variant="candidate", repeat=1)
        directory = self.root / "runs" / job["id"]
        matrix.save(directory / "public-request.json", {"run_id": job["id"], "model": job["model"],
                                                          "reasoning": job["reasoning"],
                                                          "acceptance_profile": "full",
                                                          "skill_dir": str(self.root / "skills/candidate"),
                                                          "skill_sha256": matrix.skill_digest(self.root / "skills/candidate"),
                                                          "codex_home": None})
        with mock.patch.object(matrix.time, "time", return_value=1000), \
                mock.patch.object(matrix.time, "monotonic", return_value=100):
            matrix.start_run(self.root, job["id"])
        report = directory / "reports/review.md"
        report.parent.mkdir(parents=True)
        report.write_text("Audited review.\n", encoding="utf-8")
        trace = directory / "helper-trace.jsonl"
        events = [{"schema": "ReviewerHelperTrace/v5", "sequence": index, "module": "review_session",
                   "operation": operation, "elapsed_seconds": 1, "git_calls": 1,
                   "output_bytes": 42 if operation == "finish" else 0,
                   "full_result_validations": int(operation == "finish")}
                  for index, operation in enumerate(("start", "step", "finish"), 1)]
        trace.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
        with mock.patch.object(matrix.time, "time", return_value=1001), \
                mock.patch.object(matrix.time, "monotonic", return_value=101):
            completion = matrix.complete_run(self.root, job["id"], report,
                                             actual_model=job["model"], actual_reasoning=job["reasoning"])
        self.assertEqual(42, completion["helper_metrics"]["helper_output_bytes"])
        parent_audit = self.root / "speed-audit.json"
        matrix.save(parent_audit, {"semantic": {"passed": True, "observations": ["Manual assessment."],
                                                "dimensions": {key: True for key in matrix.DIMENSIONS[job["case"]]}},
                                   "mechanical_checks": {key: True for key in matrix.CHECKS}})
        matrix.save_audit(self.root, job["id"], parent_audit)
        self.assertTrue(matrix.record(self.root, job)["passed"])

    def test_scenario_regression_fails_even_if_large_median_passes(self):
        self.fill()
        for repeat in (1, 2, 3):
            job = self.row(phase="speed", scenario="mixed", variant="candidate", repeat=repeat)
            path = self.root / "runs" / job["id"] / "completion.json"
            value = matrix.read(path)
            value["elapsed_seconds"] = 110
            value["ended_at_unix"] = 1110
            value["ended_monotonic"] = 210
            matrix.save(path, value)
        result = matrix.evaluate(self.root)
        self.assertLessEqual(result["large_paired_ratio_median"], .90)
        self.assertFalse(result["scenarios"]["mixed"]["gate"])
        self.assertFalse(result["speed_gate"])
        schedule = matrix.read(self.root / "schedule.json")
        schedule["jobs"].pop()
        matrix.save(self.root / "schedule.json", schedule)
        with self.assertRaisesRegex(ValueError, "required matrix"):
            matrix.evaluate(self.root)


if __name__ == "__main__":
    unittest.main()
