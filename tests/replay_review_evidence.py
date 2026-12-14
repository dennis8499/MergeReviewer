"""Replay two previously recorded review sessions on a verified local ZIP, without any model calls."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from tests.acceptance_baseline import skill_digest
from tests.discount_review_evaluation import check_report
from tests.replay_log_workflow import digest

SCENARIOS = {
    "general": ("va", ("local", "contract", "price-review")),
    "explicit": ("vb", ("lookup", "inventory", "readme", "author")),
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args):
    env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
           "GIT_CONFIG_VALUE_0": "false", "PYTHONDONTWRITEBYTECODE": "1"}
    child = subprocess.run([str(x) for x in args], capture_output=True, env=env, timeout=600)
    if child.returncode:
        raise RuntimeError(f"Offline replay failed ({child.returncode}) {child.stderr.decode('utf-8', 'replace')[-600:]}")
    return child.stdout.decode("utf-8").strip()


def replay(root, args, original):
    name = original["scenario"]
    group, files = SCENARIOS[name]
    source = (args.fixtures / group).resolve()
    audit = source / "audit"
    src = read(source / "source-fixture.json")
    prior = read(audit / "receipt.json")
    saved = args.records / (name + ".md")
    require(original["skill_sha256"] == digest(source / "skill"), "Recorded helper has changed")
    require(original["request_id"] == prior["request_id"] and
            original["sha256"] == sha(saved) == read(args.records / (name + ".receipt.json"))["report_sha256"],
            "Recorded session or report does not match the baseline")
    workspace = root / group
    repo = workspace / "orders-service"
    shutil.copytree(source / "workspace/orders-service", repo, ignore=shutil.ignore_patterns("review-reports"))
    for side in ("base", "head"):
        require(command("git", "-C", repo, "rev-parse", src[side]) == original[side], f"Unexpected {side}")
    history = []

    def run(operation, *arguments):
        cli = root / "merge-reviewer/scripts/review_session.py"
        raw = command(sys.executable, "-X", "utf8", "-B", cli, operation, *arguments)
        history.append({"operation": operation, "exit": 0})
        return json.loads(raw)

    started = run("start", "--workspace", workspace, "--project", repo, "--runtime-root", root / ("rt" + group),
                  "--base", src["base"], "--head", src["head"], "--draft-format", "compact", "--no-fetch")
    require(started["state"] == "ready" and not started["network_activity"]["fetch_attempt_count"],
            "Offline capture failed")
    identity = ["--runtime-root", started["runtime_root"], "--request-id", started["request_id"]]
    require(read(audit / (files[-1] + ".json"))[0]["expected_draft_sha256"] == started["draft_sha256"],
            "Initial draft differs from the recorded author request")
    for path in [Path(started["initial_hunk_reads_file"]), *(audit / (k + ".json") for k in files)]:
        operations = read(path)
        result = run("step", *identity, "--requests-file", path)
        ids = [k["id"] for k in operations]
        require(result["complete"] and ids == [k["id"] for k in result["operations"]], f"Batch failed {path.name}")
        history[-1].update(input=path.name, sha256=sha(path), ids=ids)
    original_draft, = (audit / "helper-audit/attempts").glob("*/draft.json")
    require(read(original_draft) == read(Path(started["draft_path"])), "Replayed draft differs")
    checked = run("check", *identity)
    require(not checked["errors"] and checked["ready_for_finish"] and checked["git_commands"] == 0,
            "Prepublication check failed")
    finished = run("finish", *identity)
    require(finished["state"] == "published" and finished["publication"]["verified"]
            and not finished["cleanup_pending"], "Publication or cleanup failed")
    outcome = finished["review_outcome"]
    if args.v5:
        from tests.benchmark_v5 import EXTRA
        require(outcome == finished["report_receipt"]["review_outcome"] and EXTRA <= outcome.keys(),
                "Missing v5 publication summary")
        require(outcome["priority_counts"] == dict(P0=0, P1=0, P2=1, P3=0)
                and outcome["coverage_summary"]["gaps"] == 0 and outcome["coverage_summary"]["reviewed"] == 1
                and outcome["coverage_summary"]["required_intervals"] == outcome["coverage_summary"]["observed_intervals"]
                and not outcome["affected_repositories"] and outcome["comparison_summary"] is None
                and not outcome["dependency_summary"]["total"] and len(outcome["comparison_index"]["findings"]) == 1,
                "Recorded case failed the v5 outcome checks")
        outcome = {k: v for k, v in outcome.items() if k not in EXTRA}
    require(outcome == prior["review_outcome"], "Review outcome differs")
    path = Path(finished["report_path"])
    require(sha(path) == finished["report_receipt"]["report_sha256"], "Receipt mismatch")
    reading = read(args.records / (name + ".reading.json"))
    body = path.read_text(encoding="utf-8")
    start, end = reading["example"]["finding"]
    require(saved.read_text(encoding="utf-8").splitlines()[start-1:end] == body.splitlines()[start-1:end],
            "Published finding changed")
    validated = check_report(body, reading, specified=name == "explicit")
    require(validated == original["checks"] and validated["passed"], "Numerical example mismatch")
    require(not command("git", "-C", repo, "diff", "--name-only", "HEAD", "--"), "Input repository changed")
    shutil.copyfile(path, args.output / (name + ".md"))
    return dict(scenario=name, original_request_id=prior["request_id"], replay_request_id=started["request_id"],
                helper_sha256=started["tool_identity"]["helper_sha256"], model_snapshot_sha256=original["skill_sha256"],
                base=original["base"], head=original["head"], calls=history, draft_sha256=checked["draft_sha256"],
                same_draft=True, same_finding=True, same_outcome=True, checks=validated,
                publication=finished["publication"], report_sha256=sha(path))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True, help="Digest from an independent local build")
    parser.add_argument("--records", type=Path, required=True, help="Original results, receipts and readings")
    parser.add_argument("--fixtures", type=Path, required=True, help="Parent of the preserved va and vb fixtures")
    parser.add_argument("--output", type=Path, required=True, help="New directory for the replay reports")
    parser.add_argument("--v5", action="store_true", help="Check the additional v5 summaries against this fixture.")
    args = parser.parse_args(argv)
    actual = sha(args.archive)
    require(actual == args.expected_sha256.lower(), "Candidate ZIP digest mismatch")
    records = read(args.records / "result.json")
    require(len(records) == 2 and {r["scenario"] for r in records} == set(SCENARIOS), "Expected both recordings")
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="r4-") as td:
        root = Path(td)
        with zipfile.ZipFile(args.archive) as package:
            package.extractall(root)
        report = {"archive_sha256": actual, "extracted_skill_sha256": skill_digest(root / "merge-reviewer"),
                  "model_calls": 0, "replays": [replay(root, args, row) for row in records]}
    (args.output / "zip-replay.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8")
    for row in report["replays"]:
        print(row["scenario"], len(row["calls"]), "CLI calls", row["checks"]["example"]["values"])


if __name__ == "__main__":
    main()
