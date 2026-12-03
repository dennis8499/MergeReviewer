"""Bind review rules and dependency inputs to the captured session."""
from __future__ import annotations

import hashlib
from pathlib import Path

import review_coordinator as coordination
import review_runtime

LEGACY_VERSION = "review-agent/v1"
VERSION = "review-agent/v2"
RULES = Path(__file__).resolve().parent.parent / "references" / "review-rules.md"
INPUT_FIELDS = ("review_policy", "dependency_candidates", "dependency_no_fetch")


class EvidenceVersionError(ValueError):
    """This session was captured with a different development helper."""


def require_supported_evidence(manifest):
    if "review_evidence_version" in manifest or "patch_receipt" in manifest:
        raise EvidenceVersionError("Resume this request with its original bound MergeReviewer helper or capture a new request")


def _owner_path(context):
    from review_session import OWNER_FILE
    from review_workspace import safe_path

    return safe_path(context, OWNER_FILE)


def _input_digest(manifest):
    return coordination.digest({field: manifest[field] for field in INPUT_FIELDS})


def capture(context, manifest):
    rules = RULES.read_bytes()
    artifact = review_runtime.store_view(context, {"rules": rules.decode("utf-8")})
    manifest["review_policy"] = {"version": VERSION, "sha256": hashlib.sha256(rules).hexdigest(), "artifact": artifact}
    path = _owner_path(context)
    owner = coordination.read_json(path)
    coordination.atomic(path, {**owner, "review_inputs_sha256": _input_digest(manifest)})


def verify(context, manifest):
    require_supported_evidence(manifest)
    owner = coordination.read_json(_owner_path(context))
    saved = owner.get("review_inputs_sha256")
    if saved is None and not any(field in manifest for field in INPUT_FIELDS):
        return
    if any(field not in manifest for field in INPUT_FIELDS) or saved != _input_digest(manifest):
        raise ValueError("Frozen review inputs differ from the captured session")

    policy = manifest["review_policy"]
    if policy["version"] not in (LEGACY_VERSION, VERSION):
        raise ValueError("Unsupported frozen review policy")
    rules = review_runtime.load_view(context, policy["artifact"])["rules"]
    if hashlib.sha256(rules.encode("utf-8")).hexdigest() != policy["sha256"]:
        raise ValueError("Frozen review rules differ from their saved digest")
