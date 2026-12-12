# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward profiles."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    RetryableAgentInterruption,
    raise_for_retryable_agent_response,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    run_agent_session as run_claude_code_session,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    ComponentProfile,
    CreateConfig,
    ProjectProfile,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    iter_repository_files,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_api import (
    build_python_test_import_contract,
    class_signature,
    function_signature,
    python_class_index,
    python_definition_graph,
    python_import_contract_digest,
    test_attribute_references,
    test_dotted_string_references,
    test_private_references,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    infer_python_install_contract,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
    _SOURCE_SUFFIXES,
    _TEST_DIR_PARTS,
    LanguageAdapter,
    RepoProfile,
    _skip,
    get_adapter,
    scan_test_symbols,
)


def profile_repository(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    profile: ProjectProfile,
    adapter: LanguageAdapter | None = None,
    coverage_traces: dict | None = None,
) -> RepoProfile:
    """Profile the source units the tests exercise, classifying each as
    direct / core-indirect (non-core is simply absent). Python uses deterministic
    AST/import/trace evidence; other languages may enrich heuristics with an agent.

    When `coverage_traces` (a {relative_path: {executed line numbers}} map from the
    measured test run) is provided for a Python repo, profiling is RUNTIME-TRACE
    driven: only functions/classes whose body lines were actually
    executed by the tests are documented; a symbol referenced in the test files is
    `direct`, an exercised-but-not-referenced one is `core-indirect`, and anything
    unexercised is dropped as non-core. Without traces it falls back to the static
    AST heuristic (all public API of test-imported modules)."""
    state.start("forward_profile")
    adapter = adapter or get_adapter(profile, repo_path)
    test_files = adapter.find_test_files(repo_path)
    test_symbols = scan_test_symbols(repo_path, test_files)
    install_contract = None
    test_import_contract: list[dict] = []
    if profile.language == "python":
        install_contract = infer_python_install_contract(repo_path, test_files)
        test_import_contract = build_python_test_import_contract(
            repo_path,
            test_files,
            install_contract,
        )

    # The deterministic heuristic is the language-agnostic base. Python keeps its
    # AST/import/trace facts authoritative; other languages may use agent enrichment.
    base = _heuristic_profile(repo_path, profile, test_files, test_symbols, coverage_traces)
    trace_driven = bool(coverage_traces) and profile.language == "python"
    if profile.language == "python":
        extraction = "python-ast-trace" if trace_driven else "python-ast"
    else:
        extraction = "heuristic"
    components = base
    # Python profiles already have exact AST, test-import, and runtime-trace data.
    # Re-running an agent here duplicates that extraction and can overwrite facts.
    if (
        profile.language != "python"
        and config.agent.run_agent
        and run_claude_code_session is not None
    ):
        agent_components = _agent_profile(config, state, repo_path, profile, test_files)
        if agent_components:
            components = _merge_components(base, agent_components)
            extraction = f"{extraction}+agent"

    if profile.language == "python" and install_contract is not None:
        _attach_python_public_imports(
            components,
            repo_path,
            test_files,
            install_contract=install_contract,
            test_import_contract=test_import_contract,
        )

    repo_profile = RepoProfile(
        language=adapter.language,
        components=components,
        test_files=[adapter._rel(repo_path, p) for p in test_files],
        test_symbols=test_symbols,
        extraction=extraction,
        python_install_contract=(
            install_contract.to_dict() if install_contract is not None else {}
        ),
        test_import_contract=test_import_contract,
    )
    state.write_json(
        "forward/repo_profile.json",
        {
            "language": repo_profile.language,
            "extraction": extraction,
            "profiling_method": "runtime-trace" if trace_driven else "static-ast",
            "test_symbols": test_symbols,
            "direct": [c.import_path for c in repo_profile.direct],
            "core_indirect": [c.import_path for c in repo_profile.core_indirect],
            "public_import_paths": {
                c.import_path: list((c.metadata or {}).get("public_import_paths") or [])
                for c in repo_profile.components
                if (c.metadata or {}).get("public_import_paths")
            },
            "python_install_contract": repo_profile.python_install_contract,
            "test_import_contract": repo_profile.test_import_contract,
            "test_import_contract_digest": (
                python_import_contract_digest(repo_profile.test_import_contract)
                if repo_profile.test_import_contract
                else None
            ),
        },
    )
    state.finish(
        "forward_profile",
        {
            "direct": len(repo_profile.direct),
            "core_indirect": len(repo_profile.core_indirect),
            "components": len(components),
            "extraction": extraction,
            "profiling_method": "runtime-trace" if trace_driven else "static-ast",
        },
    )
    return repo_profile


def _merge_components(
    base: list[ComponentProfile], enriched: list[ComponentProfile]
) -> list[ComponentProfile]:
    """Merge components by canonical module-plus-symbol identity."""
    by_identity = {_canonical_component_identity(component): component for component in base}
    out = list(base)
    for comp in enriched:
        identity = _canonical_component_identity(comp)
        target = by_identity.get(identity)
        if target is None:
            out.append(comp)
            by_identity[identity] = comp
            continue
        if comp.public_api and comp.public_api[0]:
            target.public_api = comp.public_api
        if comp.io_behavior:
            target.io_behavior = comp.io_behavior
        if getattr(comp, "metadata", None):
            target.metadata = {**(target.metadata or {}), **comp.metadata}
        if target.classification != "direct" and comp.classification == "direct":
            target.classification = "direct"
    return out


def _agent_profile(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    profile: ProjectProfile,
    test_files: list[Path],
) -> list[ComponentProfile]:
    manifest_path = state.root / "forward" / "repo_profile_agent.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if config.resume and manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            data = None
        recovered = _components_from_agent(data)
        if recovered:
            return recovered

    rels = [str(p.relative_to(repo_path)) for p in test_files][:40]
    prompt = _profile_prompt(profile.language, rels, manifest_path)
    try:
        result = run_claude_code_session(
            prompt=prompt,
            cwd=repo_path,
            log_path=state.logs_dir / "forward_profile_agent.jsonl",
            config=config.agent,
            manifest_path=manifest_path,
        )
        raise_for_retryable_agent_response(result)
        data = None
        if result.success and manifest_path.exists():
            try:
                data = json.loads(manifest_path.read_text())
            except json.JSONDecodeError:
                data = None
        if data is None and getattr(result, "output", None):
            data = _extract_json_list(result.output)
        return _components_from_agent(data)
    except RetryableAgentInterruption:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        state.log("forward_profile_agent_error.log", str(exc))
        return []


def _profile_prompt(language: str, test_files: list[str], manifest_path: Path) -> str:
    listed = "\n".join(f"- {t}" for t in test_files)
    return (
        f"You are analyzing a {language} repository to build a document-to-repository "
        "task. Identify the source components (classes, functions, structs, enums, "
        "traits, interfaces, public constants) that the repository's TEST FILES "
        "exercise, so another engineer could re-implement the repo from scratch and "
        "pass those tests.\n\n"
        f"Test files to start from:\n{listed}\n\n"
        "Use Read/Grep/Glob to: (1) read the test files and find every symbol they "
        "import, construct, or call (these are DIRECT components); (2) follow those "
        "into the source to find supporting components that materially affect the "
        "tested behavior (CORE-INDIRECT). Ignore purely internal helpers that tests "
        "do not depend on.\n\n"
        "For each component, capture its EXACT public signature from the source: "
        "full parameter list with types and defaults, return type, and (if present) "
        "errors/exceptions raised, plus a one-sentence behavior summary.\n\n"
        f"Write a JSON ARRAY to {manifest_path}. Each element:\n"
        '{"import_path": "<module/path::Symbol or module.Symbol>", "name": "<symbol>", '
        '"source_file": "<repository-relative production source file containing the definition>", '
        '"kind": "function|class|struct|enum|trait|interface|const", '
        '"signature": "<exact source signature>", "params": "<params or \'\'>", '
        '"returns": "<return type or \'\'>", "raises": "<errors or \'\'>", '
        '"behavior": "<one sentence>", "classification": "direct|core-indirect"}\n\n'
        "The source_file must name an existing production source file, not a test or generated artifact. "
        "It gives the documentation reviewer permission to inspect the actual implementation. "
        "Do NOT include test functions, build files, or internal helpers tests don't "
        "touch. Output only the JSON array (you may also print it)."
    )


def _components_from_agent(data) -> list[ComponentProfile]:
    if not isinstance(data, list):
        return []
    out: list[ComponentProfile] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        import_path = str(item.get("import_path") or item.get("name") or "").strip()
        name = str(item.get("name") or import_path).strip()
        if not import_path:
            continue
        normalized = import_path.replace("::", ".").strip(".")
        if name and normalized.rsplit(".", 1)[-1] != name:
            import_path = f"{import_path.rstrip('.:')}.{name}"
            normalized = import_path.replace("::", ".").strip(".")
        definition_module = normalized.rpartition(".")[0]
        classification = str(item.get("classification") or "direct").strip().lower()
        if classification not in {"direct", "core-indirect"}:
            classification = "direct"
        sig = str(item.get("signature") or "").strip()
        api: list[str] = []
        if sig:
            api.append(sig)
        comp = ComponentProfile(
            name=name,
            import_path=import_path,
            classification=classification,
            public_api=api,
            io_behavior=str(item.get("behavior") or "").strip(),
            metadata={
                "kind": str(item.get("kind") or "").strip(),
                "module": definition_module,
                "definition_module": definition_module,
                "definition_path": normalized,
                "source_file": str(item.get("source_file") or "").strip(),
                "params": str(item.get("params") or "").strip(),
                "returns": str(item.get("returns") or "").strip(),
                "raises": str(item.get("raises") or "").strip(),
            },
        )
        out.append(comp)
    return out


def _extract_json_list(text: str):
    for m in re.finditer(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL):
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
    if "[" in text and "]" in text:
        try:
            return json.loads(text[text.find("[") : text.rfind("]") + 1])
        except json.JSONDecodeError:
            return None
    return None


def _heuristic_profile(
    repo_path: Path,
    profile: ProjectProfile,
    test_files: list[Path],
    test_symbols: list[str],
    coverage_traces: dict | None = None,
) -> list[ComponentProfile]:
    if profile.language == "python":
        return _python_ast_profile(repo_path, test_files, coverage_traces, set(test_symbols))
    return _generic_symbol_profile(repo_path, profile, test_files, set(test_symbols))


def _generic_symbol_profile(
    repo_path: Path, profile: ProjectProfile, test_files: list[Path], symbols: set[str]
) -> list[ComponentProfile]:
    """Grep source files for definitions of the test-touched symbols and capture the
    signature line. Best-effort and language-agnostic (no per-language parser).
    Source files that also carry inline tests (rust #[cfg(test)], go) are still
    scanned for their definitions."""
    # Only skip files that live in dedicated test directories; inline-test source
    # files must still be scanned for the definitions they export.
    dedicated_tests = {
        str(p.relative_to(repo_path))
        for p in test_files
        if any(part.lower() in _TEST_DIR_PARTS for part in p.parts[:-1])
    }
    def_re = re.compile(
        r"^\s*(?:pub\s+(?:\([^)]*\)\s*)?)?(?:export\s+)?(?:default\s+)?"
        r"(?:async\s+)?(?:public\s+|private\s+|protected\s+|static\s+|final\s+)*"
        r"(fn|func|def|function|class|struct|enum|trait|interface|type)\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)"
    )
    components: list[ComponentProfile] = []
    seen: set[tuple[str, str]] = set()
    for path in iter_repository_files(repo_path):
        if _skip(path) or path.suffix not in _SOURCE_SUFFIXES:
            continue
        rel = str(path.relative_to(repo_path))
        if rel in dedicated_tests:
            continue
        module = rel.rsplit(".", 1)[0].replace("/", "::")
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        in_test_block = 0  # brace depth inside #[cfg(test)] mod
        for i, line in enumerate(lines):
            stripped = line.strip()
            # Skip definitions that live inside an inline test module.
            if "#[cfg(test)]" in stripped:
                in_test_block = 1
                continue
            if in_test_block:
                in_test_block += line.count("{") - line.count("}")
                if in_test_block <= 0:
                    in_test_block = 0
                continue
            m = def_re.match(line)
            if not m:
                continue
            kind, name = m.group(1), m.group(2)
            if name not in symbols:
                continue
            key = (module, name)
            if key in seen:
                continue
            seen.add(key)
            sig = stripped.rstrip("{").rstrip().rstrip(":").rstrip("(").strip()
            # extend to capture a full multi-line signature up to '{' or ';'
            sig = _full_signature(lines, i)
            doc = _preceding_doc(lines, i)
            error_strings = _extract_error_strings(lines, i)
            metadata = {"kind": kind, "module": module}
            if error_strings:
                metadata["error_strings"] = error_strings
            components.append(
                ComponentProfile(
                    name=name,
                    import_path=f"{module}::{name}",
                    classification="direct",
                    public_api=[sig],
                    io_behavior=doc,
                    metadata=metadata,
                )
            )
    return components


_ERR_STR_RE = re.compile(
    r"""(?:panic!|bail!|anyhow!|unreachable!|todo!|expect|format!|
         raise\s+[A-Za-z_][\w.]*|throw\s+new\s+[A-Za-z_][\w.]*|
         errors\.New|fmt\.Errorf|Errorf|throw)\s*\(?\s*
        (["'`])((?:\\.|(?!\1).)*?)\1""",
    re.VERBOSE,
)


def _extract_error_strings(lines: list[str], def_idx: int, max_lines: int = 400) -> list[str]:
    """Collect literal error/exception message strings from a definition's body,
    so the generated doc can specify the exact messages the tests may assert."""
    body = "\n".join(lines[def_idx : def_idx + max_lines])
    out: list[str] = []
    seen: set[str] = set()
    for m in _ERR_STR_RE.finditer(body):
        s = m.group(2).strip()
        # skip trivial / format-only fragments
        if (
            len(s) < 4
            or s in seen
            or s.startswith(("{", "%"))
            or (s.count("{}") == len(s) // 2 and "{}" in s and len(s) <= 4)
        ):
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= 8:
            break
    return out


def _full_signature(lines: list[str], idx: int, max_lines: int = 6) -> str:
    """Join lines from a definition start until the first '{' or ';' (the body or
    end of declaration), so multi-line signatures are captured."""
    buf: list[str] = []
    for j in range(idx, min(idx + max_lines, len(lines))):
        seg = lines[j]
        cut = len(seg)
        for ch in ("{", ";"):
            k = seg.find(ch)
            if k != -1:
                cut = min(cut, k)
        buf.append(seg[:cut].rstrip())
        if "{" in seg or ";" in seg:
            break
    return " ".join(s.strip() for s in buf).strip()


def _preceding_doc(lines: list[str], idx: int) -> str:
    out: list[str] = []
    j = idx - 1
    while j >= 0:
        s = lines[j].strip()
        if s.startswith(("///", "//!", "//", "#", "*", "/*", "*/")) or s.startswith('"""'):
            cleaned = s.lstrip("/#*").strip().strip('"')
            if cleaned:
                out.append(cleaned)
            j -= 1
        else:
            break
    return " ".join(reversed(out))[:200]


def _canonical_component_identity(comp: ComponentProfile) -> str:
    metadata = getattr(comp, "metadata", {}) or {}
    definition_path = str(metadata.get("definition_path") or "").strip()
    if definition_path:
        return definition_path.replace("::", ".")
    module = (
        str(metadata.get("definition_module") or metadata.get("module") or "")
        .replace("::", ".")
        .strip(".")
    )
    name = str(getattr(comp, "name", "") or "").strip()
    raw = str(comp.import_path or "").replace("::", ".").strip(".")
    if module and name:
        return f"{module}.{name}"
    if name and raw and raw.rsplit(".", 1)[-1] != name:
        return f"{raw}.{name}"
    return raw


def _python_module_name(repo_path: Path, path: Path) -> str:
    """Return the importable module name, excluding a conventional src root."""
    rel = path.relative_to(repo_path)
    package_parts: list[str] = []
    current = path.parent
    while current != repo_path and (current / "__init__.py").is_file():
        package_parts.insert(0, current.name)
        current = current.parent
    if path.name == "__init__.py" and package_parts:
        return ".".join(package_parts)
    if path.name != "__init__.py" and package_parts:
        return ".".join([*package_parts, path.stem])

    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    return ".".join(parts)


def _python_module_inventory(
    repo_path: Path, test_files: list[Path]
) -> dict[str, tuple[ast.Module, bool]]:
    test_set = {str(path.relative_to(repo_path)) for path in test_files}
    modules: dict[str, tuple[ast.Module, bool]] = {}
    for path in iter_repository_files(repo_path):
        if path.suffix != ".py":
            continue
        rel = str(path.relative_to(repo_path))
        if rel in test_set or _skip(path):
            continue
        module = _python_module_name(repo_path, path)
        if not module:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        modules.setdefault(module, (tree, path.name == "__init__.py"))
    return modules


def _python_import_from_module(
    current_module: str, is_package: bool, node: ast.ImportFrom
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


def _python_definition_graph(
    modules: dict[str, tuple[ast.Module, bool]],
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], tuple[str, str]]]:
    definitions: set[tuple[str, str]] = set()
    reexports: dict[tuple[str, str], tuple[str, str]] = {}
    for module, (tree, is_package) in modules.items():
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                definitions.add((module, node.name))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        definitions.add((module, target.id))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                definitions.add((module, node.target.id))
            elif isinstance(node, ast.ImportFrom):
                target_module = _python_import_from_module(module, is_package, node)
                if not target_module:
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bound_name = alias.asname or alias.name
                    reexports[(module, bound_name)] = (target_module, alias.name)
    return definitions, reexports


def _python_attribute_parts(node: ast.Attribute) -> list[str]:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return []
    parts.append(current.id)
    return list(reversed(parts))


def _python_component_definition_paths(comp: ComponentProfile) -> set[str]:
    paths: set[str] = set()
    raw = str(comp.import_path or "").replace("::", ".").strip(".")
    if raw:
        paths.add(raw)
        paths.add(raw.replace(".__init__.", "."))
        if raw.endswith(".__init__"):
            paths.add(raw[: -len(".__init__")])
    metadata = getattr(comp, "metadata", {}) or {}
    module = str(metadata.get("module") or "").replace("::", ".").strip(".")
    name = str(getattr(comp, "name", "") or "").strip()
    if module and name:
        paths.add(f"{module}.{name}".replace(".__init__.", "."))
    for path in list(paths):
        if path.startswith("src."):
            paths.add(path[len("src.") :])
    return {path for path in paths if path}


def _python_public_import_contracts(repo_path: Path, test_files: list[Path]) -> dict[str, set[str]]:
    """Compatibility view of the richer final-test import contract."""
    install_contract = infer_python_install_contract(repo_path, test_files)
    entries = build_python_test_import_contract(
        repo_path,
        test_files,
        install_contract,
    )
    contracts: dict[str, set[str]] = {}
    for entry in entries:
        definition_path = str(entry.get("definition_path") or "")
        required_path = str(entry.get("required_import_path") or "")
        if definition_path and required_path:
            contracts.setdefault(definition_path, set()).add(required_path)
    return contracts


def _attach_python_public_imports(
    components: list[ComponentProfile],
    repo_path: Path,
    test_files: list[Path],
    *,
    install_contract=None,
    test_import_contract: list[dict] | None = None,
) -> None:
    install_contract = install_contract or infer_python_install_contract(
        repo_path,
        test_files,
    )
    entries = test_import_contract or build_python_test_import_contract(
        repo_path,
        test_files,
        install_contract,
    )
    definitions, reexport_aliases = python_definition_graph(repo_path, test_files, install_contract)
    by_identity = {_canonical_component_identity(component): component for component in components}
    for entry in entries:
        classification = entry.get("classification")
        if classification not in {
            "local-resolved",
            "local-module",
            "local-dynamic",
        }:
            continue
        definition_path = str(entry.get("definition_path") or "")
        required_path = str(entry.get("required_import_path") or "")
        statement = str(entry.get("import_statement") or "")
        if not definition_path or not required_path:
            continue
        comp = by_identity.get(definition_path)
        definition = definitions.get(definition_path)
        if comp is None:
            if definition is not None:
                comp = ComponentProfile(
                    name=definition.symbol,
                    import_path=definition.definition_path,
                    classification="direct",
                    public_api=[definition.signature] if definition.signature else [],
                    io_behavior=definition.behavior,
                    metadata={
                        "kind": definition.kind,
                        "module": definition.module,
                        "definition_module": definition.module,
                        "definition_path": definition.definition_path,
                        "source_file": definition.source_file,
                        "error_strings": list(definition.error_strings),
                    },
                )
            else:
                comp = ComponentProfile(
                    name=definition_path.rsplit(".", 1)[-1],
                    import_path=definition_path,
                    classification="direct",
                    public_api=[],
                    io_behavior="Module required during hidden-test collection.",
                    metadata={
                        "kind": "module",
                        "definition_path": definition_path,
                        "source_file": entry.get("source_file"),
                    },
                )
            components.append(comp)
            by_identity[definition_path] = comp
        elif (
            definition is not None
            and definition.signature
            and definition.kind in {"class", "exception", "function", "constant"}
            and list(comp.public_api or []) != [definition.signature]
        ):
            # The definition graph is authoritative for a symbol the hidden
            # tests import directly. A component restored from a historical
            # profile (migration) or profiled by an older renderer carries no
            # or a stale signature; without this refresh the class block keeps
            # missing its constructor/members even after the renderer changed.
            comp.public_api = [definition.signature]
            if not comp.io_behavior and definition.behavior:
                comp.io_behavior = definition.behavior
        comp.classification = "direct"
        metadata = dict(getattr(comp, "metadata", {}) or {})
        metadata.setdefault("definition_path", definition_path)
        if definition is not None:
            metadata.setdefault("kind", definition.kind)
            metadata.setdefault("source_file", definition.source_file)
        if definition_path.rpartition(".")[0]:
            metadata.setdefault(
                "definition_module",
                definition_path.rpartition(".")[0],
            )
            metadata.setdefault("module", definition_path.rpartition(".")[0])
        metadata.setdefault("source_file", entry.get("source_file"))
        metadata["public_import_paths"] = sorted(
            {
                *(
                    str(path)
                    for path in metadata.get("public_import_paths", [])
                    if str(path).strip()
                ),
                required_path,
            }
        )
        metadata["public_import_statements"] = sorted(
            {
                *(
                    str(value)
                    for value in metadata.get("public_import_statements", [])
                    if str(value).strip()
                ),
                statement,
            }
        )
        metadata["test_import_files"] = sorted(
            {
                *(
                    str(value)
                    for value in metadata.get("test_import_files", [])
                    if str(value).strip()
                ),
                str(entry.get("test_file") or ""),
            }
            - {""}
        )
        comp.metadata = metadata

    # A module the tests import as a namespace (``local-module``) carries no
    # signatures of its own. Give every definition in it that the tests reach
    # as ``module.name`` its own component, so migration/replay documents the
    # same surface the fresh AST profiler would.
    attribute_names = test_attribute_references(test_files)
    defined_modules = {definition.module for definition in definitions.values()}
    module_paths = {
        str(entry.get("definition_path") or "")
        for entry in entries
        if entry.get("classification") in {"local-module", "local-resolved", "local-dynamic"}
        # ``from pkg import submodule`` resolves to a module object, not a
        # definition: treat it as a namespace import as well.
        and str(entry.get("definition_path") or "") in defined_modules
        and str(entry.get("definition_path") or "") not in definitions
    } - {""}
    for definition_path, definition in definitions.items():
        module, _, symbol = definition_path.rpartition(".")
        if module not in module_paths or symbol not in attribute_names:
            continue
        if not definition.signature or definition_path in by_identity:
            continue
        if symbol.startswith("_") and not (
            symbol in test_private_references(test_files) or symbol.startswith("__")
        ):
            continue
        comp = ComponentProfile(
            name=definition.symbol,
            import_path=definition.definition_path,
            classification="direct",
            public_api=[definition.signature],
            io_behavior=definition.behavior,
            metadata={
                "kind": definition.kind,
                "module": definition.module,
                "definition_module": definition.module,
                "definition_path": definition.definition_path,
                "source_file": definition.source_file,
                "error_strings": list(definition.error_strings),
                "public_import_paths": [module],
            },
        )
        components.append(comp)
        by_identity[definition_path] = comp

    # Dotted paths spelled out as strings (monkeypatch/mock targets): resolve
    # through re-exports and make sure the target has a component that lists
    # the exact path the test uses.
    for dotted in sorted(test_dotted_string_references(test_files)):
        definition_path = dotted if dotted in definitions else reexport_aliases.get(dotted)
        if not definition_path:
            continue
        definition = definitions[definition_path]
        if not definition.signature:
            continue
        symbol = definition.symbol
        if (
            symbol.startswith("_")
            and not symbol.startswith("__")
            and symbol not in test_private_references(test_files)
        ):
            continue
        comp = by_identity.get(definition_path)
        if comp is None:
            comp = ComponentProfile(
                name=symbol,
                import_path=definition_path,
                classification="direct",
                public_api=[definition.signature],
                io_behavior=definition.behavior,
                metadata={
                    "kind": definition.kind,
                    "module": definition.module,
                    "definition_module": definition.module,
                    "definition_path": definition_path,
                    "source_file": definition.source_file,
                    "error_strings": list(definition.error_strings),
                    "public_import_paths": [dotted],
                },
            )
            components.append(comp)
            by_identity[definition_path] = comp
        else:
            metadata = dict(getattr(comp, "metadata", {}) or {})
            paths = [str(p) for p in metadata.get("public_import_paths", []) if str(p).strip()]
            if dotted not in paths:
                metadata["public_import_paths"] = sorted({*paths, dotted})
                comp.metadata = metadata


def _python_ast_profile(
    repo_path: Path,
    test_files: list[Path],
    coverage_traces: dict | None = None,
    test_symbols: set[str] | None = None,
) -> list[ComponentProfile]:
    test_symbols = test_symbols or set()
    test_set = {str(p.relative_to(repo_path)) for p in test_files}
    imported_roots: set[str] = set()
    for path in test_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
    # trace mode: coverage recorded which source lines the tests actually executed
    trace_mode = bool(coverage_traces)
    traces = {}
    if trace_mode:
        for k, v in coverage_traces.items():
            traces[k.lstrip("./")] = set(v)
    components: list[ComponentProfile] = []
    parsed: dict[Path, ast.AST] = {}
    for path in iter_repository_files(repo_path):
        if path.suffix != ".py":
            continue
        rel = str(path.relative_to(repo_path))
        if rel in test_set or _skip(path):
            continue
        try:
            parsed[path] = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
    # Cross-module class index so class signatures can show bases and the
    # constructor inherited from a local (possibly private) base class.
    class_index = python_class_index(parsed.values())
    # Private names the hidden tests reach for directly are part of the
    # observable surface; everything else private stays out of the contract.
    referenced = test_private_references(test_files)
    for path, tree in parsed.items():
        rel = str(path.relative_to(repo_path))
        module = _python_module_name(repo_path, path)
        root = module.split(".")[0]
        executed = traces.get(rel.lstrip("./")) if trace_mode else None
        if trace_mode:
            # include a file only if the tests executed some of its lines (exercised);
            # unlike static mode, do NOT require an import-root match -- core-indirect
            # files are reached transitively without being imported by the tests.
            if not executed:
                continue
        elif root not in imported_roots:
            continue
        for name, sig, behavior, errs, node in _python_api_with_docs(tree, class_index, referenced):
            if trace_mode:
                # exercised iff any of the unit's function/method BODY lines executed
                if not (_body_stmt_lines(node) & executed):
                    continue  # unexercised -> non-core-indirect, dropped
                classification = "direct" if name in test_symbols else "core-indirect"
            else:
                classification = "direct"
            metadata = {"module": module}
            if errs:
                metadata["error_strings"] = errs
            components.append(
                ComponentProfile(
                    name=name,
                    import_path=f"{module}.{name}",
                    classification=classification,
                    public_api=[sig],
                    io_behavior=behavior,
                    metadata=metadata,
                )
            )
    return components


def _python_api_with_docs(
    tree: ast.AST,
    class_index: dict[str, ast.ClassDef] | None = None,
    referenced: frozenset[str] | None = None,
) -> list[tuple[str, str, str, list, ast.AST]]:
    """Yield (name, signature, behavior, error_strings, node) for each public
    top-level function/class. The AST node lets callers test whether the unit's
    function/method BODIES were exercised at runtime (trace-based profiling)."""
    out: list[tuple[str, str, str, list, ast.AST]] = []
    body = tree.body if isinstance(tree, ast.Module) else []

    def _public(name: str) -> bool:
        return not name.startswith("_") or bool(referenced and name in referenced)

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _public(node.name):
            out.append(
                (
                    node.name,
                    function_signature(node),
                    _profile_docfirst(node),
                    _py_error_strings(node),
                    node,
                )
            )
        elif isinstance(node, ast.ClassDef) and _public(node.name):
            # Same renderer as the definition graph: bases, contract dunders,
            # typed attributes, enum members, instance attributes, inherited
            # constructors and test-referenced private members.
            sig = class_signature(node, class_index, referenced)
            out.append((node.name, sig, _profile_docfirst(node), _py_error_strings(node), node))
    return out


def _body_stmt_lines(node: ast.AST) -> set[int]:
    """Line numbers of statements inside this unit's FUNCTION/METHOD bodies.

    Function bodies run only when the function is CALLED, so intersecting these with
    coverage's executed lines tells us the unit was actually exercised -- unlike the
    def/class header lines (executed at import) or class-level assignments (also run
    at import), which would falsely mark every defined unit as exercised."""
    funcs: list = []
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        funcs.append(node)
    for child in ast.walk(node):
        if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.append(child)
    lines: set[int] = set()
    for fn in funcs:
        for stmt in fn.body:
            for sub in ast.walk(stmt):
                ln = getattr(sub, "lineno", None)
                if ln:
                    lines.add(ln)
    return lines


def _py_error_strings(node: ast.AST) -> list[str]:
    """Literal messages in `raise X("..")` / `assert x, ".."` inside a node."""
    out: list[str] = []
    seen: set[str] = set()
    for sub in ast.walk(node):
        msg = None
        if isinstance(sub, ast.Raise) and isinstance(sub.exc, ast.Call):
            for arg in sub.exc.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    msg = arg.value
                    break
        elif (
            isinstance(sub, ast.Assert)
            and isinstance(sub.msg, ast.Constant)
            and isinstance(sub.msg.value, str)
        ):
            msg = sub.msg.value
        if msg and len(msg.strip()) >= 4 and msg not in seen:
            seen.add(msg)
            out.append(msg.strip())
        if len(out) >= 8:
            break
    return out


def _unparse_sig(node) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:  # pragma: no cover
        args = ", ".join(a.arg for a in node.args.args)
    ret = ""
    if getattr(node, "returns", None) is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except Exception:  # pragma: no cover
            ret = ""
    return f"{node.name}({args}){ret}"


def _profile_docfirst(node) -> str:
    doc = ast.get_docstring(node) or ""
    return doc.strip().split("\n")[0].strip()
