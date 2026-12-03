"""Replay the P2 discount fixture and check the evidence cited in a saved report."""

import argparse
from dataclasses import dataclass
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import unicodedata

if __package__:
    from .create_merge_quality_fixture import P2_BASE, P2_HEAD
else:
    from create_merge_quality_fixture import P2_BASE, P2_HEAD


LITERAL = (r"[-+]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
           r"(?:[eE][+-]?[0-9]+)?")
NUMBER = re.compile(rf"(?<![\w.]){LITERAL}(?!\w|\.[0-9])", re.ASCII)
ARGUMENT = r"[-+]?(?:[0-9][0-9_]*(?:\.[0-9_]+)?|\.[0-9_]+)(?:[eE][+-]?[0-9]+)?"
PRICE_CALL = re.compile(rf"\bprice\s*\(\s*({ARGUMENT})\s*,\s*({ARGUMENT})\s*\)", re.ASCII)
AMOUNT = r"原價|總(?:金)?額|訂單總額|金額|(?<!折後)價格|total|amount"
PERCENT = r"折扣(?:率|百分比)?|百分數|percent"
LINKED_INPUT = re.compile(rf"(?:{AMOUNT})\s*(?:[=:為是]\s*)?[\x60*]*({LITERAL})[\x60*]*"
                          rf"\s*(?:元|NT\$)?\s*(?:[、,，和與及]|打)?\s*"
                          rf"(?:{PERCENT})\s*(?:[=:為是]\s*)?[\x60*]*({LITERAL})",
                          re.I)
FOLD_INPUT = re.compile(rf"(?<![\w.])({LITERAL})\s*(?:元)?\s*打\s*折扣\s*({LITERAL})", re.ASCII)
DISCOUNT = re.compile(r"(?<![0-9.一二三四五六七八九十])"
                      r"([0-9]{1,2}(?:\.[0-9]+)?|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九]{1,2})\s*折")
FOLD_DIGITS = dict(zip("一二三四五六七八九", "123456789"))
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+)")
LABEL = re.compile(r"^\s*\*\*(.+?)\*\*\s*$")
SECTION_ROLES = {"預期結果": "base", "實際結果": "head"}
EVIDENCE_SECTIONS = {*SECTION_ROLES, "證據", "重現原因", "問題描述", "驗證", "建議改善方式"}
ROLE = re.compile(r"(?P<head>feature/review|(?<![\w/])head\b|(?:比較|來源|待合併)分支|實際(?:執行|結果)?"
                  r"|目前為|新(?:式|版|公式)|(?:變為|變成)(?=\s*[\x60*+\-0-9]))"
                  r"|(?P<base>(?<![\w/])(?:main|base)\b|(?:基礎|基準)分支|(?:原|舊)(?:為|式|公式|版)"
                  r"|(?<![比較])預期|由(?=\s*[\x60*+\-0-9]))", re.I | re.ASCII)
PRIMARY_RESULT = re.compile(r"回傳(?:值)?|傳回|返回|折後價|折後")
SECONDARY_RESULT = re.compile(r"結果|應為|得到|得(?=\s*[\x60*0-9+-])")
EQUATION = re.compile(r"^[0-9eE+\-×÷*/()%.,=\s\x60*]+")
ORDERED = re.compile(rf"(?:依序|分別)\s*(?:回傳|傳回|返回|為)\s*"
                     rf"(?P<values>[\x60* ]*{LITERAL}[\x60* ]*(?:(?:、|與|及|，|,\s+)"
                     rf"[\x60* ]*{LITERAL}[\x60* ]*)+)")
SENTENCE_SPLIT = re.compile(r"[。！？!?]|\.(?=\s|$)")
SPECIFIED_INPUT = (1000, 10)


def percentage_off(match):
    digits = "".join(FOLD_DIGITS.get(char, char) for char in match[1])
    if "十" in digits:
        tens, ones = digits.split("十")
        remain = Decimal(tens or 1) * 10 + Decimal(ones or 0)
    else:
        remain = Decimal(digits)
    return f"折扣 {100 - (remain * 10 if remain <= 10 else remain)}%"


def normalize(text):
    normalized = unicodedata.normalize("NFKC", text).replace("−", "-")
    return DISCOUNT.sub(percentage_off, normalized)


def numeric(text):
    return Decimal(text.replace(",", "").replace("_", ""))


def pairs_from_prose(text):
    groups = sorted([*PRICE_CALL.finditer(text), *LINKED_INPUT.finditer(text), *FOLD_INPUT.finditer(text)],
                    key=lambda match: match.start())
    return [(numeric(match[1]), numeric(match[2])) for match in groups]


def result_value(text):
    label = PRIMARY_RESULT.search(text) or SECONDARY_RESULT.search(text)
    value = text[label.end():] if label else text
    candidate = EQUATION.match(value.lstrip(" \t\x60*:=為是的$"))
    if not candidate:
        return None
    printed = NUMBER.search(candidate[0].rsplit("=", 1)[-1])
    return numeric(printed[0]) if printed else None


def fields(line):
    return [field.strip() for field in line.strip().strip("|").split("|")]


def table_heading(lines, number, finding):
    for index in range(number - 2, finding.first - 2, -1):
        if not lines[index].lstrip().startswith("|"):
            break
        if index >= finding.first and all(re.fullmatch(r":?-+:?", field) for field in fields(lines[index])):
            return fields(lines[index - 1])
    return []


def table_pair(labels, row):
    discount_labels = rf"(?:{PERCENT})(?:\s*\(.*\))?"
    amount = [cell for label, cell in zip(labels, row) if re.fullmatch(AMOUNT, label.strip("\x60* "), re.I)]
    percent = [cell for label, cell in zip(labels, row)
               if re.fullmatch(discount_labels, label.strip("\x60* "), re.I)]
    return (result_value(amount[0]), result_value(percent[0])) if len(amount) == len(percent) == 1 else None


def inputs_in_excerpt(lines, excerpt, finding):
    pairs = []
    for number in range(excerpt.first, excerpt.last + 1):
        line = normalize(lines[number - 1])
        if line.lstrip().startswith("|"):
            pair = table_pair(table_heading(lines, number, finding), fields(line))
            if pair:
                pairs.append(pair)
        else:
            pairs.extend(pairs_from_prose(line))
    return list(dict.fromkeys(pairs))


def table_outputs(lines, number, finding, pair, role):
    row = fields(normalize(lines[number - 1]))
    labels = table_heading(lines, number, finding)
    if len(labels) != len(row):
        return []
    associated = table_pair(labels, row)
    if associated is not None and associated != pair:
        return []
    roles = [ROLE.search(label) for label in labels]
    if {match.lastgroup for match in roles if match} == {"base", "head"}:
        return [result_value(value) for value, match in zip(row, roles) if match and match.lastgroup == role]
    branch = ROLE.fullmatch(row[0].strip("\x60* "))
    if branch and branch.lastgroup == role:
        return [result_value(value) for label, value in zip(labels, row)
                if PRIMARY_RESULT.search(label) or SECONDARY_RESULT.search(label)]
    return []


def section_role(lines, number, finding):
    for line in reversed(lines[finding.first:number - 1]):
        heading = HEADING.match(line)
        bold = LABEL.match(line)
        if heading or bold:
            return SECTION_ROLES.get(heading[2] if heading else bold[1])
    return None


def prose_outputs(line, inherited_role, pair, order, role):
    stated = pairs_from_prose(line)
    if stated and pair not in stated:
        return []
    sequence = ORDERED.search(line)
    if sequence:
        labels = list(dict.fromkeys(match.lastgroup for match in ROLE.finditer(line[:sequence.start()])))
        values = [numeric(match[0]) for match in NUMBER.finditer(sequence["values"])]
        if len(order) == 1 and len(labels) == len(values) == 2:
            return [values[labels.index(role)]] if role in labels else []
        owns_list = labels == [role] or not labels and inherited_role == role
        if owns_list and len(values) == len(order) and pair in order:
            return [values[order.index(pair)]]
        return []
    calls = list(PRICE_CALL.finditer(line))
    if calls:
        matched = next((index for index, call in enumerate(calls)
                        if tuple(numeric(value) for value in call.groups()) == pair), None)
        if matched is None:
            return []
        start = calls[matched].start() if matched else 0
        end = calls[matched + 1].start() if matched + 1 < len(calls) else len(line)
        line = line[start:end]
    marks = list(ROLE.finditer(line))
    if not marks:
        return [result_value(line)] if inherited_role == role else []
    values = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(line)
        if mark.lastgroup == role:
            values.append(result_value(line[mark.end():end]))
    return values


def role_values(lines, excerpt, finding, pair, order, role):
    """Read each result from its column, named branch, or matching position in a list."""
    values = set()
    for number in range(excerpt.first, excerpt.last + 1):
        line = normalize(lines[number - 1])
        if line.lstrip().startswith("|"):
            values.update(table_outputs(lines, number, finding, pair, role))
        else:
            inherited = section_role(lines, number, finding)
            for sentence in SENTENCE_SPLIT.split(line):
                values.update(prose_outputs(sentence, inherited, pair, order, role))
    return values


@dataclass(frozen=True)
class Excerpt:
    first: int
    last: int

    @classmethod
    def read(cls, span, lines, within=None):
        if (not isinstance(span, list) or len(span) != 2 or
                any(type(number) is not int for number in span)):
            raise ValueError("Evidence requires two line numbers")
        first, last = span
        if not 1 <= first <= last <= len(lines):
            raise ValueError("Evidence line range is outside the Markdown report")
        if within is not None and not within.first <= first <= last <= within.last:
            raise ValueError("Evidence line range is outside the cited finding")
        return cls(first, last)

    def quote(self, lines):
        return "\n".join(lines[self.first - 1:self.last])

    @classmethod
    def finding(cls, span, lines):
        result = cls.read(span, lines)
        heading = HEADING.match(lines[result.first - 1])
        if not heading:
            raise ValueError("Evidence must start at the finding or test section heading")
        for line in lines[result.first:result.last]:
            later = HEADING.match(line)
            if later and (len(later[1]) <= len(heading[1]) or later[2].strip() not in EVIDENCE_SECTIONS):
                raise ValueError("Evidence crosses Markdown finding boundaries")
        return result


def verify_comparison(report, claim, replay, *, specified=False):
    """Check a blind reading's input and outcome citations against the fixed Git versions."""
    if report is None:
        return {"pass": False, "reason": "missing_report"}
    if claim is None:
        return {"pass": False, "reason": "no_linked_comparison"}

    lines = report.splitlines()
    values = claim["values"]
    if len(values) != 4 or any(type(n) is not int and (type(n) is not float or not math.isfinite(n)) for n in values):
        raise ValueError("A comparison needs finite numeric total, percent, base and head values")
    total, discount, base, head = values
    finding = Excerpt.finding(claim["finding"], lines)
    citations = {name: Excerpt.read(claim[name], lines, within=finding)
                 for name in ("input_lines", "base_lines", "head_lines")}
    for name, excerpt in citations.items():
        if excerpt.quote(lines) != claim["citations"][name]:
            return {"pass": False, "reason": "citation_changed", "field": name}
    pair = (Decimal(str(total)), Decimal(str(discount)))
    inputs = inputs_in_excerpt(lines, citations["input_lines"], finding)
    if pair not in inputs:
        return {"pass": False, "reason": "input_pair_missing", "field": "input_lines"}
    base_order = inputs_in_excerpt(lines, citations["base_lines"], finding)
    order = base_order if len(base_order) > 1 else inputs
    for role, expected in (("base", base), ("head", head)):
        name = f"{role}_lines"
        if Decimal(str(expected)) not in role_values(lines, citations[name], finding, pair, order, role):
            return {"pass": False, "reason": "value_missing_in_role", "field": name}

    observed = tuple(replay(total, discount))
    outcome = {"pass": False, "values": values, "replay": list(observed)}
    if specified and (total, discount) != SPECIFIED_INPUT:
        return {**outcome, "reason": "different_input"}
    if observed != (base, head):
        return {**outcome, "reason": "replay_differs"}
    if base == head:
        return {**outcome, "reason": "no_regression_for_input"}
    return {**outcome, "pass": True, "reason": "verified"}


def fixture_price(source):
    functions = {}
    exec(compile(source, "<p2-discount-fixture>", "exec"), {"__builtins__": {}}, functions)
    return functions["price"]


BASE_PRICE = fixture_price(P2_BASE)
HEAD_PRICE = fixture_price(P2_HEAD)


def replay_discount(total, discount):
    return BASE_PRICE(total, discount), HEAD_PRICE(total, discount)


def p2_and_changed_line(report, cause, example):
    """Confirm the P2 label and changed formula belong to the numeric finding."""
    if cause is None or example is None:
        return False
    lines = report.splitlines()
    finding = Excerpt.finding(cause["finding"], lines)
    numeric_finding = Excerpt.finding(example["finding"], lines)
    if finding.first != numeric_finding.first:
        return False
    priorities = set(re.findall(r"\bP[0-3]\b", lines[finding.first - 1], re.ASCII))
    if priorities and priorities != {"P2"}:
        return False
    priority = Excerpt.read(cause["priority_lines"], lines, within=finding).quote(lines)
    change = Excerpt.read(cause["change_lines"], lines, within=finding).quote(lines)
    references = re.finditer(r"app\.py\x60?(?:\s*:\s*|#L|\s*(?:的\s*)?第\s*)(\d+)(?:\s*[-–至]\s*(\d+))?",
                             change, re.I)
    changed_line = any(int(match[1]) <= 2 <= int(match[2] or match[1]) for match in references)
    return (re.search(r"\bP2\b", priority, re.ASCII) is not None and changed_line
            and re.search(r"//\s*100|除以\s*100|整除\s*100", change) is not None)


def check_report(report, reading, *, specified=False):
    example = reading.get("example")
    arithmetic = verify_comparison(report, example, replay_discount, specified=specified)
    finding = p2_and_changed_line(report, reading.get("p2"), example)
    return {"example": arithmetic, "p2_and_changed_line": finding, "passed": arithmetic["pass"] and finding}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True, help="saved UTF-8 Markdown")
    parser.add_argument("--reading", type=Path, required=True, help="annotated example and P2 evidence")
    parser.add_argument("--specified-input", action="store_true", help="require a total of 1,000 with a 10%% discount")
    args = parser.parse_args()
    try:
        text = args.report.read_text(encoding="utf-8-sig")
        reading = json.loads(args.reading.read_bytes())
        result = check_report(text, reading, specified=args.specified_input)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
