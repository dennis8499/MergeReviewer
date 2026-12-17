"""Cheap authoring diagnostics from saved JSON; no Git, source reads or semantic pass."""
from __future__ import annotations

import re
import copy
import contract_boundary as boundary
import review_policy
import review_finding
import review_coverage
from review_validation import (contract_anchor_sources, contract_has_impact_anchor,
                               coverage_impact_errors, coverage_reason, completion_preview,
                               blob_line_count_key, dependency_assessment_evidence_errors,
                               dependency_evidence_matches, dependency_review_status, dependency_usage_sources,
                               required_dependency_locations,
                               evidence_within_involved_repos, finding_evidence_errors, finding_fingerprint, reproduction_errors,
                               line_interval_valid, pending_confirmation_errors,
                               repo_disposition_error)

FIELDS = ("operation_scenario", "technical_trigger", "technical_explanation", "impact_scope", "engineering_fix")


def inspect(draft, manifest, *, line_counts=None):
    errors, gaps = [], []

    def add(path, message):
        tokens = re.findall(r"[^.\[\]]+", path)
        if tokens and tokens[0] == "draft":
            tokens.pop(0)
        pointer = "/" + "/".join(token.replace("~", "~0").replace("/", "~1") for token in tokens) if tokens else ""
        # Messages have stable leading clauses; IDs and source values follow ':'.
        clause = message.split(":", 1)[0]
        code = "authoring." + re.sub(r"[^a-z0-9]+", "-", clause.lower()).strip("-")
        errors.append({"code": code, "pointer": pointer, "path": path, "message": message})

    def need(condition, path, message):
        if not condition:
            add(path, message)
        return bool(condition)

    def text(value, path):
        return need(isinstance(value, str) and value.strip(), path, "nonempty text is required")

    def array(obj, key, path="draft"):
        value = obj.get(key, [])
        if not isinstance(value, list):
            add(path + "." + key, "must be an array")
            return []
        return value

    def rows(obj, key, path="draft"):
        found = []
        for index, row in enumerate(array(obj, key, path)):
            if need(isinstance(row, dict), f"{path}.{key}[{index}]", "must be an object"):
                for name in ("id", "repo", "source", "path", "contract_id", "change_id", "status", "outcome", "symbol", "search_scope"):
                    if name in row and not isinstance(row[name], str):
                        add(f"{path}.{key}[{index}].{name}", "must be a string")
                        row[name] = None
                for name in ("related_to", "contract_ids", "impact_ids", "search_ids", "boundary_contract_ids"):
                    if name not in row:
                        continue
                    value = row[name]
                    if not isinstance(value, list):
                        add(f"{path}.{key}[{index}].{name}", "must be an array")
                        row[name] = []
                    else:
                        clean = []
                        for offset, identifier in enumerate(value):
                            if need(isinstance(identifier, str), f"{path}.{key}[{index}].{name}[{offset}]", "must be a string"):
                                clean.append(identifier)
                        row[name] = clean
                found.append(row)
        return found

    if not isinstance(draft, dict):
        add("draft", "must be an object")
        return {"errors": errors, "gaps": [], "ready_for_finish": False,
                "publication_readiness": "repair-draft",
                "evidence_verified": False, "evidence_validation": "deferred-to-finish", "git_commands": 0}
    # Normalize invalid authoring shapes only in this disposable copy. This lets
    # independent diagnostics continue after an unhashable ID or malformed list.
    draft = copy.deepcopy(draft)
    need(draft.get("schema") == "merge-reviewer-workspace-result/v3", "draft.schema", "workspace result v3 is required")
    need(draft.get("report_layout") == "engineering-review/v1", "draft.report_layout", "engineering-review/v1 is required")
    need(isinstance(draft.get("summary"), str) and draft["summary"].strip(), "draft.summary", "summary is required")
    for field in ("coverage", "impact_coverage", "repository_coverage", "findings", "merge_parent_review",
                  "next_steps", "tests_executed", "tests_not_executed", "limitations"):
        if not need(isinstance(draft.get(field), list), "draft." + field, "must be an array"):
            draft[field] = []
    if manifest.get("extension_enabled") is False:
        need(not draft.get("impact_coverage"), "draft.impact_coverage",
             "single-Repo review does not use cross-Repo impact coverage; keep this list empty")
    need(manifest.get("contract_scope_policy") in (None, boundary.POLICY, boundary.V2_POLICY), "manifest.contract_scope_policy", "unsupported policy")
    repos = {row["id"]: row for row in manifest.get("repositories", [])}
    contracts = {row["id"]: row for row in manifest.get("changed_contracts", [])}
    searches = {row["id"]: row for row in manifest.get("searches", [])}
    nodes = {row.get("id"): row for row in rows(draft, "impact_coverage")}
    need(len(nodes) == len(rows(draft, "impact_coverage")), "draft.impact_coverage", "impact IDs must be unique")
    graph = {identifier: set() for identifier in nodes}
    expected = {(row["repo"], row["source"], row["path"]) for row in manifest.get("required_coverage", [])}
    change_ids = {(row["root"]["repo"], row["root"]["source"], row["root"]["path"]): row["id"]
                  for row in boundary.changes(manifest)}
    outcomes = {row.get("change_id"): row.get("outcome") for row in rows(draft, "boundary_reviews")}
    seen = set()
    positions, blobs, source_keys = {}, {}, {}
    line_counts = line_counts or {}

    def row_path(field, row):
        if field not in positions:
            indices = positions[field] = {}
            for index, item in enumerate(draft[field]):
                indices.setdefault(id(item), index)
        return f"draft.{field}[{positions[field][id(row)]}]"

    def blob_at(source, path):
        if not source:
            return None
        identity = id(source)
        if identity not in blobs:
            entries = blobs[identity] = {}
            for entry in source.get("files", []):
                if entry.get("kind") == "blob":
                    entries.setdefault(entry.get("path"), entry)
        return blobs[identity].get(path)

    def cached_source_key(key, source, blob):
        if key not in source_keys:
            source_keys[key] = blob_line_count_key(key[0], key[1], source["ref"], key[2], blob.get("blob_sha"))
        return source_keys[key]

    fixed_lines = set()
    def evidence(items, path, *, indexed=True):
        keys = []
        if not isinstance(items, list):
            add(path, "evidence must be an array")
            return keys
        for index, item in enumerate(items):
            place = f"{path}[{index}]" if indexed else path
            if not need(isinstance(item, dict), place, "evidence must be an object"):
                continue
            if not all(need(isinstance(item.get(name), str), place + "." + name, "must be a string")
                       for name in ("repo", "source", "path", "ref")):
                continue
            repo = repos.get(item.get("repo"), {})
            source = repo.get("sources", {}).get(item.get("source"), {})
            fixed = need(bool(source) and item.get("ref") == source.get("ref"), place,
                         "evidence needs its fixed Repo/source/ref")
            blob = blob_at(source, item["path"])
            need(blob is not None, place, "evidence path is not a captured blob")
            start, end = item.get("line_start"), item.get("line_end")
            interval = need(start is None and end is None or line_interval_valid(start, end),
                            place, "invalid line interval; upper bound is checked at finish")
            key = (item["repo"], item["source"], item["path"])
            if not (fixed and blob and interval):
                continue
            if line_counts:
                count = line_counts.get(cached_source_key(key, source, blob))
                if start is None:
                    if path.startswith("draft.findings[") and type(count) is int and count > 0:
                        add(place, "nonempty finding evidence needs explicit line_start and line_end")
                    keys.append(key)
                    continue
                if type(count) is int and not need(line_interval_valid(start, end, count), place,
                                                   "evidence line interval is outside the frozen file"):
                    continue
            if indexed and start is not None:
                fixed_lines.add((*key, start, end))
            keys.append(key)
        return keys

    reviewed_anchors = set()
    for row in rows(draft, "coverage"):
        place = row_path("coverage", row)
        key = (row.get("repo"), row.get("source"), row.get("path"))
        need(key in expected and key not in seen, place, "coverage is duplicated or outside required changes")
        seen.add(key)
        need(row.get("status") in ("reviewed", "metadata-only", "not-reviewed"), place + ".status", "invalid coverage status")
        try:
            coverage_reason(row)
        except ValueError as exc:
            add(place + ".reason", str(exc))
        if row.get("status") != "reviewed":
            text(row.get("reason"), place + ".reason")
            gaps.append({"kind": "change", "id": list(key), "reason": row.get("reason", "not reviewed")})
        else:
            need(bool(row.get("evidence")), place + ".evidence", "reviewed change needs fixed evidence")
            keys = evidence(row.get("evidence", []), place + ".evidence")
            try:
                from workspace_report import allowed_sources
                sources = allowed_sources(repos.get(key[0], {}), key, blob_at=blob_at)
            except (KeyError, TypeError):
                sources = set()
            matches = [item for item in keys if item[0] == key[0] and item[2] == key[2] and item[1] in sources]
            need(bool(matches), place + ".evidence", "change coverage cites the wrong version/source")
            reviewed_anchors.update(review_finding.anchor_keys(manifest, repos.get(key[0], {}), key, matches,
                                                               blob_at=blob_at))
            if (manifest.get("extension_enabled") and
                    (manifest.get("contract_scope_policy") != boundary.V2_POLICY or
                     outcomes.get(change_ids.get(key)) == "propagates")):
                need(bool(row.get("impact_ids")) and all(i in nodes for i in row.get("impact_ids", [])),
                     place + ".impact_ids", "reviewed Group change needs impact anchors")
            if manifest.get("extension_enabled"):
                needs_contracts = (manifest.get("contract_scope_policy") != boundary.V2_POLICY
                                   or outcomes.get(change_ids.get(key)) == "propagates")
                for message in coverage_impact_errors(key, matches, row.get("impact_ids", []), nodes,
                                                       contracts.values(), needs_contracts=needs_contracts):
                    add(place + ".impact_ids", message)
    for key in expected - seen:
        add("draft.coverage", "missing required change: " + repr(key))
    for identifier, node in nodes.items():
        place = row_path("impact_coverage", node)
        need(bool(identifier), place + ".id", "impact id is required")
        need(node.get("status") in ("reviewed", "not-reviewed"), place + ".status", "invalid impact status")
        text(node.get("reason"), place + ".reason")
        if node.get("status") != "reviewed":
            gaps.append({"kind": "impact", "id": identifier, "reason": node.get("reason", "not reviewed")})
        keys = evidence(node.get("evidence", []), place + ".evidence")
        if node.get("status") == "reviewed":
            need(bool(node.get("evidence")), place + ".evidence", "reviewed impact needs fixed evidence")
            need((node.get("repo"), node.get("source"), node.get("path")) in keys,
                 place + ".evidence", "impact evidence must cover its own fixed path/source")
        if manifest.get("extension_enabled"):
            need(bool(node.get("contract_ids")), place + ".contract_ids", "Group impact needs registered contracts")
        need(all(i in contracts for i in node.get("contract_ids", [])), place + ".contract_ids", "unknown contract")
        for neighbor in node.get("related_to", []):
            if need(neighbor in nodes and neighbor != identifier, place + ".related_to", "unknown/self impact edge"):
                graph[identifier].add(neighbor)
                graph[neighbor].add(identifier)
    roots = {identifier for row in rows(draft, "coverage") for identifier in row.get("impact_ids", []) if identifier in nodes}
    reached, pending = set(), list(roots)
    while pending:
        current = pending.pop()
        if current not in reached:
            reached.add(current)
            pending.extend(graph[current] - reached)
    need(set(nodes) == reached, "draft.impact_coverage", "impact graph has disconnected nodes")
    contract_positions = {id(item): i for i, item in enumerate(manifest.get("changed_contracts", []))}
    for identifier, contract in contracts.items():
        contract_place = f"manifest.changed_contracts[{contract_positions[id(contract)]}]"
        contract_scope = boundary.scope(manifest, contract)
        need(isinstance(contract_scope, str) and contract_scope in boundary.SCOPES,
             contract_place + ".search_scope", "invalid search_scope")
        if contract_scope == "identified-repos":
            need(manifest.get("contract_scope_policy") == boundary.V2_POLICY,
                 contract_place + ".search_scope", "identified-repos scope requires boundary-contracts/v2")
            candidates = contract.get("candidate_repos")
            valid_candidates = (isinstance(candidates, list)
                                and all(isinstance(candidate, str) for candidate in candidates)
                                and len(candidates) == len(set(candidates))
                                and all(candidate in repos for candidate in candidates))
            need(valid_candidates, contract_place + ".candidate_repos",
                 "identified-repos scope needs unique captured candidate Repo IDs")
            if valid_candidates:
                anchor = contract.get("evidence")
                owner = anchor.get("repo") if isinstance(anchor, dict) else None
                need(owner not in candidates,
                     contract_place + ".candidate_repos",
                     "identified candidate Repos must exclude the contract evidence Repo")
        else:
            need("candidate_repos" not in contract, contract_place + ".candidate_repos",
                 "candidate_repos is only valid with identified-repos scope")
        evidence([contract.get("evidence", {})], contract_place + ".evidence", indexed=False)
        if not contract.get("parent_ids"):
            root = contract.get("root")
            need(isinstance(root, dict) and root in manifest.get("required_coverage", []),
                 contract_place + ".root", "initial contract root must identify a required change")
            if isinstance(root, dict):
                repo = repos.get(root.get("repo"), {})
                anchor = contract.get("evidence", {})
                try:
                    valid_sources = contract_anchor_sources(
                        repo, (root.get("repo"), root.get("source"), root.get("path")), blob_at=blob_at)
                except (KeyError, TypeError):
                    valid_sources = set()
                need(isinstance(anchor, dict) and anchor.get("repo") == root.get("repo")
                     and anchor.get("path") == root.get("path")
                     and anchor.get("source") in valid_sources,
                     contract_place + ".evidence", "initial contract anchor must cite its changed path or comparison-left deletion")
        need(contract_has_impact_anchor(contract, nodes.values()),
             "draft.impact_coverage", "every changed/propagated contract needs its own connected impact anchor: " + identifier)
    # Run the same policy validator once per local contract to collect independent
    # boundary errors together. Descendants remain available for propagation checks.
    reviews = rows(draft, "boundary_reviews")
    if manifest.get("contract_scope_policy") == boundary.V2_POLICY:
        index_v2 = boundary.v2_index(draft, manifest, contracts, nodes)
        required_changes = index_v2[0]
        by_change = {}
        for row in reviews:
            by_change.setdefault(row.get("change_id"), []).append(row)
        for identifier in required_changes:
            selected_reviews = by_change.get(identifier, [])
            place = row_path("boundary_reviews", selected_reviews[0]) if selected_reviews else "draft.boundary_reviews"
            def strict(condition, message):
                if not condition:
                    raise ValueError(message)
            def cite(row, required=True):
                values = row.get("evidence", [])
                strict(isinstance(values, list) and (values or not required), "fixed boundary evidence is required")
                return evidence(values, place + ".evidence")
            try:
                _, missing = boundary.validate_v2({**draft, "boundary_reviews": selected_reviews}, manifest, contracts,
                                                  nodes, graph, searches, cite, strict, only={identifier}, index=index_v2)
                gaps.extend({"kind": "boundary", "id": identifier, "reason": reason} for reason in missing)
            except (ValueError, KeyError, TypeError) as exc:
                add(place, str(exc))
        need(len(reviews) == len(required_changes), "draft.boundary_reviews", "every change needs one boundary review")
    elif manifest.get("contract_scope_policy") == boundary.POLICY:
        local = {i: c for i, c in contracts.items() if boundary.scope(manifest, c) == "repo-local"}
        for identifier in local:
            selected_reviews = [row for row in reviews if row.get("contract_id") == identifier]
            review_place = row_path("boundary_reviews", selected_reviews[0]) if selected_reviews else "draft.boundary_reviews"
            def strict(condition, message):
                if not condition:
                    raise ValueError(message)
            def cite(row, required=True):
                values = row.get("evidence", [])
                strict(isinstance(values, list) and (values or not required), "fixed boundary evidence is required")
                return evidence(values, review_place + ".evidence")
            try:
                _, missing = boundary.validate({"boundary_reviews": selected_reviews}, manifest, contracts,
                                               nodes, graph, searches, cite, strict, only={identifier})
                gaps.extend({"kind": "boundary", "id": identifier, "reason": reason} for reason in missing)
            except (ValueError, KeyError, TypeError) as exc:
                add(review_place, str(exc))
        need(all(row.get("contract_id") in local for row in reviews), "draft.boundary_reviews", "unknown/nonlocal boundary contract")
    else:
        need(not reviews, "draft.boundary_reviews", "boundary reviews require boundary-contracts/v1")
    dispositions = rows(draft, "repository_coverage")
    involved = {node.get("repo") for node in nodes.values()} | set(manifest.get("seed_repos", []))
    need(len(dispositions) == len(repos) and {row.get("repo") for row in dispositions} == set(repos),
         "draft.repository_coverage", "every captured Repo needs one disposition")
    for row in dispositions:
        place = row_path("repository_coverage", row)
        repo_id = row.get("repo")
        ids = row.get("search_ids", [])
        need(row.get("status") in ("seed", "related", "not-related", "unresolved"), place + ".status", "invalid Repo status")
        text(row.get("reason"), place + ".reason")
        disposition_error = repo_disposition_error(repo_id, row.get("status"),
                                                   manifest.get("seed_repos", []), involved)
        need(disposition_error is None, place + ".status", disposition_error)
        need(repos.get(repo_id, {}).get("state") != "error" or row.get("status") == "unresolved",
             place + ".status", "failed Repo capture must remain unresolved")
        if row.get("status") == "unresolved":
            gaps.append({"kind": "repo", "id": repo_id, "reason": row.get("reason", "unresolved")})
            continue
        need(isinstance(ids, list) and all(i in searches and searches[i]["repo"] == repo_id for i in ids),
             place + ".search_ids", "invalid search IDs")
        required = boundary.obligations(manifest, contracts, repo_id)
        if expected and manifest.get("extension_enabled") and row.get("status") == "related":
            need(boundary.has_related_match(repos.get(repo_id, {}), required, searches, ids),
                 place + ".search_ids", "related Repo needs a completed fixed contract search match")
        for identifier, contract in required.items():
            bound = [searches[i] for i in ids if i in searches and searches[i].get("contract_id") == identifier
                     and searches[i].get("status") == "complete" and searches[i].get("source") == repos.get(repo_id, {}).get("review_source")]
            need(bool(bound), place + ".search_ids", "missing contract search: " + identifier)
            if boundary.scope(manifest, contract) == "identified-repos":
                required_terms = {term["query"] for term in contract.get("search_terms", [])
                                  if isinstance(term, dict) and isinstance(term.get("query"), str)}
                need(required_terms <= {item.get("query") for item in bound},
                     place + ".search_ids", "identified consumer needs every fixed contract search term: " + identifier)
            if row.get("status") == "not-related":
                need(len({item["query"] for item in bound}) >= 2, place + ".search_ids", "exclusion needs alternate terms: " + identifier)
    required_parents = {item["id"] for item in manifest.get("required_merge_views", [])}
    parent_views = {item["id"]: item for item in manifest.get("required_merge_views", [])}
    parents = rows(draft, "merge_parent_review")
    need({row.get("id") for row in parents} == required_parents, "draft.merge_parent_review", "required parent views differ")
    selected = repos.get(manifest.get("selected_repo"), {})
    final = selected.get("sources", {}).get("merge-preview", selected.get("sources", {}).get("head", {}))
    final_ref = final.get("ref")
    for row in parents:
        place = row_path("merge_parent_review", row)
        need(row.get("status") in ("reviewed", "not-reviewed"), place + ".status", "invalid parent status")
        if row.get("status") != "reviewed":
            gaps.append({"kind": "parent", "id": row.get("id"), "reason": row.get("reason", "not reviewed")})
        evidence_rows = row.get("evidence", [])
        evidence(evidence_rows, place + ".evidence")
        if row.get("status") != "reviewed":
            continue
        view = parent_views.get(row.get("id"), {})
        citations = [item for item in evidence_rows if isinstance(item, dict)] if isinstance(evidence_rows, list) else []
        parent_evidence = lambda item: (item.get("repo") == manifest.get("selected_repo")
                                        and item.get("ref") == view.get("parent")
                                        and item.get("path") in view.get("paths", []))
        final_evidence = lambda item: (item.get("repo") == manifest.get("selected_repo")
                                       and item.get("ref") == final_ref
                                       and item.get("path") in view.get("paths", []))
        if view.get("final_content_available", True):
            need(any(final_evidence(item) for item in citations), place + ".evidence",
                 "merge-parent review needs final-version evidence")
        else:
            need(row.get("final_ref") == final_ref, place + ".final_ref",
                 "merge-parent absence judgment needs its fixed final_ref")
        if view.get("parent_content_available"):
            need(any(parent_evidence(item) for item in citations), place + ".evidence",
                 "merge-parent review needs its fixed parent evidence")
    previous_priority = -1
    fingerprints = {}
    for index, finding in enumerate(rows(draft, "findings")):
        place = row_path("findings", finding)
        fingerprint = finding_fingerprint(finding)
        if fingerprint:
            first = fingerprints.setdefault(fingerprint, index)
            need(first == index, place, f"duplicate finding: merge with findings[{first}] and renumber any references")
        need(finding.get("id") == f"F-{index + 1:03}", place + ".id", "finding IDs must be sequential")
        priorities = ("P0", "P1", "P2", "P3")
        priority = finding.get("priority")
        if need(priority in priorities, place + ".priority", "invalid finding priority"):
            need(priorities.index(priority) >= previous_priority, place + ".priority", "findings must be ordered P0-P3")
            previous_priority = priorities.index(priority)
        for field in (*FIELDS, "title", "impact", "trigger", "expected", "actual", "recommendation"):
            need(isinstance(finding.get(field), str) and finding[field].strip() and finding[field].strip() != "未提供",
                 place + "." + field, "is required")
        need(finding.get("owner") in ("開發", "維運設定", "QA"), place + ".owner", "invalid owner")
        need(finding.get("scenario_source") in ("code-derived", "reproduced"), place + ".scenario_source", "invalid scenario source")
        for suffix, message in reproduction_errors(finding, manifest):
            add(place + "." + suffix, message)
        need(bool(finding.get("evidence")), place + ".evidence", "finding needs fixed evidence")
        keys = evidence(finding.get("evidence", []), place + ".evidence")
        for message in finding_evidence_errors(keys, reviewed_anchors, involved):
            add(place + ".evidence", message)
        if reviewed_anchors.intersection(keys):
            message = review_finding.anchor_error(manifest, finding, reviewed_anchors)
            if message:
                add(place + ".evidence", message)
    pending = draft.get("pending_confirmations", [])
    for path, message in pending_confirmation_errors(pending, expected | required_dependency_locations(manifest)):
        add(path, message)
    for index, row in enumerate(pending if isinstance(pending, list) else []):
        if not isinstance(row, dict):
            continue
        place = f"draft.pending_confirmations[{index}]"
        keys = evidence(row.get("evidence", []), place + ".evidence")
        need(evidence_within_involved_repos(keys, involved), place + ".evidence",
             "pending evidence cannot expand excluded Repos")
    dependency_errors, dependency_gaps, dependency_rows = dependency_review_status(draft, manifest)
    for path, message in dependency_errors:
        add(path, message)
    gaps.extend(dependency_gaps)
    structured_dependencies = review_policy.requires_dependency_assessment(manifest)
    review_sources = dependency_usage_sources(repos, manifest.get("selected_repo")) if structured_dependencies else {}
    for candidate in manifest.get("dependency_candidates", []):
        row = dependency_rows.get(candidate["id"])
        if row is None:
            continue
        place = row_path("dependency_reviews", row)
        keys = evidence(row.get("evidence", []), place + ".evidence")
        need(evidence_within_involved_repos(keys, involved), place + ".evidence", "dependency evidence cannot expand excluded Repos")
        if row.get("status") in ("reviewed", "unchanged"):
            need(dependency_evidence_matches(keys, candidate, manifest["selected_repo"]), place + ".evidence",
                 "dependency evidence needs a changed dependency path and its fixed comparison source")
        if structured_dependencies:
            for path, message in dependency_assessment_evidence_errors(
                row, place, evidence=evidence, searches=searches, involved=involved,
                candidate=candidate, selected=manifest["selected_repo"], review_sources=review_sources,
                strict=review_policy.requires_verified_evidence(manifest),
            ):
                add(path, message)
    for row in rows(draft, "next_steps"):
        place = row_path("next_steps", row)
        need(row.get("owner") in ("開發", "維運設定", "QA"), place + ".owner", "invalid owner")
        text(row.get("action"), place + ".action")
    need(len(array(draft, "next_steps")) <= 3, "draft.next_steps", "at most three actions are allowed")
    for field in ("tests_executed", "tests_not_executed", "limitations", "scope_notes"):
        for index, value in enumerate(array(draft, field)):
            need(isinstance(value, str), f"draft.{field}[{index}]", "must be a string")
    if not errors:
        import review_outcomes
        _, semantic_gaps = review_outcomes.assess(draft, manifest, evidence, involved, add)
        gaps.extend({"kind": "change", "reason": reason}
                    for reason in [*semantic_gaps, *review_coverage.gaps(draft, manifest, citations=fixed_lines)])
    preview = completion_preview(draft, manifest, gaps, errors=errors)
    return {"errors": errors, "gaps": preview["blocking_gaps"], **preview,
            "ready_for_finish": not errors and not preview["blocking_gaps"],
            "evidence_verified": False, "evidence_validation": "deferred-to-finish", "git_commands": 0}
