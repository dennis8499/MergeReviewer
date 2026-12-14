"""Paired local helper measurements against the working tree's pre-v5 commit.

The model acceptance baseline stays pinned separately in acceptance_baseline.
Run via python -X utf8 -B -m tests.benchmark_v5 --output-dir <new-directory>.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from tests import replay_log_workflow as replay
from tests.acceptance_baseline import skill_digest

REVISION = "08094122d4d2e1de6fdab8ce880f41e099f6fedb"
BASELINE_SHA = "9c341afb9f0ad9ead2ac54facc1274f7cfc20f51f19a7c2e9448993ddc4a3a49"
EXTRA = {"priority_counts", "dependency_summary", "coverage_summary", "affected_repositories",
         "comparison_summary", "comparison_index", "comparison_sha256"}


def read_trial(skill):
    """A single verified byte provider isolates repeat display work from I/O."""
    sys.path.insert(0, str(skill / "scripts"))
    import review_workspace as workspace
    import review_content

    cache = workspace.FixedSourceCache(skill, None)
    data = b"".join(b"regular_value_%d = amount * 100\n" % n for n in range(10000))
    cache.read = lambda repo, name, path: data
    repo = {"id": "repo-000", "review_source": "head", "sources": {"head": {"ref": "a" * 40}}}
    manifest = {"repositories": [repo]}
    calls = 0
    original = review_content.redact_lines

    def count(*args):
        nonlocal calls
        calls += 1
        return original(*args)
    review_content.redact_lines = count
    results = []
    times = []
    for n in range(12):
        started = time.perf_counter()
        results.append(workspace.read(skill, manifest, repo["id"], "金額 file.py", None, cache=cache,
                                      line_start=n * 800 + 1, line_end=n * 800 + 47))
        times.append(time.perf_counter() - started)
    return {"cold": times[0], "warm": statistics.median(times[1:]), "total": sum(times),
            "redactions": calls, "sha256": hashlib.sha256(json.dumps(results, sort_keys=True).encode()).hexdigest()}


def paired_ratio(pairs, field):
    return statistics.median(pair["candidate"][field] / pair["baseline"][field] for pair in pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--read-trial", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.read_trial:
        print(json.dumps(read_trial(args.read_trial)))
        return 0
    if args.output_dir is None or args.repeats < 5:
        parser.error("choose a new --output-dir and at least five alternating pairs")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    baseline, candidate, identity = replay.freeze(output, REVISION, replay.ROOT / "skills/merge-reviewer")
    identity.update(baseline_skill_sha256=skill_digest(baseline), candidate_skill_sha256=skill_digest(candidate))
    replay.save(output / "identity.json", identity)
    if identity["baseline_skill_sha256"] != BASELINE_SHA:
        raise ValueError("unexpected baseline")
    paths = {"baseline": baseline, "candidate": candidate}
    expected = None
    workflow, windows = {mode: [] for mode in ("cold", "warm", "staggered")}, []
    with tempfile.TemporaryDirectory(prefix="v5-") as root:
        repo = replay.fixture(Path(root))
        for mode, i in [(mode, i) for mode in workflow for i in range(0 if mode == "cold" else -1, args.repeats)]:
            pair, rows = {}, {}
            source = repo
            if mode == "staggered":
                # Each pair sees a new checkout of the same commits. Retain the
                # prior runtime receipts, as a sequence of independent reviews does.
                source = Path(root) / f"repo{i+1}" / "workspace" / repo.name
                shutil.copytree(repo, source, ignore=shutil.ignore_patterns("review-reports"))
            for label in (paths if i % 2 == 0 else reversed(paths)):
                dest = output / f"{mode}-{i+1:02}-{label}"
                runtime = None if mode == "cold" else Path(root) / mode / label
                if mode == "staggered":
                    time.sleep(.25)
                metrics, signature = replay.worker(paths[label], source, dest, "paging", runtime=runtime)
                outcome = signature["outcome"]
                if label == "candidate":
                    if (not EXTRA <= outcome.keys() or outcome["priority_counts"] != dict(P0=0, P1=0, P2=1, P3=0)
                            or outcome["coverage_summary"]["gaps"] != 0 or outcome["affected_repositories"]
                            or outcome["dependency_summary"]["total"] or outcome["comparison_summary"] is not None):
                        raise AssertionError("new outcome failed its independent oracle")
                    signature = {**signature, "outcome": {k: v for k, v in outcome.items() if k not in EXTRA}}
                if expected is not None and signature != expected:
                    raise AssertionError("frozen sources, pages, findings, report or existing outcome changed")
                expected = signature
                pair[label] = metrics
                if mode != "cold":
                    continue
                rows[label] = json.loads(subprocess.check_output(
                    [sys.executable, "-X", "utf8", "-B", "-m", "tests.benchmark_v5",
                     "--read-trial", str(paths[label])], cwd=replay.ROOT))
            if i < 0:
                continue
            if mode == "cold":
                if rows["baseline"]["sha256"] != rows["candidate"]["sha256"] or rows["candidate"]["redactions"] != 1:
                    raise AssertionError("repeated window output or cache work changed")
                windows.append(rows)
            workflow[mode].append(pair)
            replay.save(output / f"{mode}-pair-{i+1}.json", {"workflow": pair, "windows": rows})
            print("passed pair", mode, i+1, flush=True)
    ratios = {mode: paired_ratio(pairs, "helper_workflow_seconds") for mode, pairs in workflow.items()}
    passed = all(value <= 1.05 for value in ratios.values())
    report = {**identity, "workflow": workflow, "windows": windows, "helper_ratio": ratios,
              "staggered_definition": "Sequential starts on independent checkouts with prior receipts retained.",
              "window_ratios": {k: paired_ratio(windows, k) for k in ("cold", "warm", "total")},
              "helper_within_5_percent": passed, "sources_findings_gaps_equal": True,
              "model_tokens": None, "model_review_seconds": None}
    replay.save(output / "summary.json", report)
    print(json.dumps({k: v for k, v in report.items() if k not in ("windows", "workflow")}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
