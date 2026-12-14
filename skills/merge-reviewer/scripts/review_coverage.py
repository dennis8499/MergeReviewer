"""Frozen, physical-line obligations for review-agent/v5.

This tracks the text made available to the reviewer. It does not infer the
meaning of a change, execute code, or treat a patch header as a source read.
"""
from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher
import hashlib
import re

import review_content
import review_policy
import review_runtime

INDEX = re.compile(rb"index ([a-f0-9]{40,64})\.\.([a-f0-9]{40,64})(?: [0-7]+)?")
HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _patch_blocks(stream):
    """Index actual additions and pure deletions once, including empty context lines."""
    result = {}
    pair = None
    pos = None
    changed = [0, 0]

    def flush():
        if pos is not None and any(changed):
            result[pair].append((pos[0] - changed[0], changed[0], pos[1] - changed[1], changed[1]))
        changed[:] = [0, 0]

    for line in stream:
        if line.startswith(b"diff --git "):
            flush()
            pos = pair = None
        elif match := INDEX.fullmatch(line.rstrip(b"\n")):
            pair = tuple(x.decode("ascii") for x in match.groups())
            result[pair] = []
        elif pair and (match := HUNK.match(line)):
            flush()
            pos = [int(match[1]), int(match[3])]
        elif pos is not None and not line.startswith(b"\\"):
            if line[:1] in (b"+", b"-"):
                side = int(line[:1] == b"+")
                changed[side] += 1
                pos[side] += 1
            else:
                flush()
                pos[0] += 1
                pos[1] += 1
    flush()
    return result


def _sides(change):
    right = change["source"]
    left = "head" if right == "merge-preview" else "merge-base"
    return ((left, change.get("old_path") or change["path"], change.get("old_blob")),
            (right, change["path"], change.get("new_blob")))


def _bodies(change):
    if "160000" in (change.get("old_mode"), change.get("new_mode")):
        return ()
    existing = tuple(side for side in _sides(change) if side[2] and side[2].strip("0"))
    return () if any(review_content.binary_path(path) for _, path, _ in existing) else existing


def _obligation(repo, change, cache, blocks):
    sides = _sides(change)
    rule = {"source": change["source"], "path": change["path"], "ranges": []}
    if "160000" in (change.get("old_mode"), change.get("new_mode")):
        return dict(rule, gap="子模組僅能查核版本指標。")
    if not _bodies(change):
        return dict(rule, gap="僅有二進位檔案資訊。")
    texts, aligned, wide = [], True, False
    for name, path, oid in sides:
        if not oid or not oid.strip("0"):
            texts.append([])
            continue
        raw = cache.read(repo, name, path)
        lines, encoding, lossy = review_content.decode_source(raw, path, keepends=True)
        if lines is None or lossy:
            why = "無法無失真解碼" if lossy else "僅有二進位檔案資訊"
            return dict(rule, gap=f"{name}/{path} {why}。")
        texts.append(lines)
        wide |= encoding == "utf-16"
        aligned &= review_content.git_aligned(raw, encoding, lines)
    if change.get("binary") and not wide:
        return dict(rule, gap="Git 標記為二進位差異，無法確認文字比較。")
    if sides[0][2] == sides[1][2]:
        return rule  # Pure mode, rename or copy.
    if review_content.encoding_only(sides[0][2], sides[1][2], texts):
        # Both versions must be observed. The first physical line represents
        # the file's encoding, even when Git cannot emit a textual hunk.
        if not texts[0]:
            return dict(rule, gap="檔案編碼改變，缺少可比對的文字行。")
        return dict(rule, encoding_change=True, ranges=[[*side, 1, 1] for side in sides])
    spans = blocks.get((sides[0][2], sides[1][2]))
    if (not aligned or not spans or sum(h[1] for h in spans) != change.get("deletions")
            or sum(h[3] for h in spans) != change.get("additions")):
        # Git counts LF, while source reads also count CR and UTF-16 records.
        # Bound the fallback on pathological repetitive data.
        if len(texts[0]) * len(texts[1]) > 4_000_000:
            spans = [(1, len(texts[0]), 1, 0), (1, 0, 1, len(texts[1]))]
        else:
            spans = [(i + 1, j - i, k + 1, n - k)
                     for tag, i, j, k, n in SequenceMatcher(None, *texts, autojunk=False).get_opcodes()
                     if tag != "equal"]
    for old, removed, new, added in spans:
        # The replacement is observed on its destination. A pure deletion
        # has no surviving line and must instead be observed on the left.
        side, start, count = (1, new, added) if added else (0, old, removed)
        if count:
            name, path, oid = sides[side]
            rule["ranges"].append([name, path, oid, start, start + count - 1])
    return rule


def _batches(changes, sizes):
    """Keep the two comparison sides together. Read outliers individually."""
    limit = 8 * 1024 * 1024
    batch, pending, size = [], [], 0
    for row in changes:
        bodies = _bodies(row)
        cost = sum(sizes.get(oid, limit + 1) for _, _, oid in bodies)
        if batch and (size + cost > limit or len(batch) >= 64):
            yield batch, pending
            batch, pending, size = [], [], 0
        if cost > limit:
            yield [row], []
            continue
        batch.append(row)
        pending.extend(bodies)
        size += cost
    if batch:
        yield batch, pending


def capture(context, manifest, api, *, blob_sizes=None):
    from review_workspace import FixedSourceCache, repository, safe_path
    if not manifest["required_coverage"]:
        return []
    repo = repository(manifest, manifest["selected_repo"])
    blocks = {}
    for patch in ("diff.patch", "merge-preview.patch"):
        relative = f"repos/{repo['id']}/native/{patch}"
        if relative in repo["patches"]:
            with safe_path(context, relative).open("rb") as stream:
                blocks.update(_patch_blocks(stream))
    rules = []
    for batch, pending in _batches(repo["changed_files"], blob_sizes or {}):
        cache = FixedSourceCache(context, api)
        if pending:
            cache.prefetch(manifest, [{"repo": repo["id"], "source": name, "path": path}
                                      for name, path, _ in pending])
        rules.extend(_obligation(repo, row, cache, blocks) for row in batch)
    return rules


def read_range(result):
    if result.get("lossy") or result.get("binary") or not result.get("lines"):
        return None
    return [result["repo"], result["source"], result["path"], result["lines"][0]["line"],
            result["lines"][-1]["line"]]


def _missing(start, last, ranges):
    for first, end in ranges:
        if first > start:
            break
        start = max(start, end + 1)
        if start > last:
            return None
    return start


def gaps(draft, manifest, *, citations, context=None, cache=None, observation=None):
    """Check saved read ranges or explicit fixed citations without inventing approval."""
    if not review_policy.requires_coverage(manifest):
        return []
    from review_workspace import FixedSourceIndex, repository
    repo = repository(manifest, manifest["selected_repo"])
    idx = cache.index if cache is not None else FixedSourceIndex()
    rows = {(row.get("source"), row.get("path")): row for row in draft.get("coverage", [])
            if isinstance(row, dict) and isinstance(row.get("source"), str) and isinstance(row.get("path"), str)}
    ranges = defaultdict(list)
    def record(rid, name, path, first, last):
        if rid != repo["id"] or type(first) is not int or type(last) is not int or not isinstance(path, str):
            return
        if not isinstance(name, str) or name not in repo["sources"]:
            return
        entries = idx.entries(repo["sources"][name], path)
        if len(entries) == 1:
            entry = entries[0]
            ranges[path, entry["blob_sha"], entry.get("mode")].append((first, last))

    # Use the caller's evidence validator. Never walk arbitrary draft fields
    # looking for dictionaries that resemble a citation.
    for citation in citations:
        record(*citation)
    for checkpoint in manifest.get("operations", {}).values():
        saved = checkpoint.get("read_range")
        if checkpoint.get("op") != "read" or not saved or saved[0] != repo["id"]:
            continue
        if cache is not None:
            value = review_runtime.load_view(context, checkpoint["artifact"])
            if read_range(value) != saved or hashlib.sha256(cache.read(repo, saved[1], saved[2])).hexdigest() != value["sha256"]:
                raise ValueError("Saved source window differs from its fixed content")
        record(*saved)
    for intervals in ranges.values():
        intervals.sort()
    missing = []
    totals = {"required_intervals": 0, "observed_intervals": 0, "unreadable_changes": 0}
    for rule in manifest["coverage_requirements"]:
        key = rule["source"], rule["path"]
        reviewed = rows.get(key, {}).get("status") == "reviewed"
        if rule.get("gap"):
            totals["unreadable_changes"] += 1
            if reviewed:
                missing.append(f"{key[0]}/{key[1]}: {rule['gap']}")
            continue
        for name, path, oid, start, end in rule["ranges"]:
            totals["required_intervals"] += 1
            entry, = idx.entries(repo["sources"][name], path)
            if entry["blob_sha"] != oid:
                raise ValueError("Coverage object differs from the fixed source")
            first = _missing(start, end, ranges[path, oid, entry.get("mode")])
            if first is None:
                totals["observed_intervals"] += 1
            elif reviewed:
                missing.append(f"{name}/{path}:{first}–{end} 尚缺必要差異行的讀取紀錄或固定行段引用。")
    if observation is not None:
        observation.update(totals)
    return missing


def file_summaries(manifest):
    """Prioritize large or generated files without substituting metadata for reads."""
    from pathlib import PurePosixPath
    from review_workspace import repository
    repo = repository(manifest, manifest["selected_repo"])
    changes = {(row["source"], row["path"]): row for row in repo["changed_files"]}
    dependency_paths = {p for d in manifest.get("dependency_candidates", []) for p in d["paths"]}
    summaries = []
    for rule in manifest.get("coverage_requirements", []):
        path, source = rule["path"], rule["source"]
        change = changes[source, path]
        name = PurePosixPath(path).name.lower()
        extent = sum((change.get(k) or 0) for k in ("additions", "deletions"))
        if path in dependency_paths or name.endswith((".lock", "-lock.json", "-lock.yaml")):
            kind = "dependency"
        elif name.endswith((".g.cs", ".designer.cs", ".generated.ts", ".pb.go", ".min.js")):
            kind = "possibly-generated"
        elif extent >= 500 or len(rule["ranges"]) >= 20:
            kind = "large"
        else:
            continue
        summaries.append({"path": path, "source": source, "kind": kind,
                          "additions": change.get("additions"), "deletions": change.get("deletions"),
                          "required_intervals": len(rule["ranges"]), "gap": rule.get("gap")})
    return summaries
