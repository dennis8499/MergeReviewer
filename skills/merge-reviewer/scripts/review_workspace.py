#!/usr/bin/env python3
"""Portable fixed-source Repo/Group contexts and auditable impact searches.

Preparation freezes versions, not semantic conclusions. Codex follows contracts
with search/read and records the resulting impact graph in its review draft.
"""
from __future__ import annotations

import argparse
import base64
import copy
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import contextvars
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
import uuid
from contextlib import nullcontext

sys.dont_write_bytecode = True
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import review_runtime  # noqa: E402
import merge_parent_coverage  # noqa: E402
import contract_boundary  # noqa: E402
import review_policy  # noqa: E402
import review_search  # noqa: E402
import review_content  # noqa: E402
import review_coverage  # noqa: E402

CONTEXT = "merge-reviewer-workspace-context/v3"
RESULT = "merge-reviewer-workspace-result/v3"
SNAPSHOT_POLICY = "frozen-start/v1"
COVERAGE_POLICY = "ancestor-noop/v1"
SPAN_FLAGS = ("--no-color", "--unified=0", "--inter-hunk-context=0")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_path(root: Path, value: str) -> Path:
    require(isinstance(value, str) and bool(value), "path must be nonempty")
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    require(not posix.is_absolute() and not windows.is_absolute() and not windows.drive
            and "\\" not in value and all(p not in ("", ".", "..") for p in value.split("/")),
            f"invalid relative path: {value!r}")
    path = root.joinpath(*posix.parts)
    require(path.resolve().is_relative_to(root.resolve()), "path escapes context")
    probe = path
    while probe != root:
        require(not is_link(probe), f"linked evidence path: {probe}")
        probe = probe.parent
    return path


def is_link(path: Path) -> bool:
    import stat
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                                 & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except FileNotFoundError:
        return False


def save(context: Path, manifest: dict):
    review_runtime.save_manifest(context, manifest)


def load(context: Path, *, with_digest=False) -> dict | tuple[dict, str]:
    from review_session import validate_session
    context = validate_session(context)
    raw = safe_path(context, "manifest.json").read_bytes()
    manifest = json.loads(raw.decode("utf-8"))
    require(manifest.get("schema") == CONTEXT, "not a portable workspace context")
    require("coverage_policy" not in manifest or manifest["coverage_policy"] == COVERAGE_POLICY,
            "unsupported coverage policy")
    contract_boundary.enabled(manifest, require)
    if manifest.get("snapshot_policy") is not None:
        require(manifest["snapshot_policy"] == SNAPSHOT_POLICY, "unsupported snapshot policy")
        require(all(repo.get("snapshot") is not None for repo in manifest["repositories"] if repo["state"] != "error"),
                "frozen context needs an owned snapshot for every captured Repo")
    return (manifest, hashlib.sha256(raw).hexdigest()) if with_digest else manifest


def repository(manifest: dict, repo_id: str) -> dict:
    matches = [r for r in manifest["repositories"] if r["id"] == repo_id]
    require(len(matches) == 1, f"unknown/ambiguous Repo ID: {repo_id}")
    if manifest.get("snapshot_policy") is not None and matches[0]["state"] != "error":
        require(matches[0].get("snapshot") is not None, "frozen Repo snapshot metadata is missing")
    return matches[0]


def evidence_repository(context: Path, repo: dict) -> Path:
    """New sessions never read evidence through the mutable source repository."""
    snapshot = repo.get("snapshot")
    if snapshot is None:
        require(not any(isinstance(source.get("objects"), str) and "/snapshot.git/" in source["objects"]
                        for source in repo.get("sources", {}).values()), "frozen Repo snapshot metadata is missing")
        return Path(repo["path"])  # Legacy v3 contexts retain their original behavior.
    require(isinstance(snapshot, dict) and snapshot.get("policy") == SNAPSHOT_POLICY,
            "invalid frozen snapshot metadata")
    expected = f"repos/{repo['id']}/snapshot.git"
    require(snapshot.get("git_dir") == expected, "snapshot repository identity differs")
    path = safe_path(context, expected)
    # The snapshot root and every ancestor were checked above. These are fixed
    # literal descendants, so check each remaining component once rather than
    # repeatedly resolving the same root for HEAD, refs, config and pack. Do
    # this on every access: a cache hit must still notice a replaced link.
    objects, head, refs = path / "objects", path / "HEAD", path / "refs"
    config, pack = path / "config", objects / "pack"
    for child in (objects, head, refs, config, pack):
        require(not is_link(child), f"linked evidence path: {child}")
    require(path.is_dir() and head.is_file() and objects.is_dir(),
            "frozen snapshot repository is missing")
    require(refs.is_dir(), "frozen snapshot refs directory is missing")
    if snapshot.get("head_policy") == "fixed-head/v1":
        require(head.read_text(encoding="ascii").strip() == snapshot.get("head_ref"),
                "frozen snapshot HEAD identity differs")
    require(pack.is_dir() and all(not is_link(item) for item in pack.iterdir()), "linked frozen object storage")
    require(not (path / "objects/info/alternates").exists(), "frozen snapshot cannot borrow alternate objects")
    return path


def write_snapshot_refs(context, repo):
    """Initialize refs in the new, exclusively owned bare store before delivery."""
    relative = repo["snapshot"]["git_dir"]
    for name, source in repo["sources"].items():
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name), "invalid fixed source ref name")
        require(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source["ref"]), "invalid fixed source object ID")
        target = safe_path(context, relative + "/refs/merge-reviewer/sources/" + name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source["ref"] + "\n", encoding="ascii", newline="\n")
    safe_path(context, relative + "/HEAD").write_text(repo["sources"]["head"]["ref"] + "\n", encoding="ascii", newline="\n")
    repo["snapshot"]["head_policy"] = "fixed-head/v1"
    repo["snapshot"]["head_ref"] = repo["sources"]["head"]["ref"]


def source_environment(context: Path, repo: dict, source: dict, api) -> dict:
    if repo.get("snapshot") is not None:
        git_dir = evidence_repository(context, repo)
        require(source.get("objects") == f"repos/{repo['id']}/snapshot.git/objects",
                "source is outside its frozen snapshot object store")
        return {"GIT_DIR": str(git_dir), "GIT_COMMON_DIR": str(git_dir),
                "GIT_OBJECT_DIRECTORY": str(git_dir / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": "", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": ""}
    storage = source.get("objects")
    if not storage:
        return {"GIT_ALLOW_PROTOCOL": ""}
    objects = safe_path(context, storage)
    require(objects.is_dir(), "fixed object storage is missing")
    return {"GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(api.git_path(Path(repo["path"]), "objects")),
            "GIT_ALLOW_PROTOCOL": ""}


def fixed_bytes(context: Path, repo: dict, name: str, path: str, api) -> bytes:
    safe_path(context, path)
    source = repo.get("sources", {}).get(name)
    require(source is not None, f"unknown fixed source: {repo['id']}/{name}")
    matches = [f for f in source["files"] if f["path"] == path]
    require(len(matches) == 1 and matches[0]["kind"] == "blob", "path is not a fixed blob")
    env = source_environment(context, repo, source, api)
    git_repo = evidence_repository(context, repo)
    data = api.run_git(git_repo, ["cat-file", "blob", f"{source['ref']}:{path}"], binary=True, env=env)
    digest = str(api.run_git(git_repo, ["hash-object", "--stdin"], input_bytes=data, env=env)).strip()
    require(digest == matches[0]["blob_sha"], "fixed blob identity mismatch")
    return data


class FixedSourceIndex:
    """Operation-local path lookup over the fixed inventory.

    It retains references to inventory rows so blob/mode tampering is still
    checked by each content lookup.  A replaced or resized inventory is
    re-indexed; suspicious misses and changed rows trigger one defensive rebuild.
    """

    def __init__(self):
        self._indexes = {}

    def _build(self, source):
        files = source["files"]
        require(isinstance(files, list), "fixed source inventory is malformed")
        paths = {}
        for entry in files:
            require(isinstance(entry, dict) and isinstance(entry.get("path"), str),
                    "fixed source inventory entry is malformed")
            paths.setdefault(entry["path"], []).append((entry, entry["path"]))
        self._indexes[id(source)] = (source, files, len(files), paths)
        return paths

    def entries(self, source, path):
        files = source.get("files")
        require(isinstance(files, list), "fixed source inventory is malformed")
        indexed = self._indexes.get(id(source))
        if indexed is None or indexed[0] is not source or indexed[1] is not files or indexed[2] != len(files):
            paths = self._build(source)
        else:
            paths = indexed[3]
        bucket = paths.get(path, [])
        if not bucket or any(entry.get("path") != original for entry, original in bucket):
            paths = self._build(source)
            bucket = paths.get(path, [])
        return [entry for entry, _ in bucket]


class FixedSourceCache:
    """Verified fixed content shared only within one read/validation operation.

    Metadata and safe paths are checked on every lookup. Changing a source,
    entry, repository, or object location therefore cannot reuse older bytes.
    """

    def __init__(self, context: Path, api, *, index=None):
        self.context = Path(context).resolve()
        self.api = api
        self._content = {}
        self._patches = {}
        self.comparisons = {}
        self.spans = {}
        self.display_cache = review_content.DisplayCache()
        self.index = index if index is not None else FixedSourceIndex()

    def _source_key(self, repo, name, path):
        safe_path(self.context, path)
        source = repo.get("sources", {}).get(name)
        require(source is not None, f"unknown fixed source: {repo['id']}/{name}")
        storage = source.get("objects")
        if storage:
            objects = safe_path(self.context, storage)
            require(objects.is_dir(), "fixed object storage is missing")
            storage = str(objects.resolve())
        inherited_objects = tuple(os.environ.get(key) for key in (
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_DIR", "GIT_COMMON_DIR"))
        return (str(self.context), repo["id"], str(Path(repo["path"]).resolve()),
                name, source["ref"], source["tree_sha"], storage, repo.get("snapshot"), inherited_objects, path), source

    def _blob_key(self, repo, source_name, path):
        key, source = self._source_key(repo, source_name, path)
        matches = self.index.entries(source, path)
        require(len(matches) == 1 and matches[0]["kind"] == "blob", "path is not a fixed blob")
        entry = matches[0]
        # Manifest values may be malformed JSON arrays/objects. Keep them in
        # the identity without bypassing the original content/tree validation.
        key = json.dumps(("read", key, entry["blob_sha"], entry.get("mode"), entry["kind"]),
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return key, source, entry

    def read(self, repo: dict, source_name: str, path: str) -> bytes:
        key, source, _ = self._blob_key(repo, source_name, path)
        if repo.get("snapshot") is not None:
            source_environment(self.context, repo, source, self.api)
        if key not in self._content:
            if repo.get("snapshot") is not None:
                try:
                    self.prefetch({"repositories": [repo], "snapshot_policy": SNAPSHOT_POLICY},
                                  [{"repo": repo["id"], "source": source_name, "path": path}])
                except (ValueError, KeyError, TypeError, OSError, self.api.ReviewContextError):
                    pass  # Re-run the ordinary path for its precise validation error.
            if key not in self._content:
                self._content[key] = fixed_bytes(self.context, repo, source_name, path, self.api)
        return self._content[key]

    def prefetch(self, manifest, requests, *, on_progress=None):
        groups = {}
        for request in requests:
            if on_progress:
                on_progress()
            repo = repository(manifest, request.get("repo"))
            name = request.get("source") or repo["review_source"]
            path = request.get("path")
            if repo.get("snapshot") is None or not isinstance(path, str) or "\n" in path or "\r" in path:
                continue
            key, source, entry = self._blob_key(repo, name, path)
            if key in self._content:
                continue
            environment = source_environment(self.context, repo, source, self.api)
            group = groups.setdefault(repo["id"], {"repo": repo, "env": environment, "items": [], "keys": []})
            expression = source["ref"] + ":" + path
            group["items"].append((expression, entry["blob_sha"]))
            group["keys"].append((key, expression))
        for group in groups.values():
            if on_progress:
                on_progress()
            repo = group["repo"]
            bodies = review_runtime.batch_blobs(lambda data: self.api.run_git(evidence_repository(self.context, repo),
                ["cat-file", "--batch"], binary=True, input_bytes=data, env=group["env"]),
                group["items"], repo["snapshot"]["object_format"])
            for key, expression in group["keys"]:
                self._content[key] = bodies[expression]
            if on_progress:
                on_progress()

    def patch_contents(self, repo, requests):
        """Use an exact cached alias or batch the missing sides of this patch range."""
        result, pending = {}, []
        for pair, names in requests.items():
            oid, path = pair
            if not names:
                # Only the patch-specific parent inventory can resolve a private blob.
                safe_path(self.context, path)
                pending.append((pair, None, oid))
                continue
            if "\r" in path or "\n" in path:
                result[pair] = self.read(repo, names[0], path)
                continue
            missing = None
            for name in names:
                key, source, entry = self._blob_key(repo, name, path)
                require(entry["blob_sha"] == oid, "patch blob identity differs")
                source_environment(self.context, repo, source, self.api)
                if key in self._content:
                    result[pair] = self._content[key]
                    break
                if missing is None:
                    missing = (pair, key, source["ref"] + ":" + path)
            else:
                pending.append(missing)
        if pending:
            directory = evidence_repository(self.context, repo)
            env = source_environment(self.context, repo, repo["sources"][repo["review_source"]], self.api)
            for start in range(0, len(pending), 256):
                batch = pending[start:start + 256]
                bodies = review_runtime.batch_blobs(
                    lambda data: self.api.run_git(directory, ["cat-file", "--batch"], input_bytes=data, binary=True, env=env),
                    [(expression, pair[0]) for pair, _, expression in batch], repo["snapshot"]["object_format"])
                for pair, key, expression in batch:
                    result[pair] = bodies[expression]
                    if key is not None:
                        self._content[key] = bodies[expression]
        return result

    def blob_patch(self, repo, name, old, new):
        key = (repo["id"], name, old, new)
        require(all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) for oid in (old, new)),
                "invalid rename blob IDs")
        if key not in self._patches:
            self._patches[key] = str(self.api.run_git(
                evidence_repository(self.context, repo), ["diff", *self.api.DIFF_FLAGS, *SPAN_FLAGS, old, new, "--"],
                env=source_environment(self.context, repo, repo["sources"][name], self.api)))
        return self._patches[key]

    def changed_patch(self, repo: dict, comparison_source_name: str, baseline: str, path: str) -> str:
        key, source = self._source_key(repo, comparison_source_name, path)
        entries = tuple((entry["blob_sha"], entry.get("mode"), entry["kind"])
                        for entry in self.index.entries(source, path))
        key = json.dumps(("changed-patch", key, entries, baseline, tuple(self.api.DIFF_FLAGS)),
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if key not in self._patches:
            self._patches[key] = str(self.api.run_git(
                evidence_repository(self.context, repo), ["diff", *self.api.DIFF_FLAGS, "--no-renames", *SPAN_FLAGS,
                                    baseline, source["ref"], "--", ":(literal)" + path],
                env=source_environment(self.context, repo, source, self.api)))
        return self._patches[key]


SEARCH_FLAGS = ("grep", "-n", "-z", "-I", "--no-textconv", "--no-column", "--no-color", "-F")
LEGACY_SEARCH_FLAGS = ("grep", "-n", "-I", "--no-textconv", "-F")


class FixedSearchCache:
    """Replay each successful frozen search once within one operation.

    Callers still validate and record every logical search. Legacy live-backed
    contexts and unsuccessful commands are always executed again.
    """

    def __init__(self, context: Path, api, *, persistent=False, legacy=False):
        self.context = Path(context).resolve()
        self.api = api
        self._results = {}
        self.persistent = persistent
        self.legacy = legacy
        self.terms = {}
        self.decoded = {}

    @staticmethod
    def _ordinary_path(path):
        return (isinstance(path, str) and bool(path) and
                all((char in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./ -"
                     if char.isascii() else char.isprintable()) for char in path))

    @staticmethod
    def _quoted_path(path, quote_path):
        raw = path.encode("utf-8")
        quote = any(value in raw for value in (b" ", b'"', b"\\", b"\t", b"\n", b"\r"))
        quote = quote or any(value < 32 or value == 127 or (quote_path and value >= 127) for value in raw)
        if not quote:
            return path
        escapes = {7: r"\a", 8: r"\b", 9: r"\t", 10: r"\n", 11: r"\v", 12: r"\f", 13: r"\r",
                   34: r'\"', 92: r"\\"}
        result = []
        for value in raw:
            if value in escapes:
                result.append(escapes[value])
            elif value < 32 or value == 127 or (quote_path and value >= 127):
                result.append("\\" + format(value, "03o"))
            else:
                result.append(chr(value))
        return '"' + "".join(result).encode("latin-1").decode("utf-8") + '"'

    def _save(self, key, result):
        if not self.persistent:
            return
        import review_coordinator
        cache_path = safe_path(self.context, "search-cache/" + hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")
        code, text, error = result
        raw = base64.b64encode(text.encode("utf-8", "surrogateescape")).decode("ascii")
        payload = {"key": key, "result": [code, raw, error]}
        try:
            cache_path.parent.mkdir(exist_ok=True)
            review_coordinator.atomic(cache_path, {"payload": payload,
                "sha256": hashlib.sha256(review_runtime.canonical(payload)).hexdigest()})
        except OSError:
            pass  # A disposable optimization cannot discard a fresh Git result.

    def _identity(self, repo, source_name, query):
        source = repo["sources"][source_name]
        environment = source_environment(self.context, repo, source, self.api)
        git_repo = evidence_repository(self.context, repo)
        inherited = {key: value for key, value in os.environ.items() if key.startswith("GIT_")}
        environment_identity = hashlib.sha256(json.dumps((inherited, environment), ensure_ascii=False,
                                                        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        version = "legacy" if self.legacy else review_policy.SEARCH_FORMAT
        key = json.dumps((str(self.context), repo["id"], str(Path(repo["path"]).resolve()),
                          str(git_repo), source_name, source["ref"], source["tree_sha"],
                          source.get("objects"), repo.get("snapshot"), environment_identity, version,
                          LEGACY_SEARCH_FLAGS if self.legacy else SEARCH_FLAGS, query), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        snapshot = repo.get("snapshot")
        frozen = isinstance(snapshot, dict) and snapshot.get("policy") == SNAPSHOT_POLICY
        return key, source, environment, git_repo, frozen

    def prefetch(self, manifest, requests, *, on_progress=None):
        """Batch safe literal patterns; preserve the original Git output per query."""
        if self.legacy or type(self).run is not FixedSearchCache.run:
            return  # An overridden runner need not consume this cache.
        groups = {}
        for request in requests:
            if on_progress:
                on_progress()
            try:
                repo = repository(manifest, request["repo"])
                name, query = request["source"], request["query"]
                if (not isinstance(query, str) or not query or
                        any(ord(char) < 32 or ord(char) == 127 for char in query)):
                    continue
                key, source, environment, git_repo, frozen = self._identity(repo, name, query)
                self.terms.setdefault((repo["id"], name), set()).add(query)
                # Keep the existing individual-command fallback for unusual paths.
                if not frozen or any(not self._ordinary_path(item["path"])
                                     for item in source["files"]):
                    continue
                if self.persistent and safe_path(self.context, "search-cache/" +
                        hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json").is_file():
                    continue
                group_key = (repo["id"], name, source["ref"])
                group = groups.setdefault(group_key, {"repo": git_repo, "source": source,
                                                       "env": environment, "queries": {}})
                group["queries"][query] = key
            except (ValueError, KeyError, TypeError, OSError, self.api.ReviewContextError):
                continue
        for group in groups.values():
            pending = [(query, key) for query, key in group["queries"].items() if key not in self._results]
            # Keep Windows command lines comfortably below the platform limit.
            while pending:
                if on_progress:
                    on_progress()
                chunk, length = [], 0
                while pending and len(chunk) < 32 and length + len(pending[0][0]) < 8000:
                    entry = pending.pop(0)
                    chunk.append(entry)
                    length += len(entry[0])
                if len(chunk) < 2:
                    if not chunk:
                        pending.pop(0)
                    continue
                patterns = [part for query, _ in chunk for part in ("-e", query)]
                ref = group["source"]["ref"]
                code, output, error = self.api.run_git_capture(
                    group["repo"], [*SEARCH_FLAGS, *patterns, ref, "--"], env=group["env"], lossless=True)
                if on_progress:
                    on_progress()
                if code not in (0, 1) or error:
                    continue
                matches = {query: [] for query, _ in chunk}
                terms = [(query.encode("utf-8"), matches[query]) for query, _ in chunk]
                try:
                    for _, _, body, row in review_search.native_rows(output, ref, code):
                        for token, rows in terms:
                            if token in body:
                                rows.append(row)
                except ValueError:
                    continue  # Retry individually, never cache partially parsed records.
                for query, key in chunk:
                    text = b"".join(matches[query]).decode("utf-8", "surrogateescape")
                    self._results[key] = (0 if text else 1, text, "")
                    self._save(key, self._results[key])

    def run(self, repo: dict, source_name: str, query: str) -> tuple[int, str, str]:
        key, source, environment, git_repo, frozen = self._identity(repo, source_name, query)
        cache_path = (safe_path(self.context, "search-cache/" + hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")
                      if self.persistent and frozen else None)
        if frozen and self.persistent and key not in self._results and cache_path.is_file():
            try:
                saved = json.loads(cache_path.read_text(encoding="utf-8"))
                payload = saved["payload"]
                cached_result = payload["result"]
                require(saved["sha256"] == hashlib.sha256(review_runtime.canonical(payload)).hexdigest()
                        and payload["key"] == key and isinstance(cached_result, list) and len(cached_result) == 3
                        and type(cached_result[0]) is int and cached_result[0] in (0, 1)
                        and all(isinstance(value, str) for value in cached_result[1:]), "invalid persistent search cache")
                body = base64.b64decode(cached_result[1], validate=True).decode("utf-8", "surrogateescape")
                self._results[key] = (cached_result[0], body, cached_result[2])
            except (OSError, ValueError, KeyError, TypeError):
                pass  # Disposable transport cache; final publication always replays Git.
        if not frozen or key not in self._results:
            flags = LEGACY_SEARCH_FLAGS if self.legacy else SEARCH_FLAGS
            result = self.api.run_git_capture(
                git_repo, [*flags, "-e", query, source["ref"], "--"], env=environment, lossless=not self.legacy)
            if not frozen or result[0] not in (0, 1):
                return result
            self._results[key] = result
            self._save(key, result)
        return self._results[key]


class CaptureTreeCache:
    """Tree inventories and object closure isolated to one capture operation."""

    def __init__(self, context: Path, api):
        self.context = context
        self.api = api
        self._trees = {}
        self._refs = {}

    def resolve_tree(self, repo, reference, environment):
        # Only immutable object IDs can alias another source in this capture.
        key = (repo["id"], repo["path"], reference, tuple(sorted(environment.items())))
        immutable = bool(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", reference))
        if immutable and key in self._refs:
            return self._refs[key]
        tree = str(self.api.run_git(Path(repo["path"]), ["rev-parse", f"{reference}^{{tree}}"], env=environment)).strip()
        if immutable:
            self._refs[key] = tree
        return tree

    def inventory(self, repo: dict, tree: str, environment: dict) -> tuple[list[dict], frozenset[str]]:
        inherited = {key: value for key, value in os.environ.items() if key.startswith("GIT_")}
        inherited.update(environment)
        key = (repo["id"], str(Path(repo["path"]).resolve()), tree, tuple(sorted(inherited.items())))
        if key not in self._trees:
            raw = self.api.run_git(Path(repo["path"]), ["ls-tree", "-r", "-t", "-z", tree],
                                   binary=True, env=environment)
            files, objects = [], {tree}
            for item in raw.split(b"\0"):
                if not item:
                    continue
                meta, file_path = item.split(b"\t", 1)
                mode, kind, object_id = meta.decode("ascii").split()
                if kind in ("tree", "blob"):
                    objects.add(object_id)
                if kind != "tree":
                    relative = file_path.decode("utf-8", errors="strict")
                    safe_path(self.context, relative)
                    files.append({"path": relative, "mode": mode, "kind": kind, "blob_sha": object_id})
            self._trees[key] = (files, frozenset(objects))
        files, objects = self._trees[key]
        # Source metadata stays independently mutable, as it was without caching.
        return [entry.copy() for entry in files], objects


def add_source(context: Path, repo: dict, name: str, reference: str, api, *, env=None, tree_cache=None):
    env = env or {}
    cache = tree_cache if tree_cache is not None else CaptureTreeCache(context, api)
    tree = cache.resolve_tree(repo, reference, env)
    files, _ = cache.inventory(repo, tree, env)
    storage = env.get("GIT_OBJECT_DIRECTORY")
    repo["sources"][name] = {"ref": reference, "tree_sha": tree, "files": files,
                             "objects": Path(storage).relative_to(context).as_posix() if storage else None}


def validate_commit_path(raw: bytes, path: list[str], object_format: str):
    """Verify raw commit identities and the direct parent edges of one path."""
    require(object_format in ("sha1", "sha256"), "ancestor proof object format is invalid")
    length = 40 if object_format == "sha1" else 64
    require(isinstance(raw, bytes) and isinstance(path, list) and path
            and all(isinstance(reference, str) and re.fullmatch(r"[0-9a-f]{" + str(length) + r"}", reference)
                    for reference in path) and len(path) == len(set(path)),
            "ancestor proof batch identity is invalid")
    offset = 0
    for index, reference in enumerate(path):
        boundary = raw.find(b"\n", offset)
        require(boundary >= 0, "ancestor proof commit header is incomplete")
        header = raw[offset:boundary].split()
        require(len(header) == 3 and header[0] == reference.encode("ascii")
                and header[1] == b"commit" and header[2].isdigit(), "ancestor proof commit identity differs")
        size = int(header[2])
        offset = boundary + 1
        body = raw[offset:offset + size]
        offset += size
        require(len(body) == size and raw[offset:offset + 1] == b"\n", "ancestor proof commit body is incomplete")
        offset += 1
        digest = hashlib.new(object_format, b"commit " + str(size).encode("ascii") + b"\0" + body).hexdigest()
        require(digest == reference, "ancestor proof commit checksum differs")
        if index + 1 < len(path):
            parents = [line[7:] for line in body.partition(b"\n\n")[0].split(b"\n")
                       if line.startswith(b"parent ")]
            require(path[index + 1].encode("ascii") in parents, "ancestor proof parent link differs")
    require(offset == len(raw), "ancestor proof has unexpected trailing bytes")


def capture_ancestor_path(repo: Path, base: str, head: str, api) -> list[str]:
    """Find one fixed parent path without retaining its historical trees."""
    if base == head:
        path = [base]
    else:
        graph = {}
        raw = str(api.run_git(repo, ["rev-list", "--ancestry-path", "--parents", f"{head}..{base}"]))
        for line in raw.splitlines():
            row = line.split()
            require(row and all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", item) for item in row)
                    and row[0] not in graph, "ancestor proof commit graph is invalid")
            graph[row[0]] = row[1:]
        queue, child = deque([base]), {base: None}
        while queue and head not in child:
            current = queue.popleft()
            for parent in graph.get(current, []):
                if parent not in child and (parent == head or parent in graph):
                    child[parent] = current
                    queue.append(parent)
        require(head in child, "ancestor proof cannot connect the fixed base and head")
        path, current = [], head
        while current is not None:
            path.append(current)
            current = child[current]
        path.reverse()
    bodies = api.run_git(repo, ["cat-file", "--batch"], binary=True,
                         input_bytes=("\n".join(path) + "\n").encode("ascii"))
    validate_commit_path(bodies, path, "sha1" if len(base) == 40 else "sha256")
    return path


def seal_snapshot(context: Path, repo: dict, api, *, tree_cache=None, extra_commit_objects=()):
    import review_coordinator
    active = review_coordinator.ACTIVE.get()
    with active.packing() if active else nullcontext():
        return _seal_snapshot(context, repo, api, tree_cache=tree_cache,
                              extra_commit_objects=extra_commit_objects)


def parent_patch_index(repo):
    """Only new owned snapshots can supply supplemental parent-patch objects."""
    if "parent_patch_blobs" not in repo:
        return {}
    index = repo["parent_patch_blobs"]
    require(repo.get("snapshot") and index == merge_parent_coverage.patch_blobs(repo),
            "frozen parent patch inventory differs")
    return index


def verify_parent_blobs(context, repo, api):
    index = parent_patch_index(repo)
    if not index:
        return
    directory = evidence_repository(context, repo)
    env = source_environment(context, repo, repo["sources"]["head"], api)
    objects = sorted({oid for rows in index.values() for _, _, oid, _ in rows})
    for start in range(0, len(objects), 256):
        review_runtime.batch_blobs(
            lambda data: api.run_git(directory, ["cat-file", "--batch"], input_bytes=data, binary=True, env=env),
            [(oid, oid) for oid in objects[start:start + 256]], repo["snapshot"]["object_format"])


def _write_pack(api, source, destination, object_ids, object_format, environment):
    """Keep all temporary files on the snapshot volume, even for uncached peers."""
    import review_session
    directory = review_session.filesystem_path(destination) / "objects" / "pack"
    temporary = directory / ".capture.pack"
    index = temporary.with_suffix(".idx")
    reverse = temporary.with_suffix(".rev")
    length = 20 if object_format == "sha1" else 32
    try:
        with temporary.open("xb") as stream:
            api.run_git(source, ["pack-objects", "--stdout"], output_file=stream,
                        input_bytes=("\n".join(sorted(object_ids)) + "\n").encode("ascii"),
                        env=environment)
        with temporary.open("rb") as stream:
            require(stream.read(4) == b"PACK" and temporary.stat().st_size >= 12 + length,
                    "snapshot.invalid-pack: truncated or invalid Git pack")
            stream.seek(-length, os.SEEK_END)
            checksum = stream.read(length).hex()
        # Run indexing inside the new bare repo. Never borrow preview or live objects.
        indexed = api.run_git(destination, ["index-pack", "-o", "objects/pack/.capture.idx",
                                            "objects/pack/.capture.pack"],
                              env={"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"})
        require(indexed.strip() == checksum, "snapshot.invalid-pack: Git index checksum mismatch")
        for path in (temporary, reverse, index):
            if path != reverse or path.exists():
                os.replace(path, directory / ("snapshot-" + checksum + path.suffix))
    except (OSError, api.GitCommandError) as exc:
        import errno
        detail = str(exc).lower()
        number = getattr(exc, "errno", None)
        if number == errno.EXDEV or "improper link" in detail or "cross-device" in detail:
            category = "cross-device"
        elif number == errno.ENAMETOOLONG or getattr(exc, "winerror", None) == 206 or "too long" in detail:
            category = "path-too-long"
        elif isinstance(exc, PermissionError) or "permission denied" in detail or "access is denied" in detail:
            category = "permission-denied"
        elif isinstance(exc, api.GitCommandError) and exc.args_list[0] == "index-pack":
            category = "invalid-pack"
        else:
            category = "pack-failed"
        raise api.ReviewContextError(f"snapshot.{category}: {exc}") from exc
    finally:
        for path in (temporary, index, reverse):
            path.unlink(missing_ok=True)


def _seal_snapshot(context: Path, repo: dict, api, *, tree_cache=None, extra_commit_objects=()):
    """Pack complete captured trees, without copying unrelated commit history."""
    source_repo = Path(repo["path"])
    relative = f"repos/{repo['id']}/snapshot.git"
    destination = safe_path(context, relative)
    object_format = repo.get("_preflight_object_format")
    if object_format is None:
        object_format = str(api.run_git(source_repo, ["rev-parse", "--show-object-format"])).strip()
    require(object_format in ("sha1", "sha256"), "unsupported Git object format")
    api.run_git(context, ["init", "--bare", f"--object-format={object_format}", str(destination)])
    object_ids = set()
    pack_environment = {}
    cache = tree_cache if tree_cache is not None else CaptureTreeCache(context, api)
    for source in repo["sources"].values():
        environment = source_environment(context, repo, source, api)
        # Preview objects borrow the original store, and can read every source.
        if source.get("objects"):
            pack_environment = environment
        object_ids.update((source["ref"], source["tree_sha"]))
        _, objects = cache.inventory(repo, source["tree_sha"], environment)
        object_ids.update(objects)
    # A merge can introduce text that neither parent nor the final head contains.
    # Keep only the missing patch blobs, never the whole intermediate history.
    patch_blobs = merge_parent_coverage.patch_blobs(repo)
    if patch_blobs:
        repo["parent_patch_blobs"] = patch_blobs
        for rows in patch_blobs.values():
            for _, _, oid, _ in rows:
                require(isinstance(oid, str) and re.fullmatch("[a-f0-9]{%d}" % (40 if object_format == "sha1" else 64), oid),
                        "invalid parent patch blob")
                object_ids.add(oid)
    extra = list(extra_commit_objects)
    if extra:
        bodies = api.run_git(source_repo, ["cat-file", "--batch"], binary=True,
                             input_bytes=("\n".join(extra) + "\n").encode("ascii"), env=pack_environment)
        validate_commit_path(bodies, extra, object_format)
        object_ids.update(extra)
    # A normal pack includes its delta bases; no thin pack, alternates or hardlinks.
    _write_pack(api, source_repo, destination, object_ids, object_format, pack_environment)
    repo["snapshot"] = {"policy": SNAPSHOT_POLICY, "git_dir": relative,
                        "captured_at": datetime.now(timezone.utc).isoformat(), "object_format": object_format}
    write_snapshot_refs(context, repo)
    # Resolve every source in the new store as part of the object-closure pass.
    # Preserve input order even for identical commit and tree IDs.
    sources = list(repo["sources"].values())
    for source in sources:
        source["objects"] = relative + "/objects"
    expressions = [f"{source['ref']}^{{tree}}" for source in sources] + sorted(object_ids)
    environment = source_environment(context, repo, sources[0], api)
    checked = str(api.run_git(destination, ["cat-file", "--batch-check"],
                              input_bytes=("\n".join(expressions) + "\n").encode("ascii"),
                              env=environment)).splitlines()
    require(len(checked) == len(expressions), "frozen snapshot object closure is incomplete")
    for source, result in zip(sources, checked):
        fields = result.split()
        require(len(fields) == 3 and fields[:2] == [source["tree_sha"], "tree"] and fields[2].isdigit(),
                "frozen snapshot tree identity mismatch")
    changed_blobs = {row.get(side) for row in repo.get("changed_files", []) for side in ("old_blob", "new_blob")}
    blob_sizes = {}
    for oid, result in zip(expressions[len(sources):], checked[len(sources):]):
        fields = result.split()
        require(len(fields) == 3 and fields[0] == oid and fields[2].isdigit(),
                "frozen snapshot object closure is incomplete")
        if oid in changed_blobs and fields[1] == "blob":
            blob_sizes[oid] = int(fields[2])
    verified_trees = {}
    for source in sources:
        tree = source["tree_sha"]
        if tree not in verified_trees:
            environment = source_environment(context, repo, source, api)
            listing = api.run_git(destination, ["ls-tree", "-r", "-z", tree], binary=True, env=environment)
            verified_trees[tree] = len([entry for entry in listing.split(b"\0") if entry])
        require(verified_trees[tree] == len(source["files"]),
                "frozen snapshot inventory differs")
    verify_parent_blobs(context, repo, api)
    if extra:
        bodies = api.run_git(destination, ["cat-file", "--batch"], binary=True,
                             input_bytes=("\n".join(extra) + "\n").encode("ascii"),
                             env=source_environment(context, repo, next(iter(repo["sources"].values())), api))
        validate_commit_path(bodies, extra, object_format)
    primary = repo["sources"][repo["review_source"]]
    repo["instructions"] = []
    for path in repo_instruction_paths(primary["files"], review_policy.VERSION):
        content = fixed_bytes(context, repo, repo["review_source"], path, api)
        repo["instructions"].append({"repo": repo["id"], "source": repo["review_source"],
                                     "ref": primary["ref"], "path": path,
                                     "sha256": hashlib.sha256(content).hexdigest()})
    return blob_sizes


def instruction_names(version):
    if version in (None, review_policy.LEGACY_VERSION):
        return ("AGENTS.md",)
    require(version in review_policy.SUPPORTED_VERSIONS, "Unsupported frozen review policy")
    return ("AGENTS.override.md", "AGENTS.md")


def repo_instruction_paths(files, version):
    names = instruction_names(version)
    legacy = version in (None, review_policy.LEGACY_VERSION)
    by_directory = {}
    for entry in files:
        if entry["kind"] != "blob" or (not legacy and entry["mode"] not in ("100644", "100755")):
            continue
        path = PurePosixPath(entry["path"])
        if path.name in names and (path.parent not in by_directory or path.name == names[0]):
            by_directory[path.parent] = path.as_posix()
    return sorted(by_directory.values(), key=lambda path: (path.count("/"), path))


def capture_workspace_instructions(context, roots, repositories):
    entries = []
    names = instruction_names(review_policy.VERSION)
    scopes = set(roots)
    for repo in repositories:
        scopes.update(parent for parent in repo.parents if any(parent.is_relative_to(root) for root in roots))
    for root in sorted(scopes):
        if root in repositories:
            continue  # Repo instructions come from committed, fixed trees.
        for name in names:
            path = root / name
            linked = is_link(path)
            if linked and name == "AGENTS.override.md":
                continue
            require(not linked, "linked workspace instruction file")
            if not path.is_file():
                continue
            content = path.read_bytes()
            stored = f"instructions/workspace-{len(entries):03}.md"
            target = safe_path(context, stored)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            entries.append({"path": str(path), "scope": str(root), "stored_path": stored,
                            "sha256": hashlib.sha256(content).hexdigest()})
            break
    return entries


def instructions(context, manifest, repo_id, path, api, *, cache=None):
    repo = repository(manifest, repo_id)
    if path is not None:
        safe_path(context, path)
    entries = []
    workspace_entries = manifest.get("workspace_instructions", [])
    require(isinstance(workspace_entries, list), "workspace instructions must be an array")
    for item in workspace_entries:
        require(isinstance(item, dict) and all(isinstance(item.get(field), str) and item[field]
                for field in ("path", "scope", "stored_path", "sha256")), "invalid workspace instruction metadata")
        if Path(repo["path"]).is_relative_to(Path(item["scope"])):
            raw = safe_path(context, item["stored_path"]).read_bytes()
            require(hashlib.sha256(raw).hexdigest() == item["sha256"], "workspace instruction identity mismatch")
            import review_content
            lines, encoding, lossy = review_content.decode_source(raw, item["path"])
            require(lines is not None, "workspace instruction is binary and cannot guide review")
            visible, redacted = review_content.redact_lines(lines, item["path"])
            ending = "\n" if review_content.has_trailing_newline(raw, encoding) else ""
            entries.append({**item, "content": "\n".join(visible) + ending, "encoding": encoding,
                            "lossy": lossy, "sensitive_values_redacted": redacted})
    repo_entries = repo.get("instructions", [])
    require(isinstance(repo_entries, list), "Repo instructions must be an array")
    if repo.get("snapshot") is not None:
        primary = repo["sources"][repo["review_source"]]
        policy = manifest.get("review_policy", {})
        expected = set(repo_instruction_paths(primary["files"], policy.get("version")))
        require(all(isinstance(item, dict) and item.get("repo") == repo_id
                    and item.get("source") == repo["review_source"] and item.get("ref") == primary["ref"]
                    and isinstance(item.get("path"), str) and isinstance(item.get("sha256"), str)
                    for item in repo_entries), "invalid frozen Repo instruction metadata")
        require(len(repo_entries) == len(expected) and {item["path"] for item in repo_entries} == expected,
                "frozen Repo instruction inventory differs")
    for item in repo_entries:
        parent = PurePosixPath(item["path"]).parent
        if path is None or parent in PurePosixPath(path).parents:
            raw = (cache.read(repo, item["source"], item["path"]) if cache is not None else
                   fixed_bytes(context, repo, item["source"], item["path"], api))
            require(hashlib.sha256(raw).hexdigest() == item["sha256"], "Repo instruction identity mismatch")
            import review_content
            lines, encoding, lossy = review_content.decode_source(raw, item["path"])
            require(lines is not None, "Repo instruction is binary and cannot guide review")
            visible, redacted = review_content.redact_lines(lines, item["path"])
            ending = "\n" if review_content.has_trailing_newline(raw, encoding) else ""
            entries.append({**item, "content": "\n".join(visible) + ending, "encoding": encoding,
                            "lossy": lossy, "sensitive_values_redacted": redacted})
    return {"instructions": entries}


def branch_snapshot(context: Path, repo: dict, args, api, *, tree_cache=None, frozen_refs=None):
    native_args = copy.copy(args)
    repo_path = api.normalize_path(repo["path"])
    native_args.workspace, native_args.workspace_file = str(repo_path), None
    native_args.project = str(repo_path)
    # This call works on one Repo that the workspace pass has already
    # discovered and validated. Scope its proof to that Repo because the
    # original workspace discovery may cover a parent directory.
    native_args._workspace_discovery = (repo_path, None, (repo_path,), (repo_path,), repo_path, None)
    native_args.context_dir = str(safe_path(context, f"repos/{repo['id']}/native"))
    native = api._build_manifest(native_args, frozen_refs=frozen_refs, before_snapshot=repo.get("before"))
    repo["native"] = native
    repo["review_source"] = "head"
    for name, reference in (("head", native["head_sha"]), ("base", native["base_sha"])):
        add_source(context, repo, name, reference, api, tree_cache=tree_cache)
    if native["merge_base"]:
        add_source(context, repo, "merge-base", native["merge_base"], api, tree_cache=tree_cache)
    repo["changed_files"] = [{**c, "source": "head"} for c in native["changed_files"]]
    repo["patches"] = [f"repos/{repo['id']}/native/diff.patch"]
    preview = native.get("merge_preview")
    if preview and preview.get("tree_sha"):
        info = preview["manifest_info"]
        env = {"GIT_OBJECT_DIRECTORY": info["object_directory"],
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": info["alternate_objects"]}
        add_source(context, repo, "merge-preview", preview["tree_sha"], api, env=env, tree_cache=tree_cache)
        repo["changed_files"].extend({**c, "source": "merge-preview"} for c in preview["changed_files"])
        repo["patches"].append(f"repos/{repo['id']}/native/merge-preview.patch")
    final = repo["sources"].get("merge-preview", repo["sources"]["head"])
    effective = [] if final["tree_sha"] == repo["sources"]["base"]["tree_sha"] else repo["changed_files"]
    needed = merge_parent_coverage.required(
        effective, native["merge_commits"],
        {entry["path"] for entry in final["files"] if entry["kind"] == "blob"})
    for view in needed:
        if not view.get("parent_content_available"):
            continue
        parent = view["parent"]
        name = "parent-" + parent
        if name not in repo["sources"]:
            add_source(context, repo, name, parent, api, tree_cache=tree_cache)
    repo["limitations"].extend(native["context_gaps"])
    repo["diff_base"] = native["diff_base"]


def validate_root(path: Path, api) -> Path:
    require(not is_link(path), f"linked Repo root: {path}")
    resolved = path.resolve(strict=True)
    git_root = str(api.run_git(resolved, ["rev-parse", "--show-toplevel"])).strip()
    require(git_root and Path(git_root).resolve() == resolved,
            "Repo path must be its Git root")
    return resolved


def build(args, api) -> dict:
    api.capture_phase("local-preflight")
    declared_root = Path(args.workspace).expanduser().absolute()
    require(not is_link(declared_root), "workspace root cannot be a link or junction")
    root = api.normalize_path(declared_root)
    workspace_file = api.normalize_path(args.workspace_file) if args.workspace_file else None
    discovery = getattr(args, "_workspace_discovery", None)
    workspace_digest = hashlib.sha256(workspace_file.read_bytes()).hexdigest() if workspace_file else None
    if discovery:
        declared, original_file, roots, paths, seed, original_digest = discovery
        require(root == declared and workspace_file == original_file and workspace_digest == original_digest,
                "workspace identity changed during repository discovery")
    else:
        roots = api.workspace_roots(root, workspace_file)
        paths = api.discover_repositories(root, workspace_file, roots=roots, project=args.project)
        seed, _ = api.choose_repository(root, workspace_file, args.project, repositories=paths)
        require(not workspace_file or hashlib.sha256(workspace_file.read_bytes()).hexdigest() == workspace_digest,
                "workspace file changed during repository discovery")
    require(all(not is_link(r) for r in roots), "workspace roots cannot be links or junctions")
    require(all(r.is_dir() for r in roots), "宣告的工作區資料夾不存在，無法確認 Repo 範圍。")
    require(bool(paths), "找不到 Git Repo；請指定正確工作區。")
    require(all(any(p.is_relative_to(r) for r in roots) for p in paths),
            "Repo canonical path escapes the declared workspace roots")
    require(seed in paths, "selected Repo is outside the discovered workspace")
    enabled = len(paths) > 1
    context = Path(args.context_dir)
    manifest = {
        "schema": CONTEXT, "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8],
        "workspace": str(root), "workspace_roots": [str(r) for r in roots],
        "workspace_file": str(workspace_file) if workspace_file else None,
        "workspace_file_sha256": workspace_digest,
        "review_basis": "codex-native", "scope": "group" if enabled else "repo", "target": "branch",
        "extension_enabled": enabled,
        "extension_reason": f"宣告工作區包含 {len(paths)} 個不同的 Git 根目錄。" if enabled else "宣告工作區只有一個 Git 根目錄。",
        "selected_repo": None, "repositories": [], "seed_repos": [], "searches": [],
        "changed_contracts": [], "contract_scope_policy": contract_boundary.V2_POLICY,
        "context_gaps": [], "context_dir": str(context),
        "context_cleanup_required": True, "snapshot_policy": SNAPSHOT_POLICY,
        "workspace_instructions": [], "coverage_policy": "ancestor-noop/v1",
        "network_activity": api.network_activity(),
    }
    import review_coordinator
    active = review_coordinator.ACTIVE.get()
    if active:
        manifest.update(request_id=active.request_id, runtime_root=str(active.root))
    branch_refs = None
    # Check every local root before the selected Repo is allowed to fetch.
    # Peer failures stay visible without changing ownership configuration.
    for index, candidate in enumerate(paths):
        record = {"id": f"repo-{index:03}", "name": candidate.name, "path": str(candidate),
                  "role": "seed" if candidate == seed else "candidate", "sources": {},
                  "changed_files": [], "patches": [], "limitations": [], "state": "captured"}
        manifest["repositories"].append(record)
        if candidate == seed:
            manifest["selected_repo"] = record["id"]
            manifest["seed_repos"] = [record["id"]]
        try:
            actual = validate_root(candidate, api)
            object_format = str(api.run_git(actual, ["rev-parse", "--show-object-format"])).strip()
            require(object_format in ("sha1", "sha256"), "unsupported Git object format")
            api.validate_snapshot_pack_path(actual, context, record["id"], object_format=object_format)
            record["_preflight_object_format"] = object_format
            record["head_sha"] = api.verified_commit(actual, "HEAD")
            if candidate != seed:
                require(record["head_sha"], "related Repo has no HEAD commit")
            record["refs_pinned_at"] = datetime.now(timezone.utc).isoformat()
        except (ValueError, OSError, api.ReviewContextError) as exc:
            if candidate == seed:
                raise
            record["state"] = "error"
            record["review_source"] = "head"
            record["instructions"] = []
            record["limitations"].append(str(exc))
    api.capture_phase("output-preflight")
    require(not any(context.resolve().is_relative_to(path.resolve()) for path in paths),
            "--context-dir must be outside every repository")
    manifest["workspace_instructions"] = capture_workspace_instructions(context, roots, paths)
    for record in manifest["repositories"]:
        if record["state"] == "error":
            continue
        try:
            safe_path(context, f"repos/{record['id']}").mkdir(parents=True)
            if record["id"] == manifest["selected_repo"]:
                safe_path(context, f"repos/{record['id']}/native").mkdir()
                record["before"] = api.snapshot(Path(record["path"]))
        except (ValueError, OSError, api.ReviewContextError) as exc:
            if record["id"] == manifest["selected_repo"]:
                raise
            record["state"] = "error"
            record["review_source"] = "head"
            record["instructions"] = []
            record["limitations"].append(str(exc))
    branch_refs = api.pin_branch_refs(seed, args)
    manifest["network_activity"] = api.network_activity()
    if active:
        manifest["sync_activity"] = [{k: v for k, v in item.items() if k != "receipt"}
                                     for item in active.syncs]
    selected = next(record for record in manifest["repositories"] if record["id"] == manifest["selected_repo"])
    selected["refs_pinned_at"] = datetime.now(timezone.utc).isoformat()
    manifest["refs_pinned_at"] = datetime.now(timezone.utc).isoformat()
    # All branch/peer object IDs are now fixed; sealing stays offline.
    api.capture_phase("snapshot-capture")
    selected_sizes = {}
    def capture_record(record):
        """Capture one already pinned Repo into its private evidence directory."""
        candidate = actual = Path(record["path"])
        tree_cache = CaptureTreeCache(context, api)
        if candidate != seed and not active:
            record["before"] = api.snapshot(actual)
        if candidate == seed:
            branch_snapshot(context, record, args, api, tree_cache=tree_cache, frozen_refs=branch_refs)
            native = record["native"]
            preview = native.get("merge_preview", {})
            if (native["head_sha"] == native["merge_base"] and not native["changed_files"]
                    and preview.get("status") == "clean"
                    and preview.get("tree_sha") == record["sources"]["base"]["tree_sha"]):
                api.capture_phase("ancestor-proof")
                record["ancestor_path"] = capture_ancestor_path(actual, native["base_sha"], native["head_sha"], api)
                api.capture_phase("snapshot-capture")
        else:
            record["review_source"] = "head"
            def build_peer():
                add_source(context, record, "head", record["head_sha"], api, tree_cache=tree_cache)
                seal_snapshot(context, record, api, tree_cache=tree_cache)
            if active:
                record["_pack_cache_hit"] = active.peer(context, record, api, build_peer)
            else:
                add_source(context, record, "head", record["head_sha"], api, tree_cache=tree_cache)
        # Coordinated peers are read exclusively by their already pinned
        # commit. Their working tree/index and later HEAD cannot select
        # evidence; sealing independently checks the copied object closure.
        # Keep the original live-tree drift checks for the legacy CLI.
        if candidate != seed and not active:
            require(record["before"] == api.snapshot(actual), "Repo changed during capture; rebuild context")
        if candidate == seed or not active:
            sizes = seal_snapshot(context, record, api, tree_cache=tree_cache,
                                  extra_commit_objects=record.get("ancestor_path", ()))
            if candidate == seed:
                selected_sizes.update(sizes)

    def peer_outcome(record):
        try:
            capture_record(record)
        except (ValueError, OSError, api.ReviewContextError) as exc:
            return exc
        return None

    selected_outcome = peer_outcome(selected)
    if selected_outcome:
        raise selected_outcome
    peers = [record for record in manifest["repositories"]
             if record["id"] != selected["id"] and record["state"] != "error"]
    outcomes = []
    if active and len(peers) > 1:
        # Each worker owns one Repo record, tree cache and evidence directory.
        # The selected Repo and every peer HEAD were fixed before this pool runs.
        with ThreadPoolExecutor(max_workers=min(2, len(peers)), thread_name_prefix="review-snapshot") as pool:
            futures = []
            for record in peers:
                worker_context = contextvars.copy_context()
                futures.append(pool.submit(worker_context.run, peer_outcome, record))
            outcomes = [future.result() for future in futures]
    else:
        outcomes = [peer_outcome(record) for record in peers]
    for record, outcome in zip(peers, outcomes):
        cache_hit = record.pop("_pack_cache_hit", False)
        if active and cache_hit:
            active.pack_hits += 1
        if outcome is not None:
            record["state"] = "error"
            record["review_source"] = "head"
            # A failed candidate has no sealed evidence; never expose borrowed
            # partial sources as if they were an old, live-backed v3 context.
            record["sources"] = {}
            record["instructions"] = []
            record.pop("snapshot", None)
            record["limitations"].append(str(outcome))
    for record in manifest["repositories"]:
        record.pop("_preflight_object_format", None)
        manifest["context_gaps"].extend(f"{record['id']}: {gap}" for gap in record["limitations"])
    api.capture_phase("manifest-finalize")
    manifest["required_coverage"] = required_coverage(manifest)
    manifest["boundary_changes"] = contract_boundary.changes(manifest)
    selected = repository(manifest, manifest["selected_repo"])
    native = selected["native"]
    final = selected["sources"].get("merge-preview", selected["sources"]["head"])
    effective = [] if final["tree_sha"] == selected["sources"]["base"]["tree_sha"] else selected["changed_files"]
    manifest["merge_parent_policy"] = merge_parent_coverage.POLICY
    manifest["required_merge_views"] = merge_parent_coverage.required(effective, native["merge_commits"],
        {entry["path"] for entry in final["files"] if entry["kind"] == "blob"})
    manifest["context_complete"] = not manifest["context_gaps"]
    import review_dependencies

    manifest["dependency_no_fetch"] = args.no_fetch
    manifest["review_policy"] = {"version": review_policy.VERSION}
    if review_policy.requires_coverage(manifest):
        manifest["coverage_requirements"] = review_coverage.capture(context, manifest, api, blob_sizes=selected_sizes)
        if active and manifest["required_coverage"]:
            import review_finding
            manifest["finding_anchors"] = review_finding.capture_index(context, manifest, selected, api, selected_sizes)
    if getattr(args, "_comparison_base", None):
        manifest["comparison_base"] = args._comparison_base
    manifest["dependency_candidates"] = review_dependencies.candidates(context, manifest, api)
    if review_policy.requires_web_evidence(manifest):
        import review_web
        manifest["web_search_plan"] = review_web.capture(context, manifest, api)
    review_policy.capture(context, manifest)
    manifest["capture_completed_at"] = datetime.now(timezone.utc).isoformat()
    save(context, manifest)
    return manifest

def ancestor_noop(manifest: dict) -> bool:
    """Recognize an already-contained head without trusting an authored flag."""
    if "coverage_policy" not in manifest:
        return False  # Existing v3 contexts keep their original coverage contract.
    policy = manifest["coverage_policy"]
    require(policy == COVERAGE_POLICY, "unsupported coverage policy")
    selected = [repo for repo in manifest["repositories"] if repo["id"] == manifest["selected_repo"]]
    require(len(selected) == 1, "coverage policy needs one selected Repo")
    repo = selected[0]
    require(repo.get("state") == "captured", "coverage policy needs a captured selected Repo")
    native, sources = repo.get("native"), repo.get("sources")
    require(isinstance(native, dict) and isinstance(sources, dict), "coverage policy needs captured branch metadata")
    for name, key in (("base", "base_sha"), ("head", "head_sha"), ("merge-base", "merge_base")):
        source = sources.get(name)
        reference = native.get(key)
        require(isinstance(reference, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", reference)
                and isinstance(source, dict) and source.get("ref") == reference,
                "coverage policy branch identity differs: " + name)
    require(repo.get("diff_base") == native.get("diff_base") == native["merge_base"],
            "coverage policy comparison baseline differs")
    preview = native.get("merge_preview")
    require(isinstance(preview, dict) and preview.get("status") in ("clean", "conflicts", "unavailable"),
            "coverage policy needs a merge preview outcome")
    status, tree = preview["status"], preview.get("tree_sha")
    if status in ("clean", "conflicts"):
        require(type(preview.get("exit_code")) is int and preview["exit_code"] == (0 if status == "clean" else 1),
                "coverage policy preview outcome differs")
        source = sources.get("merge-preview")
        require(isinstance(tree, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree)
                and isinstance(source, dict) and source.get("ref") == source.get("tree_sha") == tree,
                "coverage policy preview tree identity differs")
    else:
        require(tree is None and "merge-preview" not in sources,
                "unavailable merge preview exposes a tree")
    if native["head_sha"] != native["merge_base"]:
        return False
    require(native.get("changed_files") == [], "ancestor head has inconsistent committed changes")
    require(isinstance(repo.get("changed_files"), list)
            and all(isinstance(change, dict) and change.get("source") == "merge-preview"
                    for change in repo["changed_files"]),
            "ancestor coverage exposes inconsistent head changes")
    if status != "clean":
        return False
    require(tree == sources["base"].get("tree_sha"), "ancestor preview differs from the base tree")
    if not (native.get("context_complete") is True and native.get("review_complete") is True
            and not (repo.get("limitations") or native.get("context_gaps") or native.get("review_limitations"))):
        return False
    workspace_gaps = manifest.get("context_gaps")
    other_repo_prefixes = tuple(
        f"{candidate['id']}: " for candidate in manifest["repositories"] if candidate["id"] != repo["id"])
    if not isinstance(workspace_gaps, list) or not all(
            isinstance(gap, str) and gap.startswith(other_repo_prefixes) for gap in workspace_gaps):
        return False
    path = repo.get("ancestor_path")
    require(isinstance(path, list) and path
            and all(isinstance(reference, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", reference)
                    for reference in path) and len(path) == len(set(path))
            and path[0] == native["base_sha"] and path[-1] == native["head_sha"],
            "ancestor coverage needs a fixed base-to-head commit path")
    return True


def required_coverage(manifest: dict) -> list[dict]:
    if ancestor_noop(manifest):
        return []
    required = []
    seen = set()
    for repo in manifest["repositories"]:
        if repo["id"] not in manifest["seed_repos"]:
            continue
        for change in repo["changed_files"]:
            for path in dict.fromkeys([change["path"], change.get("old_path")]):
                if path:
                    key = repo["id"], change["source"], path
                    if key not in seen:
                        seen.add(key)
                        required.append({"repo": repo["id"], "source": change["source"], "path": path})
    return required


def contract_rows(manifest):
    values = manifest.get("changed_contracts", [])
    require(isinstance(values, list), "changed contracts must be an array")
    return {c["id"]: c for c in values}


def contract_comparison_reads(manifest, contract, cache):
    """Prefetch both sides needed for decoded contract coordinates in one cat-file."""
    if (not review_policy.requires_verified_evidence(manifest) or not isinstance(contract, dict)
            or contract.get("parent_ids") or not manifest.get("extension_enabled")):
        return []
    root = contract.get("root")
    if not isinstance(root, dict) or root not in manifest["required_coverage"]:
        return []
    repo = repository(manifest, root["repo"])
    before = "head" if root["source"] == "merge-preview" else "merge-base"
    requests = []
    for name in (before, root["source"]):
        entries = cache.index.entries(repo["sources"][name], root["path"])
        if len(entries) == 1 and entries[0]["kind"] == "blob":
            requests.append({**root, "source": name})
    return requests


def validate_contract(context, manifest, item, api, *, cache=None, new_registration=False):
    """Anchor reviewer-selected contracts before searching their names or aliases."""
    require(manifest.get("schema") == CONTEXT, "contract registration needs context v3")
    require(manifest.get("extension_enabled") is True, "contract registration applies only to multi-Repo extension")
    require(isinstance(item, dict), "contract must be an object")
    active_boundary = contract_boundary.enabled(manifest, require)
    search_scope = item.get("search_scope", "workspace")
    if active_boundary:
        if new_registration and manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY:
            require("search_scope" in item,
                    "new boundary-contracts/v2 contracts must declare search_scope explicitly")
        require(isinstance(search_scope, str) and search_scope in contract_boundary.SCOPES,
                "invalid contract search_scope")
        if search_scope == "identified-repos":
            require(manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY,
                    "identified-repos scope requires boundary-contracts/v2")
            candidates = item.get("candidate_repos")
            known = {row.get("id") for row in manifest.get("repositories", []) if isinstance(row, dict)}
            require(isinstance(candidates, list)
                    and all(isinstance(candidate, str) for candidate in candidates)
                    and len(candidates) == len(set(candidates))
                    and all(candidate in known for candidate in candidates),
                    "identified-repos scope needs unique captured candidate_repos IDs")
        else:
            require("candidate_repos" not in item,
                    "candidate_repos is only valid with identified-repos scope")
    contracts = contract_rows(manifest)
    identifier = item.get("id")
    require(isinstance(identifier, str) and identifier and identifier not in contracts, "duplicate/empty contract ID")
    require(item.get("kind") in ("api", "event", "package", "data", "table", "config", "behavior"), "invalid contract kind")
    require(isinstance(item.get("symbol"), str) and item["symbol"], "contract symbol is required")
    root = item.get("root")
    require(root in manifest["required_coverage"], "contract root must identify a selected change")
    parents = item.get("parent_ids", [])
    require(isinstance(parents, list) and len(set(parents)) == len(parents) and all(p in contracts for p in parents),
            "parent contracts must already be registered")
    require(all(contracts[p]["root"] == root for p in parents), "propagated contract root differs from its parents")
    evidence = item.get("evidence")
    require(isinstance(evidence, dict), "contract needs one frozen evidence anchor; evidence must be an object, not an array")
    repo = repository(manifest, evidence.get("repo"))
    if search_scope == "identified-repos":
        require(repo["id"] not in item["candidate_repos"],
                "identified candidate_repos must exclude the contract's evidence Repo")
    source, path = evidence.get("source"), evidence.get("path")
    require(source in repo["sources"] and evidence.get("ref") == repo["sources"][source]["ref"], "contract source identity differs")
    if review_policy.requires_verified_evidence(manifest):
        cache = cache or FixedSourceCache(context, api)
        try:
            cache.prefetch(manifest, contract_comparison_reads(manifest, item, cache))
        except (ValueError, KeyError, TypeError, OSError, api.ReviewContextError):
            pass  # The ordinary reads below recheck each object and report the precise error.
    raw = cache.read(repo, source, path) if cache is not None else fixed_bytes(context, repo, source, path, api)
    import review_content
    lines, encoding, lossy = review_content.decode_source(raw, path)
    require(lines is not None, "contract anchor must be readable text; binary content cannot anchor a contract")
    require(not lossy, "contract anchor cannot use lossy decoding; record the source as a review gap")
    start, end = evidence.get("line_start"), evidence.get("line_end")
    require(type(start) is int and type(end) is int and 1 <= start <= end <= len(lines), "invalid contract line interval")
    text = "\n".join(lines[start-1:end])
    require(item["symbol"] in text, "contract symbol must occur in its frozen anchor")
    if not parents:
        from workspace_report import location
        from review_validation import contract_anchor_sources
        key = location(root)
        require(evidence["repo"] == root["repo"] and path == root["path"] and
                source in contract_anchor_sources(repo, key), "initial contract anchor must cover its changed root")
        from review_finding import change_spans, git_spans
        changes = cache or FixedSourceCache(context, api)
        before = "head" if root["source"] == "merge-preview" else "merge-base"
        if review_policy.requires_verified_evidence(manifest):
            hunks = change_spans(changes, repo, before, root["source"], path, path)
            require(hunks is not None, "cannot align changed lines to a lossless frozen source")
        else:
            # Historical registrations were checked in Git's LF coordinates.
            baseline = repo["sources"]["head"]["ref"] if before == "head" else repo["diff_base"]
            hunks = git_spans(changes.changed_patch(repo, root["source"], baseline, path))
        if source != root["source"]:
            removed = [h[:2] for h in hunks]
            require(any(count > 0 and item["symbol"] in "\n".join(
                        lines[max(start, first) - 1:min(end, first + count - 1)])
                        for first, count in removed if first <= end and start <= first + count - 1),
                    "comparison-left contract symbol must occur in removed lines")
        if hunks:
            side = 2 if source == root["source"] else 0
            intervals = [h[side:side + 2] for h in hunks]
            require(any(count > 0 and first <= end and start <= first + count - 1 for first, count in intervals),
                    "initial contract anchor must overlap the actual changed lines")
    terms = item.get("search_terms")
    require(isinstance(terms, list) and terms and all(isinstance(t, dict) and
            isinstance(t.get("query"), str) and t["query"] and isinstance(t.get("reason"), str) and
            t["reason"].strip() for t in terms), "contract search terms need query and relevance reason")
    require(len({t["query"] for t in terms}) == len(terms) and item["symbol"] in {t["query"] for t in terms},
            "search terms need the exact symbol and unique queries")
    if search_scope == "identified-repos":
        require(len(terms) >= 2, "identified-repos scope needs two evidence-based contract terms")
    for term in terms:
        if term["query"] in text:
            continue
        alias = term.get("evidence")
        require(isinstance(alias, dict), "alternate query needs a frozen alias/wrapper evidence anchor")
        alias_repo = repository(manifest, alias.get("repo"))
        alias_source = alias.get("source")
        require(alias_source in alias_repo["sources"] and alias.get("ref") == alias_repo["sources"][alias_source]["ref"],
                "alias source identity differs")
        alias_raw = (cache.read(alias_repo, alias_source, alias.get("path")) if cache is not None else
                     fixed_bytes(context, alias_repo, alias_source, alias.get("path"), api))
        alias_lines, alias_encoding, alias_lossy = review_content.decode_source(alias_raw, alias.get("path", ""))
        require(alias_lines is not None, "alias anchor must be readable text")
        require(not alias_lossy, "alias anchor cannot use lossy decoding")
        first, last = alias.get("line_start"), alias.get("line_end")
        require(type(first) is int and type(last) is int and 1 <= first <= last <= len(alias_lines) and
                term["query"] in "\n".join(alias_lines[first-1:last]), "alternate query must occur in frozen alias evidence")
    value = {**item, "parent_ids": parents, "anchor_sha256": hashlib.sha256(raw).hexdigest()}
    return value


def register_contract(context, manifest, item, api, *, cache=None):
    review_policy.require_supported_evidence(manifest)
    value = validate_contract(context, manifest, item, api, cache=cache, new_registration=True)
    manifest["changed_contracts"].append(value)
    save(context, manifest)
    return value


def batch_register_contract(context, manifest, requests, api):
    review_policy.require_supported_evidence(manifest)
    require(isinstance(requests, list), "batch requests must be an array")
    values = []
    for item in requests:
        values.append(register_contract(context, manifest, item, api))
    return {"contracts": values}


def search_repositories(manifest, query, repo_ids=None, source_name=None, contract_id=None, change_id=None):
    """Resolve and validate scope before either speculative or actual Git work."""
    require(isinstance(query, str) and bool(query), "search query must be nonempty")
    require(repo_ids is None or isinstance(repo_ids, list) and all(isinstance(r, str) for r in repo_ids),
            "search repo must be an array of Repo IDs")
    change = None
    if change_id is not None:
        require(manifest.get("contract_scope_policy") == contract_boundary.V2_POLICY and contract_id is None,
                "change searches require boundary-contracts/v2 and no contract")
        change = next((row for row in contract_boundary.changes(manifest) if row["id"] == change_id), None)
        require(change is not None, "unknown change_id")
    if manifest.get("extension_enabled") is True and change is None:
        require(contract_id in contract_rows(manifest), "Group searches require a registered --contract")
    contract = None
    if contract_id is not None:
        contract = contract_rows(manifest).get(contract_id)
        require(contract and query in {t["query"] for t in contract["search_terms"]},
                "search query is unrelated to the registered contract")
    contract_scope = contract_boundary.scope(manifest, contract) if contract else None
    local_owner = contract["evidence"]["repo"] if contract_scope == "repo-local" else None
    identified_owner = contract["evidence"]["repo"] if contract_scope == "identified-repos" else None
    identified_repos = contract.get("candidate_repos", []) if identified_owner else []
    selected = repo_ids or ([change["root"]["repo"]] if change else
                            [local_owner] if local_owner else
                            [identified_owner, *identified_repos] if identified_owner else
                            [r["id"] for r in manifest["repositories"]])
    require(not change or selected == [change["root"]["repo"]], "change search must stay in its own Repo")
    require(not local_owner or selected == [local_owner], "repo-local searches use only their evidence Repo")
    require(len(selected) == len(set(selected)), "duplicate search Repo IDs")
    if identified_owner:
        allowed = {identified_owner, *identified_repos}
        require(all(repo_id in allowed for repo_id in selected),
                "identified-repos search is limited to its evidence Repo and candidate_repos")
    for repo_id in selected:
        repository(manifest, repo_id)
    return selected


def search(context: Path, manifest: dict, query: str, repo_ids: list[str] | None, api, source_name=None,
           contract_id=None, *, cache=None, change_id=None) -> dict:
    review_policy.require_supported_evidence(manifest)
    selected = search_repositories(manifest, query, repo_ids, source_name, contract_id, change_id)
    results = []
    for repo_id in selected:
        import review_coordinator
        active = review_coordinator.ACTIVE.get()
        if active:
            active.check()
        repo = repository(manifest, repo_id)
        name = source_name or repo.get("review_source")
        record = {"id": f"S-{len(manifest['searches']) + 1:04}", "repo": repo_id, "source": name,
                  "query": query, "contract_id": contract_id, "matches": [], "status": "complete",
                  "sensitive_values_redacted": False, "lossy": False}
        if change_id is not None:
            record["change_id"] = change_id
        public = {}
        try:
            source = repo["sources"][name]
            if cache is None:
                cache = FixedSearchCache(context, api, legacy=not review_policy.requires_verified_evidence(manifest))
            original, public = review_search.evaluate(cache, manifest, repo, name, query)
            record.update(original, ref=source["ref"], lossy=public["lossy"],
                          sensitive_values_redacted=public["sensitive_values_redacted"])
            # Preserve the public/ledger equality of ordinary searches. Never
            # mark a raw ledger as display-safe if it contains withheld text.
            if original["output"] == public["output"] and original["matches"] == public["matches"]:
                record["display_policy"] = public["display_policy"]
            if record["lossy"] or public.get("incomplete"):
                record.update(status="unresolved", reason="Some fixed text or native matches could not be verified.")
        except (KeyError, ValueError, api.ReviewContextError) as exc:
            record.update(status="unresolved", reason=str(exc))
        visible = {**record, **public}
        manifest["searches"].append(record)
        results.append(visible)
    save(context, manifest)
    return {"searches": results}


def read_bounds(line_start, line_end):
    if line_start is None and line_end is None:
        return
    require(type(line_start) is int and type(line_end) is int,
            "line_start and line_end must be supplied together as integers")
    require(1 <= line_start <= line_end,
            "line range must satisfy 1 <= line_start <= line_end")


def hunk_bounds(hunk):
    require(isinstance(hunk, dict) and set(hunk) == {"line_start", "line_end"}
            and type(hunk["line_start"]) is int and type(hunk["line_end"]) is int,
            "hunk needs integer line_start and line_end")
    start, end = hunk["line_start"], hunk["line_end"]
    read_bounds(start, end)
    return start, end


def read(context: Path, manifest: dict, repo_id: str, path: str, api, source_name=None, *, cache=None,
         line_start=None, line_end=None, around_line=None, context_lines=20, hunk=None) -> dict:
    require(isinstance(repo_id, str) and bool(repo_id) and path, "read needs one --repo and --path")
    read_bounds(line_start, line_end)
    if hunk is not None:
        require(line_start is None and around_line is None and context_lines == 20,
                "hunk cannot accompany explicit read bounds")
        hunk_start, hunk_end = hunk_bounds(hunk)
    repo = repository(manifest, repo_id)
    name = source_name or repo["review_source"]
    content = cache.read(repo, name, path) if cache is not None else fixed_bytes(context, repo, name, path, api)
    import review_content
    digest = hashlib.sha256(content).hexdigest()
    display = getattr(cache, "display_cache", None)
    if not isinstance(display, review_content.DisplayCache):
        display = review_content.DisplayCache(0)
    lines, encoding, lossy, redacted = display.display(content, path, digest)
    result = {"repo": repo["id"], "source": name, "ref": repo["sources"][name]["ref"], "path": path,
              "sha256": digest, "byte_size": len(content),
              "encoding": encoding, "lossy": lossy, "content_available": lines is not None}
    if lines is None:
        result.update(binary=True, lines=[], total_lines=None)
        if hunk is not None:
            result["hunk_fallback"] = "binary-source"
        return result
    visible = lines
    result["sensitive_values_redacted"] = redacted
    result["binary"] = False
    if hunk is not None:
        from review_hunks import CONTEXT_LINES

        if lossy or not review_content.git_aligned(content, encoding, lines):
            result["hunk_fallback"] = "source-line-numbering"
        elif hunk_end > len(lines):
            result["hunk_fallback"] = "hunk-outside-source"
        else:
            line_start = max(1, hunk_start - CONTEXT_LINES)
            line_end = min(len(lines), hunk_end + CONTEXT_LINES)
    if around_line is not None:
        require(line_start is None and line_end is None, "around_line cannot accompany exact bounds")
        require(type(around_line) is int and around_line >= 1 and type(context_lines) is int
                and context_lines >= 0, "around_line/context_lines must be nonnegative integer bounds")
        result.update(requested_line=around_line, total_lines=len(lines))
        if lines:
            center = min(around_line, len(lines))
            line_start, line_end = max(1, center - context_lines), min(len(lines), center + context_lines)
    if line_start is not None:
        require(line_end <= len(lines), f"line_end exceeds fixed file line count ({len(lines)})")
        result.update(line_start=line_start, line_end=line_end, total_lines=len(lines))
        result["lines"] = [{"line": i, "text": visible[i - 1]} for i in range(line_start, line_end + 1)]
    else:
        result["lines"] = [{"line": i, "text": text} for i, text in enumerate(visible, 1)]
    return result


def validate_read_request(request):
    require(isinstance(request, dict), "batch request must be an object")
    require(set(request) <= {"repo", "source", "path", "line_start", "line_end", "around_line", "context_lines", "hunk"},
            "unknown batch-read request argument")
    require(request.get("source") is None or isinstance(request["source"], str), "source must be text")
    if "hunk" in request:
        require(not ({"line_start", "line_end", "around_line", "context_lines"} & request.keys()),
                "hunk cannot accompany explicit read bounds")
        hunk_bounds(request["hunk"])
    require(("line_start" in request) == ("line_end" in request),
            "line_start and line_end must be supplied together as integers")
    if "line_start" in request:
        require(type(request["line_start"]) is int and type(request["line_end"]) is int,
                "line_start and line_end must be supplied together as integers")
        read_bounds(request["line_start"], request["line_end"])


def batch_read(context: Path, manifest: dict, requests: list[dict], api) -> dict:
    require(isinstance(requests, list), "batch requests must be an array")
    results = []
    cache = FixedSourceCache(context, api)
    for request in requests:
        validate_read_request(request)
    # Preserve ordered failure behavior: prefetch only the valid prefix.
    prefix = []
    for request in requests:
        try:
            repo = repository(manifest, request.get("repo"))
            source = repo["sources"][request.get("source") or repo["review_source"]]
            require(any(entry["path"] == request.get("path") and entry["kind"] == "blob" for entry in source["files"]), "path is not a fixed blob")
            prefix.append(request)
        except (ValueError, KeyError):
            break
    cache.prefetch(manifest, prefix)
    for request in requests:
        results.append(read(context, manifest, request.get("repo"), request.get("path"), api,
                            request.get("source"), cache=cache,
                            line_start=request.get("line_start"), line_end=request.get("line_end"),
                            around_line=request.get("around_line"), context_lines=request.get("context_lines", 20),
                            hunk=request.get("hunk")))
    return {"reads": results}


def batch_search(context: Path, manifest: dict, requests: list[dict], api) -> dict:
    review_policy.require_supported_evidence(manifest)
    require(isinstance(requests, list), "batch requests must be an array")
    results = []
    cache = FixedSearchCache(context, api, legacy=not review_policy.requires_verified_evidence(manifest))
    candidates = []
    for request in requests:
        try:
            require(isinstance(request, dict), "batch request must be an object")
            require(set(request) <= {"repo", "source", "query", "contract", "change_id"}, "unknown batch-search request argument")
            selected = search_repositories(manifest, request.get("query"), request.get("repo"),
                                           request.get("source"), request.get("contract"), request.get("change_id"))
            for repo_id in selected:
                repo = repository(manifest, repo_id)
                require((request.get("source") or repo.get("review_source")) in repo["sources"], "unknown search source")
                candidates.append({"repo": repo_id, "source": request.get("source") or repo["review_source"],
                                   "query": request["query"]})
        except (ValueError, KeyError, TypeError):
            break  # Only prefetch the valid ordered prefix.
    cache.prefetch(manifest, candidates)
    for request in requests:
        require(isinstance(request, dict), "batch request must be an object")
        require(set(request) <= {"repo", "source", "query", "contract", "change_id"}, "unknown batch-search request argument")
        repos = request.get("repo")
        require(repos is None or isinstance(repos, list) and all(isinstance(r, str) for r in repos),
                "search repo must be an array of Repo IDs")
        require(request.get("query") is None or isinstance(request["query"], str), "search query must be text")
        require(request.get("source") is None or isinstance(request["source"], str), "source must be text")
        require(request.get("contract") is None or isinstance(request["contract"], str), "contract must be text")
        value = search(context, manifest, request.get("query"), repos, api,
                       request.get("source"), request.get("contract"), cache=cache, change_id=request.get("change_id"))
        results.extend(value["searches"])
    return {"searches": results}


def ordered_step(context, manifest, operations, api, *, on_progress=None, commit=None):
    """Allowlisted composition of existing handlers, with idempotent checkpoints."""
    review_policy.require_supported_evidence(manifest)
    if not isinstance(operations, list) or not operations:
        return {"operations": [], "complete": False, "next_index": 0,
                "error": "operations must be a nonempty array"}
    content = FixedSourceCache(context, api)
    searches = FixedSearchCache(context, api, persistent=True, legacy=not review_policy.requires_verified_evidence(manifest))
    results = []
    search_requests = []
    checkpoints = manifest.get("operations", {})
    def already_checkpointed(operation):
        return (isinstance(operation, dict) and isinstance(operation.get("id"), str)
                and operation["id"] in checkpoints)
    for operation in operations:
        if isinstance(operation, dict) and operation.get("op") == "register-contract" and not already_checkpointed(operation):
            break  # A later search must resolve against the newly registered contract.
        if (not isinstance(operation, dict) or operation.get("op") != "search"
                or already_checkpointed(operation)):
            continue
        try:
            require(set(operation) <= {"id", "op", "repo", "source", "query", "contract", "change_id"}, "unknown search argument")
            selected = search_repositories(manifest, operation.get("query"), operation.get("repo"),
                                           operation.get("source"), operation.get("contract"), operation.get("change_id"))
            for repo_id in selected:
                repo = repository(manifest, repo_id)
                require((operation.get("source") or repo.get("review_source")) in repo["sources"], "unknown search source")
                search_requests.append({"repo": repo_id, "source": operation.get("source") or repo["review_source"],
                                        "query": operation.get("query")})
        except (ValueError, KeyError, TypeError):
            break
    if on_progress:
        on_progress("prefetch-searches", 0, len(operations), None)
    searches.prefetch(manifest, search_requests)
    if on_progress:
        on_progress("prefetch-searches-complete", 0, len(operations), None)
    # Speculatively batch known fixed reads. Errors are evaluated again at their
    # ordered position, so a later malformed read cannot discard a valid prefix.
    requests = []
    for operation in operations:
        if (isinstance(operation, dict) and operation.get("op") == "register-contract"
                and not already_checkpointed(operation)):
            try:
                requests.extend(contract_comparison_reads(manifest, operation.get("contract"), content))
            except (ValueError, KeyError, TypeError, OSError):
                pass  # Validate the contract at its actual position.
        if (isinstance(operation, dict) and operation.get("op") == "read"
                and not already_checkpointed(operation)):
            args = {k: v for k, v in operation.items() if k not in ("id", "op")}
            try:
                validate_read_request(args)
                item = repository(manifest, args.get("repo"))
                content._source_key(item, args.get("source") or item["review_source"], args["path"])
                requests.append(args)
            except (ValueError, KeyError, TypeError, OSError):
                pass
    try:
        if on_progress:
            on_progress("prefetch-reads", 0, len(operations), None)
        content.prefetch(manifest, requests)
        if on_progress:
            on_progress("prefetch-reads-complete", 0, len(operations), None)
    except (ValueError, KeyError, TypeError, OSError, api.ReviewContextError):
        content = FixedSourceCache(context, api)
    batch_result = None

    def commit_result(location, pending_manifest):
        if batch_result is not None:
            commit(location, pending_manifest, batch_result)

    with review_runtime.batch_manifest(context, manifest, commit=commit_result if commit is not None else None):
        for index, operation in enumerate(operations):
            contracts_before, searches_before = len(manifest["changed_contracts"]), len(manifest["searches"])
            new_operation, identifier = False, None
            try:
                if on_progress:
                    on_progress("operation", index, len(operations), operation)
                import review_coordinator
                active = review_coordinator.ACTIVE.get()
                if active:
                    active.check()
                require(isinstance(operation, dict), "operation must be an object")
                identifier = operation.get("id")
                require(isinstance(identifier, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier)),
                        "operation needs a unique id (letters, digits, underscore or hyphen)")
                fingerprint = review_coordinator.digest(operation)
                checkpoint = manifest.setdefault("operations", {}).get(identifier)
                if checkpoint:
                    legacy = hashlib.sha256(review_runtime.canonical(operation)).hexdigest()
                    require(checkpoint["fingerprint"] in (fingerprint, legacy), "operation id already has different input")
                    result = review_runtime.load_view(context, checkpoint["artifact"])
                    if on_progress:
                        on_progress("operation-complete", index + 1, len(operations), operation)
                    results.append({"id": identifier, "reused": True, "result": result})
                    continue
                new_operation = True
                kind = operation.get("op")
                args = {k: v for k, v in operation.items() if k not in ("id", "op")}
                if kind == "read":
                    validate_read_request(args)
                    content.prefetch(manifest, [args])
                    result = read(context, manifest, args.get("repo"), args.get("path"), api,
                                  args.get("source"), cache=content,
                                  line_start=args.get("line_start"), line_end=args.get("line_end"),
                                   around_line=args.get("around_line"), context_lines=args.get("context_lines", 20),
                                   hunk=args.get("hunk"))
                elif kind == "dependency-web-search":
                    import review_web
                    require(set(args) <= {"items"}, "unknown dependency lookup argument")
                    result = review_web.execute(context, manifest, args.get("items", []), api)
                elif kind == "register-contract":
                    require(set(args) == {"contract"}, "register-contract needs contract")
                    result = register_contract(context, manifest, args["contract"], api, cache=content)
                elif kind == "search":
                    require(set(args) <= {"query", "repo", "source", "contract", "change_id"}, "unknown search argument")
                    require(args.get("repo") is None or isinstance(args["repo"], list), "search repo must be an array")
                    result = search(context, manifest, args.get("query"), args.get("repo"), api,
                                    args.get("source"), args.get("contract"), cache=searches, change_id=args.get("change_id"))
                elif kind == "instructions":
                    require(set(args) <= {"repo", "path"}, "unknown instructions argument")
                    result = instructions(context, manifest, args.get("repo"), args.get("path"), api)
                elif kind == "inventory":
                    require(set(args) <= {"repo", "source"}, "unknown inventory argument")
                    selected = [repository(manifest, args["repo"])] if args.get("repo") else manifest["repositories"]
                    result = {"repositories": [{"repo": item["id"], "name": item["name"],
                              "sources": {name: value for name, value in item["sources"].items()
                                          if not args.get("source") or name == args["source"]}} for item in selected]}
                elif kind == "patch":
                    require(set(args) <= {"repo", "path", "line_start", "line_end"}, "unknown patch argument")
                    item = repository(manifest, args.get("repo"))
                    paths = set(item["patches"])
                    prefix = f"repos/{item['id']}/native"
                    paths.update(f"{prefix}/{path.name}" for path in safe_path(context, prefix).glob("*.patch"))
                    require(args.get("path") in paths, "patch must be in the captured patch index")
                    import review_content
                    raw = safe_path(context, args["path"]).read_bytes()
                    lines, encoding, lossy = review_content.decode_source(raw, args["path"])
                    require(lines is not None, "patch is binary; inspect the captured blob metadata")
                    if not review_content.git_aligned(raw, encoding, lines):
                        # Only LF delimits patch records. Bare CR belongs to the source.
                        lines = raw.decode("utf-8", "replace").removesuffix("\n").split("\n")
                    first, last = args.get("line_start", 1), args.get("line_end", len(lines))
                    require(type(first) is int and type(last) is int and 1 <= first <= last <= len(lines)
                            or not lines and first == 1 and last == 0, "invalid patch bounds")
                    visible, redacted = review_search.display_patch(
                        lines, item, content, patch_path=args["path"], first=first, last=last)
                    result = {"path": args["path"], "display_policy": review_search.DISPLAY,
                              "total_lines": len(lines), "encoding": encoding,
                              "lossy": lossy, "sensitive_values_redacted": redacted,
                              "lines": [{"line": i, "text": text} for i, text in enumerate(visible, first)]}
                elif kind == "view":
                    from review_flow import artifact_view
                    result = {**artifact_view(context, **args), "display_policy": review_search.DISPLAY}
                elif kind == "author":
                    from review_author_operation import apply
                    result = apply(context, manifest, operation)
                else:
                    raise ValueError(f"Unsupported step operation: {kind}")
                artifact = review_runtime.store_view(context, result)
                manifest["operations"][identifier] = {"fingerprint": fingerprint, "artifact": artifact, "op": kind}
                if kind == "read" and review_policy.requires_coverage(manifest):
                    if interval := review_coverage.read_range(result):
                        manifest["operations"][identifier]["read_range"] = interval
                save(context, manifest)
                if on_progress:
                    on_progress("operation-complete", index + 1, len(operations), operation)
                results.append({"id": identifier, "artifact": artifact, "result": result})
            except (ValueError, KeyError, TypeError, OSError, api.ReviewContextError) as exc:
                if new_operation:
                    del manifest["changed_contracts"][contracts_before:]
                    del manifest["searches"][searches_before:]
                    manifest["operations"].pop(identifier, None)
                message = str(exc)
                line_overflow = re.search(r"line_end exceeds fixed file line count \((\d+)\)", message)
                pointer = f"/operations/{index}/line_end" if line_overflow else f"/operations/{index}"
                batch_result = {"operations": results, "complete": False, "next_index": index, "error": message,
                        "hint": (f"line_end must be at most {line_overflow.group(1)}; use around_line for a bounded excerpt."
                                 if line_overflow else "Correct this operation and retry from next_index."),
                        "operation_id": identifier, "pointer": pointer,
                        "code": "evidence.line-range-out-of-bounds" if line_overflow else "evidence.operation-failed",
                        "terminal": False,
                         "recoverable": True, "context_retained": True}
                return batch_result
        batch_result = {"operations": results, "complete": True, "next_index": len(operations)}
    return batch_result


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("read", "search", "batch-read", "batch-search", "inventory", "view",
                                           "register-contract", "batch-register-contract", "instructions", "dependency-web-search"))
    parser.add_argument("--context-dir", type=Path, required=True)
    parser.add_argument("--repo", action="append")
    parser.add_argument("--source")
    parser.add_argument("--path")
    parser.add_argument("--line-start", type=int, help="First fixed file line (1-based; requires --line-end)")
    parser.add_argument("--line-end", type=int, help="Last fixed file line (inclusive; requires --line-start)")
    parser.add_argument("--query")
    parser.add_argument("--contract", help="Previously registered changed/propagated contract ID")
    parser.add_argument("--change-id", help="Required change ID for a Repo-local search")
    parser.add_argument("--contract-file", type=Path, help="One fixed-anchor contract JSON object")
    parser.add_argument("--requests-file", type=Path, help="Ordered JSON array for a batch command")
    parser.add_argument("--git-timeout", type=float, default=180.0)
    parser.add_argument("--shared-content", action="store_true")
    parser.add_argument("--auto-content", action="store_true")
    parser.add_argument("--page-size", type=int)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--artifact")
    parser.add_argument("--search-id", action="append", help="Select a saved search ID for view; repeatable")
    args = parser.parse_args(argv)
    import git_review_context as api
    context = args.context_dir.resolve()
    token = api.GIT_TIMEOUT_SECONDS.set(api.positive_timeout(str(args.git_timeout)))
    try:
        return _execute(args, context, api)
    except (ValueError, OSError, api.ReviewContextError) as exc:
        print(f"workspace-review: {exc}", file=sys.stderr)
        return 2
    finally:
        api.GIT_TIMEOUT_SECONDS.reset(token)


def _execute(args, context, api):
    mutation = args.command in ("search", "batch-search", "register-contract", "batch-register-contract", "dependency-web-search")
    with review_runtime.writer(context, args.git_timeout) if mutation else nullcontext():
        manifest = load(context)
        if mutation:
            review_policy.require_supported_evidence(manifest)
        if args.line_start is not None or args.line_end is not None:
            require(args.command == "read", "line arguments require read; use JSON fields for batch-read")
            read_bounds(args.line_start, args.line_end)
        require(args.search_id is None or args.command == "view", "--search-id requires view")
        if args.shared_content or args.auto_content:
            require(args.command == "batch-read" and not (args.shared_content and args.auto_content),
                    "content format requires batch-read and one format flag")
        if args.command == "view":
            require(args.artifact and args.page_size, "view needs --artifact and --page-size")
            saved = review_runtime.load_view(context, args.artifact)
            if args.search_id is not None:
                saved = review_runtime.select_searches(saved, args.search_id)
            value = review_runtime.page(saved, context,
                                        size=args.page_size, offset=args.offset, artifact=args.artifact)
        elif args.command == "dependency-web-search":
            import review_web
            requests = json.loads(args.requests_file.read_text(encoding="utf-8-sig")) if args.requests_file else []
            value = review_web.execute(context, manifest, requests, api)
        elif args.command in ("batch-read", "batch-search", "batch-register-contract"):
            require(args.requests_file, f"{args.command} needs --requests-file")
            requests = json.loads(args.requests_file.read_text(encoding="utf-8-sig"))
            operation = {"batch-read": batch_read, "batch-search": batch_search,
                         "batch-register-contract": batch_register_contract}[args.command]
            value = operation(context, manifest, requests, api)
        elif args.command == "search":
            value = search(context, manifest, args.query, args.repo, api, args.source, args.contract, change_id=args.change_id)
        elif args.command == "register-contract":
            require(args.contract_file, "register-contract needs --contract-file")
            value = register_contract(context, manifest, json.loads(args.contract_file.read_text(encoding="utf-8-sig")), api)
        elif args.command == "read":
            require(args.repo and len(args.repo) == 1 and args.path, "read needs one --repo and --path")
            value = read(context, manifest, args.repo[0], args.path, api, args.source,
                         line_start=args.line_start, line_end=args.line_end)
        elif args.command == "instructions":
            require(args.repo and len(args.repo) == 1, "instructions needs one --repo")
            value = instructions(context, manifest, args.repo[0], args.path, api)
        else:
            value = {"repositories": [{"repo": r["id"], "name": r["name"], "path": r["path"], "role": r["role"],
                       "sources": {k: {"ref": v["ref"], "files": v["files"]} for k, v in r["sources"].items()}}
                      for r in manifest["repositories"] if not args.repo or r["id"] in args.repo]}
        if args.command == "batch-read" and (args.shared_content or args.auto_content):
            shared = review_runtime.shared_reads(value)
            if args.shared_content or len(review_runtime.canonical(shared)) < len(review_runtime.canonical(value)):
                value = shared
        if args.page_size and args.command != "view":
            value = review_runtime.page(value, context, size=args.page_size, offset=args.offset)
        print(json.dumps(value, ensure_ascii=False, separators=(",", ":")) if args.page_size or args.shared_content or args.auto_content
              else json.dumps(value, ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
