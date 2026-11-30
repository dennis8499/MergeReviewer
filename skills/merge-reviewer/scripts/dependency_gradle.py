"""Read Gradle lockfile and version catalog declarations from fixed scripts."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from functools import cached_property, partial
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re


BUILD_SCRIPTS = {"build.gradle", "build.gradle.kts"}
SETTINGS_FILES = ("settings.gradle", "settings.gradle.kts")
TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|"{3}[\s\S]*?"{3}|'{3}[\s\S]*?'{3}|"""
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_$][\w$]*|\S'''
)
PATH_STRING = re.compile(r"""(['"])([^'"\\]+)\1""")
PROJECT_DIR = re.compile(r"^\$(?:projectDir|\{projectDir\})/")
SETTINGS_DIR = re.compile(r"^\$(?:rootDir|settingsDir|\{rootDir\}|\{settingsDir\})/")
SETTINGS_DIRECTORIES = {"rootDir", "settingsDir"}
VARIABLE = re.compile(r"(\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\}))")
GROOVY_PROPERTY = re.compile(r"\$[A-Za-z_]\w*\.[A-Za-z_]")
VARIABLE_SLOT = "\ue000"
TEMPLATE_ESCAPES = str.maketrans({"[": "[[]", "?": "[?]", "*": "[*]", VARIABLE_SLOT: "*"})
LOCK_MARKER = re.compile(
    r"^(?:# This is a Gradle generated file for dependency locking\.|empty=|[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+:[^=\s]+=)"
)
CONTROL_FLOW = {"if", "else", "when", "switch", "for", "while", "try"}
CONTINUATION = set("([.+-*/%?:<>=&|") | {"as", "in"}


@dataclass(frozen=True)
class LockSelection:
    path: str
    scripts: tuple[str, ...] = ()
    alternatives: frozenset[str] = frozenset()
    uncertain: bool = False
    template_paths: frozenset[str] = frozenset()
    unbound: bool = False


@dataclass(frozen=True)
class SettingsInputs:
    root: str | None
    possible_roots: frozenset[str]
    unbound_root: bool
    included_projects: frozenset[str]
    projects_under_unbound_root: frozenset[str]
    fixed_included_projects: tuple[tuple[str, str], ...]
    includes_under_unbound_root: frozenset[str]
    unbound_root_suffix: tuple[str, ...] | None
    catalogs: frozenset[str]
    catalog_suffixes: frozenset[str]


def starts_statement(index, text, tokens, spans):
    if index == 0:
        return True
    prior = tokens[index - 1]
    return prior in ("{", ";") or (
        prior not in CONTINUATION and "\n" in text[spans[index - 1].end():spans[index].start()])


def ends_statement(index, text, tokens, spans):
    return index + 1 == len(tokens) or tokens[index + 1] in (";", "}") or (
        tokens[index + 1] not in CONTINUATION and "\n" in text[spans[index].end():spans[index + 1].start()])


def declarations(raw, *, project_only=False):
    text = raw.decode("utf-8-sig")
    spans = [match for match in TOKEN.finditer(text) if match.lastgroup != "comment"]
    tokens = [match[0] for match in spans]
    blocks, results = [], []
    conditional = False
    for offset, token in enumerate(tokens):
        previous = tokens[offset - 1] if offset else None
        qualified = token == "lockFile" and tokens[offset - 2:offset] == ["dependencyLocking", "."]
        if token == "{":
            blocks.append(previous)
        elif token == "}" and blocks:
            blocks.pop()
        elif token in CONTROL_FLOW and (not blocks or "dependencyLocking" in blocks):
            conditional = True
        elif token == "lockFile" and ("dependencyLocking" in blocks or qualified):
            if project_only and ("buildscript" in blocks or tokens[offset - 4:offset - 2] == ["buildscript", "."]):
                continue
            expression = offset + 1
            setter = tokens[expression:expression + 2] == [".", "set"]
            if tokens[expression:expression + 1] == ["="]:
                expression += 1
            elif setter and tokens[expression + 2:expression + 3] == ["("]:
                expression += 3
            else:
                if setter:
                    results.append((None, None, False, False))
                continue
            qualifier = tokens[expression:expression + 2]
            root_project = qualifier == ["rootProject", "."]
            if root_project or qualifier == ["project", "."]:
                expression += 2
            match tokens[expression:expression + 4]:
                case ["file", "(", literal, ")"]:
                    value = PATH_STRING.fullmatch(literal)
                case _:
                    value = None
            if value is None:
                results.append((None, None, False, False))
                continue

            end = expression + 3
            closed = not setter or tokens[end + 1:end + 2] == [")"]
            if setter:
                end += int(closed)
            bounded = closed and ends_statement(end, text, tokens, spans)
            begin = offset - 2 if qualified else offset
            direct = starts_statement(begin, text, tokens, spans) and ((qualified and not blocks) or (
                blocks == ["dependencyLocking"] and not qualified and previous != "."))
            path = value[2]
            if "$" not in path:
                results.append((path, None, direct and bounded, root_project))
            else:
                template = path if value[1] == '"' and direct and bounded else None
                results.append((None, template, False, root_project))
    return tuple((path, template, direct and not conditional, root_project)
                 for path, template, direct, root_project in results)


def included_project_paths(value):
    project = value.removeprefix(":")
    parts = project.split(":")
    if re.search(r"[/\x00-\x1f$%]", project) or any(part in ("", ".", "..") for part in parts):
        return ()
    # Gradle also creates intermediate projects in a multi-part include.
    return tuple("/".join(parts[:length]) for length in range(1, len(parts) + 1))


def literal_include_list(index, text, tokens, spans):
    includes = []
    while index < len(tokens) and tokens[index] != "]":
        value = PATH_STRING.fullmatch(tokens[index])
        if value is None or not (paths := included_project_paths(value[2])):
            return ()
        includes.append(paths)
        index += 1
        if tokens[index:index + 1] != [","]:
            break
        index += 1
    if tokens[index:index + 2] == ["]", ")"] and ends_statement(index + 1, text, tokens, spans):
        return tuple(includes)
    return ()


def literal_includes(offset, text, tokens, spans, groovy):
    """Read literal arguments and their intermediate project IDs."""
    index = offset + 1
    wrapped = tokens[index:index + 1] == ["("]
    if not wrapped and not groovy:
        return
    index += int(wrapped)
    if groovy and wrapped and tokens[index:index + 1] == ["["]:
        yield from literal_include_list(index + 1, text, tokens, spans)
        return
    # A known vararg remains useful when a later argument is dynamic.
    while index < len(tokens):
        value = PATH_STRING.fullmatch(tokens[index])
        if value is None:
            return
        follower = tokens[index + 1] if index + 1 < len(tokens) else None
        if follower != "," and not (follower == ")" if wrapped else ends_statement(index, text, tokens, spans)):
            return
        if paths := included_project_paths(value[2]):
            yield paths
        if follower != ",":
            return
        index += 2


def literal_root_suffix(start, setter, text, tokens, spans):
    """Find a literal relative tail after a complete settingsDir.resolve call."""
    if tokens[start:start + 4] != ["settingsDir", ".", "resolve", "("]:
        return ()
    depth = 1
    for offset in range(start + 4, len(tokens)):
        depth += (tokens[offset] == "(") - (tokens[offset] == ")")
        if not depth:
            break
    else:
        return ()
    match tokens[offset + 1:offset + 6]:
        case [".", "resolve", "(", literal, ")"]:
            value = PATH_STRING.fullmatch(literal)
        case _:
            return ()
    end = offset + 5 + int(setter)
    if not value or (setter and tokens[end:end + 1] != [")"]) or not ends_statement(end, text, tokens, spans):
        return ()
    path = PurePosixPath(value[2])
    if value[2].startswith(("/", "~")) or re.search(r"[:\x00-\x1f$%]", value[2]) or ".." in path.parts:
        return None
    return path.parts


def settings_inputs(raw, *, groovy=False):
    """Find catalog imports and root project directories in a fixed settings script."""
    text = raw.decode("utf-8-sig")
    spans = [match for match in TOKEN.finditer(text) if match.lastgroup != "comment"]
    tokens = [match[0] for match in spans]
    blocks, imports = [], set()
    roots = {""}
    included_projects, unbound_projects, unbound_includes = set(), set(), set()
    earlier_project_roots = None
    project_roots = {}
    current_root = ""
    root_suffix = ()
    assignments = []
    unbound_root = False
    conditional = False
    for offset, token in enumerate(tokens):
        if token == "{":
            blocks.append(tokens[offset - 1] if offset else None)
        elif token == "}" and blocks:
            blocks.pop()
        elif token in CONTROL_FLOW and not blocks:
            conditional = True
        elif token == "rootProject" and tokens[offset + 1:offset + 4] in (
            [".", "projectDir", "="], [".", "setProjectDir", "("]
        ):
            setter = tokens[offset + 2] == "setProjectDir"
            match tokens[offset + 4:offset + 10]:
                case ["settingsDir", ".", "resolve", "(", literal, ")"]:
                    value, end = PATH_STRING.fullmatch(literal), offset + 9
                case ["file", "(", literal, ")", *_]:
                    value, end = PATH_STRING.fullmatch(literal), offset + 7
                case _:
                    value, end = None, offset
            closed = not setter or tokens[end + 1:end + 2] == [")"]
            end += int(setter and closed)
            root = value[2] if value and "$" not in value[2] else None
            if root is not None:
                roots.add(root)
            if root is None or not closed or not ends_statement(end, text, tokens, spans):
                unbound_root = True
                root = None
            direct = (not blocks and starts_statement(offset, text, tokens, spans)
                      and not follows_control_header(tokens, offset))
            if root is None and direct and not assignments:
                earlier_project_roots = {project.split("/", 1)[0] for project in included_projects}
                root_suffix = literal_root_suffix(offset + 4, setter, text, tokens, spans)
            current_root = root if direct else None
            assignments.append(current_root)
        elif token == "include" and (not offset or tokens[offset - 1] != "."
                                    or tokens[offset - 2:offset] == ["settings", "."]):
            begin = offset - 2 if tokens[offset - 2:offset] == ["settings", "."] else offset
            direct = (not blocks and starts_statement(begin, text, tokens, spans)
                      and not follows_control_header(tokens, begin))
            for projects in literal_includes(offset, text, tokens, spans, groovy):
                included_projects.update(projects)
                creation_root = current_root if direct else None
                # Existing descriptors retain their directories, including intermediate projects.
                for project in projects:
                    creation_root = project_roots.setdefault(project, creation_root)
                if direct and earlier_project_roots is not None and projects[0] not in earlier_project_roots:
                    unbound_projects.update(projects)
                    unbound_includes.add(projects[-1])
        elif token == "from" and "versionCatalogs" in blocks:
            arguments = tokens[offset + 1:offset + 7]
            if groovy and arguments[:1] == ["files"]:
                arguments = ["(", *arguments[:4], ")"]
            match arguments:
                case ["(", "files", "(", literal, ")", ")"]:
                    if value := PATH_STRING.fullmatch(literal):
                        base = SETTINGS_DIR.match(value[2]) if value[1] == '"' else None
                        if base:
                            imports.add((base[0][1:-1].strip("{}"), value[2][base.end():]))
                        else:
                            imports.add((None, value[2]))
                case _:
                    match tokens[offset + 1:offset + 12]:
                        case ["(", "files", "(", base, ".", "resolve", "(", literal, ")", ")", ")"] if base in SETTINGS_DIRECTORIES:
                            if value := PATH_STRING.fullmatch(literal):
                                imports.add((base, value[2]))
    # A catalog can be imported before the final projectDir assignment.
    paths = {(PurePosixPath(root) / path).as_posix()
             for base, path in imports for root in (roots if base == "rootDir" else ("",))}
    suffixes = {PurePosixPath(path).as_posix() for base, path in imports
                if unbound_root and base == "rootDir" and path and ".." not in PurePosixPath(path).parts}
    root = "" if not assignments else assignments[0] if len(assignments) == 1 and not conditional else None
    if len(assignments) != 1:
        unbound_projects.clear()
        unbound_includes.clear()
        root_suffix = ()
    return SettingsInputs(
        root, frozenset(roots), unbound_root, frozenset(included_projects), frozenset(unbound_projects),
        tuple((project, directory) for project, directory in project_roots.items() if directory is not None),
        frozenset(unbound_includes), root_suffix, frozenset(paths), frozenset(suffixes),
    )


def match_template(snapshot, script, template, changed_paths):
    """Match a scoped file() template without resolving any build variables."""
    if script.endswith(".gradle") and GROOVY_PROPERTY.search(template):
        return None
    template = PROJECT_DIR.sub("", template, count=1)
    tokens = VARIABLE.split(template)
    fragments, variables = tokens[::2], tokens[1::2]
    if VARIABLE_SLOT in script or any("$" in part or VARIABLE_SLOT in part for part in fragments):
        return None
    if any(variable[1:].strip("{}") in ("projectDir", "rootDir", "buildDir") for variable in variables):
        return None
    normalized = snapshot.relative(script, VARIABLE_SLOT.join(fragments))
    if normalized in (None, ".") or normalized.count(VARIABLE_SLOT) != len(variables):
        return None
    # Match each segment independently so template variables cannot consume a slash.
    patterns = [part.translate(TEMPLATE_ESCAPES) for part in normalized.split("/")]
    return {
        path for path in changed_paths
        if len(parts := path.split("/")) == len(patterns)
        and all(fnmatchcase(part, pattern) for part, pattern in zip(parts, patterns))
    }


def recognizable_lockfile(raw):
    return any(LOCK_MARKER.match(line.strip()) for line in raw.decode("utf-8-sig", errors="replace").splitlines())


def configuration_reference(tokens, end, *, inside_configurations=False, kotlin=False):
    """Return the receiver start and its name, or an unresolved name for a known lookup."""
    if end >= 4 and tokens[end - 4:end] == [".", "get", "(", ")"]:
        end -= 4
    if end >= 3 and tokens[end - 3:end - 1] == ["configurations", "."] and re.fullmatch(r"\w+", tokens[end - 1]):
        return end - 3, tokens[end - 1]
    indexed = tokens[end - 1:end] == ["]"]
    if indexed:
        opening = opening_delimiter(tokens, end, "[", "]")
        if not opening or tokens[opening - 1] != "configurations":
            return None
        start = opening - 1
    else:
        opening = opening_delimiter(tokens, end)
        if not opening or tokens[opening - 1] not in ("named", "getByName"):
            return None
        start = opening - 1
        if tokens[start - 2:start] == ["configurations", "."]:
            start -= 2
        elif not inside_configurations or tokens[start - 1:start] == ["."]:
            return None
    name = single_string_argument(tokens, opening, end, allow_trailing_comma=kotlin or not indexed)
    return start, name if name and re.fullmatch(r"[\w.-]+", name) else None


def opening_delimiter(tokens, end, opener="(", closer=")"):
    if tokens[end - 1:end] != [closer]:
        return None
    depth = 1
    for index in range(end - 2, -1, -1):
        depth += (tokens[index] == closer) - (tokens[index] == opener)
        if not depth:
            return index
    return None


def single_string_argument(tokens, opening, end, *, allow_trailing_comma=True):
    """Read a single literal inside already matched delimiters."""
    closing = end - 1
    if allow_trailing_comma and tokens[closing - 1] == ",":
        closing -= 1
    if closing != opening + 2:
        return None
    literal = PATH_STRING.fullmatch(tokens[opening + 1])
    return literal[2] if literal else None


def follows_control_header(tokens, begin):
    if tokens[begin - 1:begin] in (["else"], ["do"]):
        return True
    opening = opening_delimiter(tokens, begin)
    return bool(opening and tokens[opening - 1] in CONTROL_FLOW)


def buildscript_lock_assignment(tokens, offset, text, spans):
    setter = tokens[offset + 1:offset + 4] == [".", "set", "("]
    if not setter and tokens[offset + 1:offset + 2] != ["="]:
        return None
    begin = offset + (4 if setter else 2)
    if tokens[begin:begin + 2] == ["project", "."]:
        begin += 2
    end = begin + (4 if setter else 3)
    match tokens[begin:end + 1]:
        case ["file", "(", literal, ")"] | ["file", "(", literal, ")", ")"]:
            value = PATH_STRING.fullmatch(literal)
            return bool(value and PurePosixPath(value[2]).as_posix() == "buildscript-gradle.lockfile"
                        and ends_statement(end, text, tokens, spans))
    return False


@dataclass(frozen=True)
class LockingReceiver:
    # None denotes the script's project. An empty path denotes an unresolved receiver.
    # Other paths without a leading colon refer to children of the script's project.
    project_path: str | None = None
    buildscript: bool = False


@dataclass(frozen=True)
class LockingBlock:
    kind: str
    receiver: LockingReceiver
    conditional: bool
    configuration: str | None = None


@dataclass(frozen=True)
class LockActivation:
    receiver: LockingReceiver
    configuration: str | None
    enabled: bool
    conditional: bool


def project_reference(tokens, end, inherited):
    opening = opening_delimiter(tokens, end)
    if not opening or tokens[opening - 1] != "project":
        return None
    begin = opening - 1
    base = inherited.project_path
    if tokens[begin - 1:begin] == ["."]:
        if begin < 2 or tokens[begin - 3:begin - 2] == ["."] or tokens[begin - 2] not in ("project", "rootProject"):
            return None
        if tokens[begin - 2] == "rootProject":
            base = ":"
        begin -= 2
    path = single_string_argument(tokens, opening, end) or ""
    if path != ":" and not included_project_paths(path):
        return begin, ""
    if path.startswith(":") or base is None:
        return begin, path
    return begin, base.rstrip(":") + ":" + path if base else ""


def locking_receiver(tokens, start, inherited):
    if tokens[start - 1:start] != ["."]:
        return start, inherited
    buildscript = tokens[start - 2:start] == ["buildscript", "."]
    if buildscript:
        start -= 2
    if tokens[start - 1:start] != ["."]:
        return start, LockingReceiver(inherited.project_path, buildscript)
    if tokens[start - 3:start - 2] != ["."]:
        if tokens[start - 2:start] == ["project", "."]:
            return start - 2, LockingReceiver(inherited.project_path, buildscript)
        if tokens[start - 2:start] == ["rootProject", "."]:
            return start - 2, LockingReceiver(":", buildscript)
    if project := project_reference(tokens, start - 1, inherited):
        begin, path = project
        return begin, LockingReceiver(path, buildscript)
    return start, LockingReceiver("", buildscript or inherited.buildscript)


def direct_statement(start, text, tokens, spans):
    return starts_statement(start, text, tokens, spans) and not follows_control_header(tokens, start)


def locking_block(offset, text, tokens, spans, scope, inherited, *, kotlin):
    previous = tokens[offset - 1] if offset else None
    if follows_control_header(tokens, offset) or previous in ("try", "finally"):
        return LockingBlock("control", inherited, True)
    inside_configurations = scope[-1:] == ["configurations"]
    end = offset - 2 if tokens[offset - 2:offset] == [".", "configure"] else offset
    if reference := configuration_reference(tokens, end, inside_configurations=inside_configurations, kotlin=kotlin):
        start, name = reference
        start, receiver = locking_receiver(tokens, start, inherited)
        conditional = name is None or not direct_statement(start, text, tokens, spans)
        return LockingBlock("configuration", receiver, conditional, name)
    if previous in ("configurations", "buildscript", "dependencyLocking", "resolutionStrategy"):
        start, receiver = locking_receiver(tokens, offset - 1, inherited)
        if previous == "buildscript":
            receiver = LockingReceiver(receiver.project_path, True)
        return LockingBlock(previous, receiver, not direct_statement(start, text, tokens, spans))
    if inside_configurations and previous and re.fullmatch(r"\w+", previous) and tokens[offset - 2:offset - 1] != ["."]:
        return LockingBlock("configuration", inherited, not direct_statement(offset - 1, text, tokens, spans), previous)
    if project := project_reference(tokens, offset, inherited):
        start, path = project
        return LockingBlock("project", LockingReceiver(path), not direct_statement(start, text, tokens, spans))
    return LockingBlock("other", inherited, True)


def locking_declarations(raw, *, kotlin=False):
    """Cache the script's syntax independently of its effective Gradle project."""
    text = raw.decode("utf-8-sig")
    spans = [match for match in TOKEN.finditer(text) if match.lastgroup != "comment"]
    tokens = [match[0] for match in spans]
    blocks = []
    activations, assignments = [], []
    whole_scope = {"lockAllConfigurations": True, "unlockAllConfigurations": False}
    single_config = {"activateDependencyLocking": True, "deactivateDependencyLocking": False}
    for offset, token in enumerate(tokens):
        if token == "}":
            if blocks:
                blocks.pop()
            continue
        if token != "{" and token != "lockFile" and token not in whole_scope and token not in single_config:
            continue
        receiver = blocks[-1].receiver if blocks else LockingReceiver()
        scope = [block.kind for block in blocks if block.kind != "control"]
        while scope and scope[0] in ("project", "buildscript"):
            scope.pop(0)
        if token == "{":
            blocks.append(locking_block(offset, text, tokens, spans, scope, receiver, kotlin=kotlin))
            continue
        if token != "lockFile" and (
            tokens[offset + 1:offset + 3] != ["(", ")"] or not ends_statement(offset + 2, text, tokens, spans)
        ):
            continue
        begin = offset
        uncertain_name = False
        if token == "lockFile" or token in whole_scope:
            if tokens[offset - 2:offset] == ["dependencyLocking", "."]:
                begin, receiver = locking_receiver(tokens, offset - 2, receiver)
                direct_scope = not scope
            elif "dependencyLocking" in scope and tokens[offset - 1:offset] != ["."]:
                direct_scope = scope == ["dependencyLocking"]
            else:
                continue
            configuration = None
            enabled = whole_scope.get(token)
        else:
            strategy_block = "resolutionStrategy" in scope
            if tokens[offset - 2:offset] == ["resolutionStrategy", "."]:
                begin = offset - 2
                strategy_block = False
            elif not strategy_block:
                continue
            if tokens[begin - 1:begin] == ["."]:
                reference = configuration_reference(
                    tokens, begin - 1, inside_configurations=scope[-1:] == ["configurations"], kotlin=kotlin,
                )
                if reference is None:
                    continue
                begin, configuration = reference
                bare_lookup = tokens[begin] in ("named", "getByName")
                begin, receiver = locking_receiver(tokens, begin, receiver)
                direct_scope = not scope or (bare_lookup and scope == ["configurations"])
            else:
                owner = next((block for block in reversed(blocks) if block.kind == "configuration"), None)
                if owner is None or owner.receiver != receiver:
                    continue
                configuration = owner.configuration
                body = ["configuration", "resolutionStrategy"] if strategy_block else ["configuration"]
                direct_scope = scope in (body, ["configurations", *body])
            uncertain_name = configuration is None
            enabled = single_config[token]
        if receiver.buildscript and configuration not in (None, "classpath"):
            continue
        direct = (direct_scope and direct_statement(begin, text, tokens, spans)
                  and not any(block.conditional for block in blocks))
        if token == "lockFile":
            if receiver.buildscript:
                assignment = buildscript_lock_assignment(tokens, offset, text, spans)
                if assignment is False or (assignment and direct):
                    assignments.append((receiver, assignment))
            continue
        activations.append(LockActivation(
            receiver, "classpath" if receiver.buildscript else configuration, enabled, uncertain_name or not direct,
        ))
    return tuple(activations), tuple(assignments)


kotlin_locking_declarations = partial(locking_declarations, kotlin=True)


def lock_activity(declarations, module, *, buildscript, legacy):
    """Look up known or possible activation after applying actions in script order."""
    activations, assignments = declarations
    project = ":" + module.replace("/", ":")
    if buildscript:
        uses_default = True
        for receiver, assignment in assignments:
            if receiver.project_path in (None, project) or (receiver.project_path == "" and not assignment):
                uses_default = assignment
        if not uses_default:
            return {"classpath": False}

    activity = dict.fromkeys(legacy, True)
    for operation in activations:
        receiver = operation.receiver
        if receiver.buildscript != buildscript or receiver.project_path not in (None, "", project):
            continue
        configuration, enabled = operation.configuration, operation.enabled
        conditional = operation.conditional or receiver.project_path == ""
        if conditional:
            groups = activity.keys() | {None} if configuration is None else {configuration}
            # Running or skipping the action can produce two outcomes.
            updates = {group: (enabled if activity.get(group, activity.get(None, False)) is enabled else None)
                       for group in groups}
            activity.update(updates)
        elif configuration is None:
            activity = {None: enabled}
        else:
            activity[configuration] = enabled
    return activity


class ProjectEntries:
    """Index settings evidence for each supported entry on one fixed snapshot."""

    def __init__(self, snapshot, settings):
        self.snapshot = snapshot
        self.settings = settings
        self.relocated = {}
        self.included_by = {}
        self.fixed_included_by = {}
        self.unbound_includes = {}
        self.fixed = {}
        by_entry = {}
        for source, data in settings.items():
            entry = PurePosixPath(source).parent.as_posix()
            fixed = {}
            by_entry.setdefault(entry, []).append(fixed)
            if data is None:
                continue
            fixed_root = snapshot.relative(source, data.root or ".") if data.root is not None else None
            if fixed_root is not None:
                fixed[""] = fixed_root
            for module, root in data.fixed_included_projects:
                directory = snapshot.relative(source, root or ".")
                if directory is not None:
                    actual = (PurePosixPath(directory) / module).as_posix()
                    self.fixed_included_by.setdefault(actual, set()).add(source)
                    fixed[module] = actual
            for module in data.projects_under_unbound_root:
                self.unbound_includes.setdefault(module, set()).add(source)
            for root in data.possible_roots:
                directory = snapshot.relative(source, root or ".")
                if directory is None:
                    continue
                if root:
                    self.relocated.setdefault(directory, set()).add(source)
                for module in data.included_projects - fixed.keys():
                    actual = (PurePosixPath(directory) / module).as_posix()
                    self.included_by.setdefault(actual, set()).add(source)

        for entry, (first, *others) in by_entry.items():
            root = first.get("")
            if any(other.get("") != root for other in others):
                root = None
            for module, directory in first.items():
                if all(other.get(module) == directory for other in others):
                    self.fixed.setdefault(directory, {})[(entry, module)] = root

    def sources(self, script):
        project = PurePosixPath(script)
        sources = set()
        for directory in project.parents:
            local = {(directory / name).as_posix() for name in SETTINGS_FILES} & self.settings.keys()
            sources = local | self.relocated.get(directory.as_posix(), set())
            if sources:
                break
        directory = project.parent.as_posix()
        return sources | self.included_by.get(directory, set()) | self.fixed_included_by.get(directory, set())

    def default_entries(self, directory):
        directory_path = PurePosixPath(directory)
        if directory in self.fixed:
            return self.fixed[directory]
        if any((directory_path / name).as_posix() in self.settings for name in SETTINGS_FILES):
            return {}
        return {(directory, ""): directory}

    @cached_property
    def tracked_paths(self):
        return sorted(self.snapshot.files)

    def tracks_include(self, root, module):
        prefix = (root / module).as_posix() + "/"
        index = bisect_left(self.tracked_paths, prefix)
        return index < len(self.tracked_paths) and self.tracked_paths[index].startswith(prefix)


def root_owners(snapshot, script, settings, sources, bounded_sources):
    if not sources:
        return {script}, True, {}
    project = PurePosixPath(script)
    owners = set()
    fixed = True
    unbound_suffixes = {}
    for source in sources:
        if source in bounded_sources:
            fixed = False
            continue
        data = settings[source]
        if data is None:
            roots = ("",)
            fixed = False
            unbound_suffixes[source] = ()
        elif data.root is None:
            roots = data.possible_roots
            fixed = False
            if data.unbound_root:
                unbound_suffixes[source] = data.unbound_root_suffix
        else:
            roots = (data.root,)
        for root in roots:
            if (directory := snapshot.relative(source, root or ".")) is not None:
                owners.add((PurePosixPath(directory) / project.name).as_posix())
            else:
                fixed = False
    # A nested build script can use the root path, but its membership is unproven.
    return owners, fixed and owners == {script}, unbound_suffixes


def captured_lockfile(snapshot, path, *, other_snapshot):
    if path not in snapshot.files:
        snapshot = other_snapshot
    if path not in snapshot.files or "node_modules" in PurePosixPath(path).parts:
        return False
    try:
        return snapshot.parse(path, recognizable_lockfile)
    except (ValueError, UnicodeError, KeyError):
        return False


def matches_root_suffix(root, suffix):
    return suffix is not None and (not suffix or root.parts[-len(suffix):] == suffix)


def lock_suffix_matches(snapshot, other_snapshot, suffix, changed_paths, root_suffixes, counterpart_suffixes):
    length = len(PurePosixPath(suffix).parts)
    for path in changed_paths:
        if path == suffix or path.endswith("/" + suffix):
            root = PurePosixPath(*PurePosixPath(path).parts[:-length])
            tails = root_suffixes if path in snapshot.files else counterpart_suffixes
            if (any(matches_root_suffix(root, tail) for tail in tails)
                    and captured_lockfile(snapshot, path, other_snapshot=other_snapshot)):
                yield path


def unbound_project_roots(script, entries, sources):
    """Keep the root and module interpretations of a script tied to each settings source."""
    roots = {}
    directory = PurePosixPath(script).parent
    directories = directory.parts
    bounded = set()
    for length in range(len(directories)):
        module = "/".join(directories[length:])
        root = PurePosixPath(*directories[:length])
        for source in entries.unbound_includes.get(module, ()):
            bounded.add(source)
            if matches_root_suffix(root, entries.settings[source].unbound_root_suffix):
                roots.setdefault(root, set()).add(source)
    for source in sources:
        data = entries.settings[source]
        if data is None or not data.includes_under_unbound_root:
            continue
        bounded.add(source)
        if (matches_root_suffix(directory, data.unbound_root_suffix)
                and any(entries.tracks_include(directory, module) for module in data.includes_under_unbound_root)):
            roots.setdefault(directory, set()).add(source)
    # An early include can prove membership even when the later root is dynamic.
    bounded.difference_update(entries.fixed_included_by.get(directory.as_posix(), ()))
    return roots, bounded


def unbound_project_locks(snapshot, other_snapshot, suffix, changed_paths, roots):
    """Use the same possible root for a literal module directory and its lock."""
    for root, sources in roots.items():
        lock = (root / suffix).as_posix()
        if lock in changed_paths and captured_lockfile(snapshot, lock, other_snapshot=other_snapshot):
            yield lock, sources


def selections(snapshot, build_scripts, changed_paths, entries, *, other_snapshot):
    by_project = {}
    for script in build_scripts:
        if script in snapshot.files:
            default = (PurePosixPath(script).parent / "gradle.lockfile").as_posix()
            by_project.setdefault(default, []).append(script)

    result = {}
    for default, scripts in by_project.items():
        inputs = set(scripts)
        alternatives, template_paths, certain = set(), set(), []
        count = 0
        unbound = False
        for script in scripts:
            try:
                found = snapshot.parse(script, declarations)
            except (ValueError, UnicodeError, KeyError):
                found = ((None, None, False, False),)
            count += len(found)
            for path, template, unconditional, root_project in found:
                owners = {script}
                if root_project:
                    suffix = snapshot.relative("settings.gradle", path)
                    if suffix == "." or (suffix is not None and ".." in PurePosixPath(path).parts):
                        suffix = None
                    sources = entries.sources(script)
                    roots, bounded = ({}, set())
                    if suffix is not None and unconditional and entries.unbound_includes:
                        roots, bounded = unbound_project_roots(script, entries, sources)
                    owners, fixed, unbound_suffixes = root_owners(snapshot, script, entries.settings, sources, bounded)
                    inputs.update(sources)
                    if suffix is not None:
                        if unbound_suffixes:
                            fixed_sources = entries.fixed_included_by.get(PurePosixPath(script).parent.as_posix(), ())
                            # Only the same settings source can establish a fixed member and a usable root tail.
                            counterpart_suffixes = {tail for source, tail in unbound_suffixes.items()
                                                    if source in fixed_sources and tail}
                            alternatives.update(lock_suffix_matches(
                                snapshot, other_snapshot, suffix, changed_paths,
                                set(unbound_suffixes.values()), counterpart_suffixes,
                            ))
                        for lock, inferred_sources in unbound_project_locks(snapshot, other_snapshot, suffix, changed_paths, roots):
                            alternatives.add(lock)
                            inputs.update(inferred_sources)
                            fixed = False
                    else:
                        unbound |= bool(unbound_suffixes)
                    unconditional &= fixed
                for owner in owners:
                    if template is not None and not (owner != script and PROJECT_DIR.match(template)):
                        matches = match_template(snapshot, owner, template, changed_paths)
                        if matches is not None:
                            template_paths.update(matches)
                            continue
                    location = snapshot.relative(owner, path)
                    if location in (None, "."):
                        unbound = True
                    else:
                        alternatives.add(location)
                        if unconditional:
                            certain.append(location)
        if count:
            resolved = len(scripts) == count == len(certain) == 1
            result[default] = LockSelection(certain[0] if resolved else default, tuple(sorted(inputs)),
                                            frozenset(alternatives), uncertain=not resolved,
                                            template_paths=frozenset(template_paths), unbound=unbound)
    return result
