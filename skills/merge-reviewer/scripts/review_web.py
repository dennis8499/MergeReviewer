"""Session-owned dependency lookup ledger. The author can cite it but cannot submit events."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import re
from xml.etree import ElementTree as ET

import contract_boundary
import dependency_public as public
import dependency_web_cli as cli
import review_coordinator as coordination
import review_policy
import review_runtime


def inputs(context, manifest, api, cache=None):
    from review_workspace import FixedSourceCache, repository
    return public.PublicInputs(repository(manifest, manifest["selected_repo"]),
                               cache if cache is not None else FixedSourceCache(context, api))


def capture(context, manifest, api, cache=None):
    if manifest.get("dependency_no_fetch") is not False or not manifest["dependency_candidates"]:
        return []
    return inputs(context, manifest, api, cache).plan(manifest["dependency_candidates"])


def _binding(owner, manifest):
    from review_workspace import repository
    repo = repository(manifest, manifest["selected_repo"])
    return coordination.digest({"request": owner.get("request_id"), "session": owner["token"],
                                "inputs": owner["review_inputs_sha256"],
                                "refs": {k: v["ref"] for k, v in repo["sources"].items()}})


def _load(context, manifest):
    owner = coordination.read_json(review_policy._owner_path(context))
    binding = _binding(owner, manifest)
    artifact = owner.get("web_search_artifact")
    if not artifact:
        return {"schema": cli.SCHEMA, "binding": binding, "extra": [], "records": {}}
    ledger = review_runtime.load_view(context, artifact)
    if ledger.get("binding") != binding or ledger.get("schema") != cli.SCHEMA:
        raise ValueError("Dependency web search belongs to a different request or snapshot")
    for key, record in ledger["records"].items():
        if record["id"] != evidence_id(binding, key, record["attempts"]):
            raise ValueError("Invalid dependency web evidence hash")
    return ledger


def evidence_id(binding, key, attempts):
    return "W-" + coordination.digest([binding, key, attempts])


def _save(context, ledger):
    # The owner marker is outside the editable draft and carries the frozen input identity.
    path = review_policy._owner_path(context)
    owner = coordination.read_json(path)
    coordination.atomic(path, {**owner, "web_search_artifact": review_runtime.store_view(context, ledger)})


def _declaration(data, eco, name, version, side, path):
    import dependency_locks
    from review_dependencies import dependency_format
    if (not isinstance(path, str) or not public.valid_version(eco, version)
            or not isinstance(name, str) or len(name) > 200 or not public.NAME.fullmatch(name)):
        raise ValueError("Expected a fixed dependency declaration and exact package version")
    filename = PurePosixPath(path).name
    kind = dependency_format(path)
    family = dependency_locks.FORMATS.get(filename) or (kind or "").removeprefix("manual-").split("-")[0]
    if eco != family:
        raise ValueError("Dependency ecosystem must match the fixed declaration")
    text = data.text(side, path)
    package = public.normalized(eco, name)
    def value(basis):
        return {"version": version, "basis": basis}
    if filename in dependency_locks.FORMATS:
        packages, _ = dependency_locks._parse(filename, text.encode("utf8"))
        if packages.get(package) == version:
            return value("unresolved" if eco == "go" else "locked")
        raise ValueError("Version is not locked for this package")
    if eco == "npm" and filename.endswith(".json"):
        body = json.loads(text)
        if filename == "package.json":
            if any(body.get(field, {}).get(package) == version for field in (
                    "dependencies", "devDependencies", "optionalDependencies", "peerDependencies")):
                return value("pinned")
        elif any((k == "node_modules/" + package or k.endswith("/node_modules/" + package))
                 and not r.get("link") and r.get("version") == version
                 for k, r in body.get("packages", {}).items()):
            return value("locked")
        raise ValueError("Version must match the npm dependency")
    if eco == "nuget" and not filename.endswith(".json"):
        try:
            for node in ET.fromstring(text).iter():
                if node.tag.split("}")[-1] not in ("PackageReference", "PackageVersion", "package"):
                    continue
                attrs = {k.lower(): v for k, v in node.attrib.items()}
                if (attrs.get("include") or attrs.get("update") or attrs.get("id", "")).lower() != package:
                    continue
                declared = attrs.get("version") or node.findtext("Version")
                if declared == f"[{version}]" or (filename == "packages.config" and declared == version):
                    return value("pinned")
                if declared == version:
                    return value("unresolved")
        except ET.ParseError as error:
            raise ValueError("Unable to parse NuGet declaration") from error
        raise ValueError("Package version is missing from NuGet declaration")
    if eco == "python" and kind == "python":
        for match in re.finditer(r"(?m)^[ \t]*([\w.-]+)(?:\[[\w,.-]+\])?[ \t]*==[ \t]*([^\s;#]+)", text):
            if public.normalized(eco, match[1]) == package and match[2] == version:
                return value("pinned")
        raise ValueError("Package must match an exact fixed Python requirement")
    token = re.compile(r"(?<![\w./-])" + re.escape(name) + r"(?![\w.-])", re.I)
    if not any(token.search(s) and cli.has_version(s, version) and not s.lstrip().startswith(("#", "//", "<!--"))
               for s in text.splitlines()):
        raise ValueError("Package and version must occur in the fixed declaration")
    return value("unresolved")


def _extra(data, manifest, item):
    from review_dependencies import fixed_sides
    if not isinstance(item, dict) or not isinstance(item.get("package"), str):
        raise ValueError("Expected a dependency description")
    name = item["package"]
    path = item.get("path")
    if "candidate_id" in item:
        if set(item) - {"candidate_id", "package", "before_version", "after_version", "path"}:
            raise ValueError("Unknown file dependency field")
        candidate = next((c for c in manifest["dependency_candidates"] if c["id"] == item["candidate_id"]), None)
        if not candidate or candidate["kind"] != "file":
            raise ValueError("Expected a fixed file candidate")
        path = path or candidate["paths"][0]
        if path not in candidate["paths"]:
            raise ValueError("Unrelated dependency declaration")
        rows = []
        for i, side in enumerate(("before", "after")):
            version = item.get(side + "_version")
            if version is not None:
                fixed = _declaration(data, candidate["ecosystem"], name, version, candidate["sources"][i], path)
                rows.append(data.target(candidate, i, fixed, name, path))
        if not rows:
            raise ValueError("A file lookup needs at least one version")
        return rows, None
    if set(item) != {"change_id", "line", "ecosystem", "package", "version", "path"}:
        raise ValueError("New usage requires change_id, line, ecosystem, package, version and path")
    from review_finding import overlaps
    root = next((c["root"] for c in contract_boundary.changes(manifest) if c["id"] == item["change_id"]), None)
    line = item["line"]
    eco, version = item["ecosystem"], item["version"]
    sides = list(fixed_sides(data.repo))
    final = sides[1]
    if not root or type(line) is not int or line < 1 or eco not in public.ECOSYSTEMS:
        raise ValueError("Expected a captured usage change, ecosystem and line")
    usage = {**root, "source": final, "line_start": line, "line_end": line}
    if (path == root["path"] or line > len(data.text(final, root["path"]).splitlines())
            or not overlaps(usage, data.repo, {(root["repo"], final, root["path"])}, data.cache, False)):
        raise ValueError("New usage must cite a changed line outside the declaration")
    value = _declaration(data, eco, name, version, final, path)
    candidate = {"id": "U-" + coordination.digest(item)[:16], "kind": "package", "ecosystem": eco,
                 "package": name, "before": None, "after": value, "sources": sides, "target": path, "group": "API",
                 "related_changes": [root], "paths": [path], "usage": usage}
    return [data.target(candidate, 1, value)], candidate


def _scope(manifest, ledger):
    tasks = list(manifest.get("web_search_plan", []))
    candidates = list(manifest["dependency_candidates"])
    for extra in ledger["extra"]:
        tasks.extend(extra["targets"])
        if extra.get("candidate"):
            candidates.append(extra["candidate"])
    return tasks, candidates


def execute(context, manifest, items, api):
    if not review_policy.requires_web_evidence(manifest):
        raise ValueError("Dependency lookup requires a v6 capture")
    review_policy.verify(context, manifest)
    if manifest.get("dependency_no_fetch") is not False:
        raise ValueError("Web Search is disabled for this request")
    if not isinstance(items, list):
        raise ValueError("Dependency lookup items must be an array")
    ledger = _load(context, manifest)
    data = inputs(context, manifest, api)
    for item in items:
        tasks, candidate = _extra(data, manifest, item)
        extra = {"input": item, "targets": tasks, "candidate": candidate}
        if extra not in ledger["extra"]:
            ledger["extra"].append(extra)
    tasks, _ = _scope(manifest, ledger)
    targets = {public.identity(t): t for t in tasks if t["state"] == "public"}
    records = ledger["records"]
    # Each successful version is reusable only in this request. Persist per batch before moving on.
    for attempt in range(2):
        missing = [key for key in targets if key not in records or (
            len(records[key]["attempts"]) < 2 and records[key]["attempts"][-1]["reason"])]
        for start in range(0, len(missing), cli.BATCH):
            active = coordination.ACTIVE.get()
            if active:
                active.check()
            keys = missing[start:start + cli.BATCH]
            results = cli.attempt([targets[key] for key in keys])
            for key, result in zip(keys, results, strict=True):
                history = records.get(key, {}).get("attempts", []) + [result]
                records[key] = {"id": evidence_id(ledger["binding"], key, history), "attempts": history}
            _save(context, ledger)
    if items:
        _save(context, ledger)
    return {"web_search_evidence": describe(tasks, records),
            "usage_candidates": [x["candidate"] for x in ledger["extra"] if x["candidate"]]}


def describe(tasks, records):
    result = []
    for t in tasks:
        r = records.get(public.identity(t)) if t["state"] == "public" else None
        last = r["attempts"][-1] if r else {}
        result.append({**t, "web_evidence_id": r["id"] if r else None,
                       "verified": bool(r and not last["reason"]),
                       "reason": last.get("reason", "not-run" if t["state"] == "public" else t["state"]),
                       "attempts": r["attempts"] if r else []})
    return result


def prepare(context, manifest, draft, *, cache=None):
    """Project the owned evidence into a validation-only view, never the frozen candidate list."""
    if not review_policy.requires_web_evidence(manifest) or context is None:
        return manifest, draft
    if manifest.get("dependency_no_fetch") is not False:
        return {**manifest, "web_search_evidence": []}, draft
    ledger = _load(context, manifest)
    if cache is not None:
        import git_review_context as api
        if capture(context, manifest, api, cache) != manifest.get("web_search_plan", []):
            raise ValueError("Dependency Web Search plan differs from fixed Git evidence")
        data = inputs(context, manifest, api, cache)
        for x in ledger["extra"]:
            if _extra(data, manifest, x["input"]) != (x["targets"], x["candidate"]):
                raise ValueError("Supplementary Web Search input differs from fixed Git evidence")
    tasks, candidates = _scope(manifest, ledger)
    web = describe(tasks, ledger["records"])
    view = {**manifest, "dependency_candidates": candidates, "web_search_evidence": web}
    if not isinstance(draft, dict) or not isinstance(draft.get("dependency_reviews", []), list):
        return view, draft
    reviews = list(draft.get("dependency_reviews", []))
    pending = draft.get("pending_confirmations", [])
    if not isinstance(pending, list):
        return view, draft
    pending = list(pending)
    seen = {r.get("candidate_id") for r in reviews if isinstance(r, dict) and isinstance(r.get("candidate_id"), str)}
    for candidate in candidates:
        cid = candidate["id"]
        if cid in seen:
            continue
        rows = [r for r in web if r["candidate_id"] == cid and r["state"] == "public" and r["attempts"]]
        if not rows or all(r["verified"] and r["basis"] == "effective" for r in rows):
            continue
        errors = sorted({r["reason"] for r in rows if not r["verified"]})
        reason = ("Web Search 未取得完整的搜尋及官方原文證據（" + "、".join(errors) + "）"
                  if errors else "缺少生效版本依據")
        reviews.append({"candidate_id": cid, "status": "pending", "reason": reason})
        pending.append({"id": f"Q-{len(pending)+1:03}", "title": "確認套件相容性 " + cid,
                        "reason": reason, "owner": "開發", "missing_evidence": reason,
                        "verification": "核對 CI 實際還原版本、上游原文和呼叫條件後重新審查。",
                        "related_changes": candidate["related_changes"], "dependency_candidate_id": cid})
    return view, {**draft, "dependency_reviews": reviews, "pending_confirmations": pending}


def validation_errors(row, candidate, manifest, place):
    """Apply the same gate in author, check, native finish and manual publication."""
    from review_validation import dependency_details
    if not review_policy.requires_web_evidence(manifest):
        return
    tasks = [t for t in manifest.get("web_search_evidence", []) if t["candidate_id"] == candidate["id"]]
    online = manifest.get("dependency_no_fetch") is False
    if row["status"] == "unchanged" and tasks:
        yield place + ".status", "registered package changes cannot be marked unchanged"
    packages = set()
    for suffix, detail in dependency_details(row):
        assessment = detail.get("assessment")
        if not isinstance(assessment, dict):
            continue
        field = place + suffix + ".assessment.web_evidence_ids"
        ids = assessment.get("web_evidence_ids", [])
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            yield field, "web evidence IDs must be strings"
            continue
        if not online:
            if ids:
                yield field, "offline reviews cannot cite Web Search"
            continue
        if row["status"] != "reviewed":
            if ids:
                yield field, "pending items retain provisional sources in the helper ledger"
            continue
        name = candidate.get("package") or detail.get("package")
        if not isinstance(name, str):
            continue
        package = public.normalized(candidate["ecosystem"], name)
        packages.add(package)
        required = [t for t in tasks if t["package"] == package]
        if assessment.get("origin") != "public":
            if ids or any(t["state"] == "public" for t in required):
                yield field, "verified public inputs cannot use local validation"
            continue
        if assessment.get("web_search_unavailable_reason"):
            yield field, "online public Web Search failures must remain pending"
        if not required or not all(t["verified"] and t["basis"] == "effective" for t in required):
            yield field, "public dependency needs verified Web Search and effective versions or pending"
            continue
        if candidate["kind"] == "file":
            supplied = {(src, detail.get(s + "_version")) for s, src in zip(("before", "after"), candidate["sources"])
                        if detail.get(s + "_version") is not None}
            if supplied != {(t["source"], t["version"]) for t in required}:
                yield field, "file dependency Web Search must cover each exact version"
        if set(ids) != {t["web_evidence_id"] for t in required} or len(set(ids)) != len(ids):
            yield field, "Web Search IDs must match this request, package and versions"
        sources = assessment.get("sources", [])
        if not isinstance(sources, list):
            continue
        cited = {cli.canonical_url(s.get("url")) for s in sources if isinstance(s, dict)}
        original = [{p["url"] for p in t["attempts"][-1]["pages"]} for t in required]
        if not cited.issubset(set.union(*original)) or any(not cited.intersection(pages) for pages in original):
            yield field, "each version requires an opened official source and all citations must match"
        if candidate.get("usage") and not any(
                all(e.get(k) == v for k, v in candidate["usage"].items())
                for e in (assessment.get("usage_evidence") or []) if isinstance(e, dict)):
            yield field, "new API usage must cite the registered changed line"
    if row["status"] == "reviewed" and any(t["package"] not in packages for t in tasks):
        yield place, "all registered file packages need separate assessments"


def summary(rows):
    unique = {public.identity(t): t for t in rows if t["state"] == "public"}
    verified = sum(r["verified"] for r in unique.values())
    return {"required": len(unique), "verified": verified, "pending": len(unique) - verified}
