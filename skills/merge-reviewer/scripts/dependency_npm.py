"""Bind npm declarations and lockfile entries to their consuming projects."""
from __future__ import annotations

from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import PurePosixPath
import re
from urllib.parse import unquote

import dependency_formats as formats
from dependency_formats import UnsupportedInput
from dependency_versions import npm_ranges, npm_satisfies


LOCKS = ("npm-shrinkwrap.json", "package-lock.json")


@lru_cache(maxsize=4096)
def workspace_match(member, pattern):
    pattern = pattern.removeprefix("./").strip("/")
    if not pattern or re.search(r"[\[\]{}!()\\]", pattern):
        raise UnsupportedInput("npm workspace pattern needs manual matching")
    return match_segments(tuple(member.split("/")), tuple(pattern.split("/")))


@lru_cache(maxsize=4096)
def match_segments(parts, patterns):
    if not patterns:
        return not parts
    first, *rest = patterns
    if first == "**":
        return (match_segments(parts, tuple(rest))
                or (bool(parts) and not parts[0].startswith(".") and match_segments(parts[1:], patterns)))
    return (bool(parts) and (not parts[0].startswith(".") or first.startswith("."))
            and fnmatchcase(parts[0], first) and match_segments(parts[1:], tuple(rest)))


def workspace_patterns(project):
    workspaces = project.get("workspaces", [])
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    if not isinstance(workspaces, list) or any(not isinstance(value, str) for value in workspaces):
        raise UnsupportedInput("npm workspace roots need manual review")
    return workspaces


def install_root(snapshot, path):
    directory = PurePosixPath(path).parent
    for parent in reversed(directory.parents):
        declaration = (parent / "package.json").as_posix()
        if declaration not in snapshot.files:
            continue
        workspaces = workspace_patterns(snapshot.document(declaration))
        member = directory.relative_to(parent).as_posix()
        if True in [workspace_match(member, pattern) for pattern in workspaces]:
            return parent
    return directory


def local_manifest(snapshot, manifest, spec):
    if not spec.startswith("file:"):
        return None
    target = snapshot.relative(manifest, unquote(spec[5:]))
    return (PurePosixPath(target) / "package.json").as_posix() if target else None


def active_lock(snapshot, root):
    return next(((root / name).as_posix() for name in LOCKS if (root / name).as_posix() in snapshot.files), None)


def lock_enabled(snapshot, config):
    """Read explicit enablement from the fixed project .npmrc."""
    enabled = True
    if config in snapshot.files:
        for line in snapshot.raw(config).decode("utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            name = re.split(r"[#;]", key, maxsplit=1)[0].strip().strip("\"'").lower()
            if name == "package-lock[]":
                enabled = False
            elif name == "package-lock":
                enabled = not separator or bool(re.fullmatch(r"""(?:true|"true"|'true')\s*(?:[;#].*)?""",
                                                              value.strip(), re.I))
    return enabled


def legacy_peer_deps(snapshot, config):
    """Read the fixed project setting without resolving environment values."""
    enabled = False
    if config not in snapshot.files:
        return enabled
    in_section = False
    for line in snapshot.raw(config).decode("utf-8-sig").splitlines():
        if section := re.fullmatch(r"\[([^\]]*)\]", line.strip()):
            in_section = bool(section[1])
            continue
        if in_section:
            continue
        key, separator, value = line.partition("=")
        name = re.split(r"[#;]", key, maxsplit=1)[0].strip()
        if name[:1] in ("\"", "'") and name.endswith(name[0]):
            name = name[1:-1]
        if name == "legacy-peer-deps[]":
            return None
        if name == "legacy-peer-deps":
            if not separator:
                enabled = True
            else:
                match = re.fullmatch(r"""(["']?)(true|false)\1\s*(?:[;#].*)?""", value.strip())
                enabled = match[2] == "true" if match else None
    return enabled


def installations(snapshot, root, members):
    root_path = (root / "package.json").as_posix()
    inputs = set(members) | {root_path, (root / ".npmrc").as_posix()}
    if lock := active_lock(snapshot, root):
        inputs.add(lock)
    for member in members:
        try:
            requirements = formats.declarations(snapshot.document(member), formats.NPM_SECTIONS)
            for values in requirements.values():
                inputs.update(target for spec in values.values() if (target := local_manifest(snapshot, member, spec)))
        except (TypeError, ValueError, RecursionError):
            continue  # Inventory validation reports malformed declarations on the affected paths.
    return inputs


def installed_row(packages, location, name):
    directory = PurePosixPath(location)
    for parent in (directory, *directory.parents):
        if parent.name == "node_modules":
            continue
        path = (parent / "node_modules" / name).as_posix()
        if path in packages:
            return path, packages[path]
    return None, None


def override_names(document):
    names = set()
    pending = [document.get("overrides", {})]
    while pending:
        overrides = pending.pop()
        if not isinstance(overrides, dict):
            raise UnsupportedInput("npm overrides need fixed project evidence")
        for selector, value in overrides.items():
            if selector != ".":
                # Keep the first @ in scoped names. Later @s start version selectors.
                name = selector[:1] + selector[1:].split("@", 1)[0]
                names.add(formats.as_text(name, formats.NPM_NAME))
            if isinstance(value, dict):
                pending.append(value)
            elif not isinstance(value, str):
                raise UnsupportedInput("npm overrides need fixed project evidence")
    return names


def optional_peer(document, name):
    return document.get("peerDependenciesMeta", {}).get(name, {}).get("optional") is True


def transitive_installations(entries, workspace_locations, overrides, *, legacy_peers=False):
    installed = [(path, row) for path, row in entries.items() if "/node_modules/" in "/" + path]
    locations = {row.get("resolved") if row.get("link") is True else path for path, row in installed}
    result = set()
    for location in sorted((locations - workspace_locations) & entries.keys()):
        package = entries[location]
        requirements = formats.declarations(package, ("dependencies", "optionalDependencies", "peerDependencies"))
        optional = requirements.get("optionalDependencies", {})
        versions = {**requirements.get("dependencies", {}), **optional}
        peers = {name: spec for name, spec in requirements.get("peerDependencies", {}).items()
                 if name not in versions and legacy_peers is not True}
        if peers and legacy_peers is None:
            raise UnsupportedInput("Project .npmrc leaves legacy-peer-deps unresolved for transitive peer dependencies")
        directory = PurePosixPath(location)
        modules = directory.parent.parent if directory.parent.name.startswith("@") else directory.parent
        for name, spec in sorted({**versions, **peers}.items()):
            formats.as_text(name, formats.NPM_NAME)
            slot, row = installed_row(entries, location, name)
            peer = name in peers
            if slot is None:
                if name in optional or (peer and optional_peer(package, name)):
                    continue
                dependency = "peer dependency" if peer else "dependency"
                raise UnsupportedInput(f"npm lockfile has no applicable installation for a required transitive {dependency}")
            if peer and modules.name == "node_modules" and slot == (directory / "node_modules" / name).as_posix():
                raise UnsupportedInput("npm lockfile installs a transitive peer inside its declaring package's node_modules")
            if name in overrides:
                raise UnsupportedInput("npm override for a transitive dependency needs project evidence")
            resolved = entries.get(row.get("resolved"), {}) if row.get("link") is True else row
            satisfies = npm_satisfies(spec, resolved.get("version"))
            if satisfies is not True:
                raise UnsupportedInput(
                    "npm lockfile resolved version contradicts its fixed transitive declaration"
                    if satisfies is False else "npm transitive constraint needs manual resolution")
            result.add((row.get("name") or name, slot))
    return result


def linked_package(snapshot, root_path, member, name, spec, installed, packages):
    target = local_manifest(snapshot, member, spec)
    if installed is not None and installed.get("link") is True:
        resolved = snapshot.relative(root_path, installed.get("resolved"))
        if not resolved:
            raise UnsupportedInput("npm link does not resolve to a fixed in-Repo source")
        fixed = (PurePosixPath(resolved) / "package.json").as_posix()
        if spec.startswith("file:") and fixed != target:
            raise UnsupportedInput("npm lockfile links to a different source than the fixed declaration")
        target = fixed
        locked_target = packages.get(installed["resolved"])
    elif installed is not None or not target:
        raise UnsupportedInput("npm local package needs a fixed directory or lockfile link")
    else:
        locked_target = None
    if target not in snapshot.files:
        raise UnsupportedInput("npm local package manifest was not captured")
    document = snapshot.document(target)
    if document.get("name") != name or not isinstance(document.get("version"), str):
        raise UnsupportedInput("npm local source does not identify the declared package and version")
    version = document["version"]
    if installed is not None and (not isinstance(locked_target, dict) or locked_target.get("version") != version):
        raise UnsupportedInput("npm lockfile does not match the fixed local package version")
    if not spec.startswith("file:") and npm_satisfies(spec, version) is not True:
        raise UnsupportedInput("npm workspace link version needs manual confirmation")
    return formats.Package(version, "locked" if installed is not None else "declared", (spec,), target)


def workspace_links(snapshot, root, root_path, members, entries, *, locked):
    links = {}
    for member in sorted(set(members) - {root_path}):
        directory = PurePosixPath(member).parent
        location = directory.relative_to(root).as_posix()
        project = snapshot.document(member)
        parent_name = directory.parent.name
        fallback_name = f"{parent_name}/{directory.name}" if parent_name.startswith("@") else directory.name
        name = formats.as_text(project.get("name") or fallback_name, formats.NPM_NAME)
        version = project.get("version")
        if locked:
            link = entries.get("node_modules/" + name, {})
            target = entries.get(location)
            if (link.get("link") is not True or snapshot.relative(root_path, link.get("resolved")) != directory.as_posix()
                    or not isinstance(target, dict) or target.get("name", name) != name or target.get("version") != version):
                raise UnsupportedInput("npm lockfile does not match the fixed workspace link")
        fixed = isinstance(version, str) and formats.SEMVER.fullmatch(version)
        basis = ("locked" if locked else "declared") if fixed else "unresolved"
        formats.put(links, name, formats.Package(version if fixed else None, basis, local_path=member))

    if locked:
        patterns = workspace_patterns(snapshot.document(root_path))
        lock_root = entries.get("", {})
        if "workspaces" in lock_root and workspace_patterns(lock_root) != patterns:
            raise UnsupportedInput("npm lockfile does not match the fixed workspace membership")
        members = set(members)
        for location, entry in entries.items():
            if not location.startswith("node_modules/") or entry.get("link") is not True:
                continue
            target = snapshot.relative(root_path, entry.get("resolved"))
            if target is not None and PurePosixPath(target).is_relative_to(root):
                directory = PurePosixPath(target)
                if ((directory / "package.json").as_posix() not in members
                        and any(workspace_match(directory.relative_to(root).as_posix(), pattern) for pattern in patterns)):
                    raise UnsupportedInput("npm lockfile links to a missing workspace member")
    return links


def inventory(snapshot, root, members):
    root_path = (root / "package.json").as_posix()
    config = (root / ".npmrc").as_posix()
    lock = active_lock(snapshot, root)
    if root_path not in snapshot.files:
        if lock or members:
            raise UnsupportedInput("Cannot bind an npm lockfile to its install root")
        return formats.Inventory()
    project = snapshot.document(root_path)
    manager = project.get("packageManager")
    if (manager is not None and (not isinstance(manager, str) or not manager.startswith("npm@"))
            or manager is None and any((root / name).as_posix() in snapshot.files
                                       for name in ("pnpm-lock.yaml", "yarn.lock"))):
        raise UnsupportedInput("The project's package manager needs manual confirmation")
    if lock and not lock_enabled(snapshot, config):
        raise UnsupportedInput("Project .npmrc leaves lockfile applicability dependent on the npm install command")
    result = formats.npm_lock(snapshot.document(lock)) if lock else formats.Inventory()
    entries = snapshot.document(lock)["packages"] if lock else {}
    automatic = workspace_links(snapshot, root, root_path, members, entries, locked=bool(lock))
    for name, package in automatic.items():
        result.packages[(name, "node_modules/" + name)] = package
    settings = {}
    for member in sorted(set(members) | {root_path}):
        document = snapshot.document(member)
        declarations = formats.declarations(document, formats.NPM_SECTIONS)
        details = formats.npm_manifest(document).settings
        if details:
            settings[member] = details
        location = PurePosixPath(member).parent.relative_to(root).as_posix()
        if lock:
            locked_member = entries.get("" if location == "." else location)
            if not isinstance(locked_member, dict) or formats.declarations(
                    locked_member, formats.NPM_SECTIONS) != declarations:
                raise UnsupportedInput("npm lockfile does not reflect the fixed package declarations")
        for section, specs in declarations.items():
            for name, spec in specs.items():
                formats.as_text(name, formats.NPM_NAME)
                if section == "dependencies" and name in declarations.get("optionalDependencies", {}):
                    continue
                key = name, (member, section)
                slot, installed = installed_row(entries, location, name)
                workspace = automatic.get(name)
                root_slot = "node_modules/" + name
                if spec.startswith("file:") or (installed and installed.get("link") is True):
                    if lock and installed is None:
                        raise UnsupportedInput("npm lockfile has no link for the fixed local package")
                    package = linked_package(snapshot, root_path, member, name, spec, installed, entries)
                    result.packages[key] = package
                    if (member == root_path and workspace and package.local_path == workspace.local_path
                            and (slot == root_slot or not lock)):
                        result.direct_installations[key] = name, root_slot
                elif (not lock and workspace and workspace.version is not None
                      and npm_satisfies(spec, workspace.version) is True):
                    result.packages[key] = formats.Package(workspace.version, workspace.basis, (spec,), workspace.local_path)
                    if member == root_path:
                        result.direct_installations[key] = name, root_slot
                elif installed is None:
                    optional = (section == "optionalDependencies"
                                or (section == "peerDependencies" and optional_peer(document, name)))
                    if lock and not optional:
                        raise UnsupportedInput("npm lockfile has no applicable installation for a direct dependency")
                    if lock or not formats.SEMVER.fullmatch(spec):
                        declaration = spec if not lock and npm_ranges(spec) is not None else None
                        result.packages[key] = formats.Package(declaration, "unresolved", (spec,))
                    else:
                        result.packages[key] = formats.Package(spec, "pinned", (spec,))
                else:
                    version = installed.get("version")
                    satisfies = npm_satisfies(spec, version)
                    if satisfies is not True:
                        raise UnsupportedInput("npm lockfile resolved version contradicts its fixed declaration"
                                               if satisfies is False else "npm constraint needs manual resolution")
                    installed_key = installed.get("name") or name, slot
                    locked = result.packages[installed_key]
                    result.packages[key] = formats.Package(locked.version, "locked", (spec, *locked.details))
                    result.direct_installations[key] = installed_key
    result.settings = (settings, snapshot.blob(config)) if config in snapshot.files else settings or ()
    result.resolution = "lockfile" if lock else "declarations"
    workspace_locations = {PurePosixPath(member).parent.relative_to(root).as_posix() for member in members}
    if lock:
        result.transitive_installations = transitive_installations(
            entries, workspace_locations, override_names(project), legacy_peers=legacy_peer_deps(snapshot, config))
    return result
