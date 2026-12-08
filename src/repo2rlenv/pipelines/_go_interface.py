"""Describe the Go declarations a pull request's hidden tests compile against.

A hidden test can call a name only the reference fix defines: a new function, a
struct field, a changed signature. In Go one undefined name stops the whole test
package from compiling, so a correct fix under other names scores 0. With
``test_interface="describe"``, ``pr_runtime`` lists in the instruction the
minimum public API the tests need: the new or changed declarations of the gold
patch that the hidden tests (or a listed declaration) name, without bodies.

The base commit's compile errors are the evidence that an interface is needed and
a check on the result: every name they report missing must be listed. When one is
not, or an error is of a kind this module can't read, the report is ``uncertain``
and the instruction is left as it is, rather than describing a guessed contract.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Literal

INTERFACE_HEADING = "## Interface the tests use"
MAX_INTERFACE_LINES = 300
# A test patch line this long that the section repeats is treated as a leak.
_MIN_LEAK_LINE_CHARS = 24

InterfaceStatus = Literal["described", "not_needed", "uncertain", "unsupported"]

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOP_LEVEL_KEYWORD = re.compile(r"(func|type|const|var)\b")
_FUNC_NAME = re.compile(r"func\s*(?:\((?P<receiver>[^)]*)\)\s*)?(?P<name>[A-Za-z_]\w*)")
_IMPORT_BLOCK = re.compile(r"^import\s*\((?P<body>.*?)^\)", re.MULTILINE | re.DOTALL)
_IMPORT_LINE = re.compile(r'^import\s+(?:[\w.]+\s+)?"(?P<path>[^"]+)"', re.MULTILINE)
_IMPORT_SPEC = re.compile(r'"(?P<path>[^"]+)"')
_PACKAGE_CLAUSE = re.compile(r"^package\s+(\w+)", re.MULTILINE)
_FIELD_NAMES = re.compile(r"(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+(?P<type>\S.*)")
_STRUCT_TAG = re.compile(r"\s*`[^`]*`\s*$")
_CONTINUES_LINE = tuple("{([,;+-*/%&|^<>=!.:")
_FUNC_LITERAL = re.compile(r"\bfunc\b")
_OPENERS = {"(": ")", "[": "]", "{": "}"}
_CLOSERS = {")", "]", "}"}


class DeclarationKind(StrEnum):
    FUNC = "func"
    METHOD = "method"
    TYPE = "type"
    CONST = "const"
    VAR = "var"


@dataclass(frozen=True)
class StructField:
    names: tuple[str, ...]
    text: str


@dataclass
class Declaration:
    kind: DeclarationKind
    name: str
    receiver: str
    text: str
    fields: list[StructField] = field(default_factory=list)
    new: bool = False
    # A variable's initializer, kept out of ``text`` but compared, so a changed initializer still counts.
    initializer: str = ""

    @property
    def key(self) -> tuple[DeclarationKind, str, str]:
        return self.kind, self.receiver, self.name


def strip_comments(source: str) -> str:
    """``source`` without comments, keeping strings, runes and line breaks in place."""
    out: list[str] = []
    index, length = 0, len(source)
    while index < length:
        char = source[index]
        if source.startswith("//", index):
            end = source.find("\n", index)
            index = length if end < 0 else end
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            stop = length if end < 0 else end + 2
            out.append("\n" * source.count("\n", index, stop))
            index = stop
        elif char in "\"'`":
            stop = _string_end(source, index)
            out.append(source[index:stop])
            index = stop
        else:
            if char in ")}" and out and out[-1] == ";":
                out.pop()  # Go lets a ``;`` before a closing ``)`` or ``}`` go unwritten.
            out.append(char)
            index += 1
    return "".join(out)


def _string_end(source: str, start: int) -> int:
    quote, index = source[start], start + 1
    while index < len(source) and source[index] != quote:
        if source[index] == "\\" and quote != "`":
            index += 1
        if source[index] == "\n" and quote != "`":
            return index
        index += 1
    return index + 1


def _continues(line: str) -> bool:
    """Whether Go reads past the end of ``line``: it ends in an operator or comma, not a ``;`` or a float
    literal like ``1.``."""
    line = line.rstrip()
    return (
        line.endswith(_CONTINUES_LINE) and not line.endswith(";") and not re.search(r"\d\.$", line)
    )


def _without_strings(text: str) -> str:
    """``text`` with each string literal emptied."""
    bare, index = "", 0
    while index < len(text):
        if text[index] in "\"'`":
            end = _string_end(text, index)
            bare += text[index] * 2
            index = end
            continue
        bare += text[index]
        index += 1
    return bare


def _split_top_level(text: str, separators: str = "\n;") -> list[str]:
    """``text`` cut at ``separators`` outside brackets and strings, without empty parts; a line that ends
    with an operator or comma continues on the next, as in Go."""
    parts: list[str] = []
    depth, start, index = 0, 0, 0
    while index < len(text):
        char = text[index]
        if char in "\"'`":
            index = _string_end(text, index)
            continue
        if char in _OPENERS:
            depth += 1
        elif char in _CLOSERS:
            depth -= 1
        elif (
            char in separators
            and depth == 0
            and not (char == "\n" and _continues(text[start:index]))
        ):
            parts.append(text[start:index])
            start = index + 1
        index += 1
    parts.append(text[start:])
    parts = [part.strip().removesuffix(";").strip() for part in parts]
    return [part for part in parts if part]


def _top_level_declarations(source: str) -> list[str]:
    return [part for part in _split_top_level(source, "\n") if _TOP_LEVEL_KEYWORD.match(part)]


def _bracket_body(text: str, opener: int) -> tuple[str, int]:
    """The text inside the bracket at ``opener`` and the index just past its closer."""
    depth, index = 0, opener
    while index < len(text):
        char = text[index]
        if char in "\"'`":
            index = _string_end(text, index)
            continue
        if char in _OPENERS:
            depth += 1
        elif char in _CLOSERS:
            depth -= 1
            if depth == 0:
                return text[opener + 1 : index], index + 1
        index += 1
    return text[opener + 1 :], len(text)


def _one_line(text: str) -> str:
    """``text`` on one line, with a ``;`` where Go's semicolon insertion ends a line (between interface
    methods or anonymous struct fields). String literals are kept as written."""
    literals: list[str] = []
    bare, index = "", 0
    while index < len(text):
        if text[index] not in "\"'`":
            bare += text[index]
            index += 1
            continue
        end = _string_end(text, index)
        bare += f"\0{len(literals)}\0"
        literals.append(text[index:end])
        index = end
    lines = [line.strip() for line in bare.splitlines() if line.strip()]
    joined = lines[0] if lines else ""
    for line in lines[1:]:
        joined += (
            " " if joined.endswith(_CONTINUES_LINE) or line.startswith(("}", ")", "]")) else "; "
        )
        joined += line
    joined = " ".join(joined.split())
    for wrapped, tight in (("( ", "("), (", )", ")"), ("[ ", "["), (", ]", "]")):
        joined = joined.replace(wrapped, tight)
    return re.sub(r"\0(\d+)\0", lambda m: literals[int(m.group(1))], joined)


def _signature(declaration: str) -> str:
    """A function declaration without its body."""
    depth, index = 0, 0
    while index < len(declaration):
        char = declaration[index]
        if char in "\"'`":
            index = _string_end(declaration, index)
            continue
        literal = re.search(r"\b(?:struct|interface)\s*$", declaration[:index])
        if char == "{" and depth == 0 and not literal:
            return _one_line(declaration[:index])
        if char in _OPENERS:
            depth += 1
        elif char in _CLOSERS:
            depth -= 1
        index += 1
    return _one_line(declaration)


def _receiver_type(receiver: str) -> str:
    words = receiver.replace("*", " ").split()
    return words[-1].split("[")[0] if words else ""


def _struct_fields(body: str) -> list[StructField]:
    fields = []
    for entry in _split_top_level(body):
        bare = _STRUCT_TAG.sub("", entry)
        match = _FIELD_NAMES.fullmatch(bare)
        names = (
            tuple(name.strip() for name in match["names"].split(","))
            if match
            else (bare.lstrip("*").split(".")[-1].split("[")[0],)
        )
        fields.append(StructField(names=names, text=_one_line(entry)))
    return fields


def _type_spec(spec: str) -> Declaration:
    name = _IDENTIFIER.match(spec)
    assert name, spec
    struct = re.search(r"\bstruct\s*\{", spec)
    head = spec[: struct.start()] if struct else ""
    if struct and "=" not in head and "(" not in head:
        body, _ = _bracket_body(spec, struct.end() - 1)
        fields = _struct_fields(body)
        shown = _one_line(head + ("struct" if fields else "struct{}"))
        return Declaration(DeclarationKind.TYPE, name.group(), "", shown, fields)
    return Declaration(DeclarationKind.TYPE, name.group(), "", _one_line(spec))


def _value_specs(kind: DeclarationKind, spec: str) -> list[Declaration]:
    names_part = spec.split("=", 1)[0]
    match = _FIELD_NAMES.fullmatch(names_part.strip()) or None
    names = (
        [n.strip() for n in match["names"].split(",")]
        if match
        else [n.strip() for n in names_part.split(",")]
    )
    short = "\n" not in spec.strip() and len(spec) <= 160
    # A constant's value is a constant expression; a variable's initializer can be the implementation itself,
    # so it is shown only when it holds no function literal or composite literal body.
    code = _without_strings(spec)
    if short and (kind == DeclarationKind.CONST or not (_FUNC_LITERAL.search(code) or "{" in code)):
        shown, initializer = _one_line(spec), ""
    elif match:
        shown, initializer = _one_line(names_part), _one_line(spec)
    else:
        shown, initializer = f"{_one_line(names_part)} = ... // set by your change", _one_line(spec)
    return [
        Declaration(kind, name, "", shown, initializer=initializer)
        for name in names
        if _IDENTIFIER.fullmatch(name)
    ]


def _depends_on_position(specs: list[str]) -> bool:
    specs = [spec for spec in specs if spec.strip()]
    return len(specs) > 1 and any("=" not in spec or re.search(r"\biota\b", spec) for spec in specs)


def _grouped(text: str, keyword: str) -> list[str] | None:
    rest = text[len(keyword) :].lstrip()
    if not rest.startswith("("):
        return None
    body, _ = _bracket_body(rest, 0)
    return _split_top_level(body, "\n;")


def parse_declarations(source: str) -> list[Declaration]:
    """The top-level declarations of a Go source file, bodies left out."""
    declarations: list[Declaration] = []
    for text in _top_level_declarations(strip_comments(source)):
        keyword = _TOP_LEVEL_KEYWORD.match(text)
        assert keyword
        kind = keyword.group()
        if kind == "func":
            match = _FUNC_NAME.match(text)
            if not match:
                continue
            receiver = _receiver_type(match["receiver"] or "")
            declarations.append(
                Declaration(
                    DeclarationKind.METHOD if receiver else DeclarationKind.FUNC,
                    match["name"],
                    receiver,
                    _signature(text),
                )
            )
            continue
        specs = _grouped(text, kind)
        if specs is None:
            specs = [text[len(kind) :].strip()]
        if kind == "type":
            declarations.extend(_type_spec(spec) for spec in specs if _IDENTIFIER.match(spec))
        elif kind == "const" and _depends_on_position(specs):
            # A constant's value can come from its place in the block (iota, an omitted initializer), so its
            # declaration is the whole block.
            block = (
                "(\n" + "".join(f"\t{_one_line(spec)}\n" for spec in specs if spec.strip()) + ")"
            )
            declarations.extend(
                Declaration(DeclarationKind.CONST, d.name, "", block)
                for spec in specs
                for d in _value_specs(DeclarationKind.CONST, spec)
            )
        else:
            for spec in specs:
                declarations.extend(_value_specs(DeclarationKind(kind), spec))
    return declarations


def _package_declarations(
    files: Iterable[str],
) -> dict[tuple[DeclarationKind, str, str], Declaration]:
    return {
        declaration.key: declaration
        for source in files
        for declaration in parse_declarations(source)
    }


def _changed(before: Declaration | None, after: Declaration) -> Declaration | None:
    """``after`` cut to what differs from ``before``: a struct keeps only its new or changed fields."""
    if before is None:
        return Declaration(
            after.kind, after.name, after.receiver, after.text, after.fields, new=True
        )
    if not after.fields or not before.fields or before.text != after.text:
        same = (before.text, before.fields, before.initializer) == (
            after.text,
            after.fields,
            after.initializer,
        )
        return None if same else after
    old = set(before.fields)
    fields = [f for f in after.fields if f not in old]
    return (
        Declaration(after.kind, after.name, after.receiver, after.text, fields) if fields else None
    )


def imported_packages(test_sources: Iterable[str]) -> set[str]:
    paths: set[str] = set()
    for source in test_sources:
        code = strip_comments(source)
        paths.update(m["path"] for m in _IMPORT_LINE.finditer(code))
        for block in _IMPORT_BLOCK.finditer(code):
            paths.update(m["path"] for m in _IMPORT_SPEC.finditer(block["body"]))
    return paths


def _import_path(directory: str, modules: Mapping[str, str]) -> str | None:
    """The import path of the package in repository ``directory``: its innermost enclosing module's path
    (``modules`` maps each module's directory to it) then the package's directory in that module."""
    package = PurePosixPath(directory)
    enclosing = [root for root in modules if package.is_relative_to(root)]
    if not enclosing:
        return None
    root = max(enclosing, key=lambda r: len(PurePosixPath(r).parts))
    inside = package.relative_to(root)
    return modules[root] if inside == PurePosixPath(".") else f"{modules[root]}/{inside}"


def _imports_directory(import_path: str, directory: str, modules: Mapping[str, str]) -> bool:
    """Whether ``import_path`` names the package in repository ``directory``. Outside a known module the
    import path must end with the whole directory (``weave/backend/x`` for ``backend/x``)."""
    known = _import_path(directory, modules)
    if known is not None:
        return import_path == known
    wanted, have = PurePosixPath(directory).parts, PurePosixPath(import_path).parts
    return 0 < len(wanted) <= len(have) and have[-len(wanted) :] == wanted


@dataclass(frozen=True)
class PackageInterface:
    directory: str
    name: str
    declarations: tuple[Declaration, ...]


def _go_source(path: str) -> bool:
    return path.endswith(".go") and not path.endswith("_test.go")


def required_interface(
    before: Mapping[str, str | None],
    after: Mapping[str, str | None],
    tests: Mapping[str, str],
    modules: Mapping[str, str],
) -> list[PackageInterface]:
    """The new or changed declarations the hidden tests use, by package.

    ``before`` and ``after`` map each Go file the gold patch touches to its content before and
    after the patch (``None`` where it does not exist); ``tests`` maps each hidden test
    file to its content with the test patch; ``modules`` maps each Go module's directory to its module path.
    """
    tokens = {
        match.group()
        for source in tests.values()
        for match in _IDENTIFIER.finditer(strip_comments(source))
    }
    test_directories = {str(PurePosixPath(path).parent) for path in tests}
    imports = imported_packages(tests.values())
    directories = sorted({str(PurePosixPath(path).parent) for path in after if _go_source(path)})
    changed: dict[str, list[Declaration]] = {}
    names: dict[str, str] = {}
    for directory in directories:
        visible = directory in test_directories or any(
            _imports_directory(p, directory, modules) for p in imports
        )
        if not visible:
            continue
        files = [p for p in after if _go_source(p) and str(PurePosixPath(p).parent) == directory]
        old = _package_declarations(before[p] or "" for p in files)
        new = _package_declarations(after[p] or "" for p in files)
        changed[directory] = [
            d
            for key, declaration in new.items()
            if (d := _changed(old.get(key), declaration)) is not None
        ]
        package = next(
            (m.group(1) for p in files if (m := _PACKAGE_CLAUSE.search(after[p] or ""))), ""
        )
        names[directory] = package
    listed = _referenced(changed, tokens)
    return [
        PackageInterface(directory, names[directory], tuple(listed[directory]))
        for directory in directories
        if listed.get(directory)
    ]


def _referenced(
    changed: dict[str, list[Declaration]], tokens: set[str]
) -> dict[str, list[Declaration]]:
    """Changed declarations the tests name, then those that listed declarations name, to a fixed point,
    in source order."""
    shown: dict[tuple[str, tuple[DeclarationKind, str, str]], Declaration] = {}
    wanted = set(tokens)
    grew = True
    while grew:
        grew = False
        for directory, declarations in changed.items():
            for declaration in declarations:
                marker = (directory, declaration.key)
                if marker in shown or not (
                    declaration.name in wanted or _field_named(declaration, tokens)
                ):
                    continue
                shown[marker] = _with_used_fields(declaration, tokens)
                wanted.update(m.group() for m in _IDENTIFIER.finditer(_render(shown[marker])))
                grew = True
    return {
        directory: [shown[(directory, d.key)] for d in declarations if (directory, d.key) in shown]
        for directory, declarations in changed.items()
    }


def _field_named(declaration: Declaration, tokens: set[str]) -> bool:
    """Whether the tests name a new field of an existing struct: they can reach it through a value whose type
    they never spell, such as an unchanged function's result."""
    return not declaration.new and any(
        name in tokens for f in declaration.fields for name in f.names
    )


def _with_used_fields(declaration: Declaration, tokens: set[str]) -> Declaration:
    """A changed struct with the changed fields the tests name, or all of them when the tests name none; a new
    struct keeps every field, since the change defines the whole type."""
    used = [f for f in declaration.fields if any(name in tokens for name in f.names)]
    if declaration.new or not used:
        return declaration
    return Declaration(
        declaration.kind, declaration.name, declaration.receiver, declaration.text, used
    )


def _render(declaration: Declaration) -> str:
    if declaration.kind == DeclarationKind.TYPE and declaration.fields:
        lines = (
            [f"type {declaration.text} {{"] + [f"\t{f.text}" for f in declaration.fields] + ["}"]
        )
        return "\n".join(lines)
    if declaration.kind in (DeclarationKind.TYPE, DeclarationKind.CONST, DeclarationKind.VAR):
        return f"{declaration.kind} {declaration.text}"
    return declaration.text


def interface_section(packages: list[PackageInterface]) -> str:
    """Instruction text giving the declarations the hidden tests compile against."""
    if not packages:
        return ""
    lines: list[str] = []
    for package in packages:
        if lines:
            lines.append("")
        lines.append(f"// package {package.name} ({package.directory})")
        lines.extend(dict.fromkeys(_render(declaration) for declaration in package.declarations))
    text = "\n".join(lines).splitlines()
    shown = text[:MAX_INTERFACE_LINES]
    more = len(text) - len(shown)
    return (
        f"{INTERFACE_HEADING}\n\n"
        "Code that exercises this change compiles against these declarations, so your change has to "
        "define them as shown, in these packages. New declarations are given in full; for an existing "
        "struct only its new or changed fields are listed:\n\n"
        "```go\n"
        + "\n".join(shown)
        + "\n```"
        + (f"\n\n{more} more lines of declarations are not listed." if more else "")
    )


# --- Evidence: the base commit's compile errors in the hidden test files ---

_COMPILE_ERROR = re.compile(r"^(?:\S*/)?(?P<file>[^\s/]+\.go):\d+(?::\d+)?: (?P<message>.+)$")
_QUALIFIED = r"(?:[A-Za-z_]\w*\.)*"
_MISSING_NAME_PATTERNS = (
    re.compile(rf"^undefined: {_QUALIFIED}(?P<name>[A-Za-z_]\w*)"),
    re.compile(r"\.(?P<name>[A-Za-z_]\w*) undefined \(type .* has no field or method "),
    re.compile(
        rf"^(?:too many|not enough) arguments in call to {_QUALIFIED}(?P<name>[A-Za-z_]\w*)"
    ),
    re.compile(r"^unknown field (?P<name>[A-Za-z_]\w*) in struct literal"),
    re.compile(rf"in argument to {_QUALIFIED}(?P<name>[A-Za-z_]\w*)$"),
    re.compile(
        rf"^assignment mismatch: .* {_QUALIFIED}(?P<name>[A-Za-z_]\w*)\(.*\) returns? \d+ values?$"
    ),
)
# Not an error of their own: go vet's and the compiler's summaries.
_COMPILE_NOISE = re.compile(r"^(?:too many errors|have \(|want \()")


@dataclass(frozen=True)
class BaseCompileErrors:
    """What the hidden tests' compile errors at the base commit name."""

    missing: frozenset[str] = frozenset()
    unreadable: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.missing or self.unreadable)


def _compiler_lines(log: str) -> Iterable[str]:
    """Lines of compiler output: ``go test -json`` ``build-output`` events, or plain text."""
    for raw in log.splitlines():
        try:
            event = json.loads(raw) if raw.startswith("{") else None
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            yield raw.strip()
        elif event.get("Action") == "build-output" and isinstance(event.get("Output"), str):
            yield event["Output"].strip()


def base_compile_errors(log: str, test_files: Iterable[str]) -> BaseCompileErrors:
    """The names the base run reports missing in ``test_files`` (repository paths), and the
    errors there that name nothing this module can read."""
    names = {PurePosixPath(path).name for path in test_files}
    missing: set[str] = set()
    unreadable: list[str] = []
    for line in _compiler_lines(log):
        located = _COMPILE_ERROR.match(line)
        if not located or located["file"] not in names or _COMPILE_NOISE.match(located["message"]):
            continue
        message = located["message"]
        found = next((m for p in _MISSING_NAME_PATTERNS if (m := p.search(message))), None)
        if found:
            missing.add(found["name"])
        elif message not in unreadable:
            unreadable.append(message)
    return BaseCompileErrors(frozenset(missing), tuple(unreadable))


# --- The report ---


@dataclass(frozen=True)
class InterfaceReport:
    status: InterfaceStatus
    section: str = ""
    unresolved: tuple[str, ...] = ()

    def metadata(self) -> dict[str, object]:
        return {"status": self.status, "unresolved": list(self.unresolved)}


def _listed_names(packages: list[PackageInterface]) -> set[str]:
    return {
        name
        for package in packages
        for declaration in package.declarations
        for name in (declaration.name, *(n for f in declaration.fields for n in f.names))
    }


def _copied_test_lines(section: str, test_patch: str) -> list[str]:
    shown = {" ".join(line.split()) for line in section.splitlines()}
    added = (
        " ".join(line[1:].split())
        for line in test_patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    return [line for line in added if len(line) >= _MIN_LEAK_LINE_CHARS and line in shown]


def describe_interface(
    *,
    before: Mapping[str, str | None],
    after: Mapping[str, str | None],
    tests: Mapping[str, str],
    modules: Mapping[str, str],
    base_log: str,
    test_patch: str,
) -> InterfaceReport:
    """The interface section for a Go pull request, or why there is none.

    ``before``/``after`` map each Go file the gold patch touches to its content at
    the base commit and with the gold patch (``None``: absent); ``tests`` maps each
    hidden Go test file to its content with the test patch; ``modules`` maps each
    Go module's directory to its module path; ``base_log`` is the base run's output.
    """
    errors = base_compile_errors(base_log, tests)
    if not errors:
        return InterfaceReport("not_needed")
    if errors.unreadable:
        return InterfaceReport("uncertain", unresolved=errors.unreadable)
    packages = required_interface(before, after, tests, modules)
    unresolved = tuple(sorted(errors.missing - _listed_names(packages)))
    if unresolved:
        return InterfaceReport("uncertain", unresolved=unresolved)
    section = interface_section(packages)
    if copied := _copied_test_lines(section, test_patch):
        return InterfaceReport(
            "uncertain", unresolved=tuple(f"copies a hidden test line: {line}" for line in copied)
        )
    return InterfaceReport("described", section=section)
