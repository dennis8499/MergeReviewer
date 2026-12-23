"""Bind review rules and dependency inputs to the captured session."""
from __future__ import annotations

import hashlib
from pathlib import Path

import review_coordinator as coordination
import review_runtime

LEGACY_VERSION = "review-agent/v1"
OVERRIDE_VERSION = "review-agent/v2"
ASSESSMENT_VERSION = "review-agent/v3"
EVIDENCE_VERSION = "review-agent/v4"
COVERAGE_VERSION = "review-agent/v5"
WEB_VERSION = "review-agent/v6"
VERSION = WEB_VERSION
SEARCH_FORMAT = "git-grep-z/v1"
CAPTURE_FORMAT = "review-coverage/v2"
LEGACY_SEARCH_VERSIONS = (LEGACY_VERSION, OVERRIDE_VERSION, ASSESSMENT_VERSION)
SUPPORTED_VERSIONS = (*LEGACY_SEARCH_VERSIONS, EVIDENCE_VERSION, COVERAGE_VERSION, WEB_VERSION)
RULES = Path(__file__).resolve().parent.parent / "references" / "review-rules.md"
INPUT_FIELDS = ("review_policy", "dependency_candidates", "dependency_no_fetch")


class EvidenceVersionError(ValueError):
    """This session was captured with a different development helper."""


class SearchFormatError(EvidenceVersionError):
    """An active v4 session cannot mix two search ledger formats."""


def requires_dependency_assessment(manifest):
    policy = manifest.get("review_policy")
    return isinstance(policy, dict) and (policy.get("version") == ASSESSMENT_VERSION or requires_verified_evidence(manifest))


def requires_verified_evidence(manifest):
    policy = manifest.get("review_policy")
    return isinstance(policy, dict) and policy.get("version") in (EVIDENCE_VERSION, COVERAGE_VERSION, WEB_VERSION)


def requires_coverage(manifest):
    policy = manifest.get("review_policy")
    return isinstance(policy, dict) and policy.get("version") in (COVERAGE_VERSION, WEB_VERSION)


def requires_web_evidence(manifest):
    policy = manifest.get("review_policy")
    return isinstance(policy, dict) and policy.get("version") == WEB_VERSION


def require_supported_evidence(manifest):
    if requires_verified_evidence(manifest) and manifest["review_policy"].get("search_format") != SEARCH_FORMAT:
        raise SearchFormatError("Incompatible v4 search evidence. Resume with the original bound MergeReviewer helper "
                                "or capture a new request.")
    if requires_coverage(manifest) and manifest["review_policy"].get("capture_format") != CAPTURE_FORMAT:
        raise EvidenceVersionError("Incompatible v5 coverage and dependency inputs. Resume with the original "
                                   "bound MergeReviewer helper or capture a new request.")
    if "review_evidence_version" in manifest or "patch_receipt" in manifest:
        raise EvidenceVersionError("Resume this request with its original bound MergeReviewer helper or capture a new request")


def _owner_path(context):
    from review_session import OWNER_FILE
    from review_workspace import safe_path

    return safe_path(context, OWNER_FILE)


def _input_digest(manifest):
    inputs = {field: manifest[field] for field in INPUT_FIELDS}
    if requires_web_evidence(manifest):
        inputs["web_search_plan"] = manifest.get("web_search_plan", [])
    if requires_coverage(manifest):
        inputs["coverage_requirements"] = manifest.get("coverage_requirements")
        inputs["comparison_base"] = manifest.get("comparison_base")
    return coordination.digest(inputs)


def capture(context, manifest):
    rules = RULES.read_bytes()
    artifact = review_runtime.store_view(context, {"rules": rules.decode("utf-8")})
    manifest["review_policy"] = {"version": VERSION, "search_format": SEARCH_FORMAT,
                                 "capture_format": CAPTURE_FORMAT,
                                 "sha256": hashlib.sha256(rules).hexdigest(), "artifact": artifact}
    path = _owner_path(context)
    owner = coordination.read_json(path)
    coordination.atomic(path, {**owner, "review_inputs_sha256": _input_digest(manifest)})


def verify_capture_identity(context, manifest):
    """Check frozen inputs without requiring artifacts that cleanup may remove."""
    require_supported_evidence(manifest)
    owner = coordination.read_json(_owner_path(context))
    saved = owner.get("review_inputs_sha256")
    if saved is None and not any(field in manifest for field in INPUT_FIELDS):
        return False
    if any(field not in manifest for field in INPUT_FIELDS) or saved != _input_digest(manifest):
        raise ValueError("Frozen review inputs differ from the captured session")

    policy = manifest["review_policy"]
    if policy["version"] not in SUPPORTED_VERSIONS:
        raise ValueError("Unsupported frozen review policy")
    return True


def verify(context, manifest):
    if not verify_capture_identity(context, manifest):
        return
    policy = manifest["review_policy"]
    rules = review_runtime.load_view(context, policy["artifact"])["rules"]
    if hashlib.sha256(rules.encode("utf-8")).hexdigest() != policy["sha256"]:
        raise ValueError("Frozen review rules differ from their saved digest")
