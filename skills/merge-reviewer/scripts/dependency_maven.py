"""Resolve Maven declarations that can be proved from local POMs."""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
import re
from pathlib import PurePosixPath, PureWindowsPath
from xml.etree.ElementTree import ParseError

import dependency_formats as formats


VARIABLE = re.compile(r"\$\{([^}]+)\}")
MODEL_OPTIONS = re.compile(
    r"""(?:^|[\s'"])(?:-[DP]|-(?:gs|s|f)(?=[\s=]|$)|--(?:define|activate-profiles|file|settings|global-settings)(?=[\s=]|$))"""
)
SETTINGS_OPTION = re.compile(
    r"""(?m)(?<!\S)(?:-g?s|--(?:global-)?settings)(?:[ \t]*=[ \t]*|\s+)"""
    r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|([^\r\n]+?)(?=[ \t]+-|[ \t]*$))"""
)
PROFILE_FIELDS = {"properties", "dependencies", "dependencyManagement", "build", "repositories", "pluginRepositories"}
PLUGIN_FIELDS = {"groupId", "artifactId", "version", "inherited", "dependencies"}
DEPENDENCY_FIELDS = {"groupId", "artifactId", "version", "scope", "type", "classifier", "exclusions"}


def text(node, key):
    return (node.findtext(key) or "").strip()


def expanded(value, properties, active=frozenset()):
    def replace(match):
        name = match[1]
        if name not in properties or name in active:
            return match[0]
        return expanded(properties[name], properties, active | {name})

    return VARIABLE.sub(replace, value)


def fixed_value(value, values):
    resolved = expanded(value, values)
    if "${" in resolved:
        raise formats.UnsupportedInput("Maven property needs fixed project evidence")
    return resolved


def cli_arguments(raw):
    return "\n".join(line for line in raw.decode("utf-8-sig").splitlines() if not line.lstrip().startswith("#"))


def xml_settings(element, fields, values):
    settings = formats.frozen_xml(element, only=fields)
    expressions = set(VARIABLE.findall(" ".join(node.text or "" for child in element if child.tag in fields
                                                   for node in child.iter())))
    return settings, tuple((name, expanded("${" + name + "}", values)) for name in sorted(expressions))


def repository_settings(poms, values):
    """Compare the inherited repository declarations in Maven lookup order."""
    def resolve(value):
        return fixed_value(value, values)

    settings = []
    for container, element in (("repositories", "repository"), ("pluginRepositories", "pluginRepository")):
        repositories = {}
        for pom in reversed(poms):
            local_ids = set()
            for repository in pom.findall(f"{container}/{element}"):
                identifier = text(repository, "id")
                if not identifier or identifier in local_ids or repository.attrib:
                    raise formats.UnsupportedInput("Maven repository declaration needs fixed project evidence")
                local_ids.add(identifier)
                # Maven merges the raw declarations by ID before interpolation.
                repositories.setdefault(identifier, repository)
        if repositories:
            effective_ids = {resolve(identifier) for identifier in repositories}
            if "" in effective_ids or len(effective_ids) != len(repositories):
                raise formats.UnsupportedInput("Maven repository IDs need fixed project evidence")
            settings.append((container, tuple(formats.frozen_xml(repository, resolve=resolve)
                                              for repository in repositories.values())))
    return tuple(settings)


def dependency_exclusions(entry, values):
    if entry is None:
        return ()
    exclusions = set()
    for exclusion in entry.findall("exclusions/exclusion"):
        coordinate = tuple(fixed_value(text(exclusion, field), values) for field in ("groupId", "artifactId"))
        if not all(part == "*" or formats.NAME.fullmatch(part) for part in coordinate):
            raise formats.UnsupportedInput("Maven exclusion needs fixed project evidence")
        exclusions.add(coordinate)
    return tuple(sorted(exclusions))


def compiler_processor_settings(plugin, values):
    artifact = expanded(text(plugin, "artifactId"), values)
    group = expanded(text(plugin, "groupId"), values) or "org.apache.maven.plugins"
    if (group, artifact) != ("org.apache.maven.plugins", "maven-compiler-plugin"):
        return ()
    configurations = [(None, plugin.find("configuration"))]
    configurations.extend((text(execution, "id"), execution.find("configuration"))
                          for execution in plugin.findall("executions/execution"))
    return tuple((execution, xml_settings(configuration, {"annotationProcessorPaths"}, values))
                 for execution, configuration in configurations
                 if configuration is not None and configuration.find("annotationProcessorPaths") is not None)


@dataclass(frozen=True)
class Model:
    paths: tuple[str, ...]
    coordinates: tuple[str, ...]
    properties: dict
    values: dict
    dependency_layers: tuple
    management_layers: tuple
    build_layers: tuple
    settings: tuple


@dataclass(frozen=True)
class ReactorConfiguration:
    inputs: frozenset[str]
    config_paths: tuple[str, ...]
    selections: dict[str, tuple[PurePosixPath, str | None]]
    uncertain: bool


class MavenProjects:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.parents = {}
        self.models = {}
        self.configurations = {}

    def pom(self, path):
        result = self.snapshot.parse(path, formats.parse_xml)
        if result.tag != "project":
            raise ValueError("Expected a Maven POM")
        return result

    def parent_path(self, path):
        parent = self.pom(path).find("parent")
        if parent is None:
            return None
        relative = "../pom.xml" if parent.find("relativePath") is None else text(parent, "relativePath")
        target = self.snapshot.relative(path, relative)
        if target and target not in self.snapshot.files:
            nested = (PurePosixPath(target) / "pom.xml").as_posix()
            if nested in self.snapshot.files:
                target = nested
        if target in self.snapshot.files and target != path:
            coordinates = ("groupId", "artifactId", "version")
            requested = tuple(text(parent, name) for name in coordinates)
            declared = tuple(text(self.pom(target), name) for name in coordinates)
            if all(value and not VARIABLE.search(value) for value in (*requested, *declared)) and requested != declared:
                return None
        return target

    @cached_property
    def aggregators(self):
        by_module = {}
        for path in self.snapshot.files:
            project = PurePosixPath(path)
            if project.name.lower() != "pom.xml" or "node_modules" in project.parts:
                continue
            try:
                pom = self.pom(path)
            except (ValueError, ParseError, UnicodeError):
                continue
            # Literal profile modules identify possible entries even if activation needs review.
            modules = pom.findall("modules/module") + pom.findall("profiles/profile/modules/module")
            for module in modules:
                relative = self.snapshot.relative(path, (module.text or "").strip(), windows=True)
                if relative is None:
                    continue
                target = PurePosixPath(relative)
                if target.name.lower() != "pom.xml":
                    target /= "pom.xml"
                target_path = target.as_posix()
                if target_path != path and target_path in self.snapshot.files:
                    by_module.setdefault(target_path, set()).add(path)
        return by_module

    @cached_property
    def maven_roots(self):
        roots = {}
        for path in self.snapshot.files:
            for directory in PurePosixPath(path).parents:
                if directory.name == ".mvn":
                    roots.setdefault(directory.parent, set()).add(path)
        return roots

    def reactor_configuration(self, path):
        if path in self.configurations:
            return self.configurations[path]
        entries = {path}
        pending = [path]
        while pending:
            for aggregator in self.aggregators.get(pending.pop(), ()):
                if aggregator not in entries:
                    entries.add(aggregator)
                    pending.append(aggregator)

        selections, owners_by_config = {}, {}
        for entry in entries:
            for directory in PurePosixPath(entry).parents:
                if directory not in self.maven_roots:
                    continue
                config = (directory / ".mvn/maven.config").as_posix()
                if config in self.snapshot.files:
                    root_pom = (directory / "pom.xml").as_posix()
                    owners_by_config.setdefault(config, set()).update((entry, root_pom))
                    selections[entry] = directory, config
                else:
                    selections[entry] = directory, None
                break

        inputs = entries.union(owners_by_config)
        uncertain = False
        for config, owners in owners_by_config.items():
            try:
                arguments = self.snapshot.parse(config, cli_arguments)
            except (ValueError, UnicodeError):
                uncertain = True
                continue
            uncertain |= MODEL_OPTIONS.search(arguments) is not None
            # Preserve all invocation directories for configs shared by a reactor.
            for quoted, single_quoted, bare in SETTINGS_OPTION.findall(arguments):
                for owner in owners:
                    settings = self.snapshot.relative(owner, quoted or single_quoted or bare, windows=True)
                    if settings and settings != ".":
                        inputs.add(settings)
        result = ReactorConfiguration(frozenset(inputs), tuple(sorted(owners_by_config)), selections, uncertain)
        self.configurations[path] = result
        return result

    def changed_config_boundaries(self, other, path):
        changed_roots = self.maven_roots.keys() ^ other.maven_roots.keys()
        if not changed_roots:
            return set()
        before = self.reactor_configuration(path).selections
        after = other.reactor_configuration(path).selections
        inputs = set()
        for entry in before.keys() | after.keys():
            old_root, old_config = before.get(entry, (None, None))
            new_root, new_config = after.get(entry, (None, None))
            if old_config != new_config:
                if old_root in changed_roots:
                    inputs.update(self.maven_roots[old_root])
                if new_root in changed_roots:
                    inputs.update(other.maven_roots[new_root])
        return inputs

    def inputs(self, path):
        # Keep the literal relationship as evidence when a parent is missing on one side.
        inputs = self.reactor_configuration(path).inputs
        seen = set()
        while path and path not in seen:
            seen.add(path)
            if path not in self.snapshot.files:
                break
            try:
                if path not in self.parents:
                    self.parents[path] = self.parent_path(path)
                path = self.parents[path]
            except (ValueError, ParseError, UnicodeError):
                break
        return inputs | seen

    def model(self, path, active=frozenset()):
        if path in active:
            raise ValueError("Cyclic Maven parents need review")
        if path not in self.models:
            self.models[path] = self.load_model(path, active | {path})
        return self.models[path]

    def load_model(self, path, active):
        pom = self.pom(path)
        raw_properties = {node.tag: (node.text or "").strip() for node in pom.findall("properties/*")}
        parent = pom.find("parent")
        parent_model = None
        if parent is not None:
            local = self.parent_path(path)
            if local not in self.snapshot.files:
                raise ValueError("Maven parent is not a fixed local POM")
            parent_model = self.model(local, active)
            requested = tuple(expanded(text(parent, name), raw_properties)
                              for name in ("groupId", "artifactId", "version"))
            if requested != parent_model.coordinates:
                raise ValueError("Local Maven parent coordinates do not match the declaration")
        inherited = parent_model.coordinates if parent_model else ("", "", "")
        coordinates = (text(pom, "groupId") or inherited[0], text(pom, "artifactId"),
                       text(pom, "version") or inherited[2])
        properties = {**(parent_model.properties if parent_model else {}), **raw_properties}
        values = dict(properties)
        for name, value, parent_value in zip(("groupId", "artifactId", "version"), coordinates, inherited):
            for prefix in ("project", "pom"):
                values[f"{prefix}.{name}"] = value
                values[f"{prefix}.parent.{name}"] = parent_value
        coordinates = tuple(expanded(value, values) for value in coordinates)
        paths = parent_model.paths + (path,) if parent_model else (path,)
        deps = tuple(pom.findall("dependencies/dependency"))
        managed = tuple(pom.findall("dependencyManagement/dependencies/dependency"))
        build = tuple((kind, item) for kind in ("plugins/plugin", "pluginManagement/plugins/plugin", "extensions/extension")
                      for item in pom.findall(f"build/{kind}"))
        return Model(paths, coordinates, properties, values,
                     (parent_model.dependency_layers if parent_model else ()) + (deps,),
                     (parent_model.management_layers if parent_model else ()) + (managed,),
                     (parent_model.build_layers if parent_model else ()) + (build,),
                     (parent_model.settings if parent_model else ()) + (xml_settings(pom, {"profiles"}, values),))

    def inventory(self, path):
        if path not in self.snapshot.files:
            return formats.Inventory()
        configuration = self.reactor_configuration(path)
        if configuration.uncertain:
            raise formats.UnsupportedInput("Maven command-line settings may change the effective dependency model")
        model = self.model(path)
        documents = tuple(self.pom(origin) for origin in model.paths)
        if any(node.tag in PROFILE_FIELDS and len(node) for pom in documents for node in pom.findall("profiles/profile/*")):
            raise formats.UnsupportedInput("Maven profiles may change the effective dependency model")
        managed = dependency_entries(model.management_layers, model.values)
        deps = dependency_entries(model.dependency_layers, model.values)
        result = formats.Inventory(settings=tuple(settings for settings in model.settings if any(settings)))
        result.settings += tuple(("maven.config", self.snapshot.blob(config)) for config in configuration.config_paths)
        result.settings += repository_settings(documents, model.values)
        pom = self.pom(path)
        if modules := formats.frozen_xml(pom, only={"modules"}):
            result.settings += (modules,)
        if len(model.paths) > 1:
            result.settings += (model.paths[:-1],)
        # Compare inherited declarations using the consuming module's values.
        # The file candidate leaves plugin activation and resolution to review.
        build = tuple((kind, xml_settings(item, PLUGIN_FIELDS, model.values),
                       compiler_processor_settings(item, model.values) if kind.endswith("/plugin") else ())
                      for origin, layer in zip(model.paths, model.build_layers)
                      for kind, item in layer
                      if origin == path or text(item, "inherited").lower() != "false")
        if build:
            result.settings += (("buildDependencies", build),)
        exclusions, system_paths = {}, {}
        for key, (entry, spec, optional) in deps.items():
            artifact, kind, classifier = key
            management = managed.get(key)
            # Maven takes omitted fields from the effective dependency management entry.
            managed_entry = management[0] if management else None
            if not spec and management:
                spec = management[1]
            if not spec and not management:
                raise ValueError("Maven dependency has no fixed applicable version declaration")
            scope = expanded(text(entry, "scope") or (text(managed_entry, "scope") if managed_entry is not None else "")
                             or "compile", model.values)
            package_scope = "/".join(part for part in (formats.as_text(scope, formats.NAME), kind, classifier) if part)
            pin = re.fullmatch(r"\[([0-9][A-Za-z0-9.!+_-]*)\]", spec)
            if VARIABLE.search(spec):
                raise ValueError("Cannot expand the effective Maven dependency version")
            version, basis = ((pin[1], "pinned") if pin else (spec, "declared") if formats.VERSION.fullmatch(spec)
                              else (None, "unresolved"))
            effective_exclusions = (dependency_exclusions(entry, model.values)
                                    or dependency_exclusions(managed_entry, model.values))
            if effective_exclusions:
                exclusions[key] = effective_exclusions
            optional = fixed_value(optional, model.values).lower()
            if optional not in ("", "true", "false"):
                raise formats.UnsupportedInput("Maven optional dependency needs fixed project evidence")
            omitted_fields = DEPENDENCY_FIELDS | {"optional"}
            if scope == "system":
                path_value = text(entry, "systemPath")
                if not path_value and managed_entry is not None:
                    path_value = text(managed_entry, "systemPath")
                system_paths[key] = self.system_path(path, path_value, model.values)
                omitted_fields.add("systemPath")
            details = tuple(formats.frozen_xml(node, omit=omitted_fields) if node is not None else ()
                            for node in (managed_entry, entry))
            formats.put(result.packages, (artifact, package_scope),
                        formats.Package(version, basis, (spec, details, optional == "true")))
        if exclusions:
            result.settings += (("dependencyExclusions", tuple(sorted(exclusions.items()))),)
        if system_paths:
            result.settings += (("systemPaths", tuple(sorted(system_paths.items()))),)
        # Maven uses the first import that manages a given dependency. Keep each
        # POM's order before the inherited declarations are combined by key.
        for origin, layer in zip(model.paths, model.management_layers):
            imports = tuple(entry for entry in layer if expanded(text(entry, "scope"), model.values) == "import")
            if imports:
                entries = dependency_entries((imports,), model.values)
                result.settings += (("bomImports", origin, tuple((key, spec) for key, (_, spec, _) in entries.items())),)
        exports_management = expanded(text(pom, "packaging"), model.values) == "pom"
        if deps or exports_management:
            transitive_management = tuple(
                (key, spec, expanded(text(entry, "scope"), model.values),
                 formats.frozen_xml(entry, omit=DEPENDENCY_FIELDS), dependency_exclusions(entry, model.values))
                for key, (entry, spec, _) in sorted(managed.items())
                if (exports_management or key not in deps) and expanded(text(entry, "scope"), model.values) != "import"
            )
            if transitive_management:
                result.settings += (("dependencyManagement", transitive_management),)
        return result

    def system_path(self, path, value, properties):
        # XML cannot contain NUL. Keep the consuming POM directory anchored
        # to the captured repository instead of the host checkout.
        directory = "\0" + PurePosixPath(path).parent.as_posix()
        values = {**properties, "project.basedir": directory, "pom.basedir": directory, "basedir": directory}
        resolved = fixed_value(value, values)
        if resolved.startswith("\0"):
            relative = self.snapshot.relative(".", resolved[1:], windows=True)
            if relative not in (None, "."):
                return "repo", relative
        elif "\0" not in resolved and (PurePosixPath(resolved).is_absolute() or PureWindowsPath(resolved).is_absolute()):
            return "absolute", resolved
        raise formats.UnsupportedInput("Maven systemPath needs fixed project evidence")


def dependency_entries(layers, values):
    result = {}
    for layer in layers:
        current = {}
        for entry in layer:
            group, name, kind = (
                formats.as_text(expanded(text(entry, field) or default, values), formats.NAME)
                for field, default in (("groupId", ""), ("artifactId", ""), ("type", "jar"))
            )
            classifier = expanded(text(entry, "classifier"), values)
            if classifier:
                formats.as_text(classifier, formats.NAME)
            key = group + ":" + name, kind, classifier
            spec = expanded(text(entry, "version"), values)
            optional = text(entry, "optional")
            formats.put(current, key, (entry, spec, optional))
        result.update(current)
    return result
