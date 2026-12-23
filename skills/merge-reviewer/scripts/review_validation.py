"""Pure authoring rules shared by cheap diagnostics and final validation."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from dependency_formats import SEMVER, VERSION
from dependency_versions import npm_satisfies, nuget_satisfies, nuget_version, pip_pin_matches, pip_version
import review_policy
import review_runtime


OWNERS = {"開發", "維運設定", "QA"}
PENDING_TEXT_FIELDS = ("title", "reason", "missing_evidence", "verification")
PENDING_FIELDS = {"id", *PENDING_TEXT_FIELDS, "owner", "related_changes", "evidence", "dependency_candidate_id"}
DECLARED_RANGES = {"npm": npm_satisfies, "nuget": nuget_satisfies}
ASSESSMENT_ORIGINS = ("public", "private", "local", "unknown")
ASSESSMENT_OUTCOMES = ("affected", "not-affected", "no-relevant-issue")
UPSTREAM_SOURCE_KINDS = ("release-notes", "migration-guide", "issue", "issue-tracker", "advisory", "versioned-source", "metadata")
ASSESSMENT_EVIDENCE = ("usage_evidence", "origin_evidence", "version_evidence", "behavior_evidence")
REGISTRY_METADATA_PATHS = {
    "npmjs.com": ("/package/",), "registry.npmjs.org": ("/",),
    "pypi.org": ("/project/", "/simple/", "/pypi/"), "pypi.python.org": ("/pypi/", "/simple/"),
    "central.sonatype.com": ("/artifact/",), "mvnrepository.com": ("/artifact/",),
    "repo.maven.apache.org": ("/maven2/",), "repo1.maven.org": ("/maven2/",),
    "plugins.gradle.org": ("/plugin/",),
}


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


def fixed_dependency_version(side, *, ecosystem=None):
    if side is None or changing_snapshot(ecosystem, side["version"]):
        return None
    if (side["basis"] in ("locked", "pinned") or side.get("local_path")
            or side["basis"] == "declared" and ecosystem == "python"):
        return side["version"]
    return None


def changing_snapshot(ecosystem, version):
    return ecosystem in ("maven", "gradle") and bool(version and version.upper().endswith("-SNAPSHOT"))


def dependency_is_local(versions):
    return bool(versions) and all(version.get("local_path") for version in versions)


def missing_dependency_reviews(candidates, answered):
    missing = []
    for candidate in candidates:
        identifier = candidate["id"]
        if identifier not in answered:
            label = candidate.get("package") or "、".join(candidate["paths"])
            missing.append({"id": identifier, "reason": f"{identifier} {label} 尚未查核。"})
    return missing


def dependency_details(row):
    """A file review records a separate assessment for each identified package."""
    packages = row.get("package_changes")
    if row.get("status") == "reviewed" and isinstance(packages, list) and packages:
        for index, package in enumerate(packages):
            if isinstance(package, dict):
                yield f".package_changes[{index}]", package
    else:
        yield "", row


def text_present(value):
    return isinstance(value, str) and bool(value.strip())


def upstream_source_valid(source):
    return (isinstance(source, dict) and public_source_url(source.get("url"))
            and source.get("kind") in UPSTREAM_SOURCE_KINDS and text_present(source.get("scope")))


def substantive_upstream_source(source):
    parsed = urlsplit(source["url"])
    # A registry listing remains metadata even when the draft gives it another label.
    host, path = parsed.hostname.removeprefix("www."), parsed.path.casefold()
    nuget_listing = (host == "nuget.org" or host.endswith(".nuget.org")) and (
        path.startswith("/packages/") or host == "api.nuget.org")
    return source["kind"] != "metadata" and not nuget_listing and not path.startswith(REGISTRY_METADATA_PATHS.get(host, ()))


def exact_package_version(ecosystem, version):
    if not isinstance(version, str) or changing_snapshot(ecosystem, version):
        return False
    if ecosystem == "python":
        return pip_version(version) is not None
    if ecosystem == "go":
        return version.startswith("v") and bool(SEMVER.fullmatch(version[1:]))
    if ecosystem == "nuget":
        try:
            return nuget_version(version) is not None
        except ValueError:
            return False
    return bool((SEMVER if ecosystem == "npm" else VERSION).fullmatch(version))


def dependency_assessment_errors(row, candidate, place, *, online, finding_ids, strict=False):
    reviewed = row["status"] == "reviewed"
    if reviewed and candidate["kind"] == "file" and row.get("assessment") is not None:
        yield place + ".assessment", "a reviewed file needs assessments on its package changes"
    links = set()
    needs_upstream = False
    versions = [candidate[side] for side in ("before", "after") if candidate.get(side) is not None]
    local_candidate = dependency_is_local(versions)
    for suffix, detail in dependency_details(row):
        assessment = detail.get("assessment")
        assessment_path = place + suffix + ".assessment"
        if not reviewed and assessment is None:
            continue
        if not isinstance(assessment, dict):
            yield assessment_path, "dependency review needs a compatibility assessment"
            continue
        origin = assessment.get("origin")
        if origin not in (ASSESSMENT_ORIGINS[:-1] if reviewed else ASSESSMENT_ORIGINS):
            yield assessment_path + ".origin", "dependency assessment needs a confirmed package origin"
        if local_candidate and origin == "public":
            yield assessment_path + ".origin", "a captured local dependency needs local evidence"
        search_unavailable = text_present(assessment.get("web_search_unavailable_reason")) and origin == "public"
        if "web_search_unavailable_reason" in assessment and not search_unavailable:
            yield assessment_path + ".web_search_unavailable_reason", "public dependency needs a concrete Web Search unavailability reason"
        upstream = reviewed and online and origin == "public" and not search_unavailable
        needs_upstream |= upstream
        sources = assessment.get("sources", [])
        if not isinstance(sources, list) or not all(upstream_source_valid(source) for source in sources):
            yield assessment_path + ".sources", "upstream sources need public URLs, source types and checked scope"
        elif sources and (not online or origin != "public" or local_candidate or (reviewed and search_unavailable)):
            yield assessment_path + ".sources", "upstream sources need available Web Search and a public package in online scope"
        else:
            links.update(source["url"] for source in sources)
            if upstream and not any(substantive_upstream_source(source) for source in sources):
                yield assessment_path + ".sources", "dependency assessment needs a version-relevant upstream source beyond registry metadata"
        for field in (*ASSESSMENT_EVIDENCE, "search_ids"):
            if not isinstance(assessment.get(field, []), list):
                yield assessment_path + "." + field, "dependency assessment evidence must be an array"
        if not reviewed:
            if assessment.get("trigger") is not None and not text_present(assessment["trigger"]):
                yield assessment_path + ".trigger", "dependency trigger must be nonempty text"
            for field in ("outcome", "finding_id", "version_independent"):
                if assessment.get(field) is not None:
                    yield assessment_path + "." + field, "pending assessments save provisional evidence without a conclusion"
            continue
        outcome = assessment.get("outcome")
        if outcome not in ASSESSMENT_OUTCOMES or (outcome == "no-relevant-issue" and not upstream):
            yield assessment_path + ".outcome", "dependency assessment needs an applicable conclusion"
        if not text_present(assessment.get("trigger")):
            yield assessment_path + ".trigger", "dependency assessment needs the checked usage or trigger"
        if not (assessment.get("usage_evidence") or assessment.get("search_ids")):
            yield assessment_path + ".usage_evidence", "dependency assessment needs fixed usage evidence or a fixed search"
        if origin in ("local", "private") and not (local_candidate or assessment.get("origin_evidence")):
            yield assessment_path + ".origin_evidence", "nonpublic dependency needs frozen origin evidence"
        finding_id = assessment.get("finding_id")
        if outcome == "affected" and (not isinstance(finding_id, str) or finding_id not in finding_ids):
            yield assessment_path + ".finding_id", "affected dependency needs its saved finding"
        if strict and outcome == "affected":
            usage = assessment.get("usage_evidence")
            if not isinstance(usage, list) or not usage:
                yield assessment_path + ".usage_evidence", "affected dependency needs fixed trigger evidence beyond a search"
            if not upstream:
                behavior = assessment.get("behavior_evidence")
                declarations = row.get("evidence", [])
                version_refs = assessment.get("version_evidence", [])
                if not (isinstance(behavior, list) and behavior and all(isinstance(ref, dict)
                        and line_interval_valid(ref.get("line_start"), ref.get("line_end")) for ref in behavior)
                        and all(isinstance(items, list) for items in (declarations, version_refs, usage))
                        and distinct_dependency_context(behavior, [ref for ref in declarations + version_refs + usage
                                                                   if isinstance(ref, dict)])):
                    yield assessment_path + ".behavior_evidence", "local affected dependency needs distinct fixed package behavior evidence or pending"
        if finding_id is not None and outcome != "affected":
            yield assessment_path + ".finding_id", "only an affected dependency links a finding"
        independent = assessment.get("version_independent", False)
        if type(independent) is not bool or (independent and outcome != "not-affected"):
            yield assessment_path + ".version_independent", "only a version-independent exclusion can omit effective versions"
        if candidate["kind"] == "file":
            for field in ("before_version", "after_version"):
                if detail.get(field) is not None and not exact_package_version(candidate.get("ecosystem"), detail[field]):
                    yield place + suffix + "." + field, "manual package assessment needs an exact effective version"
        elif independent is not True and any(
            fixed_dependency_version(candidate[side], ecosystem=candidate.get("ecosystem")) is None
            and not (manual_go_version(candidate, side) and exact_package_version("go", row.get(side + "_version")))
            for side in ("before", "after") if candidate.get(side) is not None
        ):
            yield assessment_path, "version-dependent conclusion needs fixed effective versions; save as pending"
    if reviewed and row.get("method") != ("upstream" if needs_upstream else "local"):
        yield place + ".method", "dependency method must match each package origin and online scope"
    legacy_links = row.get("upstream_urls", [])
    if (not isinstance(legacy_links, list) or not all(public_source_url(url) for url in legacy_links)
            or (legacy_links and set(legacy_links) != links)):
        yield place + ".upstream_urls", "dependency URLs must match the assessment sources"


def dependency_usage_sources(repos, selected):
    acceptable = {repo: {record.get("review_source")} for repo, record in repos.items()}
    record = repos.get(selected, {})
    sources = record.get("sources", {})
    merge_preview = record.get("native", {}).get("merge_preview") or {}
    if merge_preview.get("status") == "clean" and (preview := sources.get("merge-preview")):
        acceptable[selected] = {"merge-preview"}
        if preview.get("tree_sha") and preview["tree_sha"] == sources.get("head", {}).get("tree_sha"):
            acceptable[selected].add("head")
    return acceptable


def distinct_dependency_context(items, declarations):
    """A version declaration alone does not prove origin or application use."""
    for item in items:
        if not isinstance(item, dict):
            continue
        same_file = [declaration for declaration in declarations if (
            item.get("repo"), item.get("path")) == (declaration.get("repo"), declaration.get("path"))]
        if not same_file:
            return True
        first, last = item.get("line_start"), item.get("line_end")
        if line_interval_valid(first, last) and all(
            line_interval_valid(ref.get("line_start"), ref.get("line_end"))
            and (last < ref["line_start"] or first > ref["line_end"]) for ref in same_file
        ):
            return True
    return False


def manual_go_version(candidate, side):
    return (candidate.get("ecosystem") == "go"
            and (candidate.get(side) or {}).get("basis") in ("minimum", "checksum"))


def _go_version_proven(items, selected, source, package, version, read_lines):
    # Only a separate frozen resolution record can prove the selected version.
    # Diagnostics checks the coordinates. Finish also verifies the literal pair.
    refs = [item for item in items if isinstance(item, dict) and item.get("repo") == selected
            and item.get("source") == source and isinstance(item.get("path"), str)
            and PurePosixPath(item["path"]).name not in ("go.mod", "go.sum", "go.work", "go.work.sum")
            and line_interval_valid(item.get("line_start"), item.get("line_end"))]
    if read_lines is None:
        return bool(refs)
    versions = set()
    for ref in refs:
        for line in read_lines(ref):
            # vendor/modules.txt headers or captured go list -m output.
            fields = line.strip().removeprefix("# ").split()
            if len(fields) >= 2 and fields[0] == package:
                if len(fields) != 2:  # Includes unverified replacements.
                    return False
                versions.add(fields[1])
    return versions == {version}


def dependency_assessment_evidence_errors(row, place, *, evidence, searches, involved, candidate, selected,
                                          review_sources, strict=False, read_lines=None):
    """Check assessment references using the caller's frozen-evidence reader."""
    declarations = row.get("evidence", [])
    declarations = [item for item in declarations if isinstance(item, dict) and item.get("repo") == selected
                    and item.get("path") in candidate["paths"]] if isinstance(declarations, list) else []
    local_candidate = dependency_is_local([candidate[side] for side in ("before", "after") if candidate.get(side) is not None])
    reviewed = row.get("status") == "reviewed"
    for suffix, detail in dependency_details(row):
        assessment = detail.get("assessment")
        if not isinstance(assessment, dict):
            continue
        path = place + suffix + ".assessment"
        final_usage = False
        for field in ASSESSMENT_EVIDENCE:
            items = assessment.get(field, [])
            if not isinstance(items, list):
                continue  # The shared shape validator reports this field.
            keys = evidence(items, path + "." + field)
            if not evidence_within_involved_repos(keys, involved):
                yield path + "." + field, "dependency evidence cannot expand excluded Repos"
            if field == "usage_evidence":
                final_items = [item for item in items if isinstance(item, dict)
                               and isinstance(item.get("repo"), str) and isinstance(item.get("source"), str)
                               and item["source"] in review_sources.get(item["repo"], ())]
                final_usage = bool(keys) and distinct_dependency_context(final_items, declarations)
            if (field == "origin_evidence" and reviewed and assessment.get("origin") in ("local", "private")
                    and not local_candidate and keys and not distinct_dependency_context(items, declarations)):
                yield path + "." + field, "nonpublic origin evidence must go beyond the package declaration"
            if field == "version_evidence" and reviewed and candidate.get("ecosystem") == "go":
                package = candidate.get("package") or detail.get("package")
                for side, source in zip(("before", "after"), candidate["sources"]):
                    version = detail.get(side + "_version")
                    if version is not None and not _go_version_proven(items, selected, source, package, version, read_lines):
                        yield path + "." + field, "Go version needs independent module and version evidence on " + source
            elif field == "version_evidence" and reviewed and candidate["kind"] == "file":
                sides = [source for repo, source, _ in keys if repo == selected and source in candidate["sources"]]
                for version, source in zip(("before_version", "after_version"), candidate["sources"]):
                    if detail.get(version) is not None and source not in sides:
                        yield path + "." + field, "manual package version needs evidence from its fixed comparison side"
        ids = assessment.get("search_ids", [])
        if isinstance(ids, list):
            for index, identifier in enumerate(ids):
                record = searches.get(identifier) if isinstance(identifier, str) else None
                if not (record and record.get("status") == "complete" and record.get("repo") in involved):
                    yield f"{path}.search_ids[{index}]", "dependency usage search needs a completed fixed search in an involved Repo"
                elif (not strict or assessment.get("outcome") != "affected") and record.get("source") in review_sources.get(record["repo"], ()):
                    final_usage = True
        if reviewed and not final_usage:
            yield path + ".usage_evidence", "dependency usage needs fixed review evidence beyond the package declaration"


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

    structured = review_policy.requires_dependency_assessment(manifest)
    findings = draft.get("findings", [])
    finding_ids = {row["id"] for row in (findings if isinstance(findings, list) else [])
                   if isinstance(row, dict) and isinstance(row.get("id"), str)}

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
        if not text_present(row.get("reason")):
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
            if supplied is not None and not text_present(supplied):
                errors.append((place + "." + field, "dependency version must be nonempty text or null"))
                continue
            if candidate["kind"] != "package" or status not in ("reviewed", "pending"):
                continue
            fixed = candidate[side]
            version = fixed_dependency_version(fixed, ecosystem=candidate.get("ecosystem") if structured else None)
            if fixed is None:
                valid = supplied is None
            elif supplied is None:
                assessment = row.get("assessment")
                valid = status == "pending" or version is not None or (
                    structured and isinstance(assessment, dict) and assessment.get("version_independent") is True)
            elif structured and status == "reviewed" and manual_go_version(candidate, side):
                valid = exact_package_version("go", supplied)
            elif structured and status == "reviewed" and version is None:
                valid = False
            elif candidate.get("ecosystem") == "python" and fixed["basis"] in ("pinned", "declared"):
                valid = (pip_version(fixed["version"]) == pip_version(supplied)
                         if structured else pip_pin_matches(fixed["version"], supplied))
            elif accepts_version and fixed["basis"] == "unresolved" and fixed["version"] is not None:
                valid = accepts_version(fixed["version"], supplied) is True
            else:
                valid = version is None or supplied == version
            if not valid:
                errors.append((place + "." + field, "dependency version must match the fixed evidence or be confirmed"))
        if structured and status in ("reviewed", "pending"):
            errors.extend(dependency_assessment_errors(row, candidate, place,
                          online=manifest.get("dependency_no_fetch") is False, finding_ids=finding_ids,
                          strict=review_policy.requires_verified_evidence(manifest)))
        if review_policy.requires_web_evidence(manifest):
            import review_web
            errors.extend(review_web.validation_errors(row, candidate, manifest, place))
        if status != "reviewed":
            continue
        method = row.get("method")
        links = row.get("upstream_urls", [])
        if method not in ("local", "upstream"):
            errors.append((place + ".method", "a reviewed dependency needs local or upstream verification"))
        if not structured and (not isinstance(links, list) or not all(public_source_url(url) for url in links)
                               or (method == "upstream" and (not links or manifest.get("dependency_no_fetch") is not False))
                               or (method == "local" and links)):
            errors.append((place + ".upstream_urls", "upstream verification needs online scope and public source URLs"))
        if candidate["kind"] == "file":
            packages = row.get("package_changes")
            if not isinstance(packages, list) or not packages or any(
                not isinstance(item, dict) or not text_present(item.get("package")) or not text_present(item.get("reason"))
                or not all(item.get(key) is None or text_present(item.get(key)) for key in ("before_version", "after_version"))
                or not (any(text_present(item.get(key)) for key in ("before_version", "after_version"))
                        or structured and isinstance(item.get("assessment"), dict)
                        and item["assessment"].get("version_independent") is True) for item in packages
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


def finding_fingerprint(finding):
    fields = [finding.get(k) for k in ("title", "trigger", "expected", "actual")]
    if all(text_present(field) for field in fields):
        return tuple(field.strip() for field in fields)
    return None


def reproduction_errors(finding, manifest):
    if not review_policy.requires_verified_evidence(manifest):
        return
    value = finding.get("reproduction")
    if finding.get("scenario_source") != "reproduced":
        if value is not None:
            yield "reproduction", "only reproduced findings can claim execution"
        return
    for field in ("steps", "environment", "observed"):
        if not isinstance(value, dict) or not text_present(value.get(field)) or value[field].strip() == "未提供":
            yield "reproduction." + field, "reproduced finding needs reproduction." + field


def finding_evidence_errors(keys, reviewed_anchors, involved):
    errors = []
    if not any(key in reviewed_anchors for key in keys):
        errors.append("finding must cite a reviewed seed change in its correct version")
    if not evidence_within_involved_repos(keys, involved):
        errors.append("finding evidence cannot silently expand excluded Repos")
    return errors
