"""Validate change coverage and connected impact evidence; publish one Markdown Merge Report."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import contextvars
from datetime import datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path
import re
import time
import merge_parent_coverage
import contract_boundary
import report_publication
import review_dependencies
import review_policy
import review_finding
import review_coverage
import review_search
import review_content
from review_validation import (ASSESSMENT_EVIDENCE, OWNERS, captured_blob, comparison_left_sources, contract_has_impact_anchor,
                               dependency_assessment_evidence_errors, dependency_evidence_matches, dependency_review_status,
                               dependency_usage_sources,
                               fixed_dependency_version, manual_go_version, required_dependency_locations,
                               coverage_impact_errors, coverage_reason, completion_preview,
                               evidence_within_involved_repos, finding_evidence_errors, finding_fingerprint, pending_confirmation_errors, reproduction_errors,
                               line_interval_valid, repo_disposition_error)

from review_workspace import (CONTEXT, RESULT, FixedSourceCache, FixedSearchCache, ancestor_noop,
                              SNAPSHOT_POLICY, evidence_repository, instructions,
                              repository, required_coverage, require, safe_path, source_environment,
                              validate_commit_path, validate_contract, verify_parent_blobs)

PRIORITIES = ("P0", "P1", "P2", "P3")
ENGINEERING_FIELDS = ("operation_scenario", "technical_trigger", "technical_explanation", "impact_scope", "engineering_fix")
REPORT_LAYOUT = "engineering-review/v1"
SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
VALIDATION_PROGRESS = contextvars.ContextVar("merge_review_validation_progress", default=None)


class ReportRenderError(RuntimeError):
    """An internal formatter failure after evidence validation, before staging."""


@contextmanager
def validation_progress(callback):
    """Observe this validation without changing legacy helper call signatures."""
    token = VALIDATION_PROGRESS.set(callback)
    try:
        yield
    finally:
        VALIDATION_PROGRESS.reset(token)


class ValidationProgress:
    def __init__(self, manifest, *, stage="validation"):
        self.callback = VALIDATION_PROGRESS.get()
        self.stage, self.activity, self.last_emit = stage, None, None
        self.activity_started = None
        self.activity_seconds = {}
        self.counts = {name: {"completed": 0, "total": total} for name, total in (
            ("repositories", sum(repo.get("state") != "error" for repo in manifest.get("repositories", []))),
            ("contracts", len(manifest.get("changed_contracts", []))),
            ("searches", sum(row.get("status") == "complete" for row in manifest.get("searches", []))))}

    def emit(self, activity, *, force=False):
        if self.callback is None:
            return
        moment = time.monotonic()
        changed = activity != self.activity
        if changed:
            if self.activity is not None and self.activity_started is not None:
                self.activity_seconds[self.activity] = (self.activity_seconds.get(self.activity, 0.0)
                                                        + max(0.0, moment - self.activity_started))
            self.activity, self.activity_started = activity, moment
        if force or changed or self.last_emit is None or moment - self.last_emit >= 1.0:
            self.last_emit = moment
            activity_seconds = dict(self.activity_seconds)
            activity_seconds[activity] = (activity_seconds.get(activity, 0.0)
                                          + max(0.0, moment - self.activity_started))
            self.callback(stage=self.stage, activity=activity,
                          completed=sum(row["completed"] for row in self.counts.values()),
                          total=sum(row["total"] for row in self.counts.values()),
                          validation={name: dict(row) for name, row in self.counts.items()},
                          activity_seconds=activity_seconds)

    def advance(self, category):
        row = self.counts[category]
        row["completed"] += 1
        self.emit(category, force=row["completed"] == row["total"])


def redact(value):
    """Omit common credentials from authored prose and report metadata too."""
    import review_content
    value = "\n".join(review_content.redact_auth_lines(str(value).split("\n"))[0])
    value = re.sub(r"(?is)-----BEGIN[^\r\n]*PRIVATE KEY-----.*?-----END[^\r\n]*PRIVATE KEY-----",
                   "[私鑰內容已省略]", str(value))
    value = re.sub(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/-]+=*", r"\1[已遮蔽]", value)
    value = re.sub(r"(?i)([\"']?\b(?:password|passwd|pwd|token|api[_-]?key|secret|access[_-]?key)\b[\"']?"
                   r"\s*[=:]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^;,\s&]+)", r"\1[已遮蔽]", value)
    value = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@", r"\1[已遮蔽]@", value)
    return value


def safe_excerpt(raw, path, start, end):
    """Classify the full frozen file before displaying its cited line range."""
    return _decoded_excerpt(review_content.decode_source(raw, path), path, start, end)


def _decoded_excerpt(source, path, start, end):
    source_lines, encoding, lossy = source
    if source_lines is None:
        return None, "二進位內容不顯示；保留固定來源、行號及內容 SHA-256。"
    if lossy:
        return None, "來源編碼無法可靠判定；為避免錯讀而省略文字，保留固定來源及內容 SHA-256。"
    decoded = "\n".join(source_lines)
    suffix = Path(path).suffix.lower()
    if suffix in {".pem", ".key", ".pfx", ".p12"} or re.search(r"(?i)BEGIN.*PRIVATE.*KEY", decoded):
        return None, "認證／私鑰內容已省略；保留固定來源、行號與內容 SHA-256。"
    if suffix in {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".config", ".env"} or Path(path).name.startswith(".env"):
        return None, "設定值已省略；保留固定來源、行號與內容 SHA-256。"
    if not source_lines:
        return None, None
    selected_lines = source_lines[start - 1:end]
    all_visible, _ = review_content.redact_lines(source_lines, path)
    visible = all_visible[start - 1:end]
    redacted = visible != selected_lines
    # The shared redactor distinguishes identifiers from credential values.
    # A keyword-only second pass would erase safe connectionString parameters
    # and GetConnectionString calls after they had already passed redaction.
    cleaned = "\n".join(visible)
    note = "敏感內容已遮蔽或省略；行號仍對應固定原始內容。" if redacted or cleaned != "\n".join(selected_lines) else None
    if encoding != "utf-8":
        note = (note + "；" if note else "") + f"來源以 {encoding} 無失真解碼。"
    return cleaned, note


class DraftValidationError(ValueError):
    """A repairable authoring error, never a failure of captured evidence."""


def draft_require(condition, message):
    if not condition:
        raise DraftValidationError(message)


def location(item):
    return item.get("repo"), item.get("source"), item.get("path")


def allowed_sources(repo, key, *, blob_at=captured_blob):
    source, path = key[1:]
    current = repo["sources"].get(source, {})
    if blob_at(current, path) is not None:
        return {source}
    # Deletions must be anchored in the actual left side of the comparison:
    # diff_base for a branch change, or head for a merge-preview change.
    return comparison_left_sources(repo, key, blob_at=blob_at)


def validate(draft: dict, manifest: dict, context: Path, *, timeout=180.0) -> dict:
    import git_review_context as api
    import review_authoring
    from review_session import validate_session
    context = validate_session(context)
    review_policy.require_supported_evidence(manifest)
    token = api.GIT_TIMEOUT_SECONDS.set(api.positive_timeout(str(timeout)))
    try:
        try:
            expanded = review_authoring.expand(draft, manifest, context)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise DraftValidationError(str(exc)) from exc
        return _validate(expanded, manifest, context, api)
    finally:
        api.GIT_TIMEOUT_SECONDS.reset(token)


def validate_coverage_policy(manifest, context, api):
    """Empty coverage needs independently verified owned commit ancestry and trees."""
    if not ancestor_noop(manifest):
        return False
    repo = repository(manifest, manifest["selected_repo"])
    require(isinstance(repo.get("snapshot"), dict), "ancestor proof needs an owned snapshot")
    git_repo = evidence_repository(context, repo)
    path = repo["ancestor_path"]
    bodies = api.run_git(git_repo, ["cat-file", "--batch"], binary=True,
                         input_bytes=("\n".join(path) + "\n").encode("ascii"),
                         env=source_environment(context, repo, repo["sources"]["base"], api))
    validate_commit_path(bodies, path, repo["snapshot"].get("object_format"))
    for name in ("base", "head", "merge-base", "merge-preview"):
        source = repo["sources"][name]
        actual = str(api.run_git(git_repo, ["rev-parse", f"{source['ref']}^{{tree}}"],
                                 env=source_environment(context, repo, source, api))).strip()
        require(actual == source["tree_sha"], "ancestor coverage fixed tree identity mismatch: " + name)
    return True


def prefetch_validation_sources(cache, manifest, draft=None, *, on_progress=None):
    """Speculate only; the normal validators still check every citation in order."""
    requests = {}
    index = cache.index
    repos = {repo.get("id"): repo for repo in manifest.get("repositories", []) if isinstance(repo, dict)}

    def collect(value):
        if isinstance(value, dict):
            repo, source, path = value.get("repo"), value.get("source"), value.get("path")
            if all(isinstance(item, str) and item for item in (repo, source, path)):
                entry = repos.get(repo, {}).get("sources", {}).get(source, {})
                matches = index.entries(entry, path) if isinstance(entry, dict) and "files" in entry else []
                if len(matches) == 1 and matches[0].get("kind") == "blob":
                    requests[(repo, source, path)] = {"repo": repo, "source": source, "path": path}
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    from review_workspace import contract_comparison_reads
    collect(manifest.get("changed_contracts", []))
    for contract in manifest.get("changed_contracts", []):
        try:
            collect(contract_comparison_reads(manifest, contract, cache))
        except (ValueError, KeyError, TypeError, OSError):
            pass  # Normal validation reports malformed registrations in order.
    for repo in manifest.get("repositories", []):
        collect(repo.get("instructions", []))
    if draft is not None:
        collect(draft)
        if review_policy.requires_coverage(manifest):
            for record in manifest.get("operations", {}).values():
                if record.get("op") == "read" and record.get("read_range"):
                    rid, name, path, _, _ = record["read_range"]
                    if rid == manifest["selected_repo"]:
                        collect({"repo": rid, "source": name, "path": path})
    if len(requests) > 1:
        try:
            options = {"on_progress": on_progress} if on_progress else {}
            cache.prefetch(manifest, list(requests.values()), **options)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            # Malformed/unavailable citations must fail at their original
            # validation position; no partial speculative content is trusted.
            return FixedSourceCache(cache.context, cache.api, index=index)
    return cache


def validate_search_binding(record, manifest, contracts, enabled):
    identifier, change_id = record.get("contract_id"), record.get("change_id")
    if change_id is not None:
        changes = {row["id"]: row["root"] for row in contract_boundary.changes(manifest)}
        require(manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY and identifier is None
                and change_id in changes and record.get("repo") == changes[change_id]["repo"],
                "search is not bound to a local required change")
    elif enabled or identifier is not None:
        require(identifier in contracts and record.get("query") in
                {term["query"] for term in contracts[identifier]["search_terms"]},
                "search is not bound to a relevant changed contract")
        scope = contract_boundary.scope(manifest, contracts[identifier])
        if scope == "repo-local":
            require(record.get("repo") == contracts[identifier]["evidence"]["repo"],
                    "repo-local search ledger cannot include another Repo")
        elif scope == "identified-repos":
            allowed = {contracts[identifier]["evidence"]["repo"],
                       *contracts[identifier].get("candidate_repos", [])}
            require(record.get("repo") in allowed,
                    "identified-repos search ledger cannot include an unnamed Repo")


def validate_sync_records(manifest, repos):
    """Keep each reported remote observation tied to the pinned branch SHA."""
    if manifest.get("contract_scope_policy") != contract_boundary.V2_POLICY:
        return
    activity = manifest.get("sync_activity", [])
    require(isinstance(activity, list), "invalid sync activity")
    refs = []
    for item in activity:
        require(isinstance(item, dict) and item.get("mode") in ("owner", "joined", "cached")
                and isinstance(item.get("refs"), list), "invalid ref-level sync activity")
        for ref in item["refs"]:
            require(isinstance(ref, dict) and isinstance(ref.get("input_ref"), str)
                    and isinstance(ref.get("private_ref"), str)
                    and ref["private_ref"].startswith("refs/merge-reviewer-sync/")
                    and isinstance(ref.get("sha"), str) and SHA.fullmatch(ref["sha"])
                    and ref.get("mode") == item["mode"]
                    and type(ref.get("synced_at")) in (int, float) and math.isfinite(ref["synced_at"]),
                    "invalid ref-level sync record")
            refs.append(ref)
    seed = repos[manifest["selected_repo"]]
    for role in ("base", "head"):
        private = seed["native"][f"{role}_resolved_ref"]
        if private.startswith("refs/merge-reviewer-sync/"):
            require(any(ref["private_ref"] == private and ref["sha"] == seed["sources"][role]["ref"] for ref in refs),
                    "sync record differs from the pinned branch")


def validate_captured_evidence(manifest: dict, context: Path, *, timeout=180.0):
    """Before retaining a broken draft, independently reject damaged evidence.

    This guard runs only on the opt-in retry error path. It never marks coverage
    reviewed or replaces the full validation required by the next publication.
    """
    import git_review_context as api
    from review_session import validate_session
    context = validate_session(context)
    review_policy.require_supported_evidence(manifest)
    token = api.GIT_TIMEOUT_SECONDS.set(api.positive_timeout(str(timeout)))
    try:
        require(manifest.get("schema") == CONTEXT, "workspace context v3 is required")
        require(manifest.get("target") == "branch" and manifest.get("review_basis") == "codex-native",
                "only Codex-native branch reviews are supported")
        repos = {repo["id"]: repo for repo in manifest["repositories"]}
        require(len(repos) == len(manifest["repositories"]), "duplicate Repo IDs")
        require(len({repo["path"] for repo in repos.values()}) == len(repos), "duplicate canonical Repo paths")
        contract_boundary.enabled(manifest, require)
        enabled = manifest.get("extension_enabled")
        require(type(enabled) is bool and enabled == (len(repos) > 1), "extension must match the captured Repo count")
        require(manifest.get("scope") == ("group" if enabled else "repo"), "scope differs from detected environment")
        selected = manifest.get("selected_repo")
        require(selected in repos and manifest.get("seed_repos") == [selected], "exactly one selected Repo is required")
        require(repos[selected].get("state") == "captured", "selected Repo snapshot was not captured")
        validate_sync_records(manifest, repos)
        require(all(repo.get("role") == ("seed" if repo["id"] == selected else "candidate")
                    for repo in repos.values()), "Repo roles differ from the single selected Repo")
        validate_coverage_policy(manifest, context, api)
        require(manifest.get("required_coverage") == required_coverage(manifest), "changed-path contract differs from captured changes")
        if manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY:
            require(manifest.get("boundary_changes") == contract_boundary.changes(manifest),
                    "boundary change index differs from fixed coverage")
        frozen = manifest.get("snapshot_policy") is not None
        if frozen:
            require(manifest["snapshot_policy"] == SNAPSHOT_POLICY, "unsupported snapshot policy")
            require(isinstance(manifest.get("capture_completed_at"), str), "snapshot completion time is required")
        progress = ValidationProgress(manifest, stage="evidence-recheck")
        progress.emit("source-prefetch")
        source_cache = prefetch_validation_sources(FixedSourceCache(context, api), manifest,
                         on_progress=lambda: progress.emit("source-prefetch"))
        for repo in repos.values():
            require(repo.get("state") in ("captured", "error"), "invalid captured Repo state")
            if repo["state"] == "error":
                require(repo.get("sources") == {} and repo.get("instructions") == [] and
                        repo.get("snapshot") is None, "failed candidate exposes partial frozen evidence")
                continue
            if frozen:
                require(repo.get("snapshot") is not None, "frozen context needs an owned snapshot for every captured Repo")
            git_repo = evidence_repository(context, repo)
            verified_trees, objects = {}, set()
            for source in repo["sources"].values():
                environment = source_environment(context, repo, source, api)
                actual = str(api.run_git(git_repo, ["rev-parse", f"{source['ref']}^{{tree}}"], env=environment)).strip()
                require(actual == source["tree_sha"], "fixed tree identity mismatch")
                if actual not in verified_trees:
                    raw = api.run_git(git_repo, ["ls-tree", "-r", "-t", "-z", actual], binary=True, env=environment)
                    entries = []
                    for item in raw.split(b"\0"):
                        if not item:
                            continue
                        metadata, name = item.split(b"\t", 1)
                        mode, kind, object_id = metadata.decode("ascii").split()
                        if kind in ("tree", "blob"):
                            objects.add(object_id)
                        if kind != "tree":
                            entries.append({"path": name.decode("utf-8", errors="strict"),
                                            "mode": mode, "kind": kind, "blob_sha": object_id})
                    verified_trees[actual] = entries
                require(verified_trees[actual] == source["files"], "frozen snapshot inventory differs")
                objects.update((source["ref"], actual))
            if frozen:
                require(repo["sources"], "captured Repo has no frozen sources")
                environment = source_environment(context, repo, next(iter(repo["sources"].values())), api)
                checked = str(api.run_git(git_repo, ["cat-file", "--batch-check"], env=environment,
                                          input_bytes=("\n".join(sorted(objects)) + "\n").encode("ascii")))
                require(len(checked.splitlines()) == len(objects) and
                        all(len(line.split()) == 3 for line in checked.splitlines()),
                        "frozen snapshot object closure is incomplete")
                for index in sorted((git_repo / "objects/pack").glob("*.idx")):
                    api.run_git(git_repo, ["verify-pack", str(index)], env=environment)
                verify_parent_blobs(context, repo, api)
                instructions(context, manifest, repo["id"], None, api, cache=source_cache)
            progress.advance("repositories")
        review_policy.verify(context, manifest)
        review_dependencies.verify(context, manifest, api, cache=source_cache)
        prefix = {**manifest, "changed_contracts": []}
        contracts = {}
        for contract in manifest.get("changed_contracts", []):
            checked = validate_contract(context, prefix, contract, api, cache=source_cache)
            require(checked == contract, "registered contract anchor bytes changed")
            prefix["changed_contracts"].append(contract)
            contracts[contract["id"]] = contract
            progress.advance("contracts")
        searches = {row["id"]: row for row in manifest["searches"]}
        require(len(searches) == len(manifest["searches"]), "duplicate search IDs")
        replay = FixedSearchCache(context, api, legacy=not review_policy.requires_verified_evidence(manifest))
        progress.emit("search-prefetch")
        replay.prefetch(manifest, [row for row in searches.values() if row.get("status") == "complete"],
                        on_progress=lambda: progress.emit("search-prefetch"))
        for row in searches.values():
            require(row.get("repo") in repos and row.get("status") in ("complete", "unresolved"), "invalid search record")
            if row["status"] != "complete":
                continue
            source = repos[row["repo"]]["sources"].get(row.get("source"))
            require(source and row.get("ref") == source["ref"], "search version differs from the selected snapshot")
            validate_search_binding(row, manifest, contracts, enabled)
            review_search.verify(replay, manifest, repos[row["repo"]], row)
            progress.advance("searches")
        progress.emit("complete", force=True)
    except (api.ReviewContextError, KeyError, TypeError, AttributeError) as exc:
        # This guard is only the new retry path; retain legacy CLI failures in
        # the normal validation path while reporting a fatal retry as exit 2.
        raise ValueError(str(exc)) from exc
    finally:
        api.GIT_TIMEOUT_SECONDS.reset(token)


def _validate(draft, manifest, context, api):
    require(isinstance(manifest, dict) and manifest.get("schema") == CONTEXT, "workspace context v3 is required")
    boundary_policy = contract_boundary.enabled(manifest, require)
    draft_require(isinstance(draft, dict) and draft.get("schema") == RESULT, "workspace result v3 is required")
    draft_require("report_layout" not in draft or draft["report_layout"] == REPORT_LAYOUT,
                  "unsupported report_layout")
    require(manifest.get("target") == "branch" and manifest.get("review_basis") == "codex-native",
            "only Codex-native branch reviews are supported")
    enabled = manifest.get("extension_enabled")
    require(type(enabled) is bool and enabled == (len(manifest.get("repositories", [])) > 1),
            "extension must match the captured Repo count")
    require(manifest.get("scope") == ("group" if enabled else "repo"), "scope differs from detected environment")
    selected = manifest.get("selected_repo")
    require(isinstance(selected, str) and manifest.get("seed_repos") == [selected],
            "exactly one selected Repo is required")
    require(all(r.get("role") == ("seed" if r.get("id") == selected else "candidate")
                for r in manifest["repositories"]), "Repo roles differ from the single selected Repo")
    if not enabled:
        require(not manifest.get("changed_contracts"),
                "single-Repo review does not use cross-Repo impact coverage")
        draft_require(not draft.get("impact_coverage"),
                      "single-Repo review does not use cross-Repo impact coverage")
        draft = {**draft, "impact_coverage": [],
                 "repository_coverage": draft.get("repository_coverage", [
                     {"repo": selected, "status": "seed", "reason": "使用者選定的唯一受審 Repo。", "search_ids": []}
                 ])}
    draft_require(isinstance(draft.get("summary"), str) and draft["summary"].strip(), "summary is required")
    draft = {**draft, "pending_confirmations": draft.get("pending_confirmations", [])}
    for field in ("coverage", "impact_coverage", "repository_coverage", "findings", "limitations",
                  "next_steps", "tests_executed", "tests_not_executed", "pending_confirmations"):
        draft_require(isinstance(draft.get(field), list), f"{field} must be an array")
    draft = {**draft, "scope_notes": draft.get("scope_notes", [])}
    for field in ("limitations", "tests_executed", "tests_not_executed", "scope_notes"):
        draft_require(isinstance(draft[field], list), f"{field} must be an array")
        draft_require(all(isinstance(s, str) for s in draft[field]), f"{field} must contain text")
    draft_require(len(draft["next_steps"]) <= 3, "next_steps allows up to 3 actions")
    for step in draft["next_steps"]:
        draft_require(isinstance(step, dict) and step.get("owner") in OWNERS
                and isinstance(step.get("action"), str) and step["action"].strip(), "invalid next step")
    repos = {r["id"]: r for r in manifest["repositories"]}
    require(len(repos) == len(manifest["repositories"]), "duplicate Repo IDs")
    require(len({r["path"] for r in repos.values()}) == len(repos), "duplicate canonical Repo paths")
    require(set(manifest["seed_repos"]) <= set(repos), "unknown seed Repo")
    validate_sync_records(manifest, repos)
    frozen = manifest.get("snapshot_policy") is not None
    progress = ValidationProgress(manifest)
    progress.emit("source-prefetch")
    source_cache = prefetch_validation_sources(FixedSourceCache(context, api), manifest, draft,
                     on_progress=lambda: progress.emit("source-prefetch"))
    if frozen:
        require(manifest["snapshot_policy"] == SNAPSHOT_POLICY, "unsupported snapshot policy")
        require(isinstance(manifest.get("capture_completed_at"), str), "snapshot completion time is required")
    for repo in repos.values():
        if repo["state"] != "error":
            if frozen:
                require(repo.get("snapshot") is not None, "frozen context needs an owned snapshot for every captured Repo")
                evidence_repository(context, repo)
                instructions(context, manifest, repo["id"], None, api, cache=source_cache)
            progress.advance("repositories")
    validate_coverage_policy(manifest, context, api)
    require(manifest.get("required_coverage") == required_coverage(manifest), "changed-path contract differs from captured changes")
    review_policy.verify(context, manifest)
    review_dependencies.verify(context, manifest, api, cache=source_cache)
    import review_web
    manifest, draft = review_web.prepare(context, manifest, draft, cache=source_cache)
    expected = {location(c) for c in manifest["required_coverage"]}
    contracts = {}
    contract_manifest = {**manifest, "changed_contracts": []}
    for contract in manifest.get("changed_contracts", []):
        validated = validate_contract(context, contract_manifest, contract, api, cache=source_cache)
        require(contract == validated, "registered contract anchor bytes changed")
        contracts[contract["id"]] = contract
        contract_manifest["changed_contracts"].append(contract)
        progress.advance("contracts")
    verified = set()
    line_counts = {}

    citations = set()
    def evidence(e, *, behavior=False):
        draft_require(isinstance(e, dict) and e.get("repo") in repos, "evidence must name a captured Repo ID")
        repo = repos[e["repo"]]
        name, path = e.get("source"), e.get("path")
        draft_require(name in repo["sources"], "evidence source was not captured")
        safe_path(context, path)
        source = repo["sources"][name]
        draft_require(isinstance(e.get("ref"), str) and SHA.fullmatch(e["ref"])
                and e["ref"] == source["ref"], "evidence ref must match its frozen version")
        version_key = (repo["id"], name)
        if version_key not in verified:
            env = source_environment(context, repo, source, api)
            actual = str(api.run_git(evidence_repository(context, repo), ["rev-parse", f"{source['ref']}^{{tree}}"], env=env)).strip()
            require(actual == source["tree_sha"], "fixed tree identity mismatch")
            verified.add(version_key)
        key = location(e)
        raw = source_cache.read(repo, name, path)
        start, end = e.get("line_start"), e.get("line_end")
        if behavior and review_policy.requires_verified_evidence(manifest):
            lines, _, lossy = review_content.decode_source(raw, path)
            draft_require(lines is not None and not lossy and line_interval_valid(start, end, len(lines)),
                          "behavior_evidence requires losslessly readable frozen lines. "
                          "Keep the change pending if its behavior cannot be verified.")
            line_counts[key] = len(lines)
        if start is not None or end is not None:
            if key not in line_counts:
                line_counts[key] = review_content.line_count(raw, path)
            draft_require(line_interval_valid(start, end, line_counts[key]), "evidence line interval is outside the frozen file")
            citations.add((*key, start, end))
        return key

    def evidence_list(row, required=True):
        values = row.get("evidence", [])
        draft_require(isinstance(values, list) and (bool(values) or not required), "fixed evidence is required")
        return [evidence(e) for e in values]

    parents_complete = True
    if manifest.get("merge_parent_policy") is not None:
        require(manifest["merge_parent_policy"] == merge_parent_coverage.POLICY, "unsupported merge-parent policy")
        selected_repo = repos[selected]
        verify_parent_blobs(context, selected_repo, api)
        final = selected_repo["sources"].get("merge-preview", selected_repo["sources"]["head"])
        effective = [] if final["tree_sha"] == selected_repo["sources"]["base"]["tree_sha"] else selected_repo["changed_files"]
        views = merge_parent_coverage.required(effective, selected_repo["native"]["merge_commits"],
            {entry["path"] for entry in final["files"] if entry["kind"] == "blob"})
        require(manifest.get("required_merge_views") == views, "necessary merge-parent views differ")
        parents_complete = merge_parent_coverage.validate(views, draft.get("merge_parent_review", []),
            lambda items: [evidence(item) for item in items], final_ref=final["ref"], parent_repo=selected,
            require=draft_require)

    nodes = {}
    incomplete = bool(manifest["context_gaps"] or draft["limitations"] or not parents_complete)
    gaps = list(manifest["context_gaps"]) + draft["limitations"][:]
    if not parents_complete:
        gaps.append("必要 merge-parent 尚未對照最終版本。")
    workspace_file = Path(manifest["workspace_file"]) if manifest.get("workspace_file") else None
    try:
        # Legacy v3 contexts used the live inventory as their review boundary.
        # Frozen sessions are bounded by their captured inventory and objects.
        if frozen:
            current = captured = set()
        else:
            if workspace_file is not None:
                require(hashlib.sha256(workspace_file.read_bytes()).hexdigest() == manifest.get("workspace_file_sha256"),
                        "declared workspace folders changed after capture")
            current = set(api.discover_repositories(Path(manifest["workspace"]), workspace_file,
                                                    skip_wiki_staging=False))
            captured = {Path(repo["path"]).resolve() for repo in repos.values()}
        require(current == captured, "declared Repo inventory changed after capture; review again")
    except (OSError, ValueError, api.ReviewContextError) as exc:
        incomplete = True
        gaps.append(str(exc))
    for node in draft["impact_coverage"]:
        draft_require(isinstance(node, dict), "impact node must be an object")
        identifier = node.get("id")
        draft_require(isinstance(identifier, str) and identifier and identifier not in nodes, "duplicate/empty impact ID")
        draft_require(node.get("repo") in repos and node.get("source") in repos[node["repo"]]["sources"],
                "impact node must name a fixed Repo/source")
        draft_require(isinstance(node.get("reason"), str) and node["reason"].strip(), "impact relation/disposition needs a reason")
        draft_require(node.get("status") in ("reviewed", "not-reviewed"), "invalid impact status")
        draft_require(isinstance(node.get("related_to"), list) and all(isinstance(s, str) for s in node["related_to"])
                and len(set(node["related_to"])) == len(node["related_to"]), "related_to must contain unique impact IDs")
        safe_path(context, node.get("path"))
        ids = node.get("contract_ids", [])
        draft_require(isinstance(ids, list) and all(i in contracts for i in ids), "impact contracts must be registered")
        if enabled:
            draft_require(ids, "Group impact nodes must identify their changed/propagated contracts")
        keys = evidence_list(node, node["status"] == "reviewed")
        if node["status"] == "reviewed":
            draft_require(location(node) in keys, "impact evidence must cover its own fixed path/source")
        else:
            incomplete = True
            gaps.append(f"{identifier}: {node['reason']}")
        nodes[identifier] = node
    graph = {identifier: set() for identifier in nodes}
    for identifier, node in nodes.items():
        for neighbor in node["related_to"]:
            draft_require(neighbor in nodes, "impact edge references an unknown node")
            draft_require(neighbor != identifier, "self-link is not an impact edge")
            graph[identifier].add(neighbor)
            graph[neighbor].add(identifier)

    coverage, root_nodes, reviewed_anchors = {}, set(), set()
    v2 = enabled and manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY
    change_ids = {location(row["root"]): row["id"] for row in contract_boundary.changes(manifest)}
    boundary_outcomes = {row.get("change_id"): row.get("outcome") for row in draft.get("boundary_reviews", [])
                         if isinstance(row, dict)}
    for row in draft["coverage"]:
        draft_require(isinstance(row, dict), "coverage row must be an object")
        key = location(row)
        draft_require(key in expected and key not in coverage, "coverage is extra, duplicated, or outside seed changes")
        draft_require(row.get("status") in ("reviewed", "metadata-only", "not-reviewed"), "invalid coverage status")
        try:
            reason = coverage_reason(row)
        except ValueError as exc:
            raise DraftValidationError(str(exc)) from exc
        # Preserve the legacy shape when an optional reviewed reason is absent.
        # Explicit null normalizes in the validated copy without editing the draft.
        if "reason" in row:
            row = {**row, "reason": reason}
        keys = evidence_list(row, row["status"] == "reviewed")
        if row["status"] == "reviewed":
            changes = () if review_policy.requires_coverage(manifest) else repos[key[0]]["changed_files"]
            draft_require(not any(c["source"] == key[1] and key[2] in (c["path"], c.get("old_path"))
                            and (c.get("binary") or "160000" in (c.get("old_mode"), c.get("new_mode")))
                            for c in changes), "binary/submodule change requires explicit incomplete coverage")
            allowed = allowed_sources(repos[key[0]], key)
            matches = [k for k in keys if k[0] == key[0] and k[2] == key[2] and k[1] in allowed]
            draft_require(matches, "change coverage cites the wrong version/source")
            if enabled:
                ids = row.get("impact_ids", [])
                needs_graph = not v2 or boundary_outcomes.get(change_ids.get(key)) == "propagates"
                draft_require(isinstance(ids, list) and (ids or not needs_graph) and all(i in nodes for i in ids),
                              "each propagating change needs impact nodes")
                for message in coverage_impact_errors(key, matches, ids, nodes, contracts.values(), needs_contracts=needs_graph):
                    draft_require(False, message)
                root_nodes.update(ids)
            reviewed_anchors.update(review_finding.anchor_keys(manifest, repos[key[0]], key, matches))
        else:
            draft_require(isinstance(row.get("reason"), str) and row["reason"].strip(), "unreviewed change needs a reason")
            incomplete = True
            gaps.append(f"{key}: {row['reason']}")
        coverage[key] = row
    draft_require(set(coverage) == expected, "coverage must include every changed/old/merge-preview path")
    visited, queue = set(), deque(root_nodes)
    while queue:
        current = queue.popleft()
        if current not in visited:
            visited.add(current)
            queue.extend(graph[current] - visited)
    draft_require(set(nodes) == visited, "impact graph includes nodes disconnected from the selected changes")
    if enabled:
        for contract in contracts.values():
            draft_require(contract_has_impact_anchor(contract, nodes.values()),
                    "every changed/propagated contract needs its own connected impact anchor")

    searches = {s["id"]: s for s in manifest["searches"]}
    require(len(searches) == len(manifest["searches"]), "duplicate search IDs")
    search_cache = FixedSearchCache(context, api, legacy=not review_policy.requires_verified_evidence(manifest))
    progress.emit("search-prefetch")
    search_cache.prefetch(manifest, [row for row in searches.values() if row.get("status") == "complete"],
                          on_progress=lambda: progress.emit("search-prefetch"))
    for record in searches.values():
        require(record.get("repo") in repos and record.get("status") in ("complete", "unresolved"), "invalid search record")
        if record["status"] == "complete":
            source = repos[record["repo"]]["sources"].get(record.get("source"))
            require(source and record.get("ref") == source["ref"], "search version differs from the selected snapshot")
            validate_search_binding(record, manifest, contracts, enabled)
            repo = repos[record["repo"]]
            review_search.verify(search_cache, manifest, repo, record)
            progress.advance("searches")
    boundary_reviews, boundary_gaps = contract_boundary.validate(
        draft, manifest, contracts, nodes, graph, searches, evidence_list, draft_require)
    if boundary_gaps:
        incomplete = True
        gaps.extend(boundary_gaps)
    dispositions = {}
    involved = {n["repo"] for n in nodes.values()} | set(manifest["seed_repos"])
    for row in draft["repository_coverage"]:
        draft_require(isinstance(row, dict) and row.get("repo") in repos and row["repo"] not in dispositions,
                "repository_coverage must contain unique captured Repo IDs")
        repo_id, state = row["repo"], row.get("status")
        draft_require(state in ("seed", "related", "not-related", "unresolved"), "invalid Repo disposition")
        draft_require(isinstance(row.get("reason"), str) and row["reason"].strip(), "Repo disposition needs a reason")
        ids = row.get("search_ids", [])
        draft_require(isinstance(ids, list) and all(s in searches and searches[s]["repo"] == repo_id for s in ids),
                "search IDs must come from that captured Repo")
        repo = repos[repo_id]
        disposition_error = repo_disposition_error(repo_id, state, manifest["seed_repos"], involved)
        draft_require(disposition_error is None, disposition_error)
        if repo["state"] == "error":
            draft_require(state == "unresolved", "failed Repo capture cannot be claimed reviewed/excluded")
        required_contracts = contract_boundary.obligations(manifest, contracts, repo_id)
        if expected and repo_id not in manifest["seed_repos"] and state != "unresolved" and (not boundary_policy or required_contracts):
            draft_require(ids and any(searches[s]["status"] == "complete" and
                                searches[s]["source"] == repo["review_source"] for s in ids),
                    "candidate Repo needs completed searches against its selected fixed version")
        if expected and enabled and state != "unresolved":
            source_names = (repo["review_source"],)
            for contract_id, contract in required_contracts.items():
                for source_name in source_names:
                    bound = [searches[s] for s in ids if searches[s]["status"] == "complete" and
                             searches[s]["source"] == source_name and searches[s].get("contract_id") == contract_id]
                    draft_require(bound, "candidate must search every changed/propagated contract in each review source")
                    if contract_boundary.scope(manifest, contract) == "identified-repos":
                        required_terms = {term["query"] for term in contract["search_terms"]}
                        draft_require(required_terms <= {row["query"] for row in bound},
                                      "identified consumer needs every fixed contract search term")
                    if state == "not-related":
                        draft_require(len({s["query"] for s in bound}) >= 2,
                                "exclusion needs alternate names or contract terms; one negative search is insufficient")
            if state == "related":
                draft_require(contract_boundary.has_related_match(repo, required_contracts, searches, ids),
                              "related Repo needs a completed fixed contract search match")
        if state == "unresolved":
            incomplete = True
            gaps.append(f"{repo_id}: {row['reason']}")
        if repo_id in involved:
            gaps.extend(f"{repo_id}: {g}" for g in repo["limitations"])
            incomplete = incomplete or bool(repo["limitations"])
        # An excluded candidate can gain a consumer while review is running.
        # Its exclusion is version-specific, so freshness applies to every Repo.
        if not frozen and repo.get("before"):
            now = api.snapshot(Path(repo["path"]))
            native = repo.get("native")
            if native:
                for role in ("base", "head"):
                    current_ref = api.verified_commit(Path(repo["path"]), native[f"{role}_resolved_ref"])
                    if current_ref != native[f"{role}_sha"]:
                        incomplete = True
                        gaps.append(f"{repo_id}: {role} 分支於擷取後改變，請重做審查。")
            fields = ("head", "branch")
            if any(now[f] != repo["before"][f] for f in fields):
                incomplete = True
                gaps.append(f"{repo_id}: 工作區版本於擷取後改變，請重做審查。")
        dispositions[repo_id] = row
    draft_require(set(dispositions) == set(repos), "every candidate Repo needs an explicit disposition")

    for path, message in pending_confirmation_errors(draft["pending_confirmations"],
                                                     expected | required_dependency_locations(manifest)):
        draft_require(False, f"{path}: {message}")
    for item in draft["pending_confirmations"]:
        keys = evidence_list(item, required=False)
        draft_require(evidence_within_involved_repos(keys, involved), "pending evidence cannot expand excluded Repos")

    dependency_errors, dependency_gaps, dependency_rows = dependency_review_status(draft, manifest)
    for path, message in dependency_errors:
        draft_require(False, f"{path}: {message}")
    structured_dependencies = review_policy.requires_dependency_assessment(manifest)
    review_sources = dependency_usage_sources(repos, selected) if structured_dependencies else {}
    def version_lines(item):
        raw = source_cache.read(repos[item["repo"]], item["source"], item["path"])
        lines, _, lossy = review_content.decode_source(raw, item["path"])
        draft_require(lines is not None and not lossy, "Go version evidence needs losslessly readable lines")
        return lines[item["line_start"]-1:item["line_end"]]

    for candidate in manifest.get("dependency_candidates", []):
        row = dependency_rows.get(candidate["id"])
        if row is None:
            continue
        keys = evidence_list(row, required=row.get("status") != "pending")
        draft_require(evidence_within_involved_repos(keys, involved), "dependency evidence cannot expand excluded Repos")
        if row.get("status") != "pending":
            draft_require(dependency_evidence_matches(keys, candidate, selected),
                          "dependency evidence needs a changed dependency path and its fixed comparison source")
        if structured_dependencies:
            for path, message in dependency_assessment_evidence_errors(
                row, f"draft.dependency_reviews.{candidate['id']}",
                evidence=lambda items, field: [evidence(item, behavior=field.endswith("behavior_evidence"))
                                               for item in items],
                searches=searches, involved=involved, candidate=candidate, selected=selected, review_sources=review_sources,
                strict=review_policy.requires_verified_evidence(manifest), read_lines=version_lines,
            ):
                draft_require(False, f"{path}: {message}")

    findings, anchors = [], []
    fingerprints, last_priority = set(), -1
    for index, finding in enumerate(draft["findings"], 1):
        draft_require(isinstance(finding, dict) and finding.get("id") == f"F-{index:03}", "finding IDs must be sequential")
        priority = finding.get("priority")
        draft_require(priority in PRIORITIES and PRIORITIES.index(priority) >= last_priority, "findings must be ordered P0-P3")
        last_priority = PRIORITIES.index(priority)
        for field in ("title", "impact", "trigger", "expected", "actual", "recommendation"):
            draft_require(isinstance(finding.get(field), str) and finding[field].strip(), f"finding needs {field}")
        for field in ("operation_scenario", "technical_trigger", "technical_explanation", "impact_scope",
                      "evidence_summary", "engineering_fix"):
            draft_require(field not in finding or isinstance(finding[field], str) and finding[field].strip(),
                          f"finding {field} must be nonempty text when supplied")
        if draft.get("report_layout") == REPORT_LAYOUT:
            for field in ENGINEERING_FIELDS:
                draft_require(isinstance(finding.get(field), str) and finding[field].strip()
                              and finding[field].strip() != "未提供",
                              f"report_layout={REPORT_LAYOUT} finding needs complete {field}")
        draft_require(finding.get("owner") in OWNERS and finding.get("scenario_source") in ("code-derived", "reproduced"),
                "finding needs a valid owner and scenario_source")
        for _, message in reproduction_errors(finding, manifest):
            draft_require(False, message)
        keys = evidence_list(finding)
        for message in finding_evidence_errors(keys, reviewed_anchors, involved):
            draft_require(False, message)
        fingerprint = finding_fingerprint(finding)
        draft_require(fingerprint not in fingerprints, "duplicate finding")
        fingerprints.add(fingerprint)
        verified_paths = set()
        v5 = review_policy.requires_coverage(manifest)
        excerpts = []
        for item in finding["evidence"]:
            raw = source_cache.read(repos[item["repo"]], item["source"], item["path"])
            source_text = review_content.decode_source(raw, item["path"])
            decoded, _, lossy = source_text
            start, end = item.get("line_start"), item.get("line_end")
            draft_require(not raw or (start is not None and end is not None),
                    "nonempty finding evidence needs explicit line_start and line_end")
            if (review_policy.requires_verified_evidence(manifest) and (v5 or not verified_paths)
                    and decoded is not None and not lossy and item["path"] not in verified_paths
                    and review_finding.overlaps(item, repos[item["repo"]], reviewed_anchors, source_cache,
                                                not raw, encoding_changes=v5)):
                verified_paths.add(item["path"])
            excerpt, note = _decoded_excerpt(source_text, item["path"], start, end)
            excerpts.append({**item, "excerpt": excerpt, "snapshot_note": note,
                             "content_sha256": hashlib.sha256(raw).hexdigest(), "excerpt_replaced_bytes": lossy})
        draft_require(verified_paths or not review_policy.requires_verified_evidence(manifest),
                      "finding must cite a changed line or a verified metadata change in a reviewed seed")
        findings.append({**finding, "evidence": excerpts})
        # Keep the comparison key independent of the author's evidence order.
        anchors.append(min(verified_paths, default=None))
    counts = {p: sum(f["priority"] == p for f in draft["findings"]) for p in PRIORITIES}
    import review_outcomes
    derived, semantic_gaps = review_outcomes.assess(
        draft, manifest, lambda items, path: [evidence(item, behavior=True) for item in items], involved,
        lambda path, message: draft_require(False, path + ": " + message), anchors=anchors)
    gaps.extend(semantic_gaps)
    observation = {}
    gaps.extend(review_coverage.gaps(draft, manifest, citations=citations, context=context,
                                     cache=source_cache, observation=observation))
    preview = completion_preview(draft, manifest, [*gaps, *dependency_gaps], complete_gaps=True)
    outcome = preview["expected_outcome"]
    remaining_dependencies = None
    if "dependency_candidates" in manifest:
        remaining_dependencies = [{"id": gap["id"], "reason": gap["reason"]} for gap in dependency_gaps]
    progress.emit("complete", force=True)
    return {**draft, **outcome, **derived, "coverage": list(coverage.values()), "findings": findings,
            "web_search_evidence": manifest.get("web_search_evidence", []) if review_policy.requires_web_evidence(manifest) else None,
            "web_search_offline": manifest.get("dependency_no_fetch") is not False,
            "usage_candidates": [c for c in manifest.get("dependency_candidates", []) if c.get("usage")],
            "has_verified_summary": review_policy.requires_coverage(manifest), "observation": observation,
            "dependency_count": len(manifest.get("dependency_candidates", [])),
            "priority_counts": counts,
            "remaining_dependencies": remaining_dependencies,
            "limitations": list(dict.fromkeys([*gaps, *(gap["reason"] for gap in dependency_gaps)])),
            "scope": manifest["scope"], "target": manifest["target"],
            "involved_repos": sorted(involved), "versions": [{"repo": r["id"], "path": r["path"],
                 "sources": {k: v["ref"] for k, v in r["sources"].items()}} for r in repos.values()],
            "searches": manifest["searches"],
            "changed_contracts": manifest.get("changed_contracts", []),
            "contract_scope_policy": manifest.get("contract_scope_policy"), "boundary_reviews": boundary_reviews,
             "coverage_schema": "branch-v3",
             "selected_repo": selected, "review_basis": "codex-native",
             "extension_enabled": enabled,
             "extension_status": outcome["extension_status"],
             "report_style": "review-report-zh-TW/v1",
             "snapshot_policy": manifest.get("snapshot_policy"),
            "context_sha256": hashlib.sha256((context / "manifest.json").read_bytes()).hexdigest()}


def report_summary(summary):
    """Keep technical prose while the report header supplies the formal verdict."""
    verdicts = {"需補做審查", "暫緩合併", "修正後再合併", "需人工確認", "可以合併"}
    closing_verdict = re.compile(
        r"(?:(?P<comma>[，,])|(?<=[。！？])|^)[ \t]*因此本次合併建議為[ \t]*"
        r"(?P<verdict>[^。.!！？\s]+)[ \t]*(?P<period>[。.])?(?P<tail>[ \t]*(?:\r\n?|\n)?)\Z"
    )
    last_line_index = len(summary.rstrip().splitlines()) - 1
    lines, fence = [], None
    for index, line in enumerate(summary.splitlines(keepends=True)):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            candidate, remainder = marker.groups()
            if fence is None:
                fence = candidate
            elif candidate.startswith(fence) and not remainder.strip():
                fence = None
        elif fence is None and not line.startswith(("    ", "\t")) and not line.lstrip().startswith(">"):
            plain = line.strip().replace("**", "").rstrip("。.")
            labelled = re.fullmatch(r"合併建議\s*[:：]\s*(.*)", plain)
            if labelled and labelled[1] in verdicts:
                continue
            if plain in {"建議暫緩合併", "建議修正後再合併", "建議可以合併"}:
                continue
            line = re.sub(r"(^|[。！？][ \t]*)(建議修正並補上(?:相應驗證|回歸測試))後再合併(?=[。.]?\s*$)",
                          r"\1\2", line)
            if index == last_line_index:
                ending = closing_verdict.search(line)
                if ending and ending["verdict"] in verdicts:
                    prefix = line[:ending.start()]
                    if not prefix:
                        continue
                    period = (ending["period"] or "。") if ending["comma"] else ""
                    line = prefix + period + ending["tail"]
        lines.append(line)
    return "".join(lines)


def render(result, manifest):
    import report_receipt
    manual_markers = set()
    structured_dependencies = review_policy.requires_dependency_assessment(manifest)

    def mark(value):
        text = redact(value)
        fence = "`" * max(1, max((len(run) + 1 for run in re.findall(r"`+", text)), default=1))
        return fence + (" " if text.startswith("`") else "") + text + (" " if text.endswith("`") else "") + fence

    def cell(value):
        return redact(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")

    def dependency_label(candidate):
        return mark(candidate.get("package") or "、".join(candidate["paths"]))

    def assessment_lines(assessment, indent):
        if not isinstance(assessment, dict):
            return []
        outcome = {"affected": "觸發缺陷", "not-affected": "已排除觸發",
                   "no-relevant-issue": "所查範圍未見相關問題"}.get(assessment.get("outcome"))
        trigger = assessment.get("trigger")
        details = []
        if outcome or trigger:
            finding = assessment.get("finding_id")
            related = f" [{finding}](#finding-{finding})" if finding and outcome == "觸發缺陷" else ""
            details.append(f"{indent}- {'。'.join(cell(value) for value in (outcome, trigger) if value)}{related}")
        if unavailable := assessment.get("web_search_unavailable_reason"):
            details.append(f"{indent}- Web Search 無法使用（{cell(unavailable)}）")
        for source in assessment.get("sources", []):
            details.append(f"{indent}- {cell(source['kind'])} · {cell(source['scope'])} <{redact(source['url'])}>")
        labels = ("使用條件", "套件來源", "版本依據", "版本行為證據")
        for field, label in zip(ASSESSMENT_EVIDENCE, labels):
            for item in assessment.get(field, []):
                first, last = item.get("line_start"), item.get("line_end")
                location = item["path"] if first is None else f"{item['path']}:{first}–{last}"
                details.append(f"{indent}- {label} {mark(item['repo'] + '/' + location)} · "
                               f"{mark(item['source'])} · {mark(item['ref'])}")
        if ids := assessment.get("search_ids"):
            details.append(f"{indent}- 使用條件搜尋 {'、'.join(mark(identifier) for identifier in ids)}")
        return details

    def optional(finding, field):
        return finding.get(field) or "未提供"

    def paragraphs(*values, marker=None):
        """Keep distinct authored facts while omitting exact repeated paragraphs."""
        seen, output = set(), []
        for value in values:
            for paragraph in re.split(r"\n[ \t]*\n", value.strip()):
                if marker and paragraph.rstrip("。.") == marker:
                    continue
                if paragraph and paragraph not in seen:
                    seen.add(paragraph)
                    output.extend([paragraph, ""])
        if marker:
            output.extend([marker + "。", ""])
        return output

    seed = repository(manifest, manifest["selected_repo"])
    native = seed["native"]
    engineering = result.get("report_layout") == REPORT_LAYOUT
    lines = [f"**{result['recommendation']}**｜{result['review_status']}。"
             f"確認 {len(result['findings'])} 項問題；必要證據缺口 {len(result['limitations'])} 項。", "",
             "問題數量：" + "／".join(f"{p} {result['priority_counts'][p]}" for p in PRIORITIES), ""]
    if engineering:
        risk_note = ""
        if result.get("has_verified_summary") and (result["priority_counts"]["P2"] or result["priority_counts"]["P3"]):
            risk_note = " 仍有 P2 或 P3 問題，請依下列情境評估影響及尚未執行的檢查。"
        lines = [f"# 合併審查: {seed['name']}", "", "## 審查結論", "",
                 f"**合併建議：{result['recommendation']}**", "", f"審查狀態：{result['review_status']}。{risk_note}", "", lines[2], ""]
        lines.extend([
                      f"- 審查完整性：{'完整' if result['review_complete'] else '未完整'}；"
                      f"必要證據缺口 {len(result['limitations'])} 項；待人工確認 {result['pending_confirmation_count']} 項。",
                      f"- 適用版本：{mark(native['head_input'])} ({mark(seed['sources']['head']['ref'][:8])}) → "
                      f"{mark(native['base_input'])} ({mark(seed['sources']['base']['ref'][:8])})", ""])
        summary = report_summary(result.get("summary", ""))
        if summary.strip():
            lines.extend([summary, ""])
        if result.get("next_steps"):
            first_step = result["next_steps"][0]
            lines.extend([f"下一步：{first_step['action']}（{first_step['owner']}）"
                          + (f"；另有 {len(result['next_steps']) - 1} 項見範圍與限制。" if len(result["next_steps"]) > 1 else ""), ""])
        elif result.get("limitations"):
            lines.extend(["下一步：審查負責人先補查[範圍與限制](#範圍與限制)列出的證據。", ""])
        elif result.get("pending_confirmations"):
            first = result["pending_confirmations"][0]
            lines.extend([f"下一步：{first['verification']}（{first['owner']}，見[待人工確認](#待人工確認)）", ""])
        elif result["findings"]:
            first = result["findings"][0]
            lines.extend([f"下一步：{first['owner']}先處理 [{first['id']}](#finding-{first['id']})，按問題情境核對修正結果。", ""])
        lines.extend(["已執行檢查：" + ("；".join(result["tests_executed"]) or "無"), "",
                      "未執行檢查：" + ("；".join(result["tests_not_executed"]) or "無其他紀錄"), ""])
    if result["pending_confirmation_count"] and not engineering:
        lines.extend([f"待人工確認：{result['pending_confirmation_count']} 項。", ""])
    comparison_start = len(lines)
    lines.extend(["### 比較資訊" if engineering else "## 比較資訊", "", f"- Repo：{mark(seed['name'])}", f"- 本機路徑：{mark(seed['path'])}", "",
                  "| 角色 | 輸入分支 | 實際 ref | Commit（前 8 碼） |", "| --- | --- | --- | --- |"])
    for role, label in (("base", "基礎分支"), ("head", "比較分支")):
        lines.append(f"| {label} | {cell(mark(native[f'{role}_input']))} | "
                     f"{cell(mark(native[f'{role}_resolved_ref']))} | {mark(seed['sources'][role]['ref'][:8])} |")
    lines.extend(["", f"- 合併方向：{mark(native['head_input'])} → {mark(native['base_input'])}",
                  f"- 主要差異範圍（共同祖先 → 比較分支）：{mark(native['diff_base'][:8])} → "
                  f"{mark(native['review_right'][:8])}", ""])
    if ancestor_noop(manifest):
        lines.extend(["- 比較分支已包含於基礎分支；合併預覽與基礎版本相同，沒有新增程式碼差異。", ""])
    if manifest.get("snapshot_policy") == SNAPSHOT_POLICY:
        lines.extend([f"- 快照擷取：{manifest['generated_at']} → {manifest['capture_completed_at']}（UTC）。",
                      f"- 全部 Repo SHA 固定完成：{manifest.get('refs_pinned_at', '未提供')}（UTC）。",
                      "- 適用版本：本報告僅適用於上述固定 SHA 及本次擷取的相關 Repo；後續分支更新不改變本次結論。", ""])
    comparison = []
    if engineering:
        comparison, lines = lines[comparison_start:], lines[:comparison_start]
        lines.extend(["## 問題總攬", "", "| 問題 | 優先程度 | 名稱 | 什麼情況下發生 | 會看到的影響 | 確認方式 |",
                      "| --- | --- | --- | --- | --- | --- |"])
        for finding in result["findings"]:
            confirmed = "依程式推導" if finding["scenario_source"] == "code-derived" else "已實際重現"
            scenario = finding.get("operation_scenario") or finding["trigger"]
            lines.append(f"| [{cell(finding['id'])}](#finding-{finding['id']}) | {cell(finding['priority'])} | "
                         f"{cell(finding['title'])} | {cell(scenario)} | {cell(finding['impact'])} | {confirmed} |")
        if not result["findings"]:
            lines.append("| 無已確認問題 | — | — | — | — | — |")
        lines.extend(["", "## 問題詳情（工程師參考）", ""])
    else:
        lines.extend(["## 問題", ""])
    if not result["findings"]:
        lines.extend(["無已確認問題。", ""])
    for finding in result["findings"]:
        label = "依程式推導，未實際重現" if finding["scenario_source"] == "code-derived" else "已實際重現"
        lines.extend([f"<a id=\"finding-{finding['id']}\"></a>", "",
                      f"### {finding['id']}｜[{finding['priority']}] {finding['title']}", "",
                      "**問題描述**", "",
                      *paragraphs(finding["impact"], optional(finding, "impact_scope")),
                      "**重現原因**", "",
                      *paragraphs(optional(finding, "operation_scenario"), finding["trigger"],
                                  optional(finding, "technical_trigger"), marker=label),
                      "**預期結果**", "", finding["expected"], "",
                      "**實際結果**", "", finding["actual"], "", "**證據**", "",
                      *paragraphs(optional(finding, "technical_explanation"), finding.get("evidence_summary", ""))])
        if review_policy.requires_verified_evidence(manifest) and finding["scenario_source"] == "reproduced":
            run = finding["reproduction"]
            lines.extend([f"- 執行環境　{run['environment']}", f"- 操作步驟　{run['steps']}",
                          f"- 觀察結果　{run['observed']}", ""])
        for evidence_index, evidence in enumerate(finding["evidence"]):
            if engineering and evidence_index == 2:
                lines.extend(["<details>", f"<summary>其他證據（{len(finding['evidence']) - 2} 筆）</summary>", ""])
            span = "" if evidence.get("line_start") is None else f":{evidence['line_start']}–{evidence['line_end']}"
            name = repository(manifest, evidence["repo"])["name"]
            lines.extend([f"{mark(name + '/' + evidence['path'] + span)}（來源：{mark(evidence['source'])}；"
                          f"固定版本：{mark(evidence['ref'])}）", ""])
            excerpt = evidence["excerpt"]
            if evidence.get("snapshot_note"):
                lines.extend([evidence["snapshot_note"], "", f"內容 SHA-256：{mark(evidence['content_sha256'])}", ""])
            if excerpt is None:
                if not evidence.get("snapshot_note"):
                    lines.extend(["固定版本內容為空（0 行）", ""])
            else:
                fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", excerpt)), default=0))
                language = {".cs": "csharp", ".py": "python", ".ts": "typescript", ".tsx": "tsx",
                            ".js": "javascript", ".json": "json", ".xml": "xml", ".csproj": "xml",
                            ".sql": "sql", ".yml": "yaml", ".yaml": "yaml", ".ps1": "powershell"}.get(
                                Path(evidence["path"]).suffix.lower(), "") if engineering else ""
                lines.extend([fence + language, excerpt, fence, ""])
                if evidence.get("excerpt_replaced_bytes"):
                    lines.extend(["片段以 UTF-8 顯示；無法解碼的位元組以 � 取代。", ""])
        if engineering and len(finding["evidence"]) > 2:
            lines.extend(["</details>", ""])
        fixes = paragraphs(finding["recommendation"], optional(finding, "engineering_fix"))
        fixes[-2] += f"（{finding['owner']}）"
        lines.extend(["**建議改善方式**", "", *fixes])
    lines.extend(["## 範圍與限制", "",
                  "- 審查起點：所選 Repo 的分支差異；延伸僅追查這些變更的契約與消費端。",
                  f"- 跨 Repo 延伸：{result['extension_status']}；{manifest['extension_reason']}",
                  "- 已執行檢查：" + ("；".join(result["tests_executed"]) or "無"),
                  "- 未執行檢查：" + ("；".join(result["tests_not_executed"]) or "未記錄其他檢查")])
    lines.extend(f"- 檢查缺口：{gap}" for gap in result["limitations"])
    lines.extend(f"- 範圍說明：{note}" for note in result.get("scope_notes", []))
    lines.append("")
    candidates = {candidate["id"]: candidate for candidate in manifest.get("dependency_candidates", [])}
    candidates.update({c["id"]: c for c in result.get("usage_candidates", [])})
    dependency_questions = {}
    if result.get("pending_confirmations"):
        lines.extend(["### 待人工確認", "",
                      f"共 {result['pending_confirmation_count']} 項，未列為已確認問題或計入 P0–P3；完成核對前不視為通過。", ""])
        shared_questions = {}
        for item in result["pending_confirmations"]:
            changes = "、".join(repository(manifest, row["repo"])["name"] + "/" + row["path"]
                               for row in item["related_changes"])
            if candidate := candidates.get(item.get("dependency_candidate_id")):
                dependency_questions[candidate["id"]] = item["id"]
                lines.extend([f'<a id="pending-{item["id"]}"></a>', ""])
            lines.extend([f"### {item['id']}｜{item['title']}", "", f"- 關聯變更：{changes}"])
            key = tuple(item[k] for k in ("reason", "missing_evidence", "verification", "owner"))
            first = shared_questions.setdefault(key, item["id"]) if candidate else item["id"]
            if first != item["id"]:
                lines.append(f"- 待確認原因、缺少證據及確認方式同 [{first}](#pending-{first})。")
            else:
                lines.extend([f"- 待確認原因：{item['reason']}", f"- 缺少證據：{item['missing_evidence']}",
                              f"- 確認方式：{item['verification']}（{item['owner']}）"])
            if candidate:
                identifier = candidate["id"]
                lines.append(f"- 套件候選：[{identifier}](#dependency-{identifier}) {dependency_label(candidate)}")
            for entry in item.get("evidence", []):
                name = repository(manifest, entry["repo"])["name"]
                span = f":{entry['line_start']}–{entry['line_end']}" if entry.get("line_start") is not None else ""
                lines.append(f"- 已有證據：{mark(name + '/' + entry['path'] + span)}；來源 {mark(entry['source'])}；固定版本 {mark(entry['ref'])}")
            lines.append("")
        lines.extend(["僅編輯下列人工核對紀錄；保留上方固定判斷、缺口與證據。勾選不會自動重算審查結論。", ""])
        manual_markers.add(len(lines))
        lines.extend([report_receipt.START, ""])
        for item in result["pending_confirmations"]:
            lines.extend([f"- [ ] {item['id']} 已完成核對", "", "核對人：＿＿；日期：＿＿；確認結果與證據：＿＿", ""])
        manual_markers.add(len(lines))
        lines.extend([report_receipt.END, ""])
    lines.extend(["### 下一步" if engineering else "## 下一步", ""])
    if result["next_steps"]:
        lines.extend(f"- {step['action']}（{step['owner']}）" for step in result["next_steps"])
    else:
        lines.append("無額外下一步。")
    lines.extend(["", "## 技術審查紀錄（工程師參考）" if engineering else "## 技術審查紀錄",
                  "", "<details>", "<summary>展開完整技術審查紀錄</summary>", "", *comparison])
    if policy := manifest.get("review_policy"):
        lines.extend(["", "### 審查規則", "", f"- {mark(policy['version'])} · SHA-256 {mark(policy['sha256'])}", ""])
    if candidates and result.get("web_search_evidence") is not None:
        import review_web
        web = result["web_search_evidence"]
        counts = review_web.summary(web)
        lines.extend(["### 套件 Web Search 查核", ""])
        if result.get("web_search_offline"):
            lines.append("僅本機模式，未對外查詢。")
        else:
            lines.append(f"應查 {counts['required']} 項，已驗證 {counts['verified']} 項，待確認 {counts['pending']} 項。")
        records = {r["candidate_id"]: r for r in result.get("dependency_reviews", [])}
        for entry in web:
            identifier = entry["candidate_id"]
            basis = "宣告版本，生效版本待確認" if entry["basis"] == "declared" else "生效版本"
            status = {"unknown-origin": "來源未確認，未對外查詢", "unknown-version": "版本未確認",
                      "local": "本機套件，免查"}.get(entry["state"], "已驗證" if entry["verified"] else "待確認")
            assessment = records.get(identifier, {}).get("assessment") or {}
            if assessment.get("origin") in ("local", "private"):
                status = "私有或本機套件，免查"
            lines.append(f"- {identifier} {mark(entry['package'])} · {mark(entry['version'] or '未知')} "
                         f"（{basis}） · {status} · {mark(entry['source'])}")
            if entry.get("web_evidence_id"):
                lines.append("  - 證據 " + mark(entry["web_evidence_id"]))
            for attempt in entry["attempts"]:
                lines.append("  - " + mark(attempt["at"]) + " " + mark(attempt["reason"] or "查核成功"))
                for event in attempt["queries"]:
                    lines.append("    - 搜尋 " + mark(cell(event["query"])))
                for event in attempt["pages"]:
                    lines.append("    - 官方原文 <" + cell(event["url"]) + ">")
        lines.append("")
    if candidates:
        records = {row["candidate_id"]: row for row in result.get("dependency_reviews", [])}
        status_labels = {"reviewed": "已查核", "unchanged": "相依未變", "pending": "待人工確認"}
        lines.extend(["", "### 套件查核", ""])
        for identifier, candidate in candidates.items():
            row = records.get(identifier, {})
            label = dependency_label(candidate)
            status = status_labels.get(row.get("status"), "尚未查核")
            link = ""
            if question := dependency_questions.get(identifier):
                link = f' [{question}](#pending-{question}) <a id="dependency-{identifier}"></a>'
            lines.append(f"- {identifier} {label}（{mark(candidate['target'])}） {status}{link}")
            if candidate["kind"] == "package":
                ecosystem = candidate.get("ecosystem") if structured_dependencies else None
                versions = []
                for side in ("before", "after"):
                    detail = candidate[side]
                    resolved = fixed_dependency_version(detail, ecosystem=ecosystem)
                    if row.get("status") == "reviewed" and manual_go_version(candidate, side):
                        resolved = row.get(side + "_version")
                    declaration = (detail or {}).get("version")
                    if structured_dependencies and detail is not None and resolved is None:
                        declared = f"（宣告 {mark(declaration)}）" if declaration else ""
                        versions.append(f"生效版本待確認{declared}")
                    else:
                        versions.append(mark(resolved or row.get(side + "_version") or declaration or "未指定"))
                group = candidate["group"]
                if isinstance(group, list):
                    group = " / ".join(value for value in group if value)
                scope = f"（{mark(group)}）" if group else ""
                lines.append(f"  - {versions[0]} → {versions[1]}{scope}")
                before_path = (candidate["before"] or {}).get("local_path")
                after_path = (candidate["after"] or {}).get("local_path")
                if before_path or after_path:
                    lines.append(f"  - 本機來源 {mark(before_path or '無')} → {mark(after_path or '無')}")
            if row.get("reason"):
                lines.append(f"  - {cell(row['reason'])}")
            for package in row.get("package_changes", []) if candidate["kind"] == "file" and row.get("status") == "reviewed" else []:
                lines.append(f"  - {mark(package['package'])} {mark(package.get('before_version') or '未指定')}"
                             f" → {mark(package.get('after_version') or '未指定')}。{cell(package['reason'])}")
                if structured_dependencies:
                    lines.extend(assessment_lines(package.get("assessment"), "    "))
            if structured_dependencies:
                if row.get("status") in ("reviewed", "pending"):
                    lines.extend(assessment_lines(row.get("assessment"), "  "))
            elif row.get("method") == "upstream" and row.get("status") == "reviewed":
                lines.extend(f"  - <{redact(url)}>" for url in row["upstream_urls"])
        lines.append("")
    lines.extend(["### 固定版本", "", "| Repo | 角色 | 來源 | 完整 SHA |", "| --- | --- | --- | --- |"])
    for version in result["versions"]:
        repo = repository(manifest, version["repo"])
        for source, reference in version["sources"].items():
            lines.append(f"| {cell(repo['name'])} | {repo['role']} | {cell(source)} | {mark(reference)} |")
        if not version["sources"]:
            lines.append(f"| {cell(repo['name'])} | {repo['role']} | 未擷取 | 未提供 |")
    synced = [ref for item in manifest.get("sync_activity", []) for ref in item.get("refs", [])]
    if synced:
        lines.extend(["", "### 遠端 ref 同步", "", "| 輸入 ref | 完整 SHA | 同步時間（UTC） | 來源 |",
                      "| --- | --- | --- | --- |"])
        for ref in synced:
            try:
                timestamp = datetime.fromtimestamp(ref["synced_at"], timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                timestamp = str(ref["synced_at"])
            lines.append("| " + " | ".join(cell(value) for value in
                         (ref["input_ref"], ref["sha"], timestamp, ref["mode"])) + " |")
    lines.extend(["", "### 逐檔覆蓋", "", "| Repo／路徑 | 來源 | 狀態 | 判定與證據 |", "| --- | --- | --- | --- |"])
    for row in result["coverage"]:
        repo = repository(manifest, row["repo"])
        citations = []
        for entry in row.get("evidence", []):
            reference = f"{entry['source']}@{entry['ref']}"
            if entry.get("line_start") is not None:
                reference += f":{entry['line_start']}–{entry['line_end']}"
            if structured_dependencies and (entry["repo"], entry["path"]) != (row["repo"], row["path"]):
                support = repository(manifest, entry["repo"])
                reference = f"{support['name']}/{entry['path']} {reference}"
            citations.append(reference)
        lines.append("| " + " | ".join(cell(value) for value in
                     (repo["name"] + "/" + row["path"], row["source"], row["status"],
                       (coverage_reason(row) + " " + "; ".join(citations)).strip() or "未提供")) + " |")
    if not result["coverage"]:
        lines.append("| 無必要變更路徑 | — | — | — |")
    if result.get("has_verified_summary"):
        import review_outcomes
        lines.extend(review_outcomes.render(result, manifest, mark, cell))
    lines.extend(["", "### 功能鏈與 Repo 判定", ""])
    for row in result["repository_coverage"]:
        repo = repository(manifest, row["repo"])
        lines.append(f"- {mark(repo['name'])}：{row['status']}；{row['reason']}；搜尋 {', '.join(row.get('search_ids', [])) or '無'}")
    for node in result["impact_coverage"]:
        repo = repository(manifest, node["repo"])
        lines.append(f"- {node['id']}：{mark(repo['name'] + '/' + node['path'])}；{node['source']}；{node['status']}；"
                     f"契約 {', '.join(node.get('contract_ids', [])) or '無'}；連線 {', '.join(node['related_to']) or '起點'}；{node['reason']}")
    if result.get("merge_parent_review"):
        lines.extend(["", "### 必要合併父版本對照", ""])
        for item in result["merge_parent_review"]:
            lines.append(f"- {mark(item['id'])}：{item['status']}；{redact(item['reason'])}")
    lines.extend(["", "### 變更與延伸契約", ""])
    for contract in result["changed_contracts"]:
        root = contract["root"]
        repo = repository(manifest, root["repo"])
        lines.append(f"- {contract['id']}：{contract['kind']}／{mark(contract['symbol'])}；"
                     f"起點 {mark(repo['name'] + '/' + root['path'])}；父契約 {', '.join(contract.get('parent_ids', [])) or '無'}")
    if not result["changed_contracts"]:
        lines.append("無跨 Repo 契約。")
    if result.get("boundary_reviews"):
        lines.extend(["", "### 契約邊界判定", "",
                      "本 Repo 名稱搜尋與跨 Repo 邊界搜尋分開；未執行的搜尋不列為已搜尋排除。", ""])
        for review in result["boundary_reviews"]:
            lines.append(f"- {review.get('change_id', review.get('contract_id'))}：{review['outcome']}；{review['reason']}；"
                         f"本 Repo 搜尋 {', '.join(review.get('search_ids', [])) or '未完成'}；"
                         f"輸出契約 {', '.join(review.get('boundary_contract_ids', [])) or '無'}")
            for entry in review.get("evidence", []):
                name = repository(manifest, entry["repo"])["name"]
                span = f":{entry['line_start']}–{entry['line_end']}" if entry.get("line_start") is not None else ""
                lines.append(f"  - 固定證據：{mark(name + '/' + entry['path'] + span)}；"
                             f"來源 {mark(entry['source'])}；完整 SHA {mark(entry['ref'])}")
    lines.extend(["", "### 固定版本搜尋紀錄", "",
                  "僅列搜尋識別、契約、固定來源、狀態及命中數；原始搜尋輸出與設定值不複製到報告。", "",
                  "| 搜尋 | Repo | 契約 | 來源／完整 SHA | 狀態 | 命中數 |", "| --- | --- | --- | --- | --- | --- |"])
    for row in result["searches"]:
        repo = repository(manifest, row["repo"])
        lines.append("| " + " | ".join(cell(value) for value in
                     (row["id"], repo["name"], row.get("contract_id") or row.get("change_id") or "無", row.get("source", "") + "@" + row.get("ref", ""),
                      row["status"], len(row.get("matches", [])))) + " |")
    if not result["searches"]:
        lines.append("| 無搜尋紀錄 | — | — | — | — | 0 |")
    lines.extend(["", "</details>"])
    for index, line in enumerate(lines):
        if index not in manual_markers and "<!-- merge-confirmations:" in line:
            lines[index] = line.replace("<!-- merge-confirmations:", "&lt;!-- merge-confirmations:")
    return redact("\n".join(lines)) + "\n"


def publish(context, draft, manifest, report_dir, *, timeout=180.0, on_stage=None, on_stage_receipt=None):
    result = validate(draft, manifest, context, timeout=timeout)
    seed = repository(manifest, manifest["selected_repo"])
    base = seed["sources"]["base"]["ref"]
    head = seed["sources"]["head"]["ref"]
    require(isinstance(base, str) and SHA.fullmatch(base)
            and isinstance(head, str) and SHA.fullmatch(head), "report name requires full branch commit SHAs")
    default_report_dir = not report_dir
    repo_root = Path(seed["path"]).expanduser().resolve(strict=True)
    allowed_root = repo_root if default_report_dir else None
    requested_report_dir = repo_root / "review-reports" if default_report_dir else report_dir
    report_dir = report_publication.checked_directory(requested_report_dir, allowed_root)
    require(not report_dir.is_relative_to(context.resolve()), "report directory cannot be inside owned temporary context")
    published_at = datetime.now(timezone.utc)
    # Validation already materialized excerpts. Only the pure formatter is
    # classified here; source validation and publication retain their own errors.
    try:
        content = render(result, manifest).encode("utf-8")
    except Exception as exc:
        raise ReportRenderError(f"{type(exc).__name__}: {exc}") from exc
    with report_publication.staged_report(report_dir, content, allowed_root=allowed_root) as stage:
        for offset in range(1000):
            timestamp = (published_at + timedelta(microseconds=offset)).strftime("%Y%m%dT%H%M%S%fZ")
            output = report_dir / f"merge-review-{timestamp}-{base[:8]}-{head[:8]}.md"
            if on_stage:
                on_stage(output, hashlib.sha256(stage.read_bytes()).hexdigest())
            if on_stage_receipt:
                import report_receipt
                on_stage_receipt(output, report_receipt.create(stage.read_bytes().decode("utf-8"),
                                 review_outcome=report_receipt.summarize_review(result)))
            try:
                report_publication.commit_report(stage, output, allowed_root=allowed_root)
            except FileExistsError:
                continue
            return output
    raise ValueError("report filename collisions exceeded limit")
