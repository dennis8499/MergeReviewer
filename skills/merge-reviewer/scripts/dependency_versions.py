"""Compare version constraints that can be verified from fixed dependency inputs."""
from __future__ import annotations

from operator import eq, ge, gt, le, lt
import re


NPM_PARTIAL = re.compile(
    r"v?([0-9]+|[xX*])(?:\.([0-9]+|[xX*]))?(?:\.([0-9]+|[xX*]))?"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
NUGET_VERSION = re.compile(
    r"([0-9]+(?:\.[0-9]+){0,3})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
PIP_VERSION = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[._-]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[._-]?(?P<pre_number>[0-9]+)?)?"
    r"(?:-(?P<post_implicit>[0-9]+)|[._-]?(?P<post>post|rev|r)[._-]?(?P<post_number>[0-9]+)?)?"
    r"(?:[._-]?(?P<dev>dev)[._-]?(?P<dev_number>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[._-][a-z0-9]+)*))?",
    re.IGNORECASE | re.ASCII,
)
PIP_PRERELEASE = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
OPERATORS = {"=": eq, ">=": ge, ">": gt, "<=": le, "<": lt}


def version_key(release, prerelease):
    labels = () if not prerelease else tuple(
        (0, int(label)) if label.isdecimal() else (1, label) for label in prerelease.split(".")
    )
    return release, not labels, labels


def npm_partial(value):
    match = NPM_PARTIAL.fullmatch(value)
    if match is None:
        raise ValueError("Unsupported npm version")
    major, minor, patch, pre, build = match.groups()
    raw = (major, minor, patch)
    length = next((i for i, part in enumerate(raw) if part is None or not part.isdecimal()), 3)
    if (any(part != str(int(part)) for part in raw[:length])
            or (length != 3 and (pre or build))
            or (pre and any(label.isdecimal() and label != str(int(label)) for label in pre.split(".")))):
        raise ValueError("Invalid npm version")
    release = tuple(int(part) for part in raw[:length]) + (0,) * (3 - length)
    return version_key(release, pre), length


def next_release(release, position):
    return release[:position] + (release[position] + 1,) + (0,) * (2 - position)


def npm_comparators(token):
    match = re.fullmatch(r"([<>=~^]{0,2})(.+)", token)
    if match is None:
        raise ValueError("Unsupported npm comparator")
    operator, raw = match.groups()
    lower, length = npm_partial(raw)
    release = lower[0]
    if operator not in ("", "~", "~>", "^", *OPERATORS):
        raise ValueError("Unsupported npm comparator")
    if length == 0:
        return [(lt, version_key((0, 0, 0), "0"))] if operator in (">", "<") else []
    if operator in ("~", "~>", "^"):
        position = min(length - 1, 1) if operator.startswith("~") else next(
            (i for i, part in enumerate(release[:length]) if part), length - 1)
        return [(ge, lower), (lt, version_key(next_release(release, position), "0"))]
    if length == 3:
        return [(OPERATORS[operator or "="], lower)]
    upper = next_release(release, length - 1)
    if operator == ">":
        return [(ge, version_key(upper, None))]
    if operator == "<":
        return [(lt, version_key(release, "0"))]
    if operator == "<=":
        return [(lt, version_key(upper, "0"))]
    if operator == ">=":
        return [(ge, lower)]
    return [(ge, lower), (lt, version_key(upper, "0"))]


def npm_range_part(text):
    if hyphen := re.fullmatch(r"(\S+)\s+-\s+(\S+)", text):
        return npm_comparators(">=" + hyphen[1]) + npm_comparators("<=" + hyphen[2])
    # A comparator and its version may be separated by whitespace.
    text = re.sub(r"([<>=~^])\s+", r"\1", text)
    return [test for token in text.split() for test in npm_comparators(token)]


def npm_ranges(spec):
    try:
        return [npm_range_part(part.strip()) for part in spec.split("||")]
    except (AttributeError, TypeError, ValueError):
        return None


def npm_satisfies(spec, resolved):
    alternatives = npm_ranges(spec)
    if alternatives is None:
        return None
    try:
        version, length = npm_partial(resolved)
        if length != 3:
            return None
    except (TypeError, ValueError):
        return None
    return any(all(op(version, bound) for op, bound in tests)
               and (version[1] or any(not bound[1] and version[0] == bound[0] for _, bound in tests))
               for tests in alternatives)


def nuget_version(text):
    match = NUGET_VERSION.fullmatch(text)
    if not match:
        raise ValueError("Unsupported NuGet version")
    release = tuple(int(part) for part in match[1].split("."))
    return version_key(release + (0,) * (4 - len(release)), match[2].lower() if match[2] else None)


def nuget_range(spec):
    spec = spec.strip()
    if NUGET_VERSION.fullmatch(spec):
        return ((ge, nuget_version(spec)),)
    if exact := re.fullmatch(r"\[\s*([^,\[\]]+?)\s*\]", spec):
        version = nuget_version(exact[1])
        return ((ge, version), (le, version))
    if interval := re.fullmatch(r"([\[(])\s*([^,]*?)\s*,\s*([^,]*?)\s*([\])])", spec):
        left, lower, upper, right = interval.groups()
        return tuple((operator, nuget_version(value)) for operator, value in (
            (ge if left == "[" else gt, lower), (le if right == "]" else lt, upper)) if value)
    raise ValueError("Unsupported NuGet version constraint")


def nuget_satisfies(spec, resolved):
    try:
        version = nuget_version(resolved)
        return all(operator(version, bound) for operator, bound in nuget_range(spec))
    except (TypeError, ValueError):
        return None


def release_parts(value):
    parts = [int(part) for part in value.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def pip_version(value):
    """Normalize the public and local parts needed for PEP 440 equality."""
    match = PIP_VERSION.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        pre = (match["pre"] or "").lower()
        prerelease = (PIP_PRERELEASE.get(pre, pre), int(match["pre_number"] or "0")) if pre else None
        post = match["post_implicit"]
        if match["post"]:
            post = match["post_number"] or "0"
        dev = int(match["dev_number"] or "0") if match["dev"] else None
        public = (int(match["epoch"] or "0"), release_parts(match["release"]),
                  prerelease, int(post) if post is not None else None, dev)
        local = tuple(int(part) if part.isdecimal() else part
                      for part in re.split(r"[._-]", match["local"].lower())) if match["local"] else None
    except ValueError:
        return None
    return public, local


def pip_pin_matches(pin, resolved):
    expected, actual = pip_version(pin), pip_version(resolved)
    if expected is None or actual is None:
        return False
    public, local = expected
    return public == actual[0] and (local is None or local == actual[1])
