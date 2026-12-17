"""Frozen text search and safe display. A native grep alone cannot prove absence."""
from __future__ import annotations

from bisect import bisect_left
import hashlib
import re

import review_content
import review_policy
import review_runtime

DISPLAY = "fixed-source/v3"


def native_rows(output, ref, code):
    """Parse git grep -n -z records without decoding paths or matching text."""
    raw = output.encode("utf-8", "surrogateescape")
    prefix = ref.encode("ascii") + b":"
    error = "fixed search ledger differs from captured objects: malformed native grep result"
    if code != (0 if raw else 1):
        raise ValueError(error)
    start = 0
    while start < len(raw):
        path_start = start + len(prefix)
        first = raw.find(b"\0", path_start)
        second = raw.find(b"\0", first + 1)
        end = raw.find(b"\n", second + 1)
        number = raw[first + 1:second]
        if (not raw.startswith(prefix, start) or first <= path_start or second <= first or end < second
                or not number.isdigit() or len(number) > 19 or number.startswith(b"0")):
            raise ValueError(error)
        yield raw[path_start:first], int(number), raw[second + 1:end], raw[start:end + 1]
        start = end + 1


def native_digest(rows, ref, query, locations):
    """Bind even a negative search to its format, frozen ref and literal."""
    digest = hashlib.sha256()
    def add(part):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    token = query.encode("utf-8")
    add(review_policy.SEARCH_FORMAT.encode("ascii"))
    add(ref.encode("ascii"))
    add(token)
    incomplete = False
    for path, number, body, _ in rows:
        add(path)
        add(number.to_bytes(8, "big"))
        add(body)
        if token not in body or (path, number) not in locations:
            incomplete = True
    return digest.hexdigest(), incomplete


def _batches(cache, repo, name):
    """Bound each cat-file call by byte count, except for a single large file."""
    from review_workspace import evidence_repository, source_environment
    source = repo["sources"][name]
    directory = evidence_repository(cache.context, repo)
    env = source_environment(cache.context, repo, source, cache.api)
    listing = cache.api.run_git(directory, ["ls-tree", "-rlz", source["ref"]], env=env, binary=True)
    entries, size = [], 0
    for row in listing.split(b"\0"):
        if not row:
            continue
        header, filename = row.split(b"\t", 1)
        mode, kind, oid, length = header.decode("ascii").split()
        path = filename.decode("utf-8")
        if kind != "blob" or mode == "120000" or review_content.binary_path(path):
            continue
        if entries and (size + int(length) > 8 * 1024 * 1024 or len(entries) >= 256):
            yield entries, directory, env
            entries, size = [], 0
        entries.append((path, oid))
        size += int(length)
    if entries:
        yield entries, directory, env


def _scan(cache, repo, name, queries, *, legacy=False, pre_v5=False):
    import review_coordinator
    ref = repo["sources"][name]["ref"]
    matches = {term: ([], [], {} if legacy else set()) for term in queries}
    literal_bytes = [term.encode("utf-8") for term in queries]
    uncertain_files, scanned = [], 0
    # The cache is owned by one frozen search pass. The publication pass starts empty.
    if not hasattr(cache, "_text_index"):
        cache._text_index, cache._text_bytes = {}, 0
    for entries, directory, env in _batches(cache, repo, name):
        if active := review_coordinator.ACTIVE.get():
            active.check()
        bodies = review_runtime.batch_blobs(
            lambda data: cache.api.run_git(directory, ["cat-file", "--batch"],
                                           binary=True, input_bytes=data, env=env),
            [(oid, oid) for _, oid in entries], "sha256" if len(entries[0][1]) == 64 else "sha1")
        for path, oid in entries:
            data = bodies[oid]
            if data.isascii() and not any(token in data for token in literal_bytes):
                scanned += int(review_content.ascii_text(data, pre_v5=pre_v5))
                continue
            key = (oid, path, pre_v5)
            saved = cache._text_index.get(key)
            if saved is None:
                lines, encoding, uncertain = review_content.decode_source(data, path, pre_v5=pre_v5)
                numbers = review_content.git_line_numbers(data, encoding, lines) if lines and not uncertain else []
                cost = 4 * len(data) + 160 * len(lines or ()) + len(path) * 4 + 512
                if cache._text_bytes + cost <= 8 * 1024 * 1024:
                    cache._text_index[key] = lines, encoding, uncertain, numbers
                    cache._text_bytes += cost
            else:
                lines, encoding, uncertain, numbers = saved
            if uncertain:
                uncertain_files.append({"path": path, "encoding": encoding, "blob": oid})
                continue
            if lines is None:
                continue
            scanned += 1
            shown = None
            for term, (raw, visible, native_locations) in matches.items():
                for number, line in enumerate(lines, 1):
                    if term not in line:
                        continue
                    if shown is None:
                        shown, _ = review_content.redact_lines(lines, path)
                    prefix = f"{ref}:{cache._quoted_path(path, False)}:{number}:"
                    if number <= len(numbers):
                        location = (path.encode("utf-8"), numbers[number - 1])
                        if legacy:
                            # Several bare-CR records may share a single Git row.
                            native_locations[location] = None if location in native_locations else len(raw)
                        else:
                            native_locations.add(location)
                    raw.append(prefix + line)
                    visible.append(prefix + shown[number - 1])
    return {term: (*rows, uncertain_files, scanned) for term, rows in matches.items()}


def _legacy_display(cache, source, matches, locations, shown):
    """Render only native hits with one definite, fully redacted source row."""
    if not matches or not shown:
        return [], bool(matches or shown)
    # A POSIX filename can itself contain ':1:'. Include excluded paths when
    # disambiguating the historical, non-NUL-delimited grep output.
    aliases = {}
    for item in source["files"]:
        path = item["path"]
        for filename in {path, cache._quoted_path(path, True), cache._quoted_path(path, False)}:
            aliases[filename] = path if filename not in aliases else None
    prefix = source["ref"] + ":"
    limit = max(map(len, aliases), default=0) + 21  # Two colons and up to 19 digits.
    visible, used = [], set()
    for line in matches:
        if not line.startswith(prefix):
            continue
        body = line[len(prefix):len(prefix) + limit]
        candidates = [(aliases[body[:m.start()]], int(m[1])) for m in re.finditer(r"(?=:([1-9]\d{0,18}):)", body)
                      if body[:m.start()] in aliases]
        if len(candidates) != 1 or candidates[0][0] is None:
            continue
        path, number = candidates[0]
        index = locations.get((path.encode("utf-8"), number))
        if index is not None and index not in used:
            used.add(index)
            visible.append(shown[index])
    # Decoded-only hits (e.g. BOM-marked UTF-16) have no native location.
    return visible, len(visible) != len(matches) or len(visible) != len(shown)


def evaluate(cache, manifest, repo, name, query, *, replay=False):
    """Replay the native command and independently bind decoded matches to the tree."""
    from review_workspace import require
    code, native, error = cache.run(repo, name, query)
    require(code in (0, 1), "fixed search ledger differs from captured objects: " + error)
    strict = review_policy.requires_verified_evidence(manifest)
    if not strict and replay:
        return {"output": native, "matches": native.splitlines()}, {}
    require(not any(char in query for char in "\r\n\0"), "search needs one literal term")
    key = (repo["id"], name, repo["sources"][name]["ref"])
    if not replay and review_policy.requires_coverage(manifest) and getattr(cache, "persistent", False):
        # The operation cache already binds Git output to the frozen object
        # store, flags and environment. Only reuse a completed, display-safe
        # negative from this session. Publication always scans again.
        if code == 1 and not native:
            digest, _ = native_digest((), key[2], query, ())
            if not hasattr(cache, "negative_searches"):
                cache.negative_searches = {
                    (r.get("repo"), r.get("source"), r.get("ref"), r.get("query"), r.get("native_sha256"))
                    for r in manifest.get("searches", []) if r.get("status") == "complete"
                    and r.get("display_policy") == DISPLAY and r.get("matches") == []
                    and r.get("output") == "" and r.get("lossy") is False}
            if (*key, query, digest) in cache.negative_searches:
                cache.terms.get(key[:2], set()).discard(query)
                return ({"output": "", "matches": [], "native_sha256": digest},
                        {"output": "", "matches": [], "display_policy": DISPLAY,
                         "lossy": False, "sensitive_values_redacted": False})
    pre_v5 = not review_policy.requires_coverage(manifest)
    decoded = cache.decoded.setdefault((*key, pre_v5, strict), {})
    if query not in decoded:
        queries = cache.terms.pop(key[:2], set()) | {query}
        decoded.update(_scan(cache, repo, name, queries, legacy=not strict, pre_v5=pre_v5))
    raw, shown, locations, uncertain_files, scanned = decoded[query]
    lossy = bool(uncertain_files)
    # A text-like binary suffix or magic may have been skipped. Never turn a
    # positive native hit into a completed negative search.
    if strict:
        digest, incomplete = native_digest(native_rows(native, key[2], code), key[2], query, locations)
        original = {"output": "".join(line + "\n" for line in raw), "matches": raw,
                    "native_sha256": digest}
    else:
        original = {"output": native, "matches": native.splitlines()}
        shown, incomplete = _legacy_display(cache, repo["sources"][name], original["matches"], locations, shown)
    public = {"output": "".join(line + "\n" for line in shown), "matches": shown,
              "sensitive_values_redacted": shown != raw, "lossy": lossy, "display_policy": DISPLAY}
    if incomplete:
        public["incomplete"] = True
    if lossy and not pre_v5:
        hits = len({location[0] for location in locations})
        public["search_scope"] = {"verified_hit_files": hits, "verified_no_hit_files": max(0, scanned - hits),
                                  "unresolved_files": uncertain_files, "query": query}
        original["search_scope"] = public["search_scope"]
    return original, public


def _legacy_batch_matches(cache, repo, record, output):
    """Historical prefetch quoted ordinary space-containing paths, unlike single grep."""
    from review_workspace import SNAPSHOT_POLICY
    source = repo["sources"][record["source"]]
    if ((repo.get("snapshot") or {}).get("policy") != SNAPSHOT_POLICY
            or any(ord(c) < 32 or ord(c) == 127 for c in record["query"])
            or not all(cache._ordinary_path(item["path"]) for item in source["files"])):
        return False
    prefix = source["ref"] + ":"
    paths = {item["path"] for item in source["files"] if " " in item["path"]}
    rows = []
    for line in output.split("\n"):
        path, sep, body = line[len(prefix):].partition(":")
        if line.startswith(prefix) and sep and path in paths:
            line = prefix + cache._quoted_path(path, False) + ":" + body
        rows.append(line)
    quoted = "\n".join(rows)
    return record.get("output") == quoted and record.get("matches") == quoted.splitlines()


def verify(cache, manifest, repo, record):
    from review_workspace import require
    original, public = evaluate(cache, manifest, repo, record["source"], record["query"], replay=True)
    matches = all(record.get(key) == value for key, value in original.items())
    if not matches and not review_policy.requires_verified_evidence(manifest):
        matches = _legacy_batch_matches(cache, repo, record, original["output"])
    require(not public.get("lossy") and not public.get("incomplete") and matches,
            "fixed search ledger differs from captured objects")


def _patch_text(data, path, cache=None):
    """Redact the complete source before grouping decoded records by Git LF row."""
    if not isinstance(cache, review_content.DisplayCache):
        cache = review_content.DisplayCache(0)
    shown, encoding, lossy, _ = cache.display(data, path)
    if shown is None or lossy or encoding == "utf-16":
        return None
    if review_content.git_aligned(data, encoding, shown):
        return shown
    grouped = []
    for number, text in zip(review_content.git_line_numbers(data, encoding, shown), shown):
        if number > len(grouped):
            grouped.append([])
        grouped[-1].append(text)
    return [r"\r".join(row) for row in grouped]


def _patch_resolver(repo, patch_path):
    from review_workspace import FixedSearchCache, parent_patch_index
    candidates = {}
    for name, source in repo["sources"].items():
        for entry in source["files"]:
            if entry["kind"] == "blob":
                paths = candidates.setdefault(entry["blob_sha"], {})
                modes = paths.setdefault(entry["path"], {})
                modes.setdefault(entry.get("mode"), []).append(name)
    private = set()
    for side, path, oid, mode in parent_patch_index(repo).get(patch_path, []):
        candidates.setdefault(oid, {}).setdefault(path, {})[mode] = []
        private.add((oid, path, side, mode))
    ordered = sorted(candidates)

    def resolve(oid, header, side, mode):
        if len(oid) < 4 or not oid.strip("0"):
            return None
        # A path must never break a tie between two abbreviated object IDs.
        pos = bisect_left(ordered, oid)
        if (pos >= len(ordered) or not ordered[pos].startswith(oid)
                or pos + 1 < len(ordered) and ordered[pos + 1].startswith(oid)):
            return None
        oid = ordered[pos]
        entries = candidates[oid]
        token = header.split("\t", 1)[0]
        prefix = ("a/", "b/")[side]
        if token.startswith(prefix):
            path = token[2:]
            if path not in entries:
                return None
        else:
            paths = [p for p in entries if any(
                token == FixedSearchCache._quoted_path(prefix + p, quote) for quote in (True, False))]
            if len(paths) != 1:
                return None
            path = paths[0]
        modes = entries[path]
        if mode is None and len(modes) == 1:
            mode = next(iter(modes))
        if mode not in modes:
            return None
        names = modes[mode]
        if not names and (oid, path, side, mode) not in private:
            return None
        return (oid, path), names

    return resolve


def display_patch(lines, repo, cache, *, patch_path=None, first=1, last=None):
    """Parse coordinates before the range, but only read blobs for visible source rows."""
    if last is None:
        last = len(lines)
    visible, pending, requests = [], [], {}
    ids, paths, modes, positions = None, ["", ""], [None, None], None
    resolve = None
    for number, line in enumerate(lines, 1):
        if number > last:
            break
        if line.startswith("diff --git "):
            ids, paths, modes, positions = None, ["", ""], [None, None], None
        elif match := re.fullmatch(r"(old|new|deleted file|new file) mode ([0-7]{6})", line):
            modes[int(match[1].startswith("new"))] = match[2]
        elif match := re.fullmatch(r"index ([0-9a-f]+)\.\.([0-9a-f]+)(?: ([0-7]+))?", line):
            ids = match[1], match[2]
            if match[3]:
                modes = [match[3], match[3]]
        elif match := re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            positions = [int(match[i]) - 1 for i in (1, 3)]
            remaining = [int(match[i] or 1) for i in (2, 4)]
            sides = {}
            line = match.group()
        elif positions is None:
            if line.startswith(("--- ", "+++ ")):
                paths[int(line.startswith("+++ "))] = line[4:]
            elif not line.startswith(("new file ", "deleted file ", "old mode ", "new mode ", "similarity ",
                                      "rename ", "copy ", "Binary files ", "GIT binary patch")) and line:
                line = "[已省略]"
        elif line == r"\ No newline at end of file":
            pass
        elif not line or line[0] in "+- ":
            # diff.suppressBlankEmpty emits an empty record for a blank context row.
            marker = line[:1]
            indexes = (0, 1) if marker in ("", " ") else (int(marker == "+"),)
            if all(remaining[side] > 0 for side in indexes):
                if number >= first:
                    refs = []
                    for side in indexes:
                        if side not in sides:
                            if resolve is None:
                                resolve = _patch_resolver(repo, patch_path)
                            source = resolve(ids[side], paths[side], side, modes[side]) if ids else None
                            sides[side] = source[0] if source else None
                            if source:
                                requests[source[0]] = source[1]
                        refs.append((sides[side], positions[side]))
                    pending.append((len(visible), marker, refs))
                for side in indexes:
                    positions[side] += 1
                    remaining[side] -= 1
            line = marker + "[已省略]"
        else:
            line = "[已省略]"
        if number >= first:
            visible.append(line)

    if repo.get("snapshot") is not None:
        bodies = cache.patch_contents(repo, requests)
    else:
        bodies = {key: cache.read(repo, names[0], key[1]) for key, names in requests.items()}
    display = getattr(cache, "display_cache", None)
    sources = {key: _patch_text(data, key[1], display) for key, data in bodies.items()}
    for index, marker, refs in pending:
        texts = []
        for key, pos in refs:
            data = sources.get(key)
            texts.append(data[pos] if data and 0 <= pos < len(data) else "[已省略]")
        visible[index] = marker + (texts[0] if len(set(texts)) == 1 else "[已遮蔽]")
    return visible, visible != lines[first - 1:last]
