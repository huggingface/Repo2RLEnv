# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Collected tests, fixtures, golden source patches and verifier payload contracts."""

from __future__ import annotations

import ast
import configparser
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import CreateConfig, ProjectProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import TestArtifacts
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    SOURCE_SUFFIXES as CLOSED_BOOK_SOURCE_SUFFIXES,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    is_source_path,
    iter_repository_files,
    repository_path_is_excluded,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.profiles import (
    _python_attribute_parts,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_api import (
    build_python_test_import_contract,
    python_import_contract_digest,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    infer_python_install_contract,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
    _SOURCE_SUFFIXES,
    _TEST_DIR_PARTS,
    LanguageAdapter,
    _skip,
    get_adapter,
)

_TEXT_SUFFIXES = {
    ".py",
    ".rs",
    ".go",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cxx",
    ".java",
    ".kt",
    ".md",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".cfg",
    ".ini",
    ".rst",
    ".sh",
    ".lock",
    # common text data/fixture + config formats (kept out of the "binary" bucket so
    # test fixtures ride through the text patch, not golden_assets)
    ".xml",
    ".csv",
    ".html",
    ".htm",
    ".in",
    ".tsv",
    ".sql",
    ".svg",
    ".properties",
}


_TEXT_SUFFIXES.update(CLOSED_BOOK_SOURCE_SUFFIXES)


def collect_repo_tests(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    profile: ProjectProfile,
    adapter: LanguageAdapter | None = None,
) -> TestArtifacts:
    """COLLECT (not generate) the repo's own tests: a test_patch that re-adds the
    test files after pre-cleanup, the binary fixture list, and the unit_test ids."""
    state.start("forward_tests")
    adapter = adapter or get_adapter(
        profile,
        repo_path,
        max_measured_tests=config.env.max_measured_tests,
    )
    test_files = adapter.find_test_files(repo_path)
    runnable_test_files = adapter.runnable_test_files(repo_path, test_files)
    unit_tests = adapter.enumerate_tests(repo_path, runnable_test_files)
    # Tests often read non-source TEXT fixtures (e.g. tests/data.json, fixtures.xml)
    # at runtime. These are neither source (restored by golden.patch) nor binary
    # (shipped as golden_assets), so they must ride along in the patches or the
    # tests error out with FileNotFoundError in the stripped image.
    data_fixtures, binary_files = collect_test_fixtures(repo_path, test_files)
    test_command = adapter.test_command_for_files(repo_path, runnable_test_files)
    payload_contract = _test_payload_contract(
        repo_path,
        test_files,
        test_command,
        data_fixtures,
        binary_files,
    )
    test_patch = _build_test_patch(adapter.test_payloads(repo_path, test_files) + data_fixtures)
    golden_patch = build_golden_patch(
        repo_path,
        test_files,
        adapter,
        data_fixtures,
        binary_files,
    )
    python_install_contract: dict = {}
    test_import_contract: list[dict] = []
    if adapter.language == "python":
        install_contract = infer_python_install_contract(repo_path, test_files)
        python_install_contract = install_contract.to_dict()
        test_import_contract = build_python_test_import_contract(
            repo_path,
            test_files,
            install_contract,
        )

    manifest = {
        "strategy": "collected",
        "test_generation_source": "repo-existing-tests",
        "language": adapter.language,
        "test_command": test_command,
        "test_files": [adapter._rel(repo_path, p) for p in test_files],
        "runnable_test_files": [adapter._rel(repo_path, p) for p in runnable_test_files],
        "unit_test": unit_tests,
        "passed_ptp": unit_tests,  # node IDs that must pass
        "test_count": len(unit_tests),
        "test_binary_files": binary_files,
        "test_patch": test_patch,
        "golden_patch": golden_patch,
        "python_install_contract": python_install_contract,
        "test_import_contract": test_import_contract,
        "test_import_contract_digest": (
            python_import_contract_digest(test_import_contract) if test_import_contract else None
        ),
        "test_payload_contract": payload_contract,
    }
    state.write_json(
        "forward/test_manifest.json",
        {k: v for k, v in manifest.items() if k not in {"test_patch", "golden_patch"}},
    )
    (state.root / "forward").mkdir(parents=True, exist_ok=True)
    (state.root / "forward" / "test_patch.diff").write_text(test_patch)
    (state.root / "forward" / "golden.patch").write_text(golden_patch)
    state.finish("forward_tests", {"test_count": len(unit_tests), "language": adapter.language})
    return TestArtifacts(test_manifest=manifest)


def _normalize_python_test_id(test_id: str) -> str:
    path, separator, suffix = test_id.partition("::")
    if path.endswith(".py"):
        path = path[:-3].replace("/", ".").replace("\\", ".")
    return f"{path}{separator}{suffix}"


def filter_passed_ptp(
    manifest: dict,
    passed_ids: list[str],
    failed_ids: list[str] | None = None,
) -> dict:
    """Set passed_ptp to the node ids the ORIGINAL implementation actually passed
    in the real image. these are the authoritative judging
    targets (the grader runs them). If the parser could not extract passed ids,
    subtract any exact failed ids available from quiet pytest output. If neither
    form is available, keep the enumerated set and mark suite-passrate.

    The runtime ids (e.g. cargo `compressor::tests::test_x`) may use a different
    format than the static enumeration (e.g. `src::compressor::test_x`); the
    runtime form is authoritative. ptp_dropped is reported only for enumerated ids
    that share the runtime format yet did not pass (real failures), not for pure
    format differences.
    """
    enumerated = manifest.get("unit_test", [])
    if not passed_ids:
        failed_set = {_normalize_python_test_id(test_id) for test_id in (failed_ids or [])}
        dropped = [
            test_id for test_id in enumerated if _normalize_python_test_id(test_id) in failed_set
        ]
        if dropped:
            dropped_set = set(dropped)
            manifest["passed_ptp"] = [
                test_id for test_id in enumerated if test_id not in dropped_set
            ]
            manifest["ptp_dropped"] = dropped
            manifest["ptp_method"] = "runtime-failure-subtraction"
            return manifest
        manifest["ptp_method"] = "suite-passrate"
        return manifest
    passed_set = set(passed_ids)
    # real drops = enumerated ids in the SAME format namespace that didn't pass
    matched = [t for t in enumerated if t in passed_set]
    dropped = [t for t in enumerated if t not in passed_set] if matched else []
    manifest["passed_ptp"] = passed_ids
    manifest["ptp_dropped"] = dropped
    manifest["ptp_method"] = "runtime-passing"
    return manifest


def _unified_new_file_diff(payloads: list[tuple[str, str]]) -> str:
    """A unified diff that creates each (path, content) payload from /dev/null.

    Empty files (e.g. `tests/__init__.py`) are emitted as a mode+index stanza with
    NO hunk: a zero-line hunk `@@ -0,0 +1,0 @@` is malformed and makes `git apply`
    reject the ENTIRE patch ("corrupt patch"), which would silently drop every file
    that follows. `e69de29` is git's constant empty-blob hash.
    """
    chunks: list[str] = []
    for rel, text in payloads:
        chunks.append(f"diff --git a/{rel} b/{rel}")
        chunks.append("new file mode 100644")
        if not text:
            chunks.append("index 0000000..e69de29")
            continue
        has_trailing_newline = text.endswith("\n")
        lines = text[:-1].split("\n") if has_trailing_newline else text.split("\n")
        chunks.append("--- /dev/null")
        chunks.append(f"+++ b/{rel}")
        chunks.append(f"@@ -0,0 +1,{len(lines)} @@")
        for index, ln in enumerate(lines):
            chunks.append("+" + ln)
            if not has_trailing_newline and index == len(lines) - 1:
                chunks.append("\\ No newline at end of file")
    return "\n".join(chunks) + ("\n" if chunks else "")


def _build_test_patch(payloads: list[tuple[str, str]]) -> str:
    """A unified diff that re-adds the collected tests after pre-cleanup."""
    return _unified_new_file_diff(payloads)


def build_golden_patch(
    repo_path: Path,
    test_files: list[Path],
    adapter: LanguageAdapter,
    data_fixtures: list[tuple[str, str]] | None = None,
    binary_files: list[str] | None = None,
) -> str:
    """Recreate the original implementation, tests, and text fixtures.

    Build config such as setup.py is already present in the closed workspace and
    is not duplicated in the golden solution.
    """
    payloads: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path in iter_repository_files(repo_path):
        if (
            _skip(path)
            or path.suffix not in _SOURCE_SUFFIXES
            or not is_source_path(path)
            or path == repo_path / "setup.py"
        ):
            continue
        rel = adapter._rel(repo_path, path)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        seen.add(rel)
        payloads.append((rel, text))
    # non-source text fixtures the tests read (json/xml/... under test dirs)
    for rel, text in data_fixtures or []:
        if rel not in seen:
            seen.add(rel)
            payloads.append((rel, text))
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.output import (
        _copy_closed_workspace,
    )

    remove_paths = tuple(sorted({rel for rel, _ in payloads} | set(binary_files or [])))
    with tempfile.TemporaryDirectory(prefix="programgen-golden-") as tmp:
        baseline = Path(tmp) / "repo"
        _copy_closed_workspace(repo_path, baseline, remove_paths=remove_paths)
        for path in [baseline, *baseline.rglob("*")]:
            if not path.is_symlink():
                path.chmod(path.stat().st_mode | 0o200)
        subprocess.run(["git", "init", "-q"], cwd=baseline, check=True)
        subprocess.run(
            ["git", "config", "user.email", "golden@programgen.local"],
            cwd=baseline,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "programgen"],
            cwd=baseline,
            check=True,
        )
        subprocess.run(["git", "add", "-f", "-A"], cwd=baseline, check=True)
        subprocess.run(
            ["git", "commit", "--allow-empty", "-qm", "closed baseline"],
            cwd=baseline,
            check=True,
        )
        for rel, _ in payloads:
            source = repo_path / rel
            target = baseline / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        # Repository ignore rules are task data. They must not suppress files
        # from the reference restoration patch.
        subprocess.run(["git", "add", "-f", "-A"], cwd=baseline, check=True)
        diff = subprocess.run(
            ["git", "diff", "--cached", "--binary", "--full-index", "HEAD"],
            cwd=baseline,
            check=True,
            capture_output=True,
        )
    return diff.stdout.decode("utf-8")


def collect_test_fixtures(
    repo_path: Path,
    test_files: list[Path],
) -> tuple[list[tuple[str, str]], list[str]]:
    """Collect the exact non-source payload needed by the published test suite.

    Classification is content-based, so suffixless files and uncommon textual
    formats (``.j2``, ``.diff``, ``.geojson``) are not silently dropped. Binary
    files are limited to test roots or statically referenced paths instead of the
    former whole-repository sweep.
    """
    test_set = {path.resolve() for path in test_files}
    candidates: set[Path] = set()
    for root in _test_fixture_roots(repo_path, test_files):
        candidates.update(iter_repository_files(root))
    candidates.update(_referenced_fixture_paths(repo_path, test_files))

    text_fixtures: list[tuple[str, str]] = []
    binary_fixtures: list[str] = []
    for path in sorted(candidates):
        if (
            path.resolve() in test_set
            or repository_path_is_excluded(path, repo_path)
            or (path.suffix in _SOURCE_SUFFIXES and is_source_path(path))
        ):
            continue
        try:
            relative = path.relative_to(repo_path).as_posix()
            payload = path.read_bytes()
        except (OSError, ValueError):
            continue
        if b"\x00" not in payload:
            try:
                text_fixtures.append((relative, payload.decode("utf-8")))
                continue
            except UnicodeDecodeError:
                pass
        binary_fixtures.append(relative)
    return text_fixtures, binary_fixtures


def _test_fixture_roots(repo_path: Path, test_files: list[Path]) -> set[Path]:
    roots: set[Path] = set()
    for path in test_files:
        try:
            relative = path.relative_to(repo_path)
        except ValueError:
            continue
        root = path.parent
        for index, part in enumerate(relative.parts[:-1]):
            if part.lower() in _TEST_DIR_PARTS:
                root = repo_path.joinpath(*relative.parts[: index + 1])
                break
        roots.add(root)
    return roots


def _safe_relative_fixture_literal(value: str) -> Path | None:
    value = value.strip()
    if (
        not value
        or len(value) > 240
        or any(ord(char) < 32 for char in value)
        or any(char in value for char in "*?[]{}")
    ):
        return None
    try:
        candidate = Path(value)
        encoded_parts = [part.encode("utf-8") for part in candidate.parts]
    except (UnicodeEncodeError, ValueError):
        return None
    if candidate.is_absolute() or any(len(part) > 240 for part in encoded_parts):
        return None
    return candidate


def _referenced_fixture_paths(repo_path: Path, test_files: list[Path]) -> set[Path]:
    referenced: set[Path] = set()
    repo_root = repo_path.resolve()
    for test_file in test_files:
        try:
            text = test_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        literals: set[str] = set()
        if test_file.suffix == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            if tree is not None:
                literals.update(
                    str(node.value)
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                )
        for literal in literals:
            candidate = _safe_relative_fixture_literal(literal)
            if candidate is None:
                continue
            for base in (repo_path, test_file.parent):
                try:
                    path = (base / candidate).resolve()
                    path.relative_to(repo_root)
                    is_file = path.is_file()
                except (OSError, UnicodeError, ValueError):
                    continue
                if is_file and not repository_path_is_excluded(path, repo_path):
                    referenced.add(path)
    return referenced


_BASE_EXTERNAL_COMMANDS = {
    "bash",
    "cargo",
    "cmake",
    "coverage",
    "curl",
    "git",
    "go",
    "make",
    "node",
    "npm",
    "npx",
    "patch",
    "pip",
    "pip3",
    "pnpm",
    "py.test",
    "pytest",
    "python",
    "python3",
    "ps",
    "ssh",
    "sh",
    "yarn",
}


def _declared_console_scripts(repo_path: Path) -> set[str]:
    scripts: set[str] = set()
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project") if isinstance(data, dict) else None
        declared = project.get("scripts") if isinstance(project, dict) else None
        if isinstance(declared, dict):
            scripts.update(str(name) for name in declared)
        tool = data.get("tool") if isinstance(data, dict) else None
        poetry = tool.get("poetry") if isinstance(tool, dict) else None
        declared = poetry.get("scripts") if isinstance(poetry, dict) else None
        if isinstance(declared, dict):
            scripts.update(str(name) for name in declared)
    setup_cfg = repo_path / "setup.cfg"
    if setup_cfg.is_file():
        parser = configparser.ConfigParser()
        try:
            parser.read(setup_cfg, encoding="utf-8")
        except (OSError, configparser.Error):
            parser = configparser.ConfigParser()
        if parser.has_option("options.entry_points", "console_scripts"):
            raw = parser.get("options.entry_points", "console_scripts", raw=True)
            scripts.update(
                line.partition("=")[0].strip() for line in raw.splitlines() if "=" in line
            )
    return scripts


_SUBPROCESS_FUNCTIONS = {"run", "Popen", "call", "check_call", "check_output"}


_OS_PROCESS_FUNCTIONS = {"system", "popen"}


_ASYNCIO_PROCESS_FUNCTIONS = {"create_subprocess_exec", "create_subprocess_shell"}


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return ".".join(_python_attribute_parts(node))
    return ""


def _process_call_names(tree: ast.AST) -> set[str]:
    module_aliases: dict[str, set[str]] = {
        "subprocess": set(),
        "os": set(),
        "asyncio": set(),
    }
    direct: set[str] = set()
    functions = {
        "subprocess": _SUBPROCESS_FUNCTIONS,
        "os": _OS_PROCESS_FUNCTIONS,
        "asyncio": _ASYNCIO_PROCESS_FUNCTIONS,
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in module_aliases:
                    module_aliases[alias.name].add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module in functions:
            for alias in node.names:
                if alias.name in functions[node.module]:
                    direct.add(alias.asname or alias.name)
    names = set(direct)
    for module, aliases in module_aliases.items():
        for alias in aliases:
            names.update(f"{alias}.{name}" for name in functions[module])
    return names


def _literal_command(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            parts = shlex.split(node.value)
        except ValueError:
            return None
        return parts[0] if parts else None
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _required_external_commands(test_files: list[Path]) -> set[str]:
    commands: set[str] = set()
    for path in test_files:
        if path.suffix != ".py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        process_calls = _process_call_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            if _call_name(node.func) not in process_calls:
                continue
            command = _literal_command(node.args[0])
            if command and "/" not in command and not command.startswith("."):
                commands.add(command)
    return commands


_HOST_PATH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home|root|public|storage|mnt)"
    r"(?:/[^\s'\"),;\]]+)+"
)


_PATH_CONSUMING_CALLS = {
    "open",
    "os.open",
    "os.chdir",
    "os.stat",
    "os.lstat",
    "os.listdir",
    "os.scandir",
    "os.path.exists",
    "os.path.isfile",
    "os.path.isdir",
    "shutil.copy",
    "shutil.copy2",
    "shutil.copytree",
    "shutil.move",
}


def _string_literals(node: ast.AST) -> list[str]:
    return [
        value.value
        for value in ast.walk(node)
        if isinstance(value, ast.Constant) and isinstance(value.value, str)
    ]


def _nonportable_test_paths(text: str, repo_literal: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {repo_literal} if repo_literal in text else set()
    paths = {repo_literal for value in _string_literals(tree) if repo_literal in value}
    process_calls = _process_call_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        operands: list[ast.AST] = []
        call_name = _call_name(node.func)
        if call_name in _PATH_CONSUMING_CALLS:
            operands.extend(node.args[:2])
        if call_name in process_calls:
            operands.extend(keyword.value for keyword in node.keywords if keyword.arg == "cwd")
        for operand in operands:
            for value in _string_literals(operand):
                paths.update(match.group(0) for match in _HOST_PATH_PATTERN.finditer(value))
    return paths


def _test_payload_contract(
    repo_path: Path,
    test_files: list[Path],
    test_command: list[str],
    text_fixtures: list[tuple[str, str]],
    binary_fixtures: list[str],
) -> dict[str, object]:
    repo_literal = str(repo_path.resolve())
    absolute_paths: set[str] = set()
    for path in test_files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        absolute_paths.update(_nonportable_test_paths(text, repo_literal))
    required_commands = _required_external_commands(test_files)
    declared_commands = _declared_console_scripts(repo_path)
    unresolved_commands = sorted(required_commands - declared_commands - _BASE_EXTERNAL_COMMANDS)
    return {
        "schema_version": "programgen.test-payload-contract.v1",
        "test_files": [path.relative_to(repo_path).as_posix() for path in test_files],
        "test_command": list(test_command),
        "text_fixtures": [relative for relative, _ in text_fixtures],
        "binary_fixtures": list(binary_fixtures),
        "nonportable_absolute_paths": sorted(absolute_paths),
        "required_external_commands": sorted(required_commands),
        "declared_console_scripts": sorted(declared_commands),
        "unresolved_external_commands": unresolved_commands,
    }
