"""Installed operation contracts shared by CLI discovery and request preflight."""
from __future__ import annotations

ARGUMENTS = {
    "read": {"repo", "source", "path", "line_start", "line_end", "around_line", "context_lines", "hunk"},
    "instructions": {"repo", "path"}, "inventory": {"repo", "source"},
    "patch": {"repo", "path", "line_start", "line_end"},
    "register-contract": {"contract"},
    "search": {"query", "repo", "source", "contract", "change_id"},
    "dependency-web-search": {"items"},
    "author": {"expected_draft_sha256", "expected_checkpoint_revision", "updates", "checkpoint"},
    "view": {"artifact", "pointer", "offset", "page_size", "string_offset"},
}
REQUIRED = {"read": {"repo", "path"}, "instructions": {"repo"}, "dependency-web-search": set(),
            "inventory": set(), "patch": {"repo", "path"}, "register-contract": {"contract"},
            "search": {"query"}, "author": {"expected_draft_sha256", "updates"}, "view": {"artifact"}}
TYPES = {"line_start": "integer", "line_end": "integer", "around_line": "integer",
         "context_lines": "integer", "offset": "integer", "page_size": "integer",
         "string_offset": "integer", "expected_checkpoint_revision": "integer",
         "updates": "object", "checkpoint": "object", "hunk": "object", "items": "array[object]"}


def author_update_schema():
    """Describe keyed partial updates, with explicit complete-row examples."""
    import review_author_operation as author
    from review_validation import ASSESSMENT_EVIDENCE, ASSESSMENT_ORIGINS, ASSESSMENT_OUTCOMES, UPSTREAM_SOURCE_KINDS
    from workspace_report import OWNERS, PRIORITIES

    text = {"type": "string"}
    texts = {"type": "array", "items": text}
    interval = {"line_start": {"type": "integer", "minimum": 1},
                "line_end": {"type": "integer", "minimum": 1}}
    location = {"type": "object", "required": ["repo", "source", "path"], "additionalProperties": False,
                "properties": {key: text for key in ("repo", "source", "path")}}
    compact_citation = {"type": "object", "required": ["read_id", "line_start", "line_end"],
                "additionalProperties": False,
                "properties": {"read_id": text, **interval}}
    full_citation = {"type": "object", "required": ["repo", "source", "ref", "path"],
                     "additionalProperties": False,
                     "dependentRequired": {"line_start": ["line_end"], "line_end": ["line_start"]},
                     "properties": {**location["properties"], "ref": text,
                                    **{key: {**value, "type": ["integer", "null"]} for key, value in interval.items()}},
                     "note": "Empty fixed files omit both line bounds (or use null); nonempty finding evidence still needs actual read bounds."}
    citation = {"oneOf": [compact_citation, full_citation]}
    evidence = {"type": "array", "items": citation}
    version = {"type": ["string", "null"], "minLength": 1}
    assessment = {"type": ["object", "null"], "properties": {
        "origin": {"enum": list(ASSESSMENT_ORIGINS)}, "outcome": {"enum": list(ASSESSMENT_OUTCOMES)},
        "trigger": text, "finding_id": text, "version_independent": {"type": "boolean"},
        "web_search_unavailable_reason": {"type": "string", "minLength": 1,
            "description": "Legacy fallback only. For v6 online public packages, missing Web Search requires pending."},
        "search_ids": texts, "web_evidence_ids": texts, **{key: evidence for key in ASSESSMENT_EVIDENCE},
        "sources": {"type": "array", "items": {"type": "object", "required": ["url", "kind", "scope"],
                    "properties": {"url": text, "kind": {"enum": list(UPSTREAM_SOURCE_KINDS)}, "scope": text}}},
    }, "description": "Required for reviewed packages under review-agent/v3 and later. From v4, affected packages require usage evidence and local conclusions also need distinct behavior_evidence. Pending candidates may save partial evidence."}
    properties = {
        "coverage": {"change_id": text, "status": {"enum": ["reviewed", "metadata-only", "not-reviewed"]},
                     "reason": text, "evidence": evidence, "impact_ids": texts, "behavior_required": {"type": "boolean"}},
        "boundary_reviews": {"change_id": text, "outcome": {"enum": ["contained", "propagates", "unresolved"]},
                             "reason": text, "evidence": evidence, "search_ids": texts, "boundary_contract_ids": texts},
        "repository_coverage": {"repo": text, "status": {"enum": ["seed", "related", "not-related", "unresolved"]},
                                "reason": text, "search_ids": texts},
        "merge_parent_review": {"id": text, "status": {"enum": ["reviewed", "not-reviewed"]},
                                 "reason": text, "evidence": evidence, "final_ref": text},
        "impact_coverage": {"id": text, "repo": text, "source": text, "path": text,
                             "status": {"enum": ["reviewed", "not-reviewed"]}, "reason": text,
                             "evidence": evidence, "related_to": texts, "contract_ids": texts,
                             "effect": {"enum": ["related", "affected", "compatible", "unknown"]}},
        "findings": {**{key: text for key in ("id", "title", "scenario", "trigger", "explanation", "expected", "actual", "impact", "fix",
                       "operation_scenario", "technical_trigger", "technical_explanation", "impact_scope",
                       "evidence_summary", "engineering_fix", "recommendation")},
                     "priority": {"enum": list(PRIORITIES)}, "owner": {"enum": sorted(OWNERS)},
                     "symbol": text, "root_cause": text,
                     "reproduction": {"type": ["object", "null"], "required": ["steps", "environment", "observed"],
                                      "properties": {key: {"type": "string", "minLength": 1}
                                                     for key in ("steps", "environment", "observed")},
                                      "description": "Required for reproduced findings under review-agent/v4 and later."},
                     "scenario_source": {"enum": ["code-derived", "reproduced"]}, "evidence": evidence},
        "dependency_reviews": {
            "candidate_id": text, "status": {"enum": ["reviewed", "unchanged", "pending"]},
            "reason": text, "method": {"enum": ["local", "upstream"]}, "evidence": evidence,
            "before_version": version, "after_version": version, "upstream_urls": texts, "assessment": assessment,
            "package_changes": {"type": "array",
                                "description": "Reviewed file candidates require package details. For other rows omit or use [].",
                                "items": {"type": "object", "required": ["package", "reason"], "anyOf": [
                                    {"required": ["before_version"], "properties": {"before_version": text}},
                                    {"required": ["after_version"], "properties": {"after_version": text}},
                                    {"required": ["assessment"], "properties": {"assessment": {"type": "object",
                                        "required": ["version_independent"],
                                        "properties": {"version_independent": {"const": True}}}}}],
                                          "properties": {
                "package": text, "reason": text, "before_version": version, "after_version": version,
                "assessment": assessment}}},
        },
    }
    updates = {field: {"type": "array", "merge_key": key, "items": {"type": "object", "required": [key],
               "properties": properties[field]}} for field, key in author.ROW_KEYS.items()}
    updates.update({field: texts for field in author.TEXT_LISTS})
    checks = {key: text for key in ("change_id", "input", "before", "after", "verdict", "counterevidence")}
    checks.update({key: properties["findings"][key] for key in ("scenario_source", "evidence", "reproduction")})
    updates["behavior_checks"] = {"type": "array", "items": {"type": "object", "properties": checks,
        "required": [key for key in checks if key != "reproduction"]}}
    updates["comparison_reviews"] = {"type": "array", "items": {"type": "object",
        "properties": {"previous_key": text, "verification": text, "evidence": evidence},
        "required": ["previous_key", "verification", "evidence"]}}
    updates["impact_coverage"]["description"] = "Cross-Repo graph only when extension_enabled=true. Keep [] for a single Repo; local supporting reads belong in coverage/finding evidence."
    updates["next_steps"] = {"type": "array", "items": {"type": "object", "required": ["action", "owner"],
        "properties": {"action": text, "owner": {"enum": sorted(OWNERS)}}}}
    updates["pending_confirmations"] = {"type": "array", "items": {"type": "object",
        "required": ["id", "title", "reason", "missing_evidence", "verification", "owner", "related_changes"],
         "additionalProperties": False,
         "properties": {**{key: text for key in ("title", "reason", "missing_evidence", "verification")},
                        "id": {"type": "string", "pattern": "^Q-[0-9]{3,}$",
                               "description": "Sequential IDs in array order: Q-001, Q-002, ..."},
                       "owner": {"enum": sorted(OWNERS)},
                        "related_changes": {"type": "array", "items": {"oneOf": [text, location]}},
                        "dependency_candidate_id": text, "evidence": evidence}}}
    updates["summary"] = text
    updates["replace_findings"] = {"type": "array", "items": updates["findings"]["items"],
        "description": "Replace all findings atomically. Explicitly update affected dependency links in the same operation."}
    return {"type": "object", "additionalProperties": False, "properties": updates,
            "not": {"required": ["findings", "replace_findings"]},
            "note": "Keyed rows merge into existing rows; new rows still require complete semantic validation. Lists replace the saved list. Prefer compact findings (scenario, explanation, fix); expanded fields remain accepted but must agree. Citations use completed read IDs or full fixed-source anchors and actual returned line ranges."}


def describe(operation=None):
    import review_author_operation as author
    if operation is not None and operation not in ARGUMENTS:
        raise ValueError("Unknown operation; choose " + ", ".join(ARGUMENTS))
    examples = {
        "read": {"repo": "repo-000", "source": "head", "path": "app.py", "around_line": 18, "context_lines": 15},
        "instructions": {"repo": "repo-000", "path": "app.py"},
        "inventory": {"repo": "repo-000", "source": "head"},
        "patch": {"repo": "repo-000", "path": "<path from captured patch index>"},
        "register-contract": {"contract": {"id": "C-001", "kind": "behavior", "symbol": "amountCents",
            "root": {"repo": "repo-000", "source": "head", "path": "app.py"}, "parent_ids": [],
            "search_scope": "repo-local", "evidence": {"repo": "repo-000", "source": "head",
                "ref": "<fixed SHA>", "path": "app.py", "line_start": 18, "line_end": 19},
            "search_terms": [{"query": "amountCents", "reason": "Changed field"}]}},
        "search": {"query": "amountCents", "repo": ["repo-000"], "change_id": "<captured change ID>"},
        "dependency-web-search": {},
        "author": {"expected_draft_sha256": "<current draft SHA-256>", "updates": {
                       "summary": "<judgment after reading the necessary fixed evidence>",
                       "coverage": [{"change_id": "CH-0001", "status": "reviewed", "reason": "<actual comparison>",
                                     "evidence": [{"read_id": "init-000004", "line_start": 18, "line_end": 19}]}],
                       "tests_not_executed": ["<checks not executed>"]},
                   "checkpoint": {"next_action": "Read the next required chain."}},
        "view": {"artifact": "<saved artifact SHA-256>", "pointer": "/lines", "offset": 0, "page_size": 70},
    }
    contracts = {}
    for kind in ([operation] if operation else ARGUMENTS):
        fields = {}
        for name in sorted(ARGUMENTS[kind]):
            value_type = ("array[string]" if kind == "search" and name == "repo" else
                          "object" if kind == "register-contract" and name == "contract" else TYPES.get(name, "string"))
            fields[name] = {"type": value_type, "required": name in REQUIRED[kind]}
        contract = {"fields": fields, "example": [{"id": kind.replace("-", "_") + "_1", "op": kind, **examples[kind]}]}
        if kind == "read":
            fields["hunk"]["schema"] = {"type": "object", "additionalProperties": False,
                "required": ["line_start", "line_end"],
                "properties": {name: {"type": "integer", "minimum": 1} for name in ("line_start", "line_end")}}
            fields["hunk"]["note"] = "Pilot seed interval before context padding; cannot accompany explicit read bounds."
        if kind == "author":
            contract.update(update_fields=sorted(author.UPDATE_FIELDS),
                            update_schema=author_update_schema(),
                            checkpoint_fields=["completed_operation_ids", "unread_evidence", "open_questions", "next_action", "paging"],
                            paging_requires="expected_checkpoint_revision from status, or 0 before first checkpoint")
        if kind == "dependency-web-search":
            fields["items"]["note"] = ("Omit to run all automatically identified lookups. For a file candidate "
                "provide candidate_id, package, before_version and/or after_version. For new usage provide change_id, "
                "line, ecosystem, package, version and a captured declaration path. No free-form queries or URLs.")
        if kind == "view":
            contract["note"] = "Use native view --requests-file for paging; this schema preserves the historical step operation."
        contracts[kind] = contract
    return {"schema": "MergeReviewOperationSchema/v1", "operations": contracts,
            "request_shape": "nonempty array, including a single operation",
            "serialization": {"powershell": "ConvertTo-Json -InputObject @($operations) -Depth 100",
                              "python": "json.dumps(operations, ensure_ascii=False); operations must be a list"},
            "validation": "Shape metadata is not fixed-anchor, source, line-range or semantic validation."}
