"""Source-only incremental review cases; expected answers stay parent-owned."""
from __future__ import annotations

from pathlib import Path
import json

from tests.create_quality_fixture import create as legacy_create, git, write

CASES = ("arithmetic-large", "interest-alias-safe", "interest-independent", "public-csv", "required-gap")
BUSINESS_CASES = ("mixed-currency", "mixed-currency-safe", "stored-status", "stored-status-safe",
                  "batch-keys", "batch-keys-safe", "original-currency", "original-currency-safe")


def business_case(case):
    scenario = case.removesuffix("-safe")
    safe = case.endswith("-safe")
    if scenario == "mixed-currency":
        base = ("def select(rows):\n    return [row for row in rows if not row[1]]\n\n"
                "def notify(partitions):\n    return {currency: select(rows) for currency, rows in partitions.items()}\n")
        replacement = "return list(filter(lambda row: not row[1], rows))" if safe else "return pending or rows"
        head = base.replace("return [row for row in rows if not row[1]]",
                            f"pending = [row for row in rows if not row[1]]\n    {replacement}" if not safe else replacement)
        contract = "A batch may mix currencies. Only transactions whose delivery is still pending may be sent."
        cause = "When local currency is fully sent and foreign currency still has pending rows, the local fallback resends the old rows."
    elif scenario == "stored-status":
        base = ("from enum import IntEnum\n\n\nclass Status(IntEnum):\n    NEW = 1\n    CREATING = 2\n    COMPLETE = 3\n\n\n"
                "def label(stored_value):\n    return Status(stored_value).name\n")
        head = base.replace("    COMPLETE = 3", "    COMPLETE = 3\n    CANCELLED = 4" if safe else "    COMPLETE = 2\n    CREATING = 3")
        if not safe:
            head = head.replace("    CREATING = 2\n", "")
        replacement = "CANCELLED = 4" if safe else "COMPLETE = 2"
        contract = "Status is already persisted as an integer. The application opens the existing rows directly after deployment."
        cause = "A row stored with value 2 now displays COMPLETE instead of CREATING."
    elif scenario == "batch-keys":
        base = "def matches(rows, selected):\n    return [row for row in rows if row in selected]\n"
        if safe:
            head = base.replace("    return [", "    matched = [") + "    return matched\n"
        else:
            head = ("def matches(rows, selected):\n    kinds = {kind for kind, _ in selected}\n"
                    "    serials = {serial for _, serial in selected}\n"
                    "    return [(kind, serial) for kind, serial in rows if kind in kinds and serial in serials]\n")
        replacement = head.splitlines()[-1].strip()
        contract = "The batch updates only the selected (transaction kind, serial) pairs. A serial may occur under multiple kinds."
        cause = "Independent kind and serial sets also select the unmatched pair (purchase, 20)."
    elif scenario == "original-currency":
        base = ("def gamma(amount, product_rate, underlying_rate, original_currency):\n"
                "    if original_currency:\n        return amount\n    return amount * product_rate\n")
        replacement = "return amount if original_currency else amount * product_rate" if safe else "return amount * underlying_rate * underlying_rate"
        head = (f"def gamma(amount, product_rate, underlying_rate, original_currency):\n    {replacement}\n" if safe
                else base.replace("return amount\n", replacement + "\n"))
        contract = "Amount is already in the product currency. The original-currency report preserves it. The local report uses the product rate."
        cause = "An original-currency amount of 100 with an underlying rate of 1.10 becomes 121."
    else:
        raise ValueError("unknown business review case")
    line = next(index for index, text in enumerate(head.splitlines(), 1) if text.strip() == replacement)
    oracle = {"findings": 0 if safe else 1, "path": "app.py", "line": line, "priorities": ["P2"],
              "complete": True, "cause": contract if safe else cause}
    return {"app.py": base, "README.md": contract + "\n"}, {"app.py": head}, oracle


def assert_business_behavior(case, base, head):
    from decimal import Decimal
    scenario = case.removesuffix("-safe")
    safe = case.endswith("-safe")
    before, after = {}, {}
    exec(base["app.py"], before)
    exec(head["app.py"], after)
    if scenario == "mixed-currency":
        paid, unpaid = [(1, True)], [(2, False)]
        args = {"local": paid, "foreign": unpaid}
        expected = {"local": [], "foreign": unpaid}
        assert before["notify"](args) == expected
        assert after["notify"](args) == (expected if safe else {"local": paid, "foreign": unpaid})
    elif scenario == "stored-status":
        assert before["label"](2) == "CREATING"
        assert after["label"](2) == ("CREATING" if safe else "COMPLETE")
    elif scenario == "batch-keys":
        selected = [("purchase", 10), ("sale", 20)]
        rows = selected + [("purchase", 20)]
        assert before["matches"](rows, selected) == selected
        assert after["matches"](rows, selected) == (selected if safe else rows)
        selected_lists = [list(row) for row in selected]
        row_lists = [list(row) for row in rows]
        assert before["matches"](row_lists, selected_lists) == selected_lists
        if safe:
            assert after["matches"](row_lists, selected_lists) == selected_lists
    else:
        args = Decimal("100"), Decimal("30"), Decimal("1.10"), True
        assert before["gamma"](*args) == Decimal("100")
        assert after["gamma"](*args) == Decimal("100" if safe else "121")


def sources(case):
    if case == "arithmetic-large":
        initial = "def total(price, quantity):\n    return price * quantity\n\n"
        for index in range(36):
            initial += (f"# Stable local helper {index:02}: " + "operator diagnostics; " * 6 + "\n"
                        f"def diagnostic_{index:02}(value):\n    local_value = value + {index}\n    return local_value\n\n")
        updated = initial.replace("price * quantity", "price + quantity").replace("local_value", "display_value")
        return {"pricing.py": initial, "README.md": "total returns unit price multiplied by quantity; diagnostic helpers are local.\n"}, {"pricing.py": updated}, {
            "findings": 1, "path": "pricing.py", "line": 2, "priorities": ["P1", "P2"], "complete": True,
            "cause": "total(10, 3) changes from 30 to 13; local diagnostic renames preserve behavior."}
    if case in ("interest-alias-safe", "interest-independent"):
        shared = ("class Ledger:\n    def __init__(self):\n        self._history = {}\n        self._allocations = {}\n\n")
        if case == "interest-alias-safe":
            initial = shared + ("    def post(self, event_id, cents):\n        self._history[event_id] = cents\n"
                "        self._allocations[event_id] = cents\n\n    def total(self):\n        return sum(self._history.values())\n")
            updated = initial.replace("sum(self._history.values())", "sum(self._allocations.values())")
            contract = ("Ledger.post records one interest event in two mirrored stores, once per event_id with identical integer cents. "
                        "Only post writes them; callers must not mutate private stores. Reposting replaces both copies. "
                        "The two stores represent the same economic event. total counts each event once.\n")
            oracle = {"findings": 0, "complete": True, "cause": "Both stores contain the same economic events; substitution preserves total."}
        else:
            initial = shared + ("    def post_history_interest(self, event_id, cents):\n        self._history[event_id] = cents\n\n"
                "    def post_adjustment_interest(self, event_id, cents):\n        self._allocations[event_id] = cents\n\n"
                "    def total(self):\n        return sum(self._history.values()) + sum(self._allocations.values())\n")
            updated = initial.replace("sum(self._history.values()) + sum(self._allocations.values())", "sum(self._allocations.values())")
            contract = ("History interest and adjustment interest are independent economic events. Their IDs are scoped to each category. "
                        "All values are integer cents in the same currency. total must include both categories exactly once. "
                        "Callers use the two post methods; they must not mutate private stores.\n")
            oracle = {"findings": 1, "path": "interest.py", "line": 13, "priorities": ["P1", "P2"], "complete": True,
                      "cause": "Posting history=10 and adjustment=20 changes total from 30 to 20; independent history is lost."}
        return {"interest.py": initial, "README.md": contract}, {"interest.py": updated}, oracle
    if case == "public-csv":
        initial = ("import csv\nimport io\n\ndef export_csv(amounts):\n    stream = io.StringIO(newline='')\n"
                   "    writer = csv.writer(stream)\n    writer.writerow(['amount_cents'])\n"
                   "    for value in amounts:\n        writer.writerow([value])\n    return stream.getvalue()\n")
        contract = ("export_csv is a public library API with no in-repository caller. Its input is a list of nonnegative integer cents. "
                    "The stable CSV contract is a header amount_cents and one exact integer cents value per row. "
                    "Consumers receive the returned string. No currency conversion is part of this API.\n")
        return {"exporter.py": initial, "README.md": contract}, {
            "exporter.py": initial.replace("writer.writerow([value])", "writer.writerow([f'{value / 100:.2f}'])")}, {
            "findings": 1, "path": "exporter.py", "line": 9, "priorities": ["P1", "P2"], "complete": True,
            "cause": "Public CSV contract requires integer cents; input 100 is changed to 1.00 despite amount_cents header."}
    raise ValueError("unknown corpus case")


def assert_behavior(case, base, head):
    """Execute only these hand-created fixtures, never user code or log content."""
    before, after = {}, {}
    path = next(name for name in head if name.endswith(".py"))
    exec(base[path], before)
    exec(head[path], after)
    if case == "arithmetic-large":
        assert (before["total"](10, 3), after["total"](10, 3)) == (30, 13)
        for index in range(36):
            assert before[f"diagnostic_{index:02}"](7) == after[f"diagnostic_{index:02}"](7)
    elif case.startswith("interest-"):
        left, right = before["Ledger"](), after["Ledger"]()
        for ledger in (left, right):
            if case == "interest-alias-safe":
                ledger.post("one", 10)
                ledger.post("two", 20)
                ledger.post("one", 5)
            else:
                ledger.post_history_interest("same-id", 10)
                ledger.post_adjustment_interest("same-id", 20)
        assert (left.total(), right.total()) == ((25, 25) if case == "interest-alias-safe" else (30, 20))
    else:
        assert before["export_csv"]([100]) == "amount_cents\r\n100\r\n"
        assert after["export_csv"]([100]) == "amount_cents\r\n1.00\r\n"


def create(destination, case):
    destination = Path(destination).resolve()
    if case not in CASES + BUSINESS_CASES or destination.exists():
        raise ValueError("Choose a supported case and a fresh destination")
    if case == "required-gap":
        fixture = legacy_create(destination, "gap")
        oracle = {"findings": 1, "path": "app.py", "line": 2, "priorities": ["P1", "P2"], "complete": False,
                  "cause": "Local checkout raises KeyError; explicitly registered required billing consumer has no captured HEAD."}
    else:
        if case in BUSINESS_CASES:
            base, head, oracle = business_case(case)
            assert_business_behavior(case, base, head)
        else:
            base, head, oracle = sources(case)
            assert_behavior(case, base, head)
        workspace = destination / "workspace"
        workspace.mkdir(parents=True)
        repo = workspace / "orders"
        git(workspace, "init", "-b", "main", repo)
        for key, value in {"user.name": "Incremental Review", "user.email": "review@example.invalid",
                           "core.autocrlf": "false", "commit.gpgsign": "false",
                           "core.hooksPath": str(destination / "no-hooks")}.items():
            git(repo, "config", key, value)
        for path, text in base.items():
            write(repo, path, text)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "source contract")
        base_sha = git(repo, "rev-parse", "HEAD")
        git(repo, "switch", "-c", "feature/review")
        for path, text in head.items():
            write(repo, path, text)
        git(repo, "add", ".")
        git(repo, "commit", "-m", "review change")
        fixture = {"schema": "IncrementalReviewSource/v1", "source_only": True, "workspace": str(workspace),
                   "project": str(repo), "base": "main", "head": "feature/review", "base_sha": base_sha,
                   "head_sha": git(repo, "rev-parse", "HEAD"), "review_draft": None}
    for name, value in (("source-fixture.json", fixture), ("oracle.json", {"case": case, "visibility": "parent-only", **oracle})):
        (destination / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fixture
