"""Determine which package identities can leave the frozen repository."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import re
from xml.etree import ElementTree as ET

import dependency_web_cli as cli
import dependency_locks
import review_coordinator as coordination
from review_validation import exact_package_version, fixed_dependency_version

MAP = ".merge-reviewer/public-packages.json"
NAME = re.compile(r"@?[A-Za-z0-9_][A-Za-z0-9._+-]*(?:[/:][A-Za-z0-9_][A-Za-z0-9._+-]*)*")
VERSION = re.compile(r"v?[0-9][A-Za-z0-9_.+-]{0,95}")
ECOSYSTEMS = {"python", "npm", "nuget", "maven", "gradle", "go", "rust", "cargo"}
PYPI = "https://pypi.org/simple"
NUGET = "https://api.nuget.org/v3/index.json"
NPM = "https://registry.npmjs.org"
SOURCE_OVERRIDES = {
    "python": re.compile(r"\b(?:PIP_(?:EXTRA_)?INDEX_URL|PIP_CONFIG_FILE|UV_(?:DEFAULT_)?INDEX(?:_URL)?)\b|"
                         r"--(?:extra-)?index-url\b|--find-links\b|\bpip\b.*\s-i\s", re.I),
    "nuget": re.compile(r"(?:--?source|--?configfile)\b|Restore(?:Sources|ConfigFile|AdditionalProjectSources)", re.I),
    "npm": re.compile(r"(?:--registry|npm_config_registry|npm\s+config\s+set\s+registry)\b", re.I),
    "cargo": re.compile(r"\bCARGO_REGISTRIES_\w+_INDEX\b|replace-with\s*=", re.I),
}


def normalized(eco, name):
    if eco == "python":
        return re.sub(r"[-_.]+", "-", name.lower())
    return name.lower() if eco in ("npm", "nuget") else name


def valid_version(eco, value):
    return isinstance(value, str) and bool(VERSION.fullmatch(value)) and exact_package_version(eco, value)


def identity(target):
    return coordination.digest({k: target.get(k) for k in (
        "ecosystem", "package", "version", "publisher", "docs_host")})


def _npm_source(data, package, version):
    packages = data.get("packages", {})
    suffix = "node_modules/" + package
    rows = [r for k, r in packages.items() if k == suffix or k.endswith("/" + suffix)]
    return bool(rows and any(r.get("version") == version for r in rows) and all(
        not r.get("link") and r.get("name", package) == package and
        cli.canonical_url(r.get("resolved")) == f"{NPM}/{package}/-/{package.split('/')[-1]}-{r.get('version')}.tgz"
        for r in rows))


def _nuget_source(text):
    root = ET.fromstring(text)
    groups = root.findall("packageSources")
    if len(groups) != 1 or root.find("packageSourceMapping") is not None:
        return False
    items = list(groups[0])
    return bool(len(items) == 2 and items[0].tag == "clear" and items[1].tag == "add"
                and items[1].get("value", "").rstrip("/").lower() == NUGET)


def _pypi_source(text):
    lines = [s.strip().split("#", 1)[0].strip() for s in text.splitlines()]
    options = [s for s in lines if s.startswith("-")]
    return (not any(s.endswith("\\") or " @ " in s or "$" in s for s in lines)
            and len(options) == 1 and re.fullmatch(r"(?:--index-url[= ]+|-i +)https://pypi\.org/simple/?",
                                               options[0]) is not None)


def _registry_lock(text, filename, name, version):
    """Only trust explicit per-package public registry resolutions."""
    packages, _ = dependency_locks._parse(filename, text.encode("utf-8"))
    if packages.get(name) != version:
        return False
    blocks = re.split(r"(?m)^\s*\[\[package\]\]\s*(?:#.*)?$", text)[1:]
    def public_block(block):
        if filename == "uv.lock":
            return re.search(r'(?m)^source\s*=\s*\{\s*registry\s*=\s*"https://pypi\.org/simple/?"\s*\}\s*$', block)
        return re.search(r'(?m)^source\s*=\s*"registry\+https://github\.com/rust-lang/crates\.io-index"\s*$', block)
    matching = [block for block in blocks if re.search(r'(?m)^name\s*=\s*"' + re.escape(name) + r'"[ \t]*$', block)]
    return bool(matching and all(public_block(block) for block in matching))


def _parents(path, file):
    return [(parent / file).as_posix() for parent in PurePosixPath(path).parents]


class PublicInputs:
    """Read project-specific origin information exclusively through FixedSourceCache."""

    def __init__(self, repo, cache):
        self.repo, self.cache = repo, cache
        self.paths = {}
        self.texts = {}
        self.overrides = {}

    def files(self, side):
        if side not in self.paths:
            self.paths[side] = {r["path"] for r in self.repo["sources"][side]["files"]
                                if r.get("mode") in ("100644", "100755")}
        return self.paths[side]

    def text(self, side, path):
        if path not in self.files(side):
            return ""
        key = side, path
        if key not in self.texts:
            raw = self.cache.read(self.repo, side, path)
            self.texts[key] = raw.decode("utf-8-sig", errors="strict") if b"\0" not in raw else ""
        return self.texts[key]

    def mapped(self, side, eco, package):
        # An unreviewed branch cannot introduce a disclosure exception by itself.
        def entry(source):
            data = json.loads(self.text(source, MAP) or "{}")
            return data.get(eco, {}).get(package)
        row = entry(side)
        if not isinstance(row, dict) or row != entry("base"):
            return None
        publisher = row.get("repository", "")
        host = row.get("docs_host", "")
        if (not isinstance(publisher, str) or not isinstance(host, str)
                or (publisher and not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", publisher, re.ASCII))
                or (host and (not re.fullmatch(r"[a-z0-9.-]+", host)
                              or cli.canonical_url("https://" + host) != "https://" + host))
                or not (publisher or host)):
            return None
        return {"path": MAP, "publisher": publisher, "docs_host": host}

    def overridden(self, side, eco):
        if eco not in SOURCE_OVERRIDES:
            return False
        key = side, eco
        if key not in self.overrides:
            def ci_file(path):
                return (path.startswith((".github/workflows/", ".gitlab/ci/")) or
                        PurePosixPath(path).name.lower() in (".gitlab-ci.yml", "azure-pipelines.yml",
                                                            "jenkinsfile", "dockerfile"))
            self.overrides[key] = any(SOURCE_OVERRIDES[eco].search(self.text(side, p))
                                      for p in self.files(side) if ci_file(p))
        return self.overrides[key]

    def registry(self, side, eco, package, version, path):
        files = self.files(side)
        folder = PurePosixPath(path).parent
        filename = PurePosixPath(path).name
        if self.overridden(side, eco):
            return None
        if (eco, filename) in (("python", "uv.lock"), ("cargo", "Cargo.lock")):
            if eco == "cargo" and any(p in files for name in (".cargo/config", ".cargo/config.toml")
                                      for p in _parents(path, name)):
                return None
            if _registry_lock(self.text(side, path), filename, package, version):
                page = "https://pypi.org/project/" if eco == "python" else "https://crates.io/crates/"
                return {"path": path, "registry_page": page + package}
            return None
        if eco == "python":
            if not re.fullmatch(r"requirements.*\.(txt|in)", PurePosixPath(path).name, re.I):
                return None
            if any(p in files for name in ("pip.ini", "pip.conf") for p in _parents(path, name)):
                return None
            if _pypi_source(self.text(side, path)):
                return {"path": path, "registry_page": "https://pypi.org/project/" + package}
        if eco == "nuget":
            if not path.lower().endswith((".csproj", ".fsproj", ".vbproj")):
                return None
            parents = set(PurePosixPath(path).parents)
            configs = [p for p in files if PurePosixPath(p).parent in parents and
                       PurePosixPath(p).name.lower() == "nuget.config"]
            for name in (path, *(p for p in files if PurePosixPath(p).parent in parents and
                         PurePosixPath(p).name.lower() in ("directory.build.props", "directory.build.targets",
                                                         "directory.packages.props"))):
                if re.search(r"Restore(?:Sources|ConfigFile|AdditionalProjectSources)|<Import\b",
                             self.text(side, name), re.I):
                    return None
            if len(configs) == 1 and _nuget_source(self.text(side, configs[0])):
                return {"path": configs[0], "registry_page": "https://www.nuget.org/packages/" + package}
        if eco == "npm":
            if PurePosixPath(path).name not in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
                folder = PurePosixPath(path)
            if any(p in files for p in _parents((folder / "package.json").as_posix(), ".npmrc")):
                return None
            for filename in ("npm-shrinkwrap.json", "package-lock.json"):
                lock = (folder / filename).as_posix()
                if lock in files:
                    if _npm_source(json.loads(self.text(side, lock)), package, version):
                        return {"path": lock, "registry_page": "https://www.npmjs.com/package/" + package}
                    return None
        return None

    def target(self, candidate, index, value, package=None, path=None):
        eco = candidate["ecosystem"]
        name = normalized(eco, package or candidate["package"])
        source = candidate["sources"][index]
        version = value.get("version")
        exact = fixed_dependency_version(value, ecosystem=eco)
        row = {"candidate_id": candidate["id"], "source": source, "ecosystem": eco, "package": name,
               "version": version, "basis": "effective" if exact else "declared"}
        if value.get("local_path"):
            return {**row, "state": "local"}
        if (eco not in ECOSYSTEMS or len(name) > 200 or not NAME.fullmatch(name) or ".." in name
                or (eco in ("python", "nuget") and not re.fullmatch(r"[\w.-]+", name, re.ASCII))):
            return {**row, "state": "unknown-origin"}
        if not valid_version(eco, version):
            return {**row, "state": "unknown-version"}
        try:
            origin = (self.mapped(source, eco, name) or
                      self.registry(source, eco, name, version, path or candidate["target"]))
        except (ValueError, TypeError, KeyError, AttributeError, ET.ParseError, RecursionError):
            origin = None
        if not origin:
            return {**row, "state": "unknown-origin"}
        return {**row, **origin, "state": "public"}

    def plan(self, candidates):
        rows = []
        for candidate in candidates:
            if candidate["kind"] == "package":
                for i, key in enumerate(("before", "after")):
                    if candidate.get(key):
                        rows.append(self.target(candidate, i, candidate[key]))
        return rows
