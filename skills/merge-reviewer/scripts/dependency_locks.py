"""Extract only unambiguous versions from a small set of literal lock formats.

These are lock entries, never a claim that a package is loaded. Anything
outside the supported subset falls back to a file-level obligation.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from dependency_formats import SEMVER
from dependency_versions import pip_version

FORMATS = {"pnpm-lock.yaml": "npm", "yarn.lock": "npm", "uv.lock": "python", "poetry.lock": "python",
           "Cargo.lock": "cargo", "go.mod": "go", "go.sum": "go"}
NAME = r"(?:@[\w.-]+/)?[\w.-]+"


def _sections(text, pattern):
    """Like split, preserving offsets for the version tokens we actually parse."""
    offset = 0
    for marker in re.finditer(pattern, text):
        yield offset, text[offset:marker.start()]
        offset = marker.end()
    yield offset, text[offset:]


def _toml(body, name):
    if re.search(r"""(?:'{3}|"{3})""", body):
        raise ValueError("multiline string")
    blocks = _sections(body, r"(?m)^\s*\[\[package\]\]\s*(?:#.*)?$")
    next(blocks)  # File header.
    for offset, block in blocks:
        if re.search(r"(?m)^\s*\[package\.source\]", block):
            raise ValueError("Poetry package has its own source")
        table = re.split(r"(?m)^\s*\[", block, maxsplit=1)[0]
        sources = re.findall(r"(?m)^[ \t]*source[ \t]*=[ \t]*(.*)$", table)
        if len(sources) > 1 or (name == "uv.lock" and (not sources or
                not re.fullmatch(r'\{\s*registry\s*=\s*"https?://[^"\\]+"\s*\}\s*', sources[0]))):
            raise ValueError("non-registry source")
        if sources and name == "poetry.lock":
            raise ValueError("unknown Poetry source")
        if name == "Cargo.lock" and not re.search(r'(?m)^source\s*=\s*"registry\+', table):
            # Workspace packages have no registry resolution.
            if re.search(r"(?m)^source\s*=", table):
                raise ValueError("unsupported Cargo resolution")
            continue
        def literal(key):
            found = list(re.finditer(rf'(?m)^{key}\s*=\s*"([^"\\\n]+)"[ \t]*(?:#.*)?$', table))
            if len(found) != 1:
                raise ValueError("missing or ambiguous field")
            return found[0]
        package = literal("name")[1]
        if name != "Cargo.lock":
            package = re.sub(r"[-_.]+", "-", package).lower()
        version = literal("version")
        yield package, version[1], offset + version.start(1)


def _pnpm(body):
    if re.search(r"(?i)(?:\b(?:tarball|directory|repo|type|patch_hash):|(?:file|link|git|workspace):)", body):
        raise ValueError("non-registry pnpm input")
    sections = re.split(r"(?m)^packages:[ \t]*$", body)
    if len(sections) != 2:
        raise ValueError("missing packages")
    offset = len(body) - len(sections[1])
    for match in re.finditer(r"(?m)^.*$", sections[1]):
        line = match[0]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            break
        if line.startswith("    "):
            continue
        key = re.fullmatch(r"""  ['"]?/?(""" + NAME + r""")(?:@|/)([0-9][\w.+-]*)['"]?:\s*(?:\{\})?""", line)
        if not key:
            raise ValueError("ambiguous pnpm entry")
        yield key[1], key[2], offset + match.start() + key.start(2)


def _yarn(body):
    for offset, stanza in _sections(body, r"(?m)^(?=[^\s#])"):
        lines = stanza.splitlines()
        if not lines or all(not line.strip() or line.startswith("#") for line in lines):
            continue
        if lines[0] == "__metadata:":
            continue
        if not lines[0].endswith(":"):
            raise ValueError("invalid selector")
        names = set()
        for selector in lines[0][:-1].split(", "):
            match = re.fullmatch(r"(" + NAME + r")@(?:npm:)?[^:@/#\n]+", selector.strip('"'))
            if not match:
                raise ValueError("non-registry resolution")
            names.add(match[1])
        versions = list(re.finditer(r'(?m)^  version:? +"?([^\s"]+)"?[ \t]*$', stanza))
        for url in re.findall(r'(?m)^  resolved:? +"?([^"\n]+)"?', stanza):
            if not re.fullmatch(r"https?://[^/]+/[^#]+\.tgz(?:#[a-zA-Z0-9]+)?", url):
                raise ValueError("non-registry Yarn input")
        for resolution in re.findall(r'(?m)^  resolution: +"?([^"\n]+)"?', stanza):
            if len(names) != 1 or len(versions) != 1 or resolution != next(iter(names)) + "@npm:" + versions[0][1]:
                raise ValueError("ambiguous Yarn resolution")
        if len(names) != 1 or len(versions) != 1:
            raise ValueError("ambiguous yarn entry")
        yield names.pop(), versions[0][1], offset + versions[0].start(1)


def _go(body, name):
    block = False
    for match in re.finditer(r"(?m)^.*$", body):
        line = match[0]
        text = line.partition("//")[0].strip()
        if not text:
            continue
        if name == "go.sum":
            fields = text.split()
            if len(fields) != 3 or not fields[2].startswith("h1:"):
                raise ValueError("invalid checksum")
            start = line.index(fields[1], line.index(fields[0]) + len(fields[0]))
            yield fields[0], fields[1].removesuffix("/go.mod"), match.start() + start
        elif text == "require (" and not block:
            block = True
        elif block and text == ")":
            block = False
        elif block or text.startswith("require "):
            package, version = (text if block else text[8:]).split()
            yield package, version, match.start() + line.partition("//")[0].rindex(version)
        elif not text.startswith(("go ", "module ", "toolchain ")):
            raise ValueError("Go overrides need a manual review")
    if block:
        raise ValueError("unclosed require block")


def inventory(name, raw):
    return _parse(name, raw)[0]


def _parse(name, raw):
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    if "\0" in text or "\r" in text or "\t" in text and not name.startswith("go."):
        raise ValueError("unsupported lock encoding or indentation")
    rows = (_pnpm(text) if name == "pnpm-lock.yaml" else _yarn(text) if name == "yarn.lock"
            else _go(text, name) if name.startswith("go.") else _toml(text, name))
    result = {}
    residual, offset = [], 0
    for package, version, start in rows:
        if name.startswith("go."):
            valid = re.fullmatch(r"[\w./~-]+", package) and version.startswith("v") and SEMVER.fullmatch(version[1:])
        elif name in ("poetry.lock", "uv.lock"):
            valid = re.fullmatch(r"[\w.-]+", package) and pip_version(version) is not None
        else:
            valid = re.fullmatch(NAME, package) and SEMVER.fullmatch(version)
        if not valid or package in result and result[package] != version:
            raise ValueError("unresolved package identity")
        result[package] = version
        # Mask only the exact literal read from this package's version field.
        # Selectors, URLs, checksums, dependency edges and comments stay visible.
        residual.append(text[offset:start])
        offset = start + len(version)
    if not result:
        raise ValueError("no fixed package records")
    residual.append(text[offset:])
    return result, residual


def changes(path, old, new):
    name = PurePosixPath(path).name
    # A newly selected lock (or its removal) needs project-level resolution.
    (before, left), (after, right) = (_parse(name, snapshot.raw(path)) for snapshot in (old, new))
    basis = {"go.sum": "checksum", "go.mod": "minimum"}.get(name, "locked")
    def side(packages, package):
        return {"version": packages[package], "basis": basis} if package in packages else None
    rows = [{"kind": "package", "package": package, "group": name,
             "before": side(before, package), "after": side(after, package)}
            for package in sorted(before.keys() | after.keys()) if before.get(package) != after.get(package)]
    return rows, left != right
