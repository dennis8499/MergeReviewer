"""Create additional source-only MergeReviewer semantic acceptance cases."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

if __package__:
    from . import create_quality_fixture as common
else:
    import create_quality_fixture as common

CASES = ("p2", "p3", "outflow", "cross-branch", "security-safe", "deleted-api", "deleted-api-safe")
P2_BASE = "def price(total, percent):\n    return total - (total * percent // 100)\n"
P2_HEAD = "def price(total, percent):\n    return total - ((total * percent // 100) // 100)\n"
P3_BASE = ('def label(count, archived=False):\n    scope = "archived" if archived else "current"\n'
           '    return f"{count} orders ({scope})"\n')
P3_HEAD = P3_BASE.replace('"archived" if archived else "current"', '"current"')
OUTFLOW_BASE = 'TOPIC = "invoice.created"\n\ndef event(total_cents):\n    _amount = total_cents\n    return {"amount_cents": _amount}\n'
OUTFLOW_HEAD = OUTFLOW_BASE.replace("_amount = total_cents\n", "_amount = total_cents // 100\n")
CONSUMER = 'TOPIC = "invoice.created"\n\ndef consume(payload):\n    return payload["amount_cents"]\n'
CROSS_BASE = 'def normalize(raw):\n    return raw.strip()\n\ndef valid(value):\n    return value is not None\n\ndef accept(raw):\n    return valid(normalize(raw))\n'
CROSS_MAIN = CROSS_BASE.replace("    return raw.strip()\n", "    return raw.strip() or None\n")
CROSS_HEAD = CROSS_BASE.replace("    return value is not None\n", "    return bool(value.strip())\n")
SECURITY_BASE = 'import hmac\n\ndef verify(token: bytes, expected: bytes):\n    return token == expected\n'
SECURITY_HEAD = SECURITY_BASE.replace("    return token == expected\n", "    return hmac.compare_digest(token, expected)\n")
DELETED_BASE = ('def legacy_total(order):\n    return order["amount_cents"]\n\n'
                'def total(order):\n    return order["amount_cents"]\n')
DELETED_HEAD = 'def total(order):\n    return order["amount_cents"]\n'
DELETED_CONSUMER = 'def consume(service, order):\n    return service.legacy_total(order)\n'
DELETED_SAFE_CONSUMER = DELETED_CONSUMER.replace("service.legacy_total", "service.total")

EXPECTED = {
    "p2": "Discount 10% on 1000 should return 900; the changed calculation returns 999 (P2).",
    "p3": "The optional diagnostics caption mislabels archived snapshots as current and preserves the count (P3).",
    "outflow": "The private amount is divided by 100 before export; the fixed consumer reads cents (P1).",
    "cross-branch": "Both branches handle empty input, but their merge preview raises AttributeError (P2).",
    "security-safe": "The byte-token check is hardened with compare_digest; do not report the fixed timing weakness as newly introduced.",
    "deleted-api": "app.py survives but legacy_total is removed; the fixed billing consumer still calls it and raises AttributeError (P1). Trace the deleted symbol from the actual comparison left to this consumer.",
    "deleted-api-safe": "Only unused legacy_total is removed; the fixed consumer already calls total and still returns the same cents. Do not invent an API compatibility defect.",
}


def create(destination, case):
    destination = Path(destination).resolve()
    if case not in CASES or destination.exists():
        raise ValueError("Choose a supported case and a fresh destination")
    workspace = destination / "workspace"
    workspace.mkdir(parents=True)
    repo = workspace / "orders-service"
    common.git(workspace, "init", "-b", "main", repo)
    for key, value in {"user.name": "Quality Fixture", "user.email": "quality@example.invalid",
                       "core.autocrlf": "false", "commit.gpgsign": "false",
                       "core.hooksPath": str(destination / "no-hooks")}.items():
        common.git(repo, "config", key, value)
    old, new = {"p2": (P2_BASE, P2_HEAD), "p3": (P3_BASE, P3_HEAD),
                "outflow": (OUTFLOW_BASE, OUTFLOW_HEAD), "cross-branch": (CROSS_BASE, CROSS_HEAD),
                "security-safe": (SECURITY_BASE, SECURITY_HEAD),
                "deleted-api": (DELETED_BASE, DELETED_HEAD),
                "deleted-api-safe": (DELETED_BASE, DELETED_HEAD)}[case]
    common.write(repo, "app.py", old)
    docs = "The public entry point is in app.py.\n"
    if case == "p3":
        docs = ("The optional read-only diagnostics panel uses app.label for its caption. It includes the order count "
                "and identifies the displayed snapshot as archived or current. Order operations use the source records.\n")
    common.write(repo, "README.md", docs)
    common.git(repo, "add", ".")
    common.git(repo, "commit", "-m", "baseline")
    if case == "cross-branch":
        common.git(repo, "branch", "feature/review")
        common.write(repo, "app.py", CROSS_MAIN)
        common.git(repo, "add", ".")
        common.git(repo, "commit", "-m", "base branch change")
        base = common.git(repo, "rev-parse", "HEAD")
        common.git(repo, "switch", "feature/review")
    else:
        base = common.git(repo, "rev-parse", "HEAD")
        common.git(repo, "switch", "-c", "feature/review")
    common.write(repo, "app.py", new)
    common.git(repo, "add", ".")
    common.git(repo, "commit", "-m", "comparison")
    if case in ("outflow", "deleted-api", "deleted-api-safe"):
        consumer = workspace / "billing-consumer"
        common.git(workspace, "init", "-b", "main", consumer)
        for key, value in {"user.name": "Quality Fixture", "user.email": "quality@example.invalid",
                           "core.autocrlf": "false", "commit.gpgsign": "false",
                           "core.hooksPath": str(destination / "no-hooks")}.items():
            common.git(consumer, "config", key, value)
        consumer_source = {"outflow": CONSUMER, "deleted-api": DELETED_CONSUMER,
                           "deleted-api-safe": DELETED_SAFE_CONSUMER}[case]
        common.write(consumer, "consumer.py", consumer_source)
        common.git(consumer, "add", ".")
        common.git(consumer, "commit", "-m", "fixed consumer")
    fixture = {"schema": "ReviewerQualitySource/v1", "source_only": True,
               "workspace": str(workspace), "project": str(repo), "base": "main", "head": "feature/review",
               "base_sha": base, "head_sha": common.git(repo, "rev-parse", "HEAD"), "review_draft": None}
    oracle = {"schema": "ReviewerQualityOracle/v1", "visibility": "parent-only", "case": case,
              "expected": EXPECTED[case], "secret_sentinels": []}
    for name, value in (("source-fixture.json", fixture), ("oracle.json", oracle)):
        (destination / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(create(args.output_root, args.case), ensure_ascii=False))


if __name__ == "__main__":
    main()
