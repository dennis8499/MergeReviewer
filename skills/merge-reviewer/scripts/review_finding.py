"""Finding anchors are distinct from coverage of the surviving source file."""
from __future__ import annotations

from difflib import SequenceMatcher
import re

import review_content

import review_policy
from review_validation import captured_blob, comparison_left_sources

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def anchor_keys(manifest, repo, key, matches, *, blob_at=captured_blob):
    """Cheap source/path eligibility only. Publication checks the actual diff."""
    result = set(matches)
    if not matches or not review_policy.requires_verified_evidence(manifest):
        return result
    _, source, path = key
    sources = repo["sources"]
    if source == "head":
        result.update((key[0], name, path) for name in comparison_left_sources(repo, key, blob_at=blob_at))
    if (repo.get("native", {}).get("merge_preview") or {}).get("status") == "clean" and "merge-preview" in sources:
        for name in ("base", "merge-preview"):
            if name in sources and blob_at(sources[name], path):
                result.add((key[0], name, path))
    return result


def _entry(cache, repo, name, path):
    entries = cache.index.entries(repo["sources"][name], path)
    if len(entries) > 1:
        raise ValueError("ambiguous frozen path")
    return entries[0] if entries and entries[0]["kind"] == "blob" else None


def _comparison(repo, cache):
    """Build one destination and one removal index per frozen comparison."""
    from review_workspace import evidence_repository, source_environment
    sources = repo["sources"]
    preview = repo["native"]["merge_preview"]
    if preview["status"] == "clean":
        before, after = "base", "merge-preview"
    else:
        before, after = "merge-base", "head"
    left, right = sources[before], sources[after]
    key = (repo["id"], left["ref"], right["ref"])
    if key not in cache.comparisons:
        raw = cache.api.run_git(evidence_repository(cache.context, repo),
            ["diff", *cache.api.DIFF_FLAGS, "--name-status", "--find-renames", "--find-copies",
             "-z", "--diff-algorithm=histogram", left["ref"], right["ref"], "--"],
            env=source_environment(cache.context, repo, right, cache.api))
        removed, added = {}, {}
        for row in cache.api.parse_name_status(raw):
            kind = row["status"][0]
            if kind not in ("C", "A"):
                removed[row["old_path"] or row["path"]] = row
            if kind != "D":
                added[row["path"]] = row
        cache.comparisons[key] = removed, added
    return (before, after, *cache.comparisons[key])


def capture_index(context, manifest, repo, api, sizes):
    """Index only the actual target comparison. This is a precheck, never a receipt."""
    from io import BytesIO
    from review_workspace import FixedSourceCache, evidence_repository, source_environment, SPAN_FLAGS
    from review_coverage import _patch_blocks, _batches
    cache = FixedSourceCache(context, api)
    left, right, removed, added = _comparison(repo, cache)
    sources = repo["sources"]
    raw = api.run_git(evidence_repository(context, repo),
                      ["diff", *api.DIFF_FLAGS, *SPAN_FLAGS, "--full-index", "--find-renames", "--find-copies",
                       sources[left]["ref"], sources[right]["ref"], "--"],
                      binary=True, env=source_environment(context, repo, sources[right], api))
    blocks = _patch_blocks(BytesIO(raw))
    del raw
    rows = []
    for row in [*added.values(), *(r for r in removed.values() if r["status"].startswith("D"))]:
        old_path, path = row["old_path"] or row["path"], row["path"]
        old = _entry(cache, repo, left, old_path)
        new = _entry(cache, repo, right, path)
        if not (old or new):
            continue
        rows.append(dict(row, source=right, old_blob=(old or {}).get("blob_sha"),
                         new_blob=(new or {}).get("blob_sha")))
    result = {}
    for batch, _ in _batches(rows, sizes or {}):
        cache = FixedSourceCache(context, api)
        pending = [(name, path) for row in batch for name, path, oid in (
            (left, row["old_path"] or row["path"], row["old_blob"]), (right, row["path"], row["new_blob"]))
            if oid and row["old_blob"] and row["new_blob"] and row["old_blob"] != row["new_blob"]
            and not review_content.binary_path(path)]
        cache.prefetch(manifest, [dict(repo=repo["id"], source=name, path=path) for name, path in pending])
        for row in batch:
            a, b = row["old_path"] or row["path"], row["path"]
            old, new = row["old_blob"], row["new_blob"]
            spans = None
            if old and new and old != new and (old, new) in blocks:
                # Coordinates in the Git patch are safe only on LF-aligned, lossless text.
                for name, path in ((left, a), (right, b)):
                    if review_content.binary_path(path):
                        break
                    data = cache.read(repo, name, path)
                    lines, enc, lossy = review_content.decode_source(data, path, keepends=True)
                    if lines is None or lossy or not review_content.git_aligned(data, enc, lines):
                        break
                else:
                    spans = blocks[old, new] or None
            for side, name, path, oid in ((0, left, a, old), (2, right, b, new)):
                if not oid or (side == 0 and row["status"].startswith("C")):
                    continue
                # New/deleted files and metadata-only changes accept a path anchor.
                ranges = [[h[side], h[side] + h[side + 1] - 1] for h in spans or () if h[side + 1]]
                if spans is None and old and new and old != new:
                    ranges = None  # Unaligned/encoding-only changes require the independent full check.
                elif not spans or (not ranges and not cache.read(repo, name, path)):
                    ranges = "file"
                entry = _entry(cache, repo, name, path)
                for label in (("base", "merge-base") if side == 0 else dict.fromkeys((name, "head"))):
                    if label in sources and entry == _entry(cache, repo, label, path):
                        result.setdefault(label, {})[path] = ranges
    return result


def anchor_error(manifest, finding, reviewed):
    index = manifest.get("finding_anchors")
    if index is None or not review_policy.requires_coverage(manifest):
        return
    suggestions = []
    for item in finding.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        repo, name, path = (item.get(k) for k in ("repo", "source", "path"))
        if not all(isinstance(x, str) for x in (repo, name, path)) or repo != manifest["selected_repo"]:
            continue
        ranges = index.get(name, {}).get(path, [])
        start, end = item.get("line_start"), item.get("line_end")
        if (repo, name, path) in reviewed and (ranges is None or ranges == "file" or (
                type(start) is int and type(end) is int and any(start <= b and end >= a for a, b in ranges))):
            return
        for label, paths in index.items():
            available = paths.get(path)
            if available:
                suggestions.append(f"{label}/{path} {available[:3]}")
    return "finding must cite a changed line or a verified metadata change in a reviewed seed: " + (
        ", ".join(dict.fromkeys(suggestions))[:850] or "check the frozen target comparison")


def git_spans(patch):
    return [tuple(int(value or 1) for value in hunk) for hunk in _HUNK.findall(patch)]


def change_spans(cache, repo, before, after, old_path, new_path, *, encoding_changes=False):
    """Return old/new start and count in read coordinates, or None if alignment is impossible."""
    left = repo["sources"][before]
    old, new = _entry(cache, repo, before, old_path), _entry(cache, repo, after, new_path)
    decoded, aligned = [], True
    for entry, name, path in ((old, before, old_path), (new, after, new_path)):
        if entry is None:
            decoded.append([])
            continue
        data = cache.read(repo, name, path)
        # Preserve a change to the record terminator without changing read coordinates.
        lines, encoding, lossy = review_content.decode_source(data, path, keepends=True)
        decoded.append(None if lossy else lines)
        if lines is not None and not review_content.git_aligned(data, encoding, lines):
            aligned = False
    if encoding_changes and old and new and review_content.encoding_only(old["blob_sha"], new["blob_sha"], decoded):
        return [(1, 1, 1, 1)] if decoded[0] else []
    if not aligned:
        if None in decoded:
            return None
        spans = [(i + 1, j - i, k + 1, n - k)
                 for tag, i, j, k, n in SequenceMatcher(None, *decoded, autojunk=False).get_opcodes()
                 if tag != "equal"]
    else:
        if old_path != new_path:
            if not old or not new:
                raise ValueError("missing paired rename/copy blob")
            patch = cache.blob_patch(repo, after, old["blob_sha"], new["blob_sha"])
        else:
            patch = cache.changed_patch(repo, after, left["ref"], new_path)
        spans = git_spans(patch)
    return spans


def overlaps(item, repo, reviewed, cache, empty, *, encoding_changes=False):
    """A clean merge must change the target. Fallback is only for non-clean previews."""
    path, name = item["path"], item["source"]
    if (repo["id"], name, path) not in reviewed:
        return False
    before, after, removed, added = _comparison(repo, cache)
    if name == after or (after == "merge-preview" and name == "head"):
        side, change, canonical = 2, added.get(path), after
    elif name == before or name in ("base", "merge-base"):
        side, change, canonical = 0, removed.get(path), before
    else:
        return False
    if not change:
        return False
    # A line number is portable to another source only for an identical file.
    if name != canonical and _entry(cache, repo, name, path) != _entry(cache, repo, canonical, path):
        return False
    old_path, new_path = change["old_path"] or path, change["path"]
    old = _entry(cache, repo, before, old_path)
    new = _entry(cache, repo, after, new_path)
    if old and new and old["blob_sha"] == new["blob_sha"]:
        return old["mode"] != new["mode"] or old_path != new_path
    key = (repo["id"], repo["sources"][before]["ref"], repo["sources"][after]["ref"], old_path, new_path,
           encoding_changes)
    if key not in cache.spans:
        cache.spans[key] = change_spans(cache, repo, before, after, old_path, new_path,
                                        encoding_changes=encoding_changes)
    spans = cache.spans[key]
    if spans is None:
        return False
    if empty:
        return old is None or new is None or bool(spans)
    return any(h[side + 1] and h[side] <= item["line_end"]
               and item["line_start"] < h[side] + h[side + 1] for h in spans)
