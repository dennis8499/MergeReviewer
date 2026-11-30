"""Read the supported static portions of dependency declarations and lockfiles."""
from __future__ import annotations

from dataclasses import dataclass, field
import operator
import re
import shlex
import xml.etree.ElementTree as ET

from dependency_versions import pip_version, release_parts


NAME = re.compile(r"[A-Za-z0-9_.-]+")
VERSION = re.compile(r"[0-9][A-Za-z0-9.!+_-]*")
NPM_NAME = re.compile(r"(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+")
SEMVER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?")
PIP_REQUIREMENT = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)"
                             r"(?:\[([A-Za-z0-9_, .-]+)\])?\s*((?:[<>=!~@(].*)?)")
PIP_PIN = re.compile(r"==\s*(\S+)")
PIP_MARKER = re.compile(r"([a-z_]+)\s*(==|!=|<=|>=|<|>)\s*(['\"])([^'\"]*)\3")
PIP_STRING_MARKERS = {"implementation_name", "os_name", "sys_platform", "platform_system",
                      "platform_version", "platform_machine", "platform_python_implementation"}
PIP_VERSION_MARKERS = {"python_version", "python_full_version", "implementation_version", "platform_release"}
NUMERIC_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+)*")
MARKER_COMPARISONS = {"==": operator.eq, "!=": operator.ne, "<=": operator.le, ">=": operator.ge,
                      "<": operator.lt, ">": operator.gt}
NPM_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
NUGET_ASSETS = ("IncludeAssets", "ExcludeAssets", "PrivateAssets")


class UnsupportedInput(ValueError):
    """The fixed declarations do not establish an applicable dependency set."""


@dataclass(frozen=True)
class Package:
    version: str | None
    basis: str
    details: tuple = ()
    local_path: str | None = None
    marker: str = field(default="", compare=False)


@dataclass
class Inventory:
    # A package may be resolved differently per framework, configuration or path.
    packages: dict = field(default_factory=dict)
    settings: object = ()
    resolution: str = ""
    direct_installations: dict = field(default_factory=dict)
    transitive_installations: set = field(default_factory=set)


def as_text(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("Dependency name or version needs manual resolution")
    return value


def declarations(document, sections):
    result = {}
    for section in sections:
        values = document.get(section, {})
        if not isinstance(values, dict) or any(not isinstance(v, str) for v in values.values()):
            raise ValueError("Dependency declarations must be a name-to-specification map")
        if values:
            result[section] = values
    return result


def npm_manifest(document):
    requirements = declarations(document, NPM_SECTIONS)
    packages = {}
    for section, values in requirements.items():
        for name, spec in values.items():
            as_text(name, NPM_NAME)
            packages[(name, section)] = (
                Package(spec, "pinned") if SEMVER.fullmatch(spec) else Package(None, "unresolved", (spec,)))
    settings = {key: document[key] for key in (
        "overrides", "workspaces", "packageManager", "peerDependenciesMeta", "bundledDependencies",
        "bundleDependencies", "os", "cpu", "libc") if key in document}
    return Inventory(packages, settings)


def npm_lock(document):
    if document.get("lockfileVersion") not in (2, 3) or not isinstance(document.get("packages"), dict):
        raise ValueError("Unsupported npm lockfile format")
    result = Inventory()
    for path, row in document["packages"].items():
        if not isinstance(row, dict):
            raise ValueError("Invalid npm lockfile package")
        name = row.get("name") or ("/" + path).rsplit("/node_modules/", 1)[-1]
        if "/node_modules/" not in "/" + path or row.get("link") is True:
            continue
        as_text(name, NPM_NAME)
        version = as_text(row.get("version"), SEMVER)
        details = tuple(row.get(field) for field in (
            "resolved", "integrity", "dev", "optional", "peer", "devOptional", "os", "cpu", "libc", "inBundle"))
        result.packages[(name, path)] = Package(version, "locked", details)
    return result


class _BuildXmlTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise UnsupportedInput("Custom XML declarations require manual review")


def parse_xml(raw):
    try:
        root = ET.fromstring(raw, parser=ET.XMLParser(target=_BuildXmlTree()))
    except LookupError as error:
        raise UnsupportedInput("XML encoding needs a fixed-source review") from error
    for item in root.iter():
        item.tag = item.tag.rsplit("}", 1)[-1]
    return root


def frozen_xml(element, *, only=None, omit=(), resolve=str, tag_name=str):
    """Compare relevant XML data without treating indentation as a change."""
    return tuple((name, tuple(sorted((key, resolve(value)) for key, value in child.attrib.items())),
                  resolve((child.text or "").strip()), frozen_xml(child, resolve=resolve))
                 for child in element if (name := tag_name(child.tag)) not in omit and (only is None or name in only))


def put(packages, key, entry):
    if key in packages and packages[key] != entry:
        raise ValueError("Conflicting declarations for the same dependency")
    packages[key] = entry


def gradle(text):
    result = Inventory()
    configurations = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("empty="):
            configurations.update(as_text(name.strip(), NAME) for name in line[6:].split(",") if name.strip())
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+):([^=\s]+)=(.+)", line)
        if not match:
            raise ValueError("Unsupported Gradle lockfile entry")
        version = as_text(match[2], VERSION)
        for configuration in match[3].split(","):
            configuration = as_text(configuration.strip(), NAME)
            configurations.add(configuration)
            put(result.packages, (match[1], configuration), Package(version, "locked"))
    result.settings = frozenset(configurations)
    return result


def pip_logical_lines(text):
    pending = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            line = ""
        elif line.endswith("\\"):
            pending.append(line.strip("\\"))
            continue
        if pending:
            line = "".join(pending) + line
            pending.clear()
        yield line
    if pending:
        yield "".join(pending)


def python_requirements(text):
    """Yield requirements and directives in the order pip reads them."""
    for line in pip_logical_lines(text):
        line = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        if not line:
            continue
        include = re.fullmatch(r"(-[rc])(?:[=\s]+)?(.+)|(--requirement|--constraint)[=\s]+(.+)", line)
        if include:
            directive, value = include.group(1, 2) if include[1] else include.group(3, 4)
            try:
                paths = shlex.split(value, comments=False)
            except ValueError:
                paths = []
            yield ("constraint" if directive in ("-c", "--constraint") else "requirement",
                   paths[0] if len(paths) == 1 else None)
            continue
        spec, *hashes = re.split(r"\s+--hash(?:=|\s+)", line)
        requirement, _, marker = spec.partition(";")
        match = PIP_REQUIREMENT.fullmatch(requirement.strip())
        if not match:
            yield "option", line
            continue

        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        extras = sorted(re.sub(r"[-_.]+", "-", part.strip().lower()) for part in (match[2] or "").split(",") if part.strip())
        pin = PIP_PIN.fullmatch(match[3])
        version = pip_version(pin[1]) if pin else None
        marker = marker.strip()
        if version is not None and all(re.fullmatch(r"[A-Za-z0-9]+:[0-9a-fA-F]+", digest.strip()) for digest in hashes):
            basis = "declared" if version[1] is None else "pinned"
            package = Package(pin[1], basis, tuple(sorted(digest.strip() for digest in hashes)), marker=marker)
        else:
            package = Package(None, "unresolved", (match[3], *hashes), marker=marker)
        if atom := PIP_MARKER.fullmatch(marker):
            marker = f'{atom[1]} {atom[2]} "{atom[4]}"'
        yield "package", ((name, (",".join(extras), marker)), package)


def pip_markers_disjoint(requirement, constraint):
    """Prove disjoint simple markers without choosing the helper's OS or Python."""
    left, right = PIP_MARKER.fullmatch(requirement), PIP_MARKER.fullmatch(constraint)
    if not left or not right or left[1] != right[1]:
        return False
    variable, first, second = left[1], left[4], right[4]
    first_op, second_op = left[2], right[2]
    if variable in PIP_VERSION_MARKERS:
        if not all(NUMERIC_RELEASE.fullmatch(value) for value in (first, second)):
            return False
        first, second = release_parts(first), release_parts(second)
    elif variable not in PIP_STRING_MARKERS or {first_op, second_op} - {"==", "!="}:
        return False
    if second_op == "==":
        first, second, first_op, second_op = second, first, second_op, first_op
    if first_op == "==":
        return not MARKER_COMPARISONS[second_op](first, second)
    if first_op in (">", ">="):
        first, second, first_op, second_op = second, first, second_op, first_op
    if first_op in ("<", "<=") and second_op in (">", ">="):
        return first < second or (first == second and (first_op == "<" or second_op == ">"))
    return False


def nuget_item_metadata(item, name):
    nodes = [node for node in item if node.tag.lower() == name.lower()]
    attributes = [value for key, value in item.attrib.items() if key.lower() == name.lower()]
    if len(nodes) + len(attributes) > 1 or any(node.attrib or len(node) for node in nodes):
        raise UnsupportedInput(f"Conditional or repeated NuGet {name} metadata needs project evidence")
    value = (nodes[0].text or "") if nodes else next(iter(attributes), None)
    return value, [node.tag for node in nodes]


def nuget_references(project, item_name, *, resolve, asset_default=None):
    result = {}
    download = item_name == "PackageDownload"
    version_fields = ("Version",) if download else ("Version", "VersionOverride")
    tag = item_name.lower()
    for group in project.findall("ItemGroup"):
        for item in group:
            if item.tag.lower() != tag:
                continue
            if group.get("Condition") or item.get("Condition") or item.get("Remove") or item.get("Update"):
                raise ValueError("Conditional or updated NuGet references need project evaluation")
            include = item.get("Include", "")
            if download:
                include = resolve(include, "PackageDownload Include").strip()
            name = as_text(include, NAME)
            excluded = resolve(item.get("Exclude", ""), "Exclude")
            exclusions = {pattern.strip() for pattern in excluded.split(";") if pattern.strip()}
            if any(not NAME.fullmatch(exclusion) for exclusion in exclusions):
                raise UnsupportedInput("NuGet Exclude needs fixed project evidence")
            if name in exclusions:
                continue
            name = name.lower()
            if any(name == exclusion.lower() for exclusion in exclusions):
                raise UnsupportedInput("Case-dependent NuGet Exclude needs fixed project evidence")
            versions = {}
            metadata_tags = set()
            for name_key in version_fields:
                value, tags = nuget_item_metadata(item, name_key)
                metadata_tags.update(tags)
                versions[name_key] = (value or "").strip()
            spec = versions.get("VersionOverride") or versions["Version"]
            assets = []
            for name_key in NUGET_ASSETS:
                value, tags = nuget_item_metadata(item, name_key)
                metadata_tags.update(tags)
                if value is not None:
                    value = resolve(value, name_key)
                elif asset_default is not None:
                    value = asset_default(name_key)
                if value is not None:
                    flags = tuple(sorted({flag.strip().lower() for flag in value.split(";") if flag.strip()}))
                    assets.append((name_key, flags))
            details = frozen_xml(item, omit=metadata_tags) + tuple(assets)
            put(result, name, (spec, details))
    return result


def nuget_lock(groups):
    result = Inventory()
    for framework, values in groups.items():
        for name, row in values.items():
            if row["type"] == "Project":
                continue
            details = (row.get("contentHash"), row["type"])
            result.packages[(name, framework)] = Package(row["resolved"], "locked", details)
    return result


