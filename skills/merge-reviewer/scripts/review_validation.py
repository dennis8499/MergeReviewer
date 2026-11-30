"""Pure authoring rules shared by cheap diagnostics and final validation."""
from __future__ import annotations

import hashlib
from urllib.parse import urlsplit
from dependency_versions import npm_satisfies, nuget_satisfies, pip_pin_matches
import review_runtime


OWNERS = {"開發", "維運設定", "QA"}
PENDING_TEXT_FIELDS = ("title", "reason", "missing_evidence", "verification")
PENDING_FIELDS = {"id", *PENDING_TEXT_FIELDS, "owner", "related_changes", "evidence", "dependency_candidate_id"}
DECLARED_RANGES = {"npm": npm_satisfies, "nuget": nuget_satisfies}


def pending_confirmation_errors(items, expected):
    """Validate pending decisions against the draft and manifest, without reading source."""
    path = "draft.pending_confirmations"
    if not isinstance(items, list):
        yield path, "must be an array"
        return
    fingerprints = set()
    for index, item in enumerate(items):
        row = f"{path}[{index}]"
        if not isinstance(item, dict):
            yield row, "pending confirmation must be an object"
            continue
        identifier = f"Q-{index + 1:03}"
        if item.get("id") != identifier:
            yield row + ".id", f"pending confirmation IDs must be sequential: expected {identifier}"
        if set(item) - PENDING_FIELDS:
            yield row, "unknown pending confirmation field; human confirmation is recorded only in the report"
        values = [item.get(field) for field in PENDING_TEXT_FIELDS]
        for field, value in zip(PENDING_TEXT_FIELDS, values):
            if not isinstance(value, str) or not value.strip():
                yield row + "." + field, f"pending confirmation needs {field}"
        owner = item.get("owner")
        if not isinstance(owner, str) or owner not in OWNERS:
            yield row + ".owner", "pending confirmation needs a valid owner"
        related = item.get("related_changes")
        if not isinstance(related, list) or not related:
            yield row + ".related_changes", "pending confirmation must identify captured selected changes"
        else:
            seen = set()
            fields = ("repo", "source", "path")
            for offset, change in enumerate(related):
                location = f"{row}.related_changes[{offset}]"
                if (not isinstance(change, dict) or set(change) != set(fields)
                        or not all(isinstance(change[field], str) and change[field] for field in fields)):
                    yield location, "pending confirmation must identify captured selected changes"
                    continue
                key = tuple(change[field] for field in fields)
                if key not in expected:
                    yield location, "pending confirmation must identify captured selected changes"
                elif key in seen:
                    yield location, "duplicate pending related change"
                seen.add(key)
        if item.get("dependency_candidate_id") is None and all(isinstance(value, str) and value.strip() for value in values[:3]):
            fingerprint = tuple(value.strip() for value in values[:3])
            if fingerprint in fingerprints:
                yield row, "duplicate pending confirmation"
            fingerprints.add(fingerprint)


def coverage_reason(row):
    """Preserve the v3 optional reviewed reason without coercing invalid JSON."""
    value = row.get("reason")
    if row.get("status") == "reviewed" and value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("coverage reason must be a string")
    if row.get("status") != "reviewed" and not value.strip():
        raise ValueError("unreviewed change needs a reason")
    return value


def dependency_evidence_matches(keys, candidate, selected):
    return any(repo == selected and path in candidate["paths"] and source in candidate["sources"]
               for repo, source, path in keys)


def required_dependency_locations(manifest):
    return {tuple(change[key] for key in ("repo", "source", "path"))
            for row in manifest.get("dependency_candidates", []) for change in row["related_changes"]}


def public_source_url(value):
    if not isinstance(value, str) or any(char.isspace() or char in "<>" for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("http", "https") and bool(url.hostname) and url.username is None and url.password is None
    except ValueError:
        return False


def fixed_dependency_version(side):
    if side is not None and (side["basis"] in ("locked", "pinned") or side.get("local_path")):
        return side["version"]
    return None


def missing_dependency_reviews(candidates, answered):
    missing = []
    for candidate in candidates:
        identifier = candidate["id"]
        if identifier not in answered:
            label = candidate.get("package") or "、".join(candidate["paths"])
            missing.append({"id": identifier, "reason": f"{identifier} {label} 尚未查核。"})
    return missing


def dependency_review_status(draft, manifest):
    """Check structured coverage and pending links. Git evidence is checked by the caller."""
    candidates = {item["id"]: item for item in manifest.get("dependency_candidates", [])}
    errors, gaps, rows, pending = [], [], {}, {}
    path = "draft.dependency_reviews"
    values = draft.get("dependency_reviews", [])
    if not isinstance(values, list):
        return [(path, "dependency_reviews must be an array")], gaps, rows

    pending_rows = draft.get("pending_confirmations", [])
    for index, row in enumerate(pending_rows if isinstance(pending_rows, list) else []):
        identifier = row.get("dependency_candidate_id") if isinstance(row, dict) else None
        if identifier is None:
            continue
        place = f"draft.pending_confirmations[{index}].dependency_candidate_id"
        if not isinstance(identifier, str) or identifier not in candidates or identifier in pending:
            errors.append((place, "pending confirmation needs a unique captured dependency candidate"))
        elif not isinstance(row.get("related_changes"), list) or not any(
            change in candidates[identifier]["related_changes"] for change in row["related_changes"]
        ):
            errors.append((place, "pending confirmation must cite the dependency candidate's change"))
        else:
            pending[identifier] = index

    def has_text(value):
        return isinstance(value, str) and bool(value.strip())

    for index, row in enumerate(values):
        place = f"{path}[{index}]"
        identifier = row.get("candidate_id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or identifier not in candidates or identifier in rows:
            errors.append((place + ".candidate_id", "dependency review needs a unique captured candidate"))
            continue
        rows[identifier] = row
        candidate = candidates[identifier]
        status = row.get("status")
        if status not in ("reviewed", "unchanged", "pending"):
            errors.append((place + ".status", "dependency review needs reviewed, unchanged or pending status"))
            continue
        if not has_text(row.get("reason")):
            errors.append((place + ".reason", "dependency review needs a concrete conclusion or missing evidence"))
        if (identifier in pending) != (status == "pending"):
            errors.append((place + ".status", "pending dependency review and pending confirmation must agree"))
        if status == "unchanged" and candidate["kind"] != "file":
            errors.append((place + ".status", "a captured package change requires a package review"))
        if status != "pending" and not row.get("evidence"):
            errors.append((place + ".evidence", "dependency conclusion needs fixed evidence"))
        if (candidate["kind"] == "package" or status != "reviewed") and row.get("package_changes", []) != []:
            errors.append((place + ".package_changes", "only a reviewed file candidate accepts package details; use [] to clear"))
        accepts_version = DECLARED_RANGES.get(candidate.get("ecosystem"))
        for side in ("before", "after"):
            field = side + "_version"
            supplied = row.get(field)
            if supplied is not None and not has_text(supplied):
                errors.append((place + "." + field, "dependency version must be nonempty text or null"))
                continue
            if candidate["kind"] != "package" or status not in ("reviewed", "pending"):
                continue
            fixed = candidate[side]
            version = fixed_dependency_version(fixed)
            if fixed is None:
                valid = supplied is None
            elif supplied is None:
                valid = status == "pending" or version is not None
            elif candidate.get("ecosystem") == "python" and fixed["basis"] in ("pinned", "declared"):
                valid = pip_pin_matches(fixed["version"], supplied)
            elif accepts_version and fixed["basis"] == "unresolved" and fixed["version"] is not None:
                valid = accepts_version(fixed["version"], supplied) is True
            else:
                valid = version is None or supplied == version
            if not valid:
                errors.append((place + "." + field, "dependency version must match the fixed evidence or be confirmed"))
        if status != "reviewed":
            continue
        method = row.get("method")
        links = row.get("upstream_urls", [])
        if method not in ("local", "upstream"):
            errors.append((place + ".method", "a reviewed dependency needs local or upstream verification"))
        if (not isinstance(links, list) or not all(public_source_url(url) for url in links)
                or (method == "upstream" and (not links or manifest.get("dependency_no_fetch") is not False))
                or (method == "local" and links)):
            errors.append((place + ".upstream_urls", "upstream verification needs online scope and public source URLs"))
        if candidate["kind"] == "file":
            packages = row.get("package_changes")
            if not isinstance(packages, list) or not packages or any(
                not isinstance(item, dict) or not has_text(item.get("package")) or not has_text(item.get("reason"))
                or not all(item.get(key) is None or has_text(item.get(key)) for key in ("before_version", "after_version"))
                or not any(has_text(item.get(key)) for key in ("before_version", "after_version")) for item in packages
            ):
                errors.append((place + ".package_changes", "file dependency review needs the identified packages, versions and conclusions"))

    for identifier, index in pending.items():
        if identifier not in rows:
            errors.append((f"draft.pending_confirmations[{index}].dependency_candidate_id",
                           "pending confirmation needs its dependency review row"))
    gaps.extend({"kind": "dependency", **item} for item in missing_dependency_reviews(candidates.values(), rows))
    return errors, gaps, rows


def completion_preview(draft, manifest, gaps=(), *, errors=(), complete_gaps=False):
    """One outcome policy for JSON-only check and verified publication.

    Callers supply their coverage/graph gaps. Fixed capture limitations and
    authored blocking limitations are always included; notes and unrun tests
    never establish missing evidence. No semantic judgment is inferred here.
    """
    blocking, seen = [], set()

    def add(kind, reason, identifier=None):
        if not isinstance(reason, str):
            return  # Editable shape errors are reported separately.
        key = (kind, reason, review_runtime.canonical(identifier))
        if key not in seen:
            seen.add(key)
            row = {"kind": kind, "reason": reason}
            if identifier is not None:
                row["id"] = identifier
            blocking.append(row)

    for gap in gaps:
        if isinstance(gap, dict):
            add(gap.get("kind", "evidence"), gap.get("reason"), gap.get("id"))
        elif isinstance(gap, str):
            add("evidence", gap)
    if not complete_gaps:
        for reason in manifest.get("context_gaps", []):
            add("capture", reason)
        impacts = draft.get("impact_coverage", [])
        impacts = impacts if isinstance(impacts, list) else []
        involved = set(manifest.get("seed_repos", [])) | {
            row.get("repo") for row in impacts if isinstance(row, dict) and isinstance(row.get("repo"), str)}
        for repo in manifest.get("repositories", []):
            if repo.get("id") not in involved:
                continue
            for reason in repo.get("limitations", []):
                text = f"{repo['id']}: {reason}"
                if text not in manifest.get("context_gaps", []):
                    add("capture", text, repo["id"])
        for reason in draft.get("limitations", []) if isinstance(draft.get("limitations", []), list) else []:
            add("limitation", reason)
    incomplete = bool(blocking)
    pending = draft.get("pending_confirmations", [])
    pending = [row for row in pending if isinstance(row, dict)] if isinstance(pending, list) else []
    for row in pending:
        add("pending", row.get("reason", "待人工確認。"), row.get("id"))
    findings = draft.get("findings", [])
    findings = [row for row in findings if isinstance(row, dict)] if isinstance(findings, list) else []
    counts = {priority: sum(row.get("priority") == priority for row in findings)
              for priority in ("P0", "P1", "P2", "P3")}
    state = "審查未完成" if incomplete else ("待人工確認" if pending else (
        "沒有差異" if not manifest.get("required_coverage") else (
            "發現具體問題" if findings else "未發現具體問題")))
    recommendation = "需補做審查" if incomplete else ("暫緩合併" if counts["P0"] else (
        "修正後再合併" if counts["P1"] else ("需人工確認" if pending else "可以合併")))
    outcome = {"review_complete": not (incomplete or pending), "review_status": state,
               "recommendation": recommendation, "pending_confirmation_count": len(pending),
               "extension_status": ("incomplete" if incomplete else "complete")
                                   if manifest.get("extension_enabled") else "disabled"}
    if errors:
        outcome.update(review_complete=None, review_status="unknown", recommendation="修正草稿後重新檢查")
    readiness = "repair-draft" if errors else "incomplete" if incomplete else "ready"
    return {"expected_outcome": outcome, "blocking_gaps": blocking, "publication_readiness": readiness}


def captured_blob(source, path):
    return next((entry for entry in source.get("files", [])
                 if entry.get("path") == path and entry.get("kind") == "blob"), None)


def comparison_left_sources(repo, key, *, blob_at=captured_blob):
    """Captured names for the actual left side, including divergent branches."""
    source, path = key[1:]
    baseline = (repo["sources"].get("head", {}).get("ref") if source == "merge-preview"
                else repo.get("diff_base"))
    if not isinstance(baseline, str) or not baseline:
        return set()
    return {name for name, version in repo["sources"].items()
            if version.get("ref") == baseline and blob_at(version, path) is not None}


def contract_anchor_sources(repo, key, *, blob_at=captured_blob):
    """Contract anchors can describe removed symbols in a surviving file.

    Registration still verifies the symbol against removed lines. This broader
    source set must never replace the final-content coverage requirement.
    """
    source, path = key[1:]
    current = repo["sources"].get(source, {})
    right = {source} if blob_at(current, path) is not None else set()
    return right | comparison_left_sources(repo, key, blob_at=blob_at)


def contract_has_impact_anchor(contract, nodes):
    anchor = contract.get("evidence", {})
    if not isinstance(anchor, dict):
        return False
    key = tuple(anchor.get(name) for name in ("repo", "source", "path"))
    return all(isinstance(value, str) and value for value in key) and any(
        tuple(node.get(name) for name in ("repo", "source", "path")) == key
        and contract["id"] in node.get("contract_ids", []) for node in nodes)


def coverage_impact_errors(key, matches, identifiers, nodes, contracts, *, needs_contracts):
    roots = [nodes[identifier] for identifier in identifiers if identifier in nodes]
    errors = []
    if any(tuple(node.get(name) for name in ("repo", "source", "path")) not in matches for node in roots):
        errors.append("change's impact roots must cover its own frozen evidence")
    if needs_contracts:
        applicable = {contract["id"] for contract in contracts
                      if isinstance(contract.get("root"), dict)
                      and tuple(contract["root"].get(name) for name in ("repo", "source", "path")) == key
                      and not contract.get("parent_ids")}
        if not applicable:
            errors.append("each reviewed Group change needs an anchored changed contract")
        if not applicable <= {identifier for node in roots for identifier in node.get("contract_ids", [])}:
            errors.append("change impact roots must cover their registered contracts")
    return errors


def blob_line_count_key(repo, source, ref, path, blob_sha):
    identity = {"repo": repo, "source": source, "ref": ref, "path": path, "blob_sha": blob_sha}
    return hashlib.sha256(review_runtime.canonical(identity)).hexdigest()


def fixed_line_count_key(manifest, request):
    repo = next((item for item in manifest.get("repositories", [])
                 if item.get("id") == request.get("repo")), None)
    source_name = request.get("source") or (repo or {}).get("review_source")
    source = (repo or {}).get("sources", {}).get(source_name, {})
    path = request.get("path")
    entry = captured_blob(source, path)
    if not entry:
        return None
    return blob_line_count_key(repo["id"], source_name, source.get("ref"), path, entry.get("blob_sha"))


def repo_disposition_error(repo_id, state, seed_repos, involved):
    if repo_id in seed_repos:
        return None if state in ("seed", "unresolved") else "seed cannot be excluded"
    if repo_id in involved:
        return None if state in ("related", "unresolved") else "reachable Repo cannot be excluded"
    return (None if state in ("not-related", "unresolved")
            else "unrelated Repo cannot be expanded without evidence")


def line_interval_valid(first, last, count=None):
    return (type(first) is int and type(last) is int and 1 <= first <= last
            and (count is None or last <= count))


def evidence_within_involved_repos(keys, involved):
    return all(key[0] in involved for key in keys)


def finding_evidence_errors(keys, reviewed_anchors, involved):
    errors = []
    if not any(key in reviewed_anchors for key in keys):
        errors.append("finding must cite a reviewed seed change in its correct version")
    if not evidence_within_involved_repos(keys, involved):
        errors.append("finding evidence cannot silently expand excluded Repos")
    return errors
