# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward python_api."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    iter_repository_files,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    _PYTHON_SOURCE_EXCLUDED_PARTS,
    PythonInstallContract,
    _rel,
    _safe_resolve,
    _skip_source,
)


@dataclass(frozen=True)
class PythonDefinition:
    module: str
    symbol: str
    source_file: str
    kind: str
    signature: str
    behavior: str
    error_strings: tuple[str, ...] = ()

    @property
    def definition_path(self) -> str:
        return f"{self.module}.{self.symbol}"


@dataclass(frozen=True)
class _ModuleRecord:
    module: str
    source_file: str
    tree: ast.Module | None
    is_package: bool


def python_definition_graph(
    repo_path: Path,
    test_files: Iterable[Path],
    install_contract: PythonInstallContract,
) -> tuple[dict[str, PythonDefinition], dict[str, str]]:
    """Definitions keyed by ``module.symbol`` plus the re-export map
    ``alias_path -> definition_path`` (``pkg.config.config.NAME`` ->
    ``pkg.config.constants.NAME``), so a dotted path that tests reference
    through a re-exporting module can be resolved to its definition."""
    test_files = [Path(path) for path in test_files]
    modules = _module_inventory(
        repo_path,
        list(test_files),
        install_contract,
        install_contract.package_roots,
    )
    definitions, reexports, _ = _definition_graph(modules, test_private_references(test_files))
    by_path = {definition.definition_path: definition for definition in definitions.values()}
    aliases: dict[str, str] = {}
    for (module, name), (target_module, target_name) in reexports.items():
        target = f"{target_module}.{target_name}"
        # Follow chained re-exports a few hops; stop at a real definition.
        for _ in range(6):
            if target in by_path:
                aliases[f"{module}.{name}"] = target
                break
            nxt = reexports.get(tuple(target.rsplit(".", 1)))
            if not nxt:
                break
            target = f"{nxt[0]}.{nxt[1]}"
    return by_path, aliases


def python_definitions(
    repo_path: Path,
    test_files: Iterable[Path],
    install_contract: PythonInstallContract,
) -> dict[str, PythonDefinition]:
    return python_definition_graph(repo_path, test_files, install_contract)[0]


def test_dotted_string_references(test_files: Iterable[Path]) -> frozenset[str]:
    """Dotted paths the tests spell out as strings (``monkeypatch.setattr(
    "pkg.mod.NAME", ...)``, ``mock.patch("pkg.mod.func")``). The module in
    such a path is often never imported by the test, so the attribute the
    test replaces or reads would otherwise not reach the contract."""
    paths: set[str] = set()
    for path in test_files:
        try:
            tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value.strip()
                if (
                    3 < len(value) < 200
                    and "." in value
                    and re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)+", value)
                ):
                    paths.add(value)
    return frozenset(paths)


_PYTHON_MODULE_SUFFIXES = {".py", ".pyi", ".pyx"}


def _module_inventory(
    repo_path: Path,
    test_files: list[Path],
    contract: PythonInstallContract,
    package_roots: tuple[str, ...],
) -> dict[str, _ModuleRecord]:
    test_set = {_safe_resolve(path) for path in test_files}
    project = repo_path / contract.project_root
    modules: dict[str, _ModuleRecord] = {}
    for path in iter_repository_files(
        project,
        excluded_parts=_PYTHON_SOURCE_EXCLUDED_PARTS,
    ):
        if (
            path.suffix not in _PYTHON_MODULE_SUFFIXES
            or _safe_resolve(path) in test_set
            or _skip_source(path, repo_path)
        ):
            continue
        aliases = _module_aliases_for_path(project, path, package_roots)
        if not aliases:
            continue
        tree = None
        if path.suffix in {".py", ".pyi"}:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError):
                tree = None
        record = _ModuleRecord(
            module=aliases[0],
            source_file=_rel(repo_path, path),
            tree=tree,
            is_package=path.name == "__init__.py",
        )
        for alias in aliases:
            modules.setdefault(alias, record)
    return modules


def _module_aliases_for_path(
    project: Path,
    path: Path,
    package_roots: tuple[str, ...],
) -> tuple[str, ...]:
    """Return canonical install name followed by exact repo-root aliases."""
    resolved = _safe_resolve(path)
    aliases: list[str] = []
    for root_name in package_roots:
        root = _safe_resolve(project / root_name)
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        module = _module_from_relative_path(rel)
        if module:
            aliases.append(module)
    try:
        project_relative = resolved.relative_to(_safe_resolve(project))
    except ValueError:
        project_relative = None
    if project_relative is not None:
        module = _module_from_relative_path(project_relative)
        if module:
            aliases.append(module)
    return tuple(dict.fromkeys(aliases))


def _module_from_relative_path(path: Path) -> str | None:
    if path.suffix not in _PYTHON_MODULE_SUFFIXES:
        return None
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or None


def _definition_graph(
    modules: dict[str, _ModuleRecord],
    referenced: frozenset[str] | None = None,
) -> tuple[
    dict[tuple[str, str], PythonDefinition],
    dict[tuple[str, str], tuple[str, str]],
    dict[str, tuple[str, ...]],
]:
    definitions: dict[tuple[str, str], PythonDefinition] = {}
    reexports: dict[tuple[str, str], tuple[str, str]] = {}
    star_reexports: dict[str, list[str]] = {}
    visited: set[str] = set()
    class_index = python_class_index(
        record.tree for record in modules.values() if record.tree is not None
    )
    for record in modules.values():
        module = record.module
        if module in visited:
            continue
        visited.add(module)
        if record.tree is None:
            continue
        for node in _module_scope_nodes(record.tree.body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions[(module, node.name)] = PythonDefinition(
                    module=module,
                    symbol=node.name,
                    source_file=record.source_file,
                    kind="function",
                    signature=function_signature(node),
                    behavior=_docfirst(node),
                    error_strings=tuple(_error_strings(node)),
                )
            elif isinstance(node, ast.ClassDef):
                signature = class_signature(node, class_index, referenced)
                definitions[(module, node.name)] = PythonDefinition(
                    module=module,
                    symbol=node.name,
                    source_file=record.source_file,
                    kind="exception" if _looks_like_exception(node) else "class",
                    signature=signature,
                    behavior=_docfirst(node),
                    error_strings=tuple(_error_strings(node)),
                )
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for name in _assigned_names(node):
                    annotation = ""
                    if isinstance(node, ast.AnnAssign):
                        try:
                            annotation = f": {ast.unparse(node.annotation)}"
                        except Exception:
                            annotation = ""
                    else:
                        # ``NAME: type`` (never the value) keeps the constant on
                        # the signature side of the leak scan and tells the
                        # agent what shape the tests read.
                        annotation = f": {_value_annotation(node.value)}"
                    definitions[(module, name)] = PythonDefinition(
                        module=module,
                        symbol=name,
                        source_file=record.source_file,
                        kind="constant",
                        signature=f"{name}{annotation}",
                        behavior="Module-level value required by the test import contract.",
                    )
            elif isinstance(node, ast.ImportFrom):
                target_module = _absolute_import_module(module, record.is_package, node)
                if not target_module:
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        star_reexports.setdefault(module, []).append(target_module)
                        continue
                    reexports[(module, alias.asname or alias.name)] = (
                        target_module,
                        alias.name,
                    )
    return (
        definitions,
        reexports,
        {module: tuple(dict.fromkeys(targets)) for module, targets in star_reexports.items()},
    )


def _absolute_import_module(
    current_module: str,
    is_package: bool,
    node: ast.ImportFrom,
) -> str | None:
    if node.level == 0:
        return node.module
    package = current_module if is_package else current_module.rpartition(".")[0]
    parts = package.split(".") if package else []
    ascend = node.level - 1
    if ascend > len(parts):
        return None
    base = parts[: len(parts) - ascend] if ascend else parts
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base) or None


def _module_scope_nodes(nodes: list[ast.stmt]) -> Iterable[ast.stmt]:
    for node in nodes:
        yield node
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        children = [child for child in ast.iter_child_nodes(node) if isinstance(child, ast.stmt)]
        yield from _module_scope_nodes(children)


_CONTRACT_DUNDERS = frozenset(
    {
        "__init__",
        "__new__",
        "__post_init__",
        "__call__",
        "__len__",
        "__iter__",
        "__next__",
        "__aiter__",
        "__anext__",
        "__getitem__",
        "__setitem__",
        "__delitem__",
        "__contains__",
        "__enter__",
        "__exit__",
        "__aenter__",
        "__aexit__",
        "__eq__",
        "__ne__",
        "__lt__",
        "__le__",
        "__gt__",
        "__ge__",
        "__hash__",
        "__add__",
        "__radd__",
        "__sub__",
        "__rsub__",
        "__mul__",
        "__rmul__",
        "__matmul__",
        "__rmatmul__",
        "__truediv__",
        "__floordiv__",
        "__mod__",
        "__pow__",
        "__neg__",
        "__abs__",
        "__bool__",
        "__repr__",
        "__str__",
        "__format__",
    }
)


def _is_contract_member(name: str) -> bool:
    """Public members plus the dunders that define the observable contract."""
    return name in _CONTRACT_DUNDERS or not name.startswith("_")


def _indent_block(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + line if line else line for line in text.splitlines())


_ENUM_BASE_SUFFIXES = ("Enum", "Flag")


_CONSTRUCTORS = ("__init__", "__new__")


_ATTRIBUTE_CONSTRUCTORS = ("__init__", "__post_init__")


_PRIVATE_PATH_SEGMENT = re.compile(r"(?:^|\.)(_[A-Za-z0-9]\w*)(?=\.|$)")


def python_class_index(trees) -> dict[str, ast.ClassDef]:
    """Module-scope classes across the repository keyed by simple name, so a
    class signature can resolve local base classes for inherited constructors
    and enum detection. On duplicate names the first definition wins."""
    index: dict[str, ast.ClassDef] = {}
    for tree in trees:
        body = tree.body if isinstance(tree, ast.Module) else []
        for node in _module_scope_nodes(body):
            if isinstance(node, ast.ClassDef):
                index.setdefault(node.name, node)
    return index


def _is_private_name(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__") and len(name) > 1


def test_private_references(test_files: Iterable[Path]) -> frozenset[str]:
    """Single-underscore names the hidden tests reach for directly.

    Private members are excluded from the contract by default; a test that
    imports ``_helper``, reads ``Cls._state`` or monkeypatches
    ``"pkg.mod._fn"`` makes that member part of the observable surface, so
    only those names are admitted. Names are collected without their owner:
    a private member is rendered when any test references its name."""
    names: set[str] = set()
    for path in test_files:
        try:
            tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if _is_private_name(alias.name):
                        names.add(alias.name)
                if node.module:
                    names.update(seg for seg in node.module.split(".") if _is_private_name(seg))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.update(seg for seg in alias.name.split(".") if _is_private_name(seg))
            elif isinstance(node, ast.Attribute):
                if _is_private_name(node.attr):
                    names.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):  # noqa: SIM102
                if "." in node.value and len(node.value) < 200:
                    for match in _PRIVATE_PATH_SEGMENT.finditer(node.value):
                        names.add(match.group(1))
    return frozenset(names)


def test_attribute_references(test_files: Iterable[Path]) -> frozenset[str]:
    """Every attribute/imported name the hidden tests use, public or private.

    Used to decide which definitions of a module imported as a namespace
    (``import pkg.mod as m; m.helper()``) need their own contract entry."""
    names: set[str] = set()
    for path in test_files:
        try:
            tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                names.update(alias.name for alias in node.names if alias.name != "*")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and ("." in node.value and len(node.value) < 200 and " " not in node.value)
            ):
                names.add(node.value.rsplit(".", 1)[-1])
    return frozenset(names)


def _member_allowed(name: str, referenced: frozenset[str] | None) -> bool:
    return _is_contract_member(name) or (
        bool(referenced) and _is_private_name(name) and name in referenced
    )


def _base_names(node: ast.ClassDef) -> list[str]:
    names: list[str] = []
    for base in node.bases:
        try:
            names.append(ast.unparse(base))
        except Exception:
            continue
    return names


def _is_enum_class(
    node: ast.ClassDef,
    class_index: dict[str, ast.ClassDef] | None,
    depth: int = 0,
) -> bool:
    if depth > 6:
        return False
    for base in _base_names(node):
        leaf = base.split(".")[-1]
        if leaf.endswith(_ENUM_BASE_SUFFIXES):
            return True
        parent = (class_index or {}).get(leaf)
        if (
            parent is not None
            and parent is not node
            and _is_enum_class(parent, class_index, depth + 1)
        ):
            return True
    return False


def _has_dataclass_decorator(node: ast.ClassDef) -> bool:
    """True only when a dataclass decorator synthesizes ``__init__``; with
    ``init=False`` (h11's events) the class keeps the inherited constructor."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        try:
            name = ast.unparse(target).split(".")[-1]
        except Exception:
            continue
        if name != "dataclass":
            continue
        if isinstance(decorator, ast.Call):
            for keyword in decorator.keywords:
                if (
                    keyword.arg == "init"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is False
                ):
                    return False
        return True
    return False


def _value_annotation(value: ast.AST | None) -> str:
    """Type-only rendering of an assignment: never the value."""
    if isinstance(value, ast.Constant):
        if value.value is None:
            # ``x = None`` is a placeholder default, not the attribute's type.
            return "Any"
        return type(value.value).__name__
    if isinstance(value, ast.JoinedStr):
        return "str"
    if isinstance(value, ast.Tuple):
        return "tuple"
    if isinstance(value, ast.List):
        return "list"
    if isinstance(value, ast.Dict):
        return "dict"
    if isinstance(value, ast.Set):
        return "set"
    return "Any"


def _own_constructors(
    node: ast.ClassDef,
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        child
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        and child.name in _CONSTRUCTORS
    ]


def _self_targets(target: ast.AST) -> list[ast.Attribute]:
    if isinstance(target, ast.Attribute):
        if isinstance(target.value, ast.Name) and target.value.id == "self":
            return [target]
        return []
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[ast.Attribute] = []
        for element in target.elts:
            out.extend(_self_targets(element))
        return out
    return []


def _instance_attribute_signatures(
    node: ast.ClassDef,
    referenced: frozenset[str] | None,
    *,
    skip: set[str],
) -> list[str]:
    """``name: type`` for every ``self.name = ...`` a constructor performs.

    Hidden tests read these attributes on instances; the class body never
    declares them, so without this pass the contract had no source for them
    (roughly one in six failing forward trajectories reached for such
    an attribute). Constructor bodies are scanned first, then every other
    method in source order: state that an update/refresh method sets
    (``self.window_open = ...`` in a ``_update_from_node``) is read by the
    tests just the same."""
    members: list[str] = []
    seen: set[str] = set(skip)
    methods = [
        child for child in node.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    ordered = [m for m in methods if m.name in _ATTRIBUTE_CONSTRUCTORS] + [
        m for m in methods if m.name not in _ATTRIBUTE_CONSTRUCTORS
    ]
    for child in ordered:
        for stmt in ast.walk(child):
            if isinstance(stmt, ast.AnnAssign):
                targets = _self_targets(stmt.target)
                annotation = ""
                try:
                    annotation = ast.unparse(stmt.annotation)
                except Exception:
                    annotation = "Any"
                for target in targets:
                    if target.attr in seen or not _member_allowed(target.attr, referenced):
                        continue
                    seen.add(target.attr)
                    members.append(f"{target.attr}: {annotation or 'Any'}")
            elif isinstance(stmt, ast.Assign):
                for raw in stmt.targets:
                    targets = _self_targets(raw)
                    if not targets:
                        continue
                    single = len(targets) == 1 and isinstance(raw, ast.Attribute)
                    for target in targets:
                        if target.attr in seen or not _member_allowed(target.attr, referenced):
                            continue
                        seen.add(target.attr)
                        annotation = _value_annotation(stmt.value) if single else "Any"
                        members.append(f"{target.attr}: {annotation}")
    return members


def _inherited_members(
    node: ast.ClassDef,
    class_index: dict[str, ast.ClassDef] | None,
    referenced: frozenset[str] | None = None,
    *,
    rendered: set[str],
) -> list[str]:
    """Members a class inherits from *local* base classes and does not override.

    Hidden tests use the subclass: ``device.window_open`` set by a
    ``FritzhomeDeviceThermostat`` mixin, ``Response(**kw)`` constructed
    through ``_ResponseBase.__init__``. The mixins/bases are often private or
    not imported by any test, so their members would otherwise never reach
    the document. Bases are visited breadth-first (left to right, then their
    bases); a name rendered earlier wins. Enum and init-synthesizing
    dataclass subclasses do not inherit constructors."""
    if not class_index:
        return []
    skip_constructors = _is_enum_class(node, class_index) or _has_dataclass_decorator(node)
    members: list[str] = []
    seen_classes: set[str] = {node.name}
    queue = [class_index.get(base.split(".")[-1]) for base in _base_names(node)]
    depth = 0
    while queue and depth < 6:
        next_queue: list[ast.ClassDef | None] = []
        for parent in queue:
            if parent is None or parent.name in seen_classes:
                continue
            seen_classes.add(parent.name)
            enum_parent = _is_enum_class(parent, class_index)
            for child in parent.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if child.name in rendered or not _member_allowed(child.name, referenced):
                        continue
                    if skip_constructors and child.name in _CONSTRUCTORS:
                        continue
                    members.append(function_signature(child))
                    rendered.add(child.name)
                elif isinstance(child, ast.AnnAssign):
                    for name in _assigned_names(child):
                        if name in rendered or not _member_allowed(name, referenced):
                            continue
                        try:
                            annotation = ast.unparse(child.annotation)
                        except Exception:
                            continue
                        members.append(f"{name}: {annotation}")
                        rendered.add(name)
                elif isinstance(child, ast.Assign):
                    for name in _assigned_names(child):
                        if name in rendered or not _member_allowed(name, referenced):
                            continue
                        annotation = parent.name if enum_parent else _value_annotation(child.value)
                        members.append(f"{name}: {annotation}")
                        rendered.add(name)
            for member in _instance_attribute_signatures(parent, referenced, skip=set(rendered)):
                members.append(member)
                rendered.add(member.split(":")[0].strip())
            next_queue.extend(class_index.get(base.split(".")[-1]) for base in _base_names(parent))
        queue = next_queue
        depth += 1
    return members


def class_signature(
    node: ast.ClassDef,
    class_index: dict[str, ast.ClassDef] | None = None,
    referenced: frozenset[str] | None = None,
) -> str:
    """`class Name(Bases)` plus the member signatures a hidden test can touch.

    Single source of truth for every class signature that reaches the
    instruction document (definition graph, test import contract, and the
    AST profiler in tests.py)."""
    bases = _base_names(node)
    header = f"class {node.name}" + (f"({', '.join(bases)})" if bases else "")
    members = _class_member_signatures(node, class_index=class_index, referenced=referenced)
    if members:
        header += ":\n" + "\n".join(_indent_block(member) for member in members)
    return header


def _class_member_signatures(
    node: ast.ClassDef,
    *,
    class_index: dict[str, ast.ClassDef] | None = None,
    referenced: frozenset[str] | None = None,
) -> list[str]:
    """Signatures of the members a hidden test can legitimately touch.

    Only shapes that :func:`programgen.modes.forward.quality._is_signature_line`
    accepts are emitted -- ``def`` / ``class`` / ``name: type`` -- so the
    appendix never trips the leaked-logic check. Un-annotated class assignments
    (enum members, class constants) are rendered as ``name: type`` with the
    enum class or the literal's type as the annotation and never the value,
    which keeps them on the signature side of the leak scan. Private members
    are admitted only when ``referenced`` (names the tests touch) lists them."""
    members: list[str] = []
    rendered_names: set[str] = set()
    enum_class = _is_enum_class(node, class_index)
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _member_allowed(child.name, referenced):
                continue
            members.append(function_signature(child))
            rendered_names.add(child.name)
        elif isinstance(child, ast.ClassDef):
            # Nested classes (option containers, enums) are addressed by tests as
            # ``Outer.Inner``; dropping them left that surface undocumented.
            if not _member_allowed(child.name, referenced):
                continue
            members.append(class_signature(child, class_index, referenced))
            rendered_names.add(child.name)
        elif isinstance(child, ast.AnnAssign):
            for name in _assigned_names(child):
                if not _member_allowed(name, referenced):
                    continue
                try:
                    annotation = ast.unparse(child.annotation)
                except Exception:
                    continue
                members.append(f"{name}: {annotation}")
                rendered_names.add(name)
        elif isinstance(child, ast.Assign):
            for name in _assigned_names(child):
                if not _member_allowed(name, referenced):
                    continue
                annotation = node.name if enum_class else _value_annotation(child.value)
                members.append(f"{name}: {annotation}")
                rendered_names.add(name)
    for member in _instance_attribute_signatures(node, referenced, skip=set(rendered_names)):
        members.append(member)
        rendered_names.add(member.split(":")[0].strip())
    members.extend(_inherited_members(node, class_index, referenced, rendered=rendered_names))
    return members


_SIGNATURE_DECORATORS = frozenset(
    {
        "property",
        "classmethod",
        "staticmethod",
        "abstractmethod",
        "cached_property",
        "contextmanager",
        "asynccontextmanager",
        "overload",
        "setter",
        "getter",
        "deleter",
    }
)


def _signature_decorators(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Decorators that change how a callable is used (`@property` makes
    ``obj.x`` an attribute read, `@classmethod` a ``Cls.x()`` call). Rendered
    as ``@leaf``; anything else (logging, caching, validation) stays out."""
    rendered: list[str] = []
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        try:
            text = ast.unparse(target)
        except Exception:
            continue
        leaf = text.split(".")[-1]
        if leaf not in _SIGNATURE_DECORATORS:
            continue
        if leaf in {"setter", "getter", "deleter"} and "." in text:
            rendered.append("@" + ".".join(text.split(".")[-2:]))
        else:
            rendered.append("@" + leaf)
    return rendered


def function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """``[@decorator\n]def name(args) -> ret`` for one callable."""
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    lines = [*_signature_decorators(node), prefix + _function_signature(node)]
    return "\n".join(lines)


def _function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:
        args = ", ".join(argument.arg for argument in node.args.args)
    returns = ""
    if node.returns is not None:
        try:
            returns = f" -> {ast.unparse(node.returns)}"
        except Exception:
            returns = ""
    return f"{node.name}({args}){returns}"


def _docfirst(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> str:
    doc = ast.get_docstring(node) or ""
    return doc.strip().split("\n")[0].strip()


def _error_strings(node: ast.AST) -> list[str]:
    values: list[str] = []
    for child in ast.walk(node):
        value = None
        if isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call):
            for argument in child.exc.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    value = argument.value.strip()
                    break
        elif (
            isinstance(child, ast.Assert)
            and isinstance(child.msg, ast.Constant)
            and isinstance(child.msg.value, str)
        ):
            value = child.msg.value.strip()
        if value and value not in values:
            values.append(value)
    return values[:8]


def _looks_like_exception(node: ast.ClassDef) -> bool:
    for base in node.bases:
        try:
            name = ast.unparse(base)
        except Exception:
            continue
        if name.endswith("Error") or name.endswith("Exception"):
            return True
    return node.name.endswith("Error") or node.name.endswith("Exception")


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


IMPORT_CONTRACT_SCHEMA = "programgen.python-test-import-contract.v1"


@dataclass(frozen=True)
class PythonImportContractEntry:
    test_file: str
    source_file: str | None
    import_root: str
    definition_path: str | None
    required_import_path: str
    import_statement: str
    symbol: str | None
    kind: str
    classification: str

    def to_dict(self) -> dict:
        return asdict(self)


def build_python_test_import_contract(
    repo_path: Path,
    test_files: Iterable[Path],
    install_contract: PythonInstallContract,
) -> list[dict]:
    files = [Path(path) for path in test_files]
    project = _safe_resolve(repo_path / install_contract.project_root)
    extra_roots: list[str] = []
    for root in _test_declared_import_roots(repo_path, files):
        try:
            _safe_resolve(root).relative_to(project)
        except ValueError:
            continue
        extra_roots.append(_rel(project, root))
    module_roots = tuple(dict.fromkeys((*install_contract.package_roots, *extra_roots)))
    payload_modules = _payload_module_inventory(
        repo_path,
        files,
        install_contract,
        module_roots,
    )
    modules = _module_inventory(repo_path, files, install_contract, module_roots)
    definitions, reexports, star_reexports = _definition_graph(
        modules, test_private_references(files)
    )
    owned_packages = {alias for alias, record in modules.items() if record.is_package}
    entries: dict[tuple, PythonImportContractEntry] = {}
    resolved_cache: dict[tuple[str, str], PythonDefinition | None] = {}

    def resolve(
        module: str,
        symbol: str,
        seen: set[tuple[str, str]] | None = None,
    ) -> PythonDefinition | None:
        module_record = modules.get(module)
        definition_module = module_record.module if module_record else module
        key = (definition_module, symbol)
        if key in resolved_cache:
            return resolved_cache[key]
        definition = definitions.get(key)
        if definition is not None:
            resolved_cache[key] = definition
            return definition
        visited = set(seen or ())
        if key in visited:
            return None
        visited.add(key)
        target = reexports.get(key)
        if target is not None:
            result = resolve(target[0], target[1], visited)
            resolved_cache[key] = result
            return result
        result = next(
            (
                resolved
                for target_module in star_reexports.get(definition_module, ())
                if (
                    resolved := resolve(
                        target_module,
                        symbol,
                        visited,
                    )
                )
                is not None
            ),
            None,
        )
        resolved_cache[key] = result
        return result

    def add(
        *,
        test_file: str,
        module: str,
        symbol: str | None,
        required_path: str,
        statement: str,
    ) -> None:
        root = module.split(".")[0]
        definition = resolve(module, symbol) if symbol else None
        module_record = modules.get(module)
        definition_module = module_record.module if module_record else module
        payload_source = payload_modules.get(module)
        if payload_source is not None:
            classification = "test-support"
            source_file = payload_source
            definition_path = f"{module}.{symbol}" if symbol and symbol != "*" else module
            kind = "test-support"
        elif definition is not None:
            classification = "local-resolved"
            source_file = definition.source_file
            definition_path = definition.definition_path
            kind = definition.kind
        elif symbol is None and module_record is not None:
            classification = "local-module"
            source_file = module_record.source_file
            definition_path = definition_module
            kind = "module"
        elif (
            symbol is not None
            and module_record is not None
            and (definition_module, symbol) in reexports
        ):
            classification = "local-resolved"
            source_file = module_record.source_file
            definition_path = f"{definition_module}.{symbol}"
            kind = "reexport"
        elif symbol is not None and module_record is not None:
            classification = "local-dynamic"
            source_file = module_record.source_file
            definition_path = f"{definition_module}.{symbol}"
            kind = "dynamic-export"
        elif any(module.startswith(f"{package}.") for package in owned_packages):
            classification = "local-unresolved"
            source_file = None
            definition_path = None
            kind = "unresolved"
        else:
            classification = "external"
            source_file = None
            definition_path = None
            kind = "external"
        entry = PythonImportContractEntry(
            test_file=test_file,
            source_file=source_file,
            import_root=root,
            definition_path=definition_path,
            required_import_path=required_path,
            import_statement=statement,
            symbol=symbol,
            kind=kind,
            classification=classification,
        )
        key = (
            entry.test_file,
            entry.definition_path,
            entry.required_import_path,
            entry.import_statement,
            entry.classification,
        )
        entries[key] = entry

    for path in files:
        rel_test = _rel(repo_path, path)
        test_module = next(
            (module for module, source_file in payload_modules.items() if source_file == rel_test),
            None,
        )
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(text)
        except (OSError, SyntaxError):
            continue
        aliases: dict[str, tuple[str, str]] = {}
        parents = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                statement = _statement(text, node)
                for alias in node.names:
                    module = alias.name
                    binding = alias.asname or module.split(".")[0]
                    bound_module = module if alias.asname else module.split(".")[0]
                    aliases[binding] = (bound_module, statement)
                    add(
                        test_file=rel_test,
                        module=module,
                        symbol=None,
                        required_path=module,
                        statement=statement,
                    )
            elif isinstance(node, ast.ImportFrom):
                import_module = (
                    _absolute_import_module(
                        test_module,
                        path.name == "__init__.py",
                        node,
                    )
                    if test_module
                    else node.module
                )
                if not import_module:
                    continue
                statement = _statement(text, node)
                for alias in node.names:
                    if alias.name == "*":
                        add(
                            test_file=rel_test,
                            module=import_module,
                            symbol=None,
                            required_path=f"{import_module}.*",
                            statement=statement,
                        )
                        continue
                    submodule = f"{import_module}.{alias.name}"
                    if (submodule in modules or submodule in payload_modules) and (
                        import_module,
                        alias.name,
                    ) not in definitions:
                        aliases[alias.asname or alias.name] = (submodule, statement)
                        add(
                            test_file=rel_test,
                            module=submodule,
                            symbol=None,
                            required_path=submodule,
                            statement=statement,
                        )
                    else:
                        add(
                            test_file=rel_test,
                            module=import_module,
                            symbol=alias.name,
                            required_path=f"{import_module}.{alias.name}",
                            statement=statement,
                        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if isinstance(parents.get(node), ast.Attribute):
                continue
            parts = _attribute_parts(node)
            if not parts or parts[0] not in aliases:
                continue
            base_module, statement = aliases[parts[0]]
            absolute = base_module.split(".") + parts[1:]
            for cut in range(len(absolute), 1, -1):
                module = ".".join(absolute[: cut - 1])
                symbol = absolute[cut - 1]
                if resolve(module, symbol) is not None:
                    add(
                        test_file=rel_test,
                        module=module,
                        symbol=symbol,
                        required_path=".".join(absolute[:cut]),
                        statement=statement,
                    )
                    break
            else:
                # The mandatory local module import was already recorded.
                # An unresolved attribute can instead be an imported dependency
                # or module attribute (time.time, smtplib.SMTP, __file__).
                continue
    return [
        entry.to_dict()
        for entry in sorted(
            entries.values(),
            key=lambda item: (
                item.test_file,
                item.required_import_path,
                item.import_statement,
                item.classification,
            ),
        )
    ]


def python_import_contract_digest(entries: Iterable[dict]) -> str:
    payload = json.dumps(list(entries), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dotted_ast_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_ast_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _static_test_path(
    node: ast.AST,
    *,
    test_file: Path,
    names: dict[str, Path],
    repo_path: Path,
) -> Path | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value)
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return test_file
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _static_test_path(node.left, test_file=test_file, names=names, repo_path=repo_path)
        right = _static_test_path(node.right, test_file=test_file, names=names, repo_path=repo_path)
        return left / str(right) if left is not None and right is not None else None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        value = _static_test_path(node.value, test_file=test_file, names=names, repo_path=repo_path)
        return value.parent if value is not None else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
    ):
        value = _static_test_path(
            node.value.value,
            test_file=test_file,
            names=names,
            repo_path=repo_path,
        )
        if value is None:
            return None
        try:
            return value.parents[node.slice.value]
        except IndexError:
            return None
    if not isinstance(node, ast.Call):
        return None
    call_name = _dotted_ast_name(node.func)
    if call_name in {"Path", "pathlib.Path", "str", "os.fspath"} and node.args:
        return _static_test_path(
            node.args[0], test_file=test_file, names=names, repo_path=repo_path
        )
    if isinstance(node.func, ast.Attribute) and node.func.attr == "resolve":
        value = _static_test_path(
            node.func.value,
            test_file=test_file,
            names=names,
            repo_path=repo_path,
        )
        return _safe_resolve(value) if value is not None else None
    if call_name == "os.path.dirname" and node.args:
        value = _static_test_path(
            node.args[0], test_file=test_file, names=names, repo_path=repo_path
        )
        return value.parent if value is not None else None
    if call_name == "os.path.join" and node.args:
        values = [
            _static_test_path(arg, test_file=test_file, names=names, repo_path=repo_path)
            for arg in node.args
        ]
        resolved_values = [value for value in values if value is not None]
        if len(resolved_values) != len(values):
            return None
        result = resolved_values[0]
        for value in resolved_values[1:]:
            result = result / str(value)
        return result
    if call_name == "os.path.abspath" and node.args:
        value = _static_test_path(
            node.args[0], test_file=test_file, names=names, repo_path=repo_path
        )
        if value is None:
            return None
        return _safe_resolve(value if value.is_absolute() else repo_path / value)
    return None


def _test_declared_import_roots(repo_path: Path, test_files: list[Path]) -> tuple[Path, ...]:
    repo_root = _safe_resolve(repo_path)
    roots: set[Path] = set()
    for test_file in test_files:
        try:
            tree = ast.parse(test_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        sys_aliases = {"sys"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                sys_aliases.update(
                    alias.asname or alias.name for alias in node.names if alias.name == "sys"
                )
        names: dict[str, Path] = {"__file__": _safe_resolve(test_file)}
        assignments = sorted(
            (node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))),
            key=lambda node: getattr(node, "lineno", 0),
        )
        for _ in range(2):
            for node in assignments:
                value_node = node.value
                if value_node is None:
                    continue
                value = _static_test_path(
                    value_node,
                    test_file=test_file,
                    names=names,
                    repo_path=repo_root,
                )
                if value is None:
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        names[target.id] = value
        process_names = {
            f"{alias}.path.{method}" for alias in sys_aliases for method in ("insert", "append")
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            call_name = _dotted_ast_name(node.func)
            if call_name not in process_names:
                continue
            value_node = (
                node.args[1]
                if call_name.endswith(".insert") and len(node.args) >= 2
                else node.args[0]
                if call_name.endswith(".append") and node.args
                else None
            )
            if value_node is None:
                continue
            value = _static_test_path(
                value_node,
                test_file=test_file,
                names=names,
                repo_path=repo_root,
            )
            if value is None:
                continue
            candidate = _safe_resolve(value if value.is_absolute() else repo_root / value)
            try:
                candidate.relative_to(repo_root)
            except ValueError:
                continue
            if candidate.is_dir():
                roots.add(candidate)
    return tuple(sorted(roots))


def python_test_import_roots(repo_path: Path, test_files: Iterable[Path]) -> tuple[Path, ...]:
    """Repository-local paths explicitly added by the repository's test code.

    Use the same static evidence for execution and import-contract analysis;
    never execute a test runner just to discover its environment.
    """
    return _test_declared_import_roots(repo_path, list(test_files))


def _payload_module_inventory(
    repo_path: Path,
    test_files: list[Path],
    contract: PythonInstallContract,
    package_roots: tuple[str, ...],
) -> dict[str, str]:
    project = repo_path / contract.project_root
    payload: dict[str, str] = {}
    for path in test_files:
        for module in _module_aliases_for_path(project, path, package_roots):
            payload[module] = _rel(repo_path, path)
    return payload


def _statement(text: str, node: ast.AST) -> str:
    segment = ast.get_source_segment(text, node)
    if segment:
        return " ".join(segment.split())
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _attribute_parts(node: ast.Attribute) -> list[str]:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return []
    parts.append(current.id)
    return list(reversed(parts))
