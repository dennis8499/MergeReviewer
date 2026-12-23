"""Shared v5 semantic checks and validated publication summaries."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
import hashlib
import os

import contract_boundary
import review_coordinator as coordination
import review_policy
from review_validation import reproduction_errors, text_present

EMPTY_BLOBS = {hashlib.new(algorithm, b"blob 0\0").hexdigest() for algorithm in ("sha1", "sha256")}


def _key(row):
    return tuple(row.get(field) for field in ("repo", "source", "path"))


def _identity(path):
    return coordination.digest(os.path.normcase(os.path.normpath(path)))


def _valid_text(value):
    return text_present(value) and value.strip() != "未提供"


def _findings(repo, draft, anchors):
    """Use only an independently verified changed seed path at publication."""
    rows = []
    for finding, path in zip(draft["findings"], anchors):
        symbol, cause = (finding.get(field) for field in ("symbol", "root_cause"))
        key = None
        if path and _valid_text(symbol) and _valid_text(cause):
            key = coordination.digest([_identity(repo["path"]), path, symbol.strip(), cause.strip()])
        rows.append({"id": finding["id"], "key": key, "path": path, "title": finding["title"],
                     "priority": finding["priority"], "symbol": symbol, "root_cause": cause})
    return rows


def _compare(previous, current, rechecks, error):
    if not previous:
        return None
    prior = previous.get("findings", [])
    left, right = (Counter(r["key"] for r in rows) for rows in (prior, current))
    matched = {r["key"]: r for r in current if r["key"] and left[r["key"]] == right[r["key"]] == 1}
    result = []
    for row in prior:
        key = row["key"]
        state = "uncertain"
        if key in matched:
            if key in rechecks:
                error(rechecks[key][0], "a current finding cannot be confirmed fixed")
            state = "still_present"
        elif key in rechecks:
            if right[key] or any(item["path"] == row["path"] and not item["key"] for item in current):
                error(rechecks[key][0], "a current or ambiguous finding cannot be confirmed fixed")
            else:
                state = "confirmed_fixed"
        result.append({"previous_id": row["id"], "current_id": matched.get(key, {}).get("id"),
                       "state": state, "title": row["title"], "key": key})
    for row in current:
        key = row["key"]
        if key in matched:
            continue
        new = (previous.get("available") and previous.get("complete") and key and right[key] == 1
               and not left[key] and not any(not item["key"] for item in prior))
        result.append({"previous_id": None, "current_id": row["id"], "state": "added" if new else "uncertain",
                       "title": row["title"], "key": key})
    totals = Counter(item["state"] for item in result)
    return {"request_id": previous["request_id"], "available": previous["available"],
            "counts": {k: totals[k] for k in ("added", "still_present", "confirmed_fixed", "uncertain")},
            "items": result}


def _effects(draft, seed, error, gaps):
    # A hop crosses a repository boundary. Traversal within a Repo costs zero.
    nodes = {row["id"]: row for row in draft["impact_coverage"]}
    edges = defaultdict(set)
    roots = {i for r in draft["coverage"] for i in r.get("impact_ids", []) if i in nodes and nodes[i]["repo"] == seed}
    locations = Counter(_key(node) for node in nodes.values())
    cited = defaultdict(list)
    for finding in draft["findings"]:
        for item in finding["evidence"]:
            cited[_key(item)].append((item.get("line_start"), item.get("line_end")))
    for i, node in nodes.items():
        for j in node["related_to"]:
            edges[i].add(j)
            edges[j].add(i)
    distance, queue = {i: 0 for i in roots}, deque(roots)
    while queue:
        i = queue.popleft()
        for j in edges[i]:
            if j not in nodes:
                continue
            hop = int(nodes[i]["repo"] != nodes[j]["repo"])
            if distance[i] + hop < distance.get(j, float("inf")):
                distance[j] = distance[i] + hop
                (queue.append if hop else queue.appendleft)(j)
    by_repo = defaultdict(list)
    for pos, node in enumerate(nodes.values()):
        effect = node.get("effect", "related")
        place = f"draft.impact_coverage[{pos}].effect"
        if effect not in ("related", "affected", "compatible", "unknown"):
            error(place, "invalid impact effect")
            continue
        if effect in ("affected", "compatible"):
            key = _key(node)
            own = [e for e in node["evidence"] if _key(e) == key]
            if node["status"] != "reviewed" or not own:
                error(place, "impact conclusion needs reviewed evidence on its own fixed path")
            ranges = [(e["line_start"], e["line_end"]) for e in own if e.get("line_start") is not None]
            if not ranges and locations[key] > 1:
                error(place, "consumers sharing a path need distinct line evidence")
            # A path-only finding is possible only for a verified empty file.
            overlap = any(first is not None and first <= end and start <= last
                          for start, end in ranges for first, last in cited[key])
            if not ranges and locations[key] == 1:
                overlap = (None, None) in cited[key]
            if effect == "affected" and not overlap:
                error(place, "affected impact needs a finding citing this consumer")
            if effect == "compatible" and node["repo"] != seed and (overlap or (cited[key] and not ranges)):
                error(place, "compatible impact conflicts with finding evidence on this consumer")
        if node.get("effect") == "unknown":
            gaps.append(f"{node['id']} 跨 Repo 影響尚待確認。")
        by_repo[node["repo"]].append((distance.get(node["id"]), effect if node["status"] == "reviewed" else "unknown"))
    result = []
    for row in draft["repository_coverage"]:
        rid = row["repo"]
        if rid == seed or row["status"] == "not-related":
            continue
        values = by_repo[rid]
        hops = min((hop for hop, _ in values if hop is not None), default=None)
        effects = {effect for _, effect in values}
        if row["status"] == "unresolved" or not effects:
            effects.add("unknown")
        effect = next(k for k in ("affected", "unknown", "related", "compatible") if k in effects)
        result.append({"repo": rid, "relation": "direct" if hops == 1 else "indirect" if hops else "unknown",
                       "effect": effect, "unresolved": "unknown" in effects})
    return result


def assess(draft, manifest, evidence, involved, error, *, anchors=None):
    """Run shape and fixed-location checks in both paths. Only finish supplies anchors."""
    if not review_policy.requires_coverage(manifest):
        return {}, []
    seed = manifest["selected_repo"]
    repo = next(r for r in manifest["repositories"] if r["id"] == seed)
    preview = repo.get("native", {}).get("merge_preview") or {}
    final = "merge-preview" if preview.get("status") == "clean" and "merge-preview" in repo["sources"] else "head"
    previous = manifest.get("comparison_base")
    prior = (previous or {}).get("findings", [])
    identities = Counter(item["key"] for item in prior)
    changes = {row["id"]: _key(row["root"]) for row in contract_boundary.changes(manifest)}
    covered = {_key(row): row for row in draft["coverage"]}
    pairs = {(c["source"], c["path"]): c for c in repo["changed_files"]}
    old_paths = defaultdict(list)
    for change in repo["changed_files"]:
        if change.get("old_path"):
            old_paths[change["source"], change["old_path"]].append(change)
    gaps, checked, rechecks = [], set(), {}

    def records(field):
        items = draft.get(field, [])
        if not isinstance(items, list):
            error("draft." + field, "must be an array")
            return
        for pos, row in enumerate(items):
            place = f"draft.{field}[{pos}]"
            if not isinstance(row, dict):
                error(place, "must be an object")
                continue
            entries = row.get("evidence")
            if not isinstance(entries, list) or not entries or any(
                    not isinstance(e, dict) or type(e.get("line_start")) is not int or type(e.get("line_end")) is not int
                    for e in entries):
                error(place + ".evidence", "fixed line evidence is required")
                continue
            keys = set(evidence(entries, place + ".evidence"))
            if any(k[0] not in involved for k in keys):
                error(place, "evidence cannot expand excluded Repos")
            yield place, row, keys

    for place, row, keys in records("behavior_checks"):
        change = row.get("change_id")
        if not isinstance(change, str) or change not in changes:
            error(place + ".change_id", "unknown change_id")
            continue
        root = changes[change]
        if covered.get(root, {}).get("status") != "reviewed":
            error(place, "behavior check needs reviewed change")
        for field in ("input", "before", "after", "verdict", "counterevidence"):
            if not _valid_text(row.get(field)):
                error(place + "." + field, "behavior check requires nonempty text")
        if row.get("scenario_source") not in ("code-derived", "reproduced"):
            error(place + ".scenario_source", "invalid scenario source")
        for field, message in reproduction_errors(row, manifest):
            error(place + "." + field, message)
        _, source, path = root
        pair = pairs.get((source, path))
        if pair is None:
            prior_paths = old_paths[source, path]
            if len(prior_paths) != 1:
                error(place, "behavior check needs an unambiguous change path")
                continue
            pair = prior_paths[0]
        left = "head" if source == "merge-preview" else "merge-base"
        required = {(seed, name, file) for name, file, blob in (
            (left, pair.get("old_path") or path, pair.get("old_blob")),
            (source, pair["path"], pair.get("new_blob"))) if blob and blob.strip("0") and blob not in EMPTY_BLOBS}
        fixed = {(rid, repo["sources"][name]["ref"], p) for rid, name, p in keys if rid == seed}
        if not required or not all((rid, repo["sources"][name]["ref"], p) in fixed for rid, name, p in required):
            error(place + ".evidence", "behavior check needs both available sides of the fixed change")
        checked.add(root)
    for pos, row in enumerate(draft["coverage"]):
        if type(row.get("behavior_required", False)) is not bool:
            error(f"draft.coverage[{pos}].behavior_required", "must be boolean")
        if row.get("behavior_required") and _key(row) not in checked:
            gaps.append(f"{row['source']}/{row['path']} 尚缺業務行為前後對照。")
    for pos, row in enumerate(draft["findings"]):
        for field in ("symbol", "root_cause"):
            if field in row and not _valid_text(row[field]):
                error(f"draft.findings[{pos}].{field}", "must be nonempty text")
    for place, row, keys in records("comparison_reviews"):
        key = row.get("previous_key")
        if not isinstance(key, str) or not key or identities[key] != 1 or key in rechecks:
            error(place, "comparison requires a unique previous finding key")
            continue
        old = next(item for item in prior if item["key"] == key)
        if any(finding.get("symbol") == old.get("symbol") and finding.get("root_cause") == old.get("root_cause")
               and any(item["repo"] == seed and item["path"] == old["path"] for item in finding["evidence"])
               for finding in draft["findings"]):
            error(place, "a current finding cannot be confirmed fixed")
        if not _valid_text(row.get("verification")) or (seed, final, old["path"]) not in keys:
            error(place, "recheck needs verification and current final evidence at the prior path")
        rechecks[key] = (place, row)
    effects = _effects(draft, seed, error, gaps)
    if anchors is None:
        return {}, gaps
    names = {r["id"]: r["name"] for r in manifest["repositories"]}
    for item in effects:
        item["name"] = names[item["repo"]]
    findings = _findings(repo, draft, anchors)
    index = {"repo": _identity(repo["path"]), "versions": {k: repo["sources"][k]["ref"]
             for k in ("base", "head", final)}, "findings": findings}
    return {"comparison_index": index, "comparison_summary": _compare(previous, findings, rechecks, error),
            "affected_repositories": effects}, gaps


def summary(result):
    dependencies = result.get("dependency_reviews", [])
    web = {}
    if result.get("web_search_evidence") is not None:
        import review_web
        web["web_search"] = {**review_web.summary(result["web_search_evidence"]),
                             "offline": result.get("web_search_offline", False)}
    return {"priority_counts": result["priority_counts"],
            "coverage_summary": {**result["observation"], "total": len(result["coverage"]),
                "reviewed": sum(r["status"] == "reviewed" for r in result["coverage"]),
                "behavior_checks": len(result.get("behavior_checks", [])),
                "gaps": len(result["limitations"])},
            "dependency_summary": {"total": result["dependency_count"], **web,
                "reviewed": sum(r["status"] == "reviewed" for r in dependencies),
                "unchanged": sum(r["status"] == "unchanged" for r in dependencies),
                "pending": len(result["remaining_dependencies"] or []) + sum(r["status"] == "pending" for r in dependencies)},
            **{key: result[key] for key in ("affected_repositories", "comparison_summary", "comparison_index")}}


def compact(outcome):
    result = {key: outcome[key] for key in ("priority_counts", "coverage_summary", "dependency_summary") if key in outcome}
    if "affected_repositories" in outcome:
        rows = outcome["affected_repositories"]
        result["affected_repositories"] = {"total": len(rows),
            "items": [{**row, "name": row.get("name", "")[:160]} for row in rows[:3]]}
    if outcome.get("comparison_summary"):
        result["comparison_summary"] = {k: v for k, v in outcome["comparison_summary"].items() if k != "items"}
    return result


def previous(request_id, seed, outcome):
    index = outcome.get("comparison_index")
    base = {"request_id": request_id, "available": False, "complete": outcome.get("review_complete") is True,
            "findings": []}
    if index is None:
        return base
    if (index.get("repo") != _identity(str(seed.resolve())) or not isinstance(index.get("versions"), dict)
            or not isinstance(index.get("findings"), list)
            or not all(isinstance(row, dict) and isinstance(row.get("id"), str)
                       and isinstance(row.get("title"), str) and isinstance(row.get("path"), str)
                       and "key" in row and (row["key"] is None or isinstance(row["key"], str))
                       for row in index["findings"])):
        raise ValueError("Comparison index is invalid or belongs to a different Repo.")
    return {**base, "available": True, "versions": index["versions"], "findings": index["findings"],
            "sha256": outcome["comparison_sha256"]}


def render(result, manifest, mark, cell):
    counts = result["observation"]
    lines = ["", "### 差異行讀取紀錄", "",
             f"已提供或引用 {counts['observed_intervals']}／{counts['required_intervals']} 個必要行段，"
             f"無法可靠比對的異動 {counts['unreadable_changes']} 項。逐檔審查判定另列。"]
    checks = result.get("behavior_checks", [])
    if checks:
        lines += ["", "### 業務行為對照", ""]
    for row in checks:
        mode = "已實際重現" if row["scenario_source"] == "reproduced" else "依程式推導，未實際重現"
        lines.extend([f"- {mark(row['change_id'])}（{mode}）｜輸入 {cell(row['input'])}",
                      f"  - 原本 {cell(row['before'])} → 變更後 {cell(row['after'])}",
                      f"  - 判斷 {cell(row['verdict'])}。反證檢查 {cell(row['counterevidence'])}。"])
        if row.get("reproduction"):
            lines.append("  - 重現紀錄 " + "／".join(cell(row["reproduction"][k]) for k in ("steps", "environment", "observed")))
        lines.append("  - " + "、".join(mark(f"{e['repo']}/{e['source']}/{e['path']}:{e['line_start']}–{e['line_end']}")
                                      for e in row["evidence"]))
    if result["affected_repositories"]:
        lines += ["", "### 跨 Repo 影響", ""]
        names = {r["id"]: r["name"] for r in manifest["repositories"]}
        effects = {"related": "相關", "compatible": "相容", "unknown": "待確認", "affected": "受影響"}
        relations = {"direct": "直接", "indirect": "間接", "unknown": "關聯待查"}
        for row in result["affected_repositories"]:
            suffix = "（另有待確認項目）" if row["unresolved"] and row["effect"] != "unknown" else ""
            lines.append(f"- {mark(names[row['repo']])}｜{relations[row['relation']]}｜{effects[row['effect']]}{suffix}")
    comparison = result["comparison_summary"]
    if comparison:
        states = {"added": "新增", "still_present": "仍存在", "confirmed_fixed": "已複查修正", "uncertain": "待確認"}
        lines.extend(["", "### 前次審查比較", "", f"- 前次請求 {mark(comparison['request_id'])}"])
        if not comparison["available"]:
            lines.append("- 舊報告缺少可驗證的問題索引，無法判定增減。")
        else:
            lines.append("- " + "／".join(f"{states[k]} {n}" for k, n in comparison["counts"].items()))
        rechecks = {row["previous_key"]: row for row in result.get("comparison_reviews", [])}
        for item in comparison["items"]:
            lines.append(f"- {states[item['state']]}｜{item['previous_id'] or '—'} → {item['current_id'] or '—'}｜{cell(item['title'])}")
            if item["state"] == "confirmed_fixed":
                row = rechecks[item["key"]]
                lines.append("  - " + cell(row["verification"]) + " " + "、".join(
                    mark(f"{e['path']}@{e['ref'][:8]}:{e['line_start']}–{e['line_end']}") for e in row["evidence"]))
    return lines
