"""Owned-context generation checks and optional compact evidence transport."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import uuid

from git_network_lease import DirectoryLease

_WRITERS = ContextVar("review_context_writers", default=frozenset())
_DEFERRED = ContextVar("review_deferred_manifest", default=None)


@contextmanager
def batch_manifest(context, manifest, *, commit=None):
    """One generation commit for a new ordered batch, including a valid prefix."""
    state = {"context": str(Path(context).resolve()), "dirty": False}
    token = _DEFERRED.set(state)
    try:
        yield
    finally:
        _DEFERRED.reset(token)
        if state["dirty"]:
            (commit or save_manifest)(context, manifest)


@contextmanager
def writer(context, timeout=180.0, *, allow_pending=False):
    context = Path(context).resolve()
    key = str(context)
    if key in _WRITERS.get():
        yield
        return
    marker = context / ".merge-reviewer-owned.json"
    ownership = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
    managed = isinstance(ownership, dict) and ownership.get("schema") == "merge-reviewer-session/v2"
    if managed:
        import review_coordinator
        import review_session
        review_session.validate_session(context)
        lease = review_coordinator.FileLock(Path(ownership["runtime"]) / "jobs" /
            (ownership["request_id"] + ".manifest.lock"), timeout=timeout).acquire()
    else:
        lease = DirectoryLease(context, name="manifest-writer.lock", kind="manifest", timeout=timeout).acquire()
    token = _WRITERS.set(_WRITERS.get() | {key})
    try:
        if managed and not allow_pending:
            import review_manifest_recovery as recovery

            if recovery.read_pending(context) is not None:
                raise recovery.Retryable("A manifest commit is pending for this review request.")
        yield
    finally:
        _WRITERS.reset(token)
        lease.release()


def save_manifest(context, manifest, *, replace=None):
    context = Path(context).resolve()
    deferred = _DEFERRED.get()
    if deferred and deferred["context"] == str(context):
        deferred["dirty"] = True
        return
    with writer(context):
        target = context / "manifest.json"
        if target.is_symlink():
            raise ValueError("Manifest cannot be a link")
        expected = manifest.get("generation", 0)
        if type(expected) is not int or expected < 0:
            raise ValueError("Invalid manifest generation")
        exists = target.exists()
        old = target.read_bytes() if exists else b""
        actual = json.loads(old.decode("utf-8-sig")).get("generation", 0) if exists else 0
        if actual != expected:
            raise ValueError("Manifest generation changed; reload before writing")
        updated = {**manifest, "generation": expected + 1}
        temporary = context / (".manifest-" + uuid.uuid4().hex + ".json")
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            if replace is None:
                os.replace(temporary, target)
            else:
                replace(temporary, target, {
                    "sha256": hashlib.sha256(old).hexdigest(), "generation": expected,
                }, {
                    "sha256": hashlib.sha256(temporary.read_bytes()).hexdigest(), "generation": expected + 1,
                })
        finally:
            if replace is None:
                temporary.unlink(missing_ok=True)
        manifest["generation"] = expected + 1


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def batch_blobs(run, items, object_format):
    """One raw cat-file process; validate every expression, OID and byte body."""
    if object_format not in ("sha1", "sha256"):
        raise ValueError("Unsupported object format")
    unique = {}
    for expression, expected in items:
        if expression in unique and unique[expression] != expected:
            raise ValueError("Conflicting fixed batch blob identity")
        unique[expression] = expected
    if any("\n" in expression or "\r" in expression for expression in unique):
        raise ValueError("Line-delimited batch cannot represent this Git path")
    raw = run(("\n".join(unique) + "\n").encode("utf-8"))
    offset, result = 0, {}
    for expression, expected in unique.items():
        boundary = raw.find(b"\n", offset)
        if boundary < 0:
            raise ValueError("Incomplete cat-file batch header")
        header = raw[offset:boundary].split()
        if len(header) != 3 or header[1] != b"blob" or header[0].decode("ascii") != expected:
            raise ValueError("Fixed batch blob identity differs")
        size = int(header[2])
        offset = boundary + 1
        content = raw[offset:offset + size]
        offset += size
        if len(content) != size or raw[offset:offset + 1] != b"\n":
            raise ValueError("Incomplete cat-file batch body")
        offset += 1
        digest = hashlib.new(object_format, b"blob " + str(size).encode("ascii") + b"\0" + content).hexdigest()
        if digest != expected:
            raise ValueError("Fixed batch blob checksum differs")
        result[expression] = content
    if offset != len(raw):
        raise ValueError("Unexpected cat-file batch trailing data")
    return result


def shared_reads(value):
    contents, reads = {}, []
    for item in value["reads"]:
        identifier = item["sha256"]
        if "line_start" in item:
            # Different excerpts of the same full blob must not share a body.
            identifier = hashlib.sha256(canonical({"sha256": item["sha256"],
                "line_start": item["line_start"], "line_end": item["line_end"]})).hexdigest()
        if item.get("sensitive_values_redacted"):
            identifier = hashlib.sha256(canonical({"content_id": identifier, "visible_lines": item["lines"]})).hexdigest()
        contents.setdefault(identifier, {"lines": item["lines"]})
        reads.append({**{key: content for key, content in item.items() if key != "lines"}, "content_id": identifier})
    return {"schema": "MergeReviewEvidenceBatch/v1", "reads": reads, "contents": contents}


def _views(context, *, create=False):
    root = Path(context).resolve()
    directory = root / "views"
    if directory.is_symlink() or (directory.exists() and directory.resolve() != directory):
        raise ValueError("Evidence view directory cannot be a link")
    if create:
        directory.mkdir(exist_ok=True)
    return directory


def store_view(context, value):
    raw = canonical(value)
    identifier = hashlib.sha256(raw).hexdigest()
    target = _views(context, create=True) / (identifier + ".json")
    if target.is_symlink():
        raise ValueError("Evidence view cannot be a link")
    temporary = target.with_name(".view-" + uuid.uuid4().hex)
    try:
        temporary.write_bytes(raw)
        try:
            os.link(temporary, target)
        except FileExistsError:
            if target.read_bytes() != raw:
                raise ValueError("Evidence view identity mismatch")
        except OSError as exc:
            # Some Windows managed runtimes deny hard-link creation. The view
            # name is content-addressed, so an atomic no-replace rename retains
            # the same identity and still lets readers verify the SHA-256.
            if os.name != "nt" or not (getattr(exc, "winerror", None) == 5 or exc.errno in (1, 13, 17, 95)):
                raise
            if target.exists():
                if target.read_bytes() != raw:
                    raise ValueError("Evidence view identity mismatch")
            else:
                try:
                    os.rename(temporary, target)
                except FileExistsError:
                    if target.read_bytes() != raw:
                        raise ValueError("Evidence view identity mismatch")
    finally:
        temporary.unlink(missing_ok=True)
    return identifier


def load_view(context, identifier):
    if not isinstance(identifier, str) or len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
        raise ValueError("Invalid evidence artifact ID")
    path = _views(context) / (identifier + ".json")
    if path.is_symlink():
        raise ValueError("Evidence view cannot be a link")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != identifier:
        raise ValueError("Evidence view checksum mismatch")
    value = json.loads(raw)
    # Older checkpoints only masked individual match lines and cannot be
    # redisplayed safely. Never rewrite a hash-addressed artifact in place.
    if b'"matches"' in raw or b'.patch"' in raw or b'"file_index"' in raw or b'"view_complete"' in raw:
        _check_display(value, context)
    return value


def _check_display(value, context):
    from review_search import DISPLAY
    if isinstance(value, list):
        for item in value:
            _check_display(item, context)
    elif isinstance(value, dict):
        # Compact projections may lift query/source out of each search row.
        search = ("matches" in value and "status" in value
                  and (value.get("matches") or value.get("output")))
        patch = (isinstance(value.get("path"), str) and value["path"].endswith(".patch")
                 and "ref" not in value and "sensitive_values_redacted" in value
                 and ("lines" in value or "file_index" in value))
        if (search or patch) and value.get("display_policy") != DISPLAY:
            raise ValueError("Legacy search or patch display is not safe to replay. Read with a new operation ID.")
        if ("view_complete" in value and "artifact" in value and "pointer" in value
                and value.get("display_policy") != DISPLAY and any(k in value for k in ("items", "value", "text"))):
            # A derived page may have discarded all source fields. Follow its
            # verified parent before exposing even a single projected string.
            try:
                load_view(context, value["artifact"])
            except (OSError, ValueError, RecursionError) as exc:
                raise ValueError("Legacy page cannot be verified. Read with a new operation ID.") from exc
        for item in value.values():
            _check_display(item, context)


def select_searches(value, identifiers):
    """Select saved logical searches before paging, without rewriting evidence."""
    if not isinstance(value, dict) or not isinstance(value.get("searches"), list):
        raise ValueError("--search-id requires a search artifact with a searches array")
    if not identifiers or any(not isinstance(identifier, str) or not identifier for identifier in identifiers):
        raise ValueError("--search-id must be a nonempty search ID")
    rows = value["searches"]
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows):
        raise ValueError("Search artifact entries must be objects with a text id")
    available = {row["id"] for row in rows}
    if len(available) != len(rows):
        raise ValueError("Search artifact contains duplicate search IDs")
    selected = set(identifiers)
    unknown = selected - available
    if unknown:
        raise ValueError("Unknown search ID in artifact: " + ", ".join(sorted(unknown)))
    return {**value, "searches": [row for row in rows if row["id"] in selected]}


def page(value, context, *, size, offset=0, artifact=None):
    if type(size) is not int or size < 1 or type(offset) is not int or offset < 0:
        raise ValueError("Page size must be positive and offset nonnegative")
    identifier = artifact or store_view(context, value)
    def visit(item):
        if isinstance(item, list):
            return [visit(child) for child in item]
        if not isinstance(item, dict):
            return item
        result = {key: visit(child) for key, child in item.items() if key != "output" or "matches" not in item}
        if isinstance(item.get("matches"), list):
            total = len(item["matches"])
            result["matches"] = item["matches"][offset:offset + size]
            result["view"] = {"total_matches": total, "offset": offset,
                              "next_offset": offset + size if offset + size < total else None,
                              "view_complete": offset == 0 and size >= total,
                              "evidence_complete": True}
        return result
    return {"schema": "ReviewEvidenceView/v1", "artifact": identifier,
            "artifact_path": str(_views(context) / (identifier + ".json")), "result": visit(value)}
