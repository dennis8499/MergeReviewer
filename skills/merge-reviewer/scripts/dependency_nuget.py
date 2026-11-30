"""Discover fixed MSBuild inputs and evaluate their static NuGet properties."""
from __future__ import annotations

from functools import partial
from pathlib import PurePosixPath
import re
from xml.etree.ElementTree import ParseError

import dependency_formats as formats
from dependency_formats import UnsupportedInput
from dependency_versions import nuget_satisfies


CENTRAL_PROPS = "Directory.Packages.props"
CENTRAL_PATH = "directorypackagespropspath"
BUILD_PROPS = "Directory.Build.props"
BUILD_TARGETS = "Directory.Build.targets"
RESTORE_PATHS = ("NuGetLockFilePath", "RestoreConfigFile")
RESTORE_PATH_NAMES = frozenset(name.lower() for name in RESTORE_PATHS)
PACKAGE_ITEMS = {"packagereference", "packagedownload", "packageversion", "globalpackagereference"}
RESTORE_FOLDERS = ("RestoreFallbackFolders", "RestoreAdditionalProjectFallbackFolders",
                   "RestoreAdditionalProjectFallbackFoldersExcludes")
RESTORE_PROPERTIES = (
    "ManagePackageVersionsCentrally", "TargetFramework", "TargetFrameworks",
    "RuntimeIdentifier", "RuntimeIdentifiers", "RestorePackagesWithLockFile", "RestoreLockedMode",
    "CentralPackageTransitivePinningEnabled", "CentralPackageVersionOverrideEnabled",
    "RestoreSources", "RestoreAdditionalProjectSources", *RESTORE_FOLDERS,
    "ImportDirectoryBuildTargets", "DirectoryBuildTargetsPath", *RESTORE_PATHS,
)
VARIABLE = re.compile(r"\$\(([A-Za-z_][A-Za-z0-9_.-]*)\)")
# XML cannot contain NUL. Use it to represent a root in the Git tree, without
# accepting host-absolute paths from the captured project.
TREE_ROOT = "\0"


def default_locks(path):
    project = PurePosixPath(path)
    return tuple((project.parent / name).as_posix() for name in
                 (f"packages.{project.stem.replace(' ', '_')}.lock.json", "packages.lock.json"))


def default_central_props(path):
    return ((parent / CENTRAL_PROPS).as_posix() for parent in PurePosixPath(path).parents)


def dynamic(value):
    return value is None or any(token in value for token in ("$(", "%(", "@("))


class NuGetProject:
    def __init__(self, snapshot, path):
        self.snapshot = snapshot
        self.path = path
        self.inputs = set()
        self.possible_paths = set()
        self.possible_central_paths = set()
        self.properties = {}
        self.values = {}
        self.documents = []
        self.asset_defaults = {}
        self.visited = set()
        self.error = None
        self.lock = self.config = None
        self.central_props = None
        if path not in snapshot.files:
            return

        if source := snapshot.nearest(path, BUILD_PROPS):
            self.read(source, True, frozenset())
        self.central_props = self.read_central_props()
        self.read(path, True, frozenset())
        self.read_targets()
        self.properties = {name: self.values[name.lower()] for name in RESTORE_PROPERTIES if name.lower() in self.values}
        if any(dynamic(value) for value in self.properties.values()):
            self.unresolved("Cannot resolve a conditional or dynamic MSBuild restore property")
        for name, value in self.properties.items():
            if name in RESTORE_FOLDERS and value is not None:
                self.properties[name] = tuple(path.strip() for path in value.split(";") if path.strip())
            elif name not in RESTORE_PATHS and value and TREE_ROOT in value:
                self.unresolved("MSBuild restore property needs project evidence")

        defaults = default_locks(path)
        self.lock = self.restore_path("NuGetLockFilePath")
        if not self.properties.get("NuGetLockFilePath"):
            self.lock = defaults[0] if defaults[0] in snapshot.files else defaults[1]
        self.config = self.restore_path("RestoreConfigFile")
        self.inputs.update(value for value in (self.lock, self.config) if value is not None)
        if self.error is not None:
            self.inputs.update(self.possible_paths)
            self.inputs.update(defaults)

    def unresolved(self, reason):
        if self.error is None:
            self.error = UnsupportedInput(reason)

    def expand(self, value, source):
        def replace(match):
            name = match[1].lower()
            if name == "msbuildprojectdirectory":
                return TREE_ROOT + PurePosixPath(self.path).parent.as_posix()
            if name == "msbuildprojectname":
                return PurePosixPath(self.path).stem
            if name == "msbuildthisfiledirectory":
                return TREE_ROOT + PurePosixPath(source).parent.as_posix() + "/"
            known = self.values.get(name)
            return known if known is not None else match[0]

        return VARIABLE.sub(replace, value)

    def fixed_path(self, owner, value, *, wildcard=False):
        if dynamic(value) or ";" in value or (not wildcard and re.search(r"[*?]", value)):
            return None
        if value.startswith(TREE_ROOT):
            return self.snapshot.relative(".", value[len(TREE_ROOT):], windows=True)
        return self.snapshot.relative(owner, value, windows=True)

    def wildcard_inputs(self, source, value):
        if not re.search(r"[*?]", value):
            return ()
        pattern = self.fixed_path(source, value, wildcard=True)
        if pattern is None or not re.search(r"[*?]", pattern):
            return ()
        parts = pattern.split("/")
        regex = []
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            if part == "**":
                regex.append(r".+" if last else r"(?:[^/]+/)*")
            else:
                regex.append(re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]"))
                if not last:
                    regex.append("/")
        matches = re.compile("".join(regex), re.IGNORECASE)
        return sorted(path for path in self.snapshot.files if matches.fullmatch(path))

    def restore_path(self, name):
        value = self.properties.get(name)
        if value:
            path = self.fixed_path(self.path, value)
            if path not in (None, "."):
                return path
            self.unresolved(f"{name} must resolve to a fixed in-Repo file")
        return None

    def read_central_props(self):
        enabled = self.values.get("importdirectorypackagesprops", "")
        if enabled is not None and enabled.lower() == "false":
            return None
        redirected = self.values.get(CENTRAL_PATH, "")
        uncertain = enabled is None or enabled.lower() not in ("", "true") or redirected is None
        selected, possible = None, set()
        if redirected:
            path = self.fixed_path(self.path, redirected)
            if path not in (None, "."):
                self.inputs.add(path)
                possible.update(self.snapshot.case_variants(path))
                if path in possible:
                    selected = path
            # NuGet expects an absolute override. Only paths anchored by a
            # fixed MSBuild directory property can establish that selection.
            uncertain |= path in (None, ".") or not redirected.startswith(TREE_ROOT)
        else:
            for path in default_central_props(self.path):
                possible.update(self.snapshot.case_variants(path))
                if path in possible:
                    selected = path
                    break
        if uncertain or possible - {selected}:
            self.unresolved("Central NuGet props selection needs project evidence")
            if uncertain:
                for path in self.possible_central_paths:
                    self.inputs.add(path)
                    possible.update(self.snapshot.case_variants(path))
            for path in sorted(possible):
                self.read(path, False, frozenset())
            return None
        if selected:
            self.read(selected, True, frozenset())
        return selected

    def read_targets(self):
        enabled = self.values.get("importdirectorybuildtargets", "")
        if enabled is not None and enabled.lower() == "false":
            return
        source = self.snapshot.nearest(self.path, BUILD_TARGETS)
        redirected = self.values.get("directorybuildtargetspath", "")
        if redirected != "" or enabled is None or enabled.lower() not in ("", "true"):
            self.unresolved("Directory.Build.targets activation needs project evidence")
            if target := self.fixed_path(self.path, redirected):
                self.read(target, False, frozenset())
            if source:
                self.read(source, False, frozenset())
        elif source:
            self.read(source, True, frozenset())

    def read(self, source, active, chain):
        self.inputs.add(source)
        if source in chain:
            self.unresolved("Cyclic MSBuild imports need project evidence")
            return
        visit = source, active
        if visit in self.visited:
            return
        self.visited.add(visit)
        try:
            document = self.snapshot.parse(source, formats.parse_xml)
            if document.tag != "Project":
                raise UnsupportedInput("Expected an MSBuild project")
            if active:
                self.documents.append((source, document))
            self.read_elements(document, source, active, chain | {source})
        except (ValueError, KeyError, ParseError, RecursionError) as error:
            self.unresolved(str(error) if isinstance(error, UnsupportedInput)
                            else "MSBuild input needs a fixed-source review")

    def read_elements(self, parent, source, active, chain):
        for node in parent:
            if node.tag == "PropertyGroup":
                self.read_properties(node, source, active and not node.get("Condition"))
            elif node.tag == "ItemDefinitionGroup":
                self.read_asset_defaults(node, source, active and not node.get("Condition"))
            elif node.tag == "Import":
                value = self.expand(node.get("Project", ""), source)
                path = self.fixed_path(source, value)
                applicable = active and not node.get("Condition")
                if not applicable or path in (None, "."):
                    self.unresolved("Conditional or dynamic MSBuild imports need project evidence")
                if path not in (None, "."):
                    self.read(path, applicable, chain)
                elif value:
                    for matched in self.wildcard_inputs(source, value):
                        self.read(matched, False, chain)
            elif node.tag == "ImportGroup":
                self.read_elements(node, source, active and not node.get("Condition"), chain)
            elif node.tag == "Choose":
                self.unresolved("Conditional MSBuild inputs need project evidence")
                for choice in node:
                    self.read_elements(choice, source, False, chain)
            elif node.tag == "Target" and self.target_writes_packages(node, source):
                self.unresolved("NuGet package items created in MSBuild targets need fixed project evidence")

    def target_writes_packages(self, target, source):
        restore = any(name.strip().casefold() == "collectpackagereferences"
                      for attr in ("Name", "BeforeTargets", "AfterTargets")
                      for name in target.get(attr, "").split(";"))
        for item in target.iter():
            if item.tag.lower() in PACKAGE_ITEMS:
                return True
            if item.tag == "Output" and (name := item.get("ItemName")):
                # MSBuild expands ItemName when the task runs, after target properties can change.
                if (restore and dynamic(name)) or self.expand(name, source).lower() in PACKAGE_ITEMS:
                    return True
        return False

    def read_properties(self, group, source, active):
        for item in group:
            name = item.tag.lower()
            value = self.expand((item.text or "").strip(), source)
            if name in RESTORE_PATH_NAMES or name == CENTRAL_PATH:
                path = self.fixed_path(self.path, value)
                if path not in (None, "."):
                    paths = self.possible_central_paths if name == CENTRAL_PATH else self.possible_paths
                    paths.add(path)
            self.values[name] = value if active and not item.get("Condition") and not len(item) else None

    def read_asset_defaults(self, group, source, active):
        names = {name.lower(): name for name in formats.NUGET_ASSETS}
        for definition in group:
            if definition.tag.lower() != "packagereference":
                continue
            if not active or definition.attrib:
                self.unresolved("Conditional PackageReference defaults need project evidence")
                continue
            for item in definition:
                name = names.get(item.tag.lower())
                if name is None or item.attrib or len(item):
                    self.unresolved("PackageReference default metadata needs project evidence")
                else:
                    self.asset_defaults[name] = (item.text or "", source)

    def reference_value(self, value, field, *, source):
        resolved = self.expand(value, source)
        if dynamic(resolved) or TREE_ROOT in resolved:
            raise UnsupportedInput(f"NuGet {field} needs fixed project evidence")
        return resolved

    def asset_default(self, name):
        if name in self.asset_defaults:
            value, source = self.asset_defaults[name]
            return self.reference_value(value, name, source=source)

    def references(self, item_name):
        if self.error is not None:
            raise self.error
        result = {}
        defaults = self.asset_default if item_name == "PackageReference" else None
        for source, document in self.documents:
            resolve = partial(self.reference_value, source=source)
            for name, (declared, details) in formats.nuget_references(
                document, item_name, resolve=resolve, asset_default=defaults
            ).items():
                version = resolve(declared, "version property")
                formats.put(result, name, (version, details))
        return result


def lock_group_rows(document):
    groups = document.get("dependencies")
    if not isinstance(groups, dict):
        raise UnsupportedInput("Invalid NuGet lockfile dependencies")
    result = {}
    for target, values in groups.items():
        if not isinstance(values, dict):
            raise UnsupportedInput("Invalid NuGet lockfile target")
        rows = {}
        for name, row in values.items():
            key = formats.as_text(name, formats.NAME).lower()
            if key in rows or not isinstance(row, dict):
                raise UnsupportedInput("Invalid or repeated NuGet lockfile package")
            if row.get("type") not in ("Direct", "Transitive", "CentralTransitive", "Project"):
                raise UnsupportedInput("NuGet lockfile package type needs project evidence")
            if row["type"] != "Project":
                formats.as_text(row.get("resolved"), formats.VERSION)
            rows[key] = row
        result[target] = rows
    return result


def checked_lock_rows(target, rows, roots):
    selected = {}
    pending = sorted(roots, reverse=True)
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        row = rows[name]
        selected[name] = row
        dependencies = row.get("dependencies", {})
        if not isinstance(dependencies, dict):
            raise UnsupportedInput("NuGet lockfile dependency ranges need project evidence")
        for child, spec in dependencies.items():
            key = formats.as_text(child, formats.NAME).lower()
            if key not in rows:
                raise UnsupportedInput(f"NuGet lockfile target {target} is missing {child}, required by {name}")
            dependency = rows[key]
            if dependency["type"] != "Project":
                resolved = dependency["resolved"]
                satisfies = nuget_satisfies(spec, resolved) if isinstance(spec, str) else None
                if satisfies is None:
                    raise UnsupportedInput(f"NuGet lockfile target {target} needs manual review of the range for {child}, required by {name}")
                if not satisfies:
                    raise UnsupportedInput(
                        f"NuGet lockfile target {target} resolves {child} to {resolved}, which contradicts {name}'s range {spec}"
                    )
            pending.append(key)
    return selected


def effective_lock_groups(document):
    groups = lock_group_rows(document)
    result = {}
    for target, delta in groups.items():
        framework, separator, _ = target.partition("/")
        if not separator:
            result[target] = checked_lock_rows(target, delta, delta)
            continue
        if framework not in groups:
            raise UnsupportedInput(f"NuGet runtime lockfile target {target} has no matching framework group")
        rows = {**groups[framework], **delta}
        # RID groups store differences. Follow the effective edges so an
        # overridden package can drop a dependency inherited from the TFM.
        roots = set(delta) | {name for name, row in rows.items() if row["type"] in ("Direct", "Project")}
        result[target] = checked_lock_rows(target, rows, roots)
    return result
