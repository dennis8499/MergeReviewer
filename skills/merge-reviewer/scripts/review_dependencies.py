"""Create review obligations from the selected Repo's fixed dependency inputs."""
from __future__ import annotations

import codecs
from functools import cached_property, partial
import json
from pathlib import PurePosixPath
import posixpath
import re
from xml.etree.ElementTree import ParseError

import dependency_formats as formats
from dependency_formats import UnsupportedInput
import dependency_gradle as gradle
import dependency_locks
import review_policy
from dependency_maven import MavenProjects
import dependency_npm as npm
from dependency_nuget import CENTRAL_PROPS, NuGetProject, default_central_props, default_locks, effective_lock_groups
from dependency_versions import nuget_range, nuget_satisfies, nuget_version, pip_pin_matches


REGULAR = {"100644", "100755"}
GRADLE_LOCK_FILES = ("gradle.lockfile", "buildscript-gradle.lockfile")
NUGET_PROJECTS = (".csproj", ".fsproj", ".vbproj")
MAVEN_SETTINGS = {
    "extensions.xml": "Maven core extensions changed",
    "maven.config": "Maven command-line configuration changed",
}
PIP_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
)
PIP_ENCODING_COOKIE = re.compile(br"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
MANUAL_FILES = {
    "nuget.config": "nuget", "packages.config": "nuget", "directory.build.props": "nuget",
    "directory.build.targets": "nuget", "settings.xml": "maven",
    "build.gradle": "gradle", "build.gradle.kts": "gradle", "settings.gradle": "gradle",
    "settings.gradle.kts": "gradle", "gradle.properties": "gradle", "libs.versions.toml": "gradle",
    "pnpm-lock.yaml": "npm", "pnpm-workspace.yaml": "npm", "yarn.lock": "npm", ".yarnrc.yml": "npm",
    ".npmrc": "npm", "uv.lock": "python", "poetry.lock": "python", "pyproject.toml": "python",
    "pipfile": "python", "pipfile.lock": "python", "pip.conf": "python", "pip.ini": "python",
    "setup.cfg": "python", "setup.py": "python",
}
INPUT_ERRORS = (ValueError, ParseError, UnicodeError, TypeError, KeyError, AttributeError, RecursionError)


def dependency_format(path):
    file = PurePosixPath(path)
    if "node_modules" in file.parts:
        return None
    name = file.name
    if file.suffix.lower() in NUGET_PROJECTS:
        return "nuget-project"
    if name.casefold() == CENTRAL_PROPS.casefold() or re.fullmatch(r"packages(?:\..+)?\.lock\.json", name):
        return "nuget-input"
    if name == "package.json" or name in npm.LOCKS:
        return "npm-input"
    if name == "pom.xml":
        return "maven"
    if name in MAVEN_SETTINGS and file.parent.name == ".mvn":
        return "maven-settings"
    if name in GRADLE_LOCK_FILES:
        return "gradle"
    if file.parent.parts[-2:] == ("gradle", "dependency-locks") and name.endswith(".lockfile"):
        return "gradle-legacy"
    if re.fullmatch(r"(?:constraints.*\.(?:txt|in)|pylock(?:\..+)?\.toml)", name, re.I):
        return "manual-python"
    if (re.fullmatch(r"requirements.*\.(?:txt|in)", name, re.I)
            or file.suffix.lower() in {".txt", ".in"} and any(part.lower() == "requirements" for part in file.parent.parts)):
        return "python"
    if name.lower() in MANUAL_FILES:
        return "manual-" + MANUAL_FILES[name.lower()]
    return None


class Snapshot:
    def __init__(self, repo, source, cache, parsed):
        self.repo = repo
        self.source = source
        self.cache = cache
        self.files = {row["path"]: row for row in repo["sources"][source]["files"]}
        self.parsed = parsed

    @staticmethod
    def relative(owner, value, *, windows=False):
        if not isinstance(value, str) or not value or re.search(r"[:\x00-\x1f$%]", value):
            return None
        if windows:
            value = value.replace("\\", "/")
        if "\\" in value or value.startswith(("/", "~")):
            return None
        path = posixpath.normpath(posixpath.join(posixpath.dirname(owner), value))
        return path if path != ".." and not path.startswith("../") else None

    def blob(self, path):
        row = self.files[path]
        if row.get("mode") not in REGULAR:
            raise UnsupportedInput("Dependency input is not a regular file")
        return row["blob_sha"]

    def raw(self, path):
        return self.parse(path, bytes)

    def parse(self, path, parser):
        blob = self.blob(path)
        key = parser, blob
        if key not in self.parsed:
            self.parsed[key] = parser(self.cache.read(self.repo, self.source, path))
        return self.parsed[key]

    def document(self, path):
        value = self.parse(path, json.loads)
        if not isinstance(value, dict):
            raise UnsupportedInput("Expected a dependency JSON object")
        return value

    def nearest(self, path, name):
        return next((candidate for parent in PurePosixPath(path).parents
                     if (candidate := (parent / name).as_posix()) in self.files), None)

    @cached_property
    def paths_by_case(self):
        result = {}
        for path in self.files:
            result.setdefault(path.casefold(), []).append(path)
        return result

    def case_variants(self, path):
        return self.paths_by_case.get(path.casefold(), ())


def nuget_requested_range_matches(row, spec):
    requested = row.get("requested")
    try:
        return isinstance(requested, str) and nuget_range(requested) == nuget_range(spec)
    except ValueError as error:
        raise UnsupportedInput("NuGet range needs manual resolution") from error


def nuget_inventory(snapshot, project):
    path = project.path
    if path not in snapshot.files:
        return formats.Inventory()
    properties = project.properties
    refs = project.references("PackageReference")
    transitive = {}
    if properties.get("ManagePackageVersionsCentrally", "").lower() == "true":
        central = project.references("PackageVersion")
        refs = {name: (spec or central.get(name, ("", ()))[0], detail) for name, (spec, detail) in refs.items()}
        if properties.get("CentralPackageTransitivePinningEnabled", "").lower() == "true":
            transitive = {name: entry for name, entry in central.items() if name not in refs}
    if any(not spec for spec, _ in refs.values()):
        raise UnsupportedInput("A NuGet version could not be resolved from the project declarations")
    downloads = project.references("PackageDownload")
    if any(not spec for spec, _ in downloads.values()):
        raise UnsupportedInput("A PackageDownload version could not be resolved from the project declarations")
    frameworks = (properties.get("TargetFrameworks") or properties.get("TargetFramework") or "").split(";")
    lock, config = project.lock, project.config
    other_items = {"projectreference", "globalpackagereference"}
    additional_references = tuple((group.get("Condition"), items)
                                  for _, document in project.documents for group in document.findall("ItemGroup")
                                  if (items := formats.frozen_xml(group, only=other_items, tag_name=str.lower)))
    global_references = project.references("GlobalPackageReference")
    settings = (
        {key: value for key, value in properties.items() if key not in ("TargetFramework", "TargetFrameworks")},
        additional_references,
        tuple(sorted(global_references.items())),
        tuple(sorted(downloads.items())),
        tuple((name, detail) for name, (_, detail) in sorted(refs.items()) if detail),
        snapshot.blob(config) if config in snapshot.files else None,
        project.central_props,
    )
    settings = settings if any(settings) else ()
    if lock not in snapshot.files:
        if properties.get("RestoreLockedMode", "").lower() == "true" and refs:
            raise UnsupportedInput("The fixed project requires a NuGet lockfile that was not captured")
        if transitive and (refs or additional_references or downloads):
            settings += (("central-transitive", tuple(sorted(transitive.items()))),)
        packages = {}
        for name, (spec, _) in refs.items():
            pin = re.fullmatch(r"\[\s*([^\[\], ]+)\s*\]", spec)
            if pin:
                nuget_version(pin[1])
                version = formats.Package(pin[1], "pinned")
            else:
                try:
                    nuget_range(spec)
                except ValueError:
                    declared_range = None
                else:
                    declared_range = spec
                version = formats.Package(declared_range, "unresolved", (spec,))
            for framework in frameworks:
                packages[(name, framework)] = version
        return formats.Inventory(packages, settings, "declarations")
    if (not properties.get("NuGetLockFilePath") and lock == default_locks(path)[1] and sum(
        PurePosixPath(name).parent == PurePosixPath(path).parent and name.lower().endswith(NUGET_PROJECTS)
        for name in snapshot.files
    ) != 1):
        raise UnsupportedInput("Default NuGet lockfile cannot be bound to one project")
    groups = effective_lock_groups(snapshot.document(lock))
    if frameworks != [""] and set(frameworks) != {target.split("/")[0] for target in groups}:
        raise UnsupportedInput("NuGet lockfile target frameworks differ from the project")
    runtimes = {value.strip().lower() for key in ("RuntimeIdentifier", "RuntimeIdentifiers")
                for value in properties.get(key, "").split(";") if value.strip()}
    locked_runtimes = {target.partition("/")[2].lower() for target in groups}
    if runtimes - locked_runtimes:
        raise UnsupportedInput("NuGet lockfile is missing declared runtime targets")
    for values in groups.values():
        direct = {name: row for name, row in values.items() if row["type"] == "Direct"}
        if direct.keys() != refs.keys():
            raise UnsupportedInput("NuGet lockfile does not reflect the fixed PackageReference declarations")
        for name, (spec, _) in refs.items():
            row = direct[name]
            if not nuget_requested_range_matches(row, spec):
                raise UnsupportedInput("NuGet lockfile does not reflect the fixed PackageReference declarations")
            if nuget_satisfies(spec, row["resolved"]) is not True:
                raise UnsupportedInput("NuGet lockfile resolved version contradicts its fixed constraint")
        for name, row in values.items():
            kind = row["type"]
            pin = transitive.get(name)
            if kind == "Transitive" and pin is not None:
                raise UnsupportedInput("NuGet lockfile has not applied the fixed central transitive pin")
            if kind == "CentralTransitive" and (pin is None or not nuget_requested_range_matches(row, pin[0])
                                                or nuget_satisfies(pin[0], row["resolved"]) is not True):
                raise UnsupportedInput("NuGet lockfile does not reflect the fixed central transitive pin")
    locked = formats.nuget_lock(groups)
    locked.settings = settings
    locked.resolution = "lockfile"
    return locked


def requirement_events(raw):
    encoding = next((encoding for bom, encoding in PIP_BOMS if raw.startswith(bom)), None)
    if encoding is None:
        encoding = "utf-8"
        for line in raw.split(b"\n", 2)[:2]:
            if cookie := PIP_ENCODING_COOKIE.match(line):
                encoding = cookie[1].decode("ascii")
                break
    try:
        text = raw.decode(encoding)
    except (LookupError, UnicodeError) as error:
        raise UnsupportedInput("pip requirements encoding needs a fixed-source review") from error
    return tuple(formats.python_requirements(text))


def pip_project(snapshot, path):
    """Return the evidence paths even when one include needs manual resolution."""
    inputs, options, constraints, completed = {path}, [], {}, {}
    result = formats.Inventory()
    if path not in snapshot.files:
        return inputs, result, None

    def flatten(file, constraint=False, active=frozenset()):
        if file in active:
            raise UnsupportedInput("Cyclic pip requirements or constraints")
        visit = file, constraint
        if visit in completed:
            had_options, error = completed[visit]
            if error is not None:
                raise error
            if had_options:
                raise UnsupportedInput("Repeated pip source options need a fixed installation-order review")
            # Repeating identical package or constraint declarations leaves the inventory unchanged.
            return
        initial_options = len(options)
        first_error = None
        for kind, value in snapshot.parse(file, requirement_events):
            try:
                if kind == "option":
                    options.append((constraint, value))
                elif kind == "package":
                    key, package = value
                    if constraint and key[1][0]:
                        raise UnsupportedInput("pip constraints cannot declare extras")
                    formats.put(constraints if constraint else result.packages, key, package)
                else:
                    target = snapshot.relative(file, value, windows=True)
                    if target:
                        inputs.add(target)
                    if target not in snapshot.files:
                        raise UnsupportedInput("pip include is missing or has no fixed in-Repo path")
                    flatten(target, kind == "constraint", active | {file})
            except INPUT_ERRORS as error:
                first_error = first_error or error
        completed[visit] = len(options) != initial_options, first_error
        if first_error is not None:
            raise first_error

    try:
        flatten(path)
        limits = {}
        for (name, (_, marker)), limit in constraints.items():
            limits.setdefault(name, []).append((marker, limit))
        for key, package in result.packages.items():
            name, (_, marker) = key
            # A constraint must cover every build allowed by the declaration.
            if package.basis in ("declared", "pinned") and any(
                not formats.pip_markers_disjoint(marker, condition)
                and not pip_pin_matches(limit.version, package.version)
                for condition, limit in limits.get(name, ())
            ):
                result.packages[key] = formats.Package(None, "unresolved", (package,))
        result.settings = (tuple(options), tuple(sorted(constraints.items()))) if options or constraints else ()
    except INPUT_ERRORS as error:
        return inputs, result, error
    return inputs, result, None


def gradle_inventory(snapshot, path):
    if path not in snapshot.files:
        return formats.Inventory(settings=frozenset())
    return formats.gradle(snapshot.raw(path).decode("utf-8-sig"))


def gradle_inventory_for_groups(inventory, groups):
    return formats.Inventory(
        packages={key: package for key, package in inventory.packages.items() if key[1] in groups},
        settings=inventory.settings & groups,
    )


def gradle_empty_state_changes(before, after, before_legacy, after_legacy, packages):
    before_effective = before.settings | before_legacy
    after_effective = after.settings | after_legacy
    return ((before.settings - after_effective) | (after.settings - before_effective)) - {group for _, group in packages}


def gradle_activity_for(scope, group):
    return scope.get(group, scope.get(None, False))


GRADLE_PROJECT_LOCK_DECLARATIONS = partial(gradle.declarations, project_only=True)


def uses_gradle_project_lock(snapshot, script, root, path, default):
    declarations = snapshot.parse(script, GRADLE_PROJECT_LOCK_DECLARATIONS)
    if not declarations:
        return path == default
    root_script = (PurePosixPath(root) / PurePosixPath(script).name).as_posix() if root is not None else None
    return all(direct and (owner := (root_script if root_project else script)) is not None
               and snapshot.relative(owner, value) == path
               for value, _, direct, root_project in declarations)


def gradle_lock_activities(snapshot, path, default, legacy, entries):
    consumer = PurePosixPath(default)
    owners = entries.default_entries(consumer.parent.as_posix())
    if not owners:
        return {}
    scripts = {}
    for name in sorted(gradle.BUILD_SCRIPTS):
        script = (consumer.parent / name).as_posix()
        if script in snapshot.files:
            parser = gradle.kotlin_locking_declarations if name.endswith(".kts") else gradle.locking_declarations
            try:
                scripts[script] = snapshot.parse(script, parser)
            except INPUT_ERRORS:
                scripts[script] = None
    if not scripts:
        return dict.fromkeys(owners, (dict.fromkeys(legacy, True),)) if path == default and legacy else {}

    buildscript = consumer.name == "buildscript-gradle.lockfile"
    activities = {}
    for entry, root in owners.items():
        scopes = []
        for script, declarations in scripts.items():
            scope = {}
            if declarations is not None:
                try:
                    if buildscript or uses_gradle_project_lock(snapshot, script, root, path, default):
                        scope = gradle.lock_activity(declarations, entry[1], buildscript=buildscript, legacy=legacy)
                except INPUT_ERRORS:
                    pass
            scopes.append(scope)
        if any(state is not False for scope in scopes for state in scope.values()):
            activities[entry] = tuple(scopes)
    return activities


def gradle_lock_target(legacy):
    configuration = PurePosixPath(legacy).stem
    directory = PurePosixPath(legacy).parents[2]
    if configuration == "buildscript-classpath":
        return "classpath", (directory / "buildscript-gradle.lockfile").as_posix()
    return configuration, (directory / "gradle.lockfile").as_posix()


def gradle_legacy_applies(snapshot, legacy, configuration, modern):
    if legacy not in snapshot.files:
        return False
    try:
        return configuration not in gradle_inventory(snapshot, modern).settings
    except INPUT_ERRORS:
        return True


def fixed_sides(repo):
    preview = repo["native"].get("merge_preview") or {}
    if preview.get("status") == "clean":
        return "base", "merge-preview"
    left = "base" if repo["sources"]["base"]["ref"] == repo["diff_base"] else "merge-base"
    return left, "head"


def covered_npm_installations(before, after):
    covered = set()
    for key in before.direct_installations.keys() | after.direct_installations.keys():
        old, new = before.direct_installations.get(key), after.direct_installations.get(key)
        if old == new:
            covered.add(old)
        elif old is None and new not in before.packages:
            covered.add(new)
        elif new is None and old not in after.packages:
            covered.add(old)
    return covered - before.transitive_installations - after.transitive_installations


def candidates(context, manifest, api, *, cache=None):
    from review_workspace import FixedSourceCache, repository

    repo = repository(manifest, manifest["selected_repo"])
    if not manifest["required_coverage"]:
        return []
    cache = cache if cache is not None else FixedSourceCache(context, api)
    sides = fixed_sides(repo)
    parsed = {}
    old, new = [Snapshot(repo, source, cache, parsed) for source in sides]
    all_paths = old.files.keys() | new.files.keys()
    changed = {path for path in all_paths if old.files.get(path) != new.files.get(path)}
    if not changed:
        return []
    kinds = {path: kind for path in all_paths if (kind := dependency_format(path))}
    extra_locks = {}
    if review_policy.requires_coverage(manifest):
        for path in changed:
            file = PurePosixPath(path)
            if file.name in dependency_locks.FORMATS and "node_modules" not in file.parts:
                extra_locks[path] = dependency_locks.FORMATS[file.name]

    # Discover consumers from both versions before intersecting their inputs with the changed paths.
    # Batch the initial declarations once per object, including unchanged parents and projects.
    if isinstance(cache, FixedSourceCache):
        declarations = gradle.BUILD_SCRIPTS | set(gradle.SETTINGS_FILES) | {"package.json"}
        requests, seen = [], set()
        for snapshot in (old, new):
            for path, kind in sorted(kinds.items()):
                if (kind not in ("nuget-project", "maven", "python")
                        and PurePosixPath(path).name not in declarations
                        or path not in snapshot.files or snapshot.files[path]["mode"] not in REGULAR):
                    continue
                blob = snapshot.blob(path)
                if blob not in seen:
                    seen.add(blob)
                    requests.append({"repo": repo["id"], "source": snapshot.source, "path": path})
        cache.prefetch(manifest, requests)

    result, handled = [], set()
    legacy_configurations = {old: {}, new: {}}
    changes_by_path = {}
    for row in manifest["required_coverage"]:
        changes_by_path.setdefault(row["path"], []).append(row)

    def common(ecosystem, scope, paths):
        paths = sorted(paths)
        anchors = [row for path in paths for row in changes_by_path.get(path, [])]
        if not anchors:
            anchors = [{"repo": repo["id"], "source": sides[1] if path in new.files else sides[0], "path": path}
                       for path in paths]
        return {"ecosystem": ecosystem, "target": scope, "paths": paths, "sources": list(sides),
                "related_changes": anchors}

    def manual(ecosystem, scope, paths, reason):
        handled.update(paths)
        result.append({**common(ecosystem, scope, paths), "kind": "file", "reason": reason})

    def has_gradle_file(path):
        return any(row["ecosystem"] == "gradle" and row["kind"] == "file" and path in row["paths"] for row in result)

    def compare(ecosystem, scope, paths, load, *, gradle_scope=None):
        handled.update(paths)
        try:
            before, after = load(old), load(new)
        except INPUT_ERRORS as error:
            reason = str(error) if isinstance(error, UnsupportedInput) else "Dependency input needs a fixed-source review"
            manual(ecosystem, scope, paths, reason)
            return
        if {before.resolution, after.resolution} == {"declarations", "lockfile"}:
            manual(ecosystem, scope, paths, "Adding or removing the active lockfile changes how versions are resolved")
            return
        item = common(ecosystem, scope, paths)
        unresolved = None
        keys = (before.packages.keys() | after.packages.keys()) - covered_npm_installations(before, after)
        for name, group in sorted(keys, key=lambda key: (key[0], repr(key[1]))):
            previous, current = before.packages.get((name, group)), after.packages.get((name, group))
            if previous == current:
                continue
            if ecosystem == "python" and any(pkg is not None and pkg.basis == "unresolved" for pkg in (previous, current)):
                unresolved = "pip requirement or applicable constraint needs a fixed version review"
                continue
            if ecosystem == "npm" and isinstance(group, str) and any(
                pkg is not None and pkg.local_path is not None and pkg.basis == "unresolved" for pkg in (previous, current)
            ):
                unresolved = "npm workspace link has no fixed package version"
                continue
            if ecosystem == "python":
                group = group[0], (current or previous).marker
            row = {**item, "kind": "package", "package": name, "group": list(group) if isinstance(group, tuple) else group}
            for key, package in (("before", previous), ("after", current)):
                row[key] = None if package is None else {"version": package.version, "basis": package.basis}
                if package is not None and package.local_path is not None:
                    row[key]["local_path"] = package.local_path
            if ecosystem == "npm" and isinstance(group, tuple):
                root = PurePosixPath(scope)
                member = group[0]
                inputs = {member, (root / "package.json").as_posix(), npm.active_lock(old, root), npm.active_lock(new, root)}
                inputs.update(package.local_path for package in (previous, current) if package is not None)
                row.update(common(ecosystem, PurePosixPath(member).parent.as_posix(), paths & inputs or paths))
                if (previous and previous.local_path) != (current and current.local_path):
                    row["reason"] = "Local npm source changed for the consuming declaration"
                elif previous is None or current is None:
                    row["reason"] = "Direct npm declaration added or removed in the consuming project"
                else:
                    row["reason"] = "Direct npm declaration or its installation changed"
            result.append(row)
        if unresolved:
            manual(ecosystem, scope, paths, unresolved)
        elif ecosystem == "gradle":
            empty_state_changes = gradle_empty_state_changes(before, after, legacy_configurations[old].get(gradle_scope, set()),
                                                             legacy_configurations[new].get(gradle_scope, set()), keys)
            if empty_state_changes:
                configurations = ", ".join(sorted(empty_state_changes))
                manual(ecosystem, scope, paths, f"Empty Gradle lock state changed for {configurations}")
        elif before.settings != after.settings:
            manual(ecosystem, scope, paths, "Dependency options or source declarations changed")

    inactive_central_props, unresolved_central_props = set(), set()
    for path in sorted(path for path, kind in kinds.items() if kind == "nuget-project"):
        projects = {snapshot: NuGetProject(snapshot, path) for snapshot in (old, new)}
        inputs = projects[old].inputs | projects[new].inputs
        handled.update(set(default_locks(path)) - inputs)
        defaults = {variant for default in default_central_props(path) for snap in projects
                    if path in snap.files for variant in snap.case_variants(default)}
        if any(project.error is not None for project in projects.values()):
            unresolved_central_props.update(defaults)
        else:
            inactive_central_props.update(defaults - inputs)
        paths = inputs & changed
        if paths:
            compare("nuget", path, paths, lambda snap: nuget_inventory(snap, projects[snap]))
    handled.update(inactive_central_props - unresolved_central_props)

    npm_groups = {old: {}, new: {}}
    npm_paths = sorted(path for path, kind in kinds.items() if kind == "npm-input")
    for snap in (old, new):
        for path in npm_paths:
            if path not in snap.files:
                continue
            try:
                root = npm.install_root(snap, path)
            except INPUT_ERRORS:
                continue
            members = npm_groups[snap].setdefault(root, set())
            if PurePosixPath(path).name == "package.json":
                members.add(path)
    for root in sorted(npm_groups[old].keys() | npm_groups[new].keys()):
        paths = set()
        for snap in (old, new):
            members = npm_groups[snap].get(root)
            if members is not None:
                paths.update(npm.installations(snap, root, members) & changed)
                # A lockfile that is superseded at this root has no effect in this snapshot.
                handled.update((root / name).as_posix() for name in npm.LOCKS if (root / name).as_posix() in snap.files)
        if paths:
            compare("npm", root.as_posix(), paths, lambda snap: (
                npm.inventory(snap, root, npm_groups[snap][root]) if root in npm_groups[snap] else formats.Inventory()
            ))

    maven = {snap: MavenProjects(snap) for snap in (old, new)}
    for path in sorted(path for path, kind in kinds.items() if kind == "maven"):
        paths = (maven[old].inputs(path) | maven[new].inputs(path)
                 | maven[old].changed_config_boundaries(maven[new], path)) & changed
        if paths:
            compare("maven", path, paths, lambda snap: maven[snap].inventory(path))

    pip_roots = sorted(path for path, kind in kinds.items() if kind == "python")
    pip_projects = {snap: {path: pip_project(snap, path) for path in pip_roots} for snap in (old, new)}
    for path in pip_roots:
        before, after = (pip_projects[snap][path] for snap in (old, new))
        paths = (before[0] | after[0]) & changed
        if not paths:
            continue
        if error := before[2] or after[2]:
            manual("python", path, paths, str(error) if isinstance(error, UnsupportedInput)
                   else "pip requirements or constraints need a fixed-source review")
        else:
            compare("python", path, paths, lambda snap: pip_projects[snap][path][1])

    catalogs = set()
    settings = {old: {}, new: {}}
    groovy_settings = partial(gradle.settings_inputs, groovy=True)
    for script in sorted(path for path in kinds if PurePosixPath(path).name in gradle.SETTINGS_FILES):
        target = PurePosixPath(script).parent.as_posix()
        parser = groovy_settings if script.endswith(".gradle") else gradle.settings_inputs
        for snap in (old, new):
            if script not in snap.files:
                continue
            try:
                data = snap.parse(script, parser)
            except INPUT_ERRORS:
                settings[snap][script] = None
                continue
            settings[snap][script] = data
            for value in data.catalogs:
                path = snap.relative(script, value)
                if path in changed:
                    catalogs.add((target, path))
            if data.catalog_suffixes:
                catalogs.update((target, path) for path in changed
                                if any(path == suffix or path.endswith("/" + suffix) for suffix in data.catalog_suffixes))
    for path in changed & kinds.keys():
        catalog = PurePosixPath(path)
        if catalog.parts[-2:] == ("gradle", "libs.versions.toml"):
            root = catalog.parents[1]
            if any((root / name).as_posix() in all_paths for name in (*gradle.SETTINGS_FILES, *gradle.BUILD_SCRIPTS)):
                catalogs.add((root.as_posix(), path))
    for target, path in sorted(catalogs):
        manual("gradle", target, {path}, "An imported Gradle version catalog changed")

    build_scripts = sorted(path for path in kinds if PurePosixPath(path).name in gradle.BUILD_SCRIPTS)
    entries = {snap: gradle.ProjectEntries(snap, settings[snap]) for snap in (old, new)}
    locks = {snap: gradle.selections(snap, build_scripts, changed, entries[snap], other_snapshot=other)
             for snap, other in ((old, new), (new, old))}
    custom_consumers = {}
    for selections in locks.values():
        for default, selection in selections.items():
            for path in selection.alternatives - {default}:
                if kinds.get(path) == "gradle":
                    custom_consumers.setdefault(path, set()).add(default)
    legacy_locks = {path: gradle_lock_target(path) for path, kind in kinds.items() if kind == "gradle-legacy"}
    legacy_targets = {target for _, target in legacy_locks.values()}
    build_directories = {PurePosixPath(script).parent for script in build_scripts}
    shared_default_locks = {path for path, consumers in custom_consumers.items()
                            if len(consumers) > 1 or path in legacy_targets or PurePosixPath(path).parent in build_directories}
    gradle_targets = set(locks[old]) | set(locks[new])
    for path, (configuration, modern) in sorted(legacy_locks.items()):
        gradle_targets.add(modern)
        directory = PurePosixPath(modern).parent.as_posix()
        old_lock, new_lock = (locks[snap].get(modern, gradle.LockSelection(modern)) for snap in (old, new))
        shared = modern in shared_default_locks or bool((old_lock.alternatives | new_lock.alternatives) & shared_default_locks)
        active = set()
        for snap in (old, new):
            if path in snap.files and (not shared or entries[snap].default_entries(directory)):
                active.add(snap)
                legacy_configurations[snap].setdefault(modern, set()).add(configuration)
        before = old in active and (old_lock.uncertain or gradle_legacy_applies(old, path, configuration, old_lock.path))
        after = new in active and (new_lock.uncertain or gradle_legacy_applies(new, path, configuration, new_lock.path))
        paths = ({path} if before or after else set()) & changed
        if before != after:
            paths |= {old_lock.path, new_lock.path, *old_lock.scripts, *new_lock.scripts} & changed
        handled.add(path)
        if paths:
            manual("gradle", path, paths, "An applicable legacy Gradle lock configuration changed")

    for path in sorted(path for path, kind in kinds.items() if kind == "gradle"):
        handled.add(path)
        if path not in custom_consumers:
            gradle_targets.add(path)
    for modern in sorted(gradle_targets):
        old_lock, new_lock = (locks[snap].get(modern, gradle.LockSelection(modern)) for snap in (old, new))
        paths = {old_lock.path, new_lock.path} & changed
        if old_lock.uncertain or new_lock.uncertain or old_lock.path != new_lock.path:
            paths |= {*old_lock.scripts, *new_lock.scripts} & changed
            paths |= (old_lock.alternatives | new_lock.alternatives) & changed
            paths |= old_lock.template_paths | new_lock.template_paths
            if modern in shared_default_locks:
                paths.discard(modern)
            if paths:
                manual("gradle", new_lock.path, paths, "Gradle lockfile selection changed or needs project evidence")
        elif paths and old_lock.path not in shared_default_locks:
            compare("gradle", new_lock.path, paths, lambda snap: gradle_inventory(snap, new_lock.path), gradle_scope=modern)

    for path in sorted(shared_default_locks & changed):
        matched = []
        possible = []
        for consumer in sorted(custom_consumers[path] | {path}):
            before, after = (gradle_lock_activities(snap, path, consumer,
                                                    legacy_configurations[snap].get(consumer, ()), entries[snap])
                             for snap in (old, new))
            matched.extend(before[entry] + after[entry] for entry in before.keys() & after.keys())
            possible.extend(scope for side in (before, after) for scopes in side.values() for scope in scopes)
        if not possible:
            continue
        try:
            inventories = {snap: gradle_inventory(snap, path) for snap in (old, new)}
        except INPUT_ERRORS as error:
            if not has_gradle_file(path):
                reason = str(error) if isinstance(error, UnsupportedInput) else "Dependency input needs a fixed-source review"
                manual("gradle", path, {path}, reason)
            continue
        previous, current = inventories[old], inventories[new]
        packages = previous.packages.keys() | current.packages.keys()
        groups = {key[1] for key in packages if previous.packages.get(key) != current.packages.get(key)}
        groups |= gradle_empty_state_changes(previous, current, legacy_configurations[old].get(path, set()),
                                             legacy_configurations[new].get(path, set()), packages)
        confirmed = {group for group in groups
                     if any(all(gradle_activity_for(scope, group) is True for scope in scopes) for scopes in matched)}
        if confirmed:
            compare("gradle", path, {path}, lambda snap: gradle_inventory_for_groups(inventories[snap], confirmed),
                    gradle_scope=path)
        if (any(gradle_activity_for(scope, group) is not False for group in groups - confirmed for scope in possible)
                and not has_gradle_file(path)):
            manual("gradle", path, {path}, "Gradle lock activation needs configuration evidence")

    if any(lock.unbound for selections in locks.values() for lock in selections.values()):
        for path in sorted(changed - handled):
            if (path.endswith(".lockfile") and "node_modules" not in PurePosixPath(path).parts
                    and any(snap.files.get(path, {}).get("mode") in REGULAR
                            and snap.parse(path, gradle.recognizable_lockfile) for snap in (old, new))):
                manual("gradle", path, {path}, "Gradle lockfile applicability needs project evidence")

    for path, ecosystem in sorted(extra_locks.items()):
        handled.add(path)
        try:
            rows, residual = dependency_locks.changes(path, old, new)
        except INPUT_ERRORS:
            rows, residual = [], True
        if rows:
            info = common(ecosystem, path, {path})
            result.extend({**info, **row} for row in rows)
        if residual or not rows:
            reason = ("Review changes beyond the extracted package versions" if rows
                      else "Dependency file requires a fixed-source review")
            manual(ecosystem, path, {path}, reason)
    for path in sorted(changed & kinds.keys()):
        kind = kinds[path]
        if path not in handled:
            if kind == "maven-settings":
                file = PurePosixPath(path)
                pom = (file.parents[1] / "pom.xml").as_posix()
                manual("maven", pom if pom in all_paths else path, {path}, MAVEN_SETTINGS[file.name])
            else:
                manual(kind.removeprefix("manual-").removesuffix("-input").removesuffix("-project"),
                       path, {path}, "Dependency file requires a fixed-source review")
    return [{"id": f"D-{index:04}", **row} for index, row in enumerate(result, 1)]


def restore_guide(repo, candidates):
    """Point to fixed inputs and group upstream lookups without inferring a restore."""
    nuget = [row for row in candidates if row.get("ecosystem") == "nuget"]
    if not nuget:
        return {}
    groups, sources = {}, {}
    for row in nuget:
        for side in ("before", "after"):
            version = (row.get(side) or {}).get("version")
            if row.get("package") and version:
                key = (row["package"].casefold(), version)
                ids = groups.setdefault(key, [])
                if row["id"] not in ids:
                    ids.append(row["id"])
    for name in sorted({name for row in nuget for name in row.get("sources", [])}):
        source = repo["sources"][name]
        paths = []
        for item in source["files"]:
            if item["kind"] != "blob":
                continue
            path = PurePosixPath(item["path"].casefold())
            if (path.name in {"packages.lock.json", "nuget.config", "directory.packages.props",
                              "directory.build.props", "directory.build.targets", "project.assets.json",
                              ".gitlab-ci.yml", "azure-pipelines.yml", "global.json"}
                    or path.name.startswith("packages.") and path.name.endswith(".lock.json")
                    or str(path).startswith(".github/workflows/") and path.suffix in {".yaml", ".yml"}):
                paths.append(item["path"])
        sources[name] = {"ref": source["ref"], "paths": sorted(paths)}
    return {"nuget_restore": {"fixed_inputs": sources, "upstream_lookups": [
        {"package": package, "version": version, "candidate_ids": ids}
        for (package, version), ids in groups.items()]}}


def verify(context, manifest, api, *, cache=None):
    if "dependency_candidates" in manifest and candidates(context, manifest, api, cache=cache) != manifest.get("dependency_candidates"):
        raise ValueError("Frozen dependency candidates differ from the captured Git files")
