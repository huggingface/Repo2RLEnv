# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward test_contracts."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import native_build_profile
from repo2rlenv.pipelines.recipes.programgen.engine.models import ComponentProfile, ProjectProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    EXCLUDED_REPOSITORY_PARTS,
    RUST_TEST_SIDECAR_SUFFIX,
    iter_repository_files,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    SOURCE_SUFFIXES as CLOSED_BOOK_SOURCE_SUFFIXES,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_api import (
    python_test_import_roots,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
    _PYTEST_EXTERNAL_DIR_PARTS,
    _PYTEST_STANDARD_FILE_RE,
    _PYTEST_SUPPORT_DIR_PARTS,
    _PYTEST_UNIT_DIR_PARTS,
    PythonDependencyDeclarations,
    _canonical_requirement_name,
    _filtered_pytest_addopts,
    _pip_install_with_fallback,
    _pytest_collect_addopts,
    _pytest_testpaths,
    pytest_plugin_requirements,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    infer_python_install_contract,
    python_contract_provision_commands,
)

_SOURCE_SUFFIXES = set(CLOSED_BOOK_SOURCE_SUFFIXES)


_SKIP_DIR_PARTS = set(EXCLUDED_REPOSITORY_PARTS)


_PY_TEST_CODE_MARKER = re.compile(
    # pytest collects ``test*`` functions and ``Test*`` classes by default;
    # keep every file the original measurement could have collected from.
    r"^\s*(?:async\s+)?def\s+test\w*\s*\("
    r"|^\s*class\s+Test\w*\s*[(:]"
    r"|unittest\.TestCase|\bTestCase\)|absltest|parameterized\.TestCase"
    r"|^\s*(?:import|from)\s+pytest\b"
    r"|^\s*(?:import|from)\s+unittest\b"
    r"|@pytest\."
    r"|pytest\.main\(|unittest\.main\("
    r"|^\s*sys\.path\.(?:insert|append)\(",
    re.M,
)


_TEST_NAME_RE = re.compile(
    r"(^tests?|_test$|\.test$|\.spec$|^spec$|tests?$|_tests?$)", re.IGNORECASE
)


_TEST_DIR_PARTS = {
    "test",
    "tests",
    "spec",
    "specs",
    "__tests__",
    "testdata",
    "test_files",
}


@dataclass
class RepoProfile:
    language: str
    components: list[ComponentProfile] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    test_symbols: list[str] = field(default_factory=list)
    extraction: str = "heuristic"  # "agent" | "heuristic" | "python-ast"
    python_install_contract: dict = field(default_factory=dict)
    test_import_contract: list[dict] = field(default_factory=list)

    @property
    def direct(self) -> list[ComponentProfile]:
        return [c for c in self.components if c.classification == "direct"]

    @property
    def core_indirect(self) -> list[ComponentProfile]:
        return [c for c in self.components if c.classification == "core-indirect"]


class LanguageAdapter:
    """Language metadata + generic, language-agnostic test discovery. Component
    extraction is delegated to the agent (programgen.modes.forward.docs / profile_repository);
    this class deliberately does NOT hand-parse each language."""

    language = "generic"
    test_command: ClassVar[list[str]] = ["true"]
    source_suffixes: tuple[str, ...] = tuple(sorted(_SOURCE_SUFFIXES))
    inline_test_marker: re.Pattern[str] | None = None

    def __init__(self, *, max_measured_tests: int | None = None):
        self.max_measured_tests = max_measured_tests

    def provision_command(self, repo_path: Path) -> list[str]:
        """Command that installs dependencies INTO the image layer so tests run
        offline after pre-cleanup. generic: no-op."""
        return ["true"]

    def test_command_for(self, repo_path: Path) -> list[str]:
        return list(self.test_command)

    def can_narrow_to_budget(self) -> bool:
        """Whether the emitted test command can hold the suite to the budget.

        A language that runs its suite whole has no way back under an exceeded
        budget, so its over-budget repos are tagged hard instead of silently
        running the full suite and reporting a smaller denominator.
        """
        return False

    def test_command_for_files(
        self,
        repo_path: Path,
        test_files: list[Path],
    ) -> list[str]:
        del test_files
        return self.test_command_for(repo_path)

    def runnable_test_files(
        self,
        repo_path: Path,
        test_files: list[Path],
    ) -> list[Path]:
        del repo_path
        return list(test_files)

    @property
    def offline_test_command(self) -> list[str]:
        """Test command after pre-cleanup (deps already provisioned, no network)."""
        return self.test_command

    def parse_passed_tests(self, output: str) -> list[str]:
        """Parse PASSED test node ids from the suite output. generic: unparseable."""
        return []

    def parse_failed_tests(self, output: str) -> list[str]:
        """Parse FAILED test node ids from suite output. generic: unparseable."""
        return []

    def find_test_files(self, repo_path: Path) -> list[Path]:
        return _generic_find_test_files(repo_path, self.source_suffixes, self.inline_test_marker)

    def enumerate_tests(self, repo_path: Path, test_files: list[Path]) -> list[str]:
        return _generic_enumerate_tests(repo_path, test_files, self.language)

    def test_payloads(self, repo_path: Path, test_files: list[Path]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for path in test_files:
            try:
                out.append((self._rel(repo_path, path), path.read_text(encoding="utf-8")))
            except UnicodeDecodeError:
                continue
        return out

    @staticmethod
    def _rel(repo_path: Path, path: Path) -> str:
        return str(path.relative_to(repo_path))


def _skip(path: Path) -> bool:
    return any(part in _SKIP_DIR_PARTS for part in path.parts)


def _generic_find_test_files(
    repo_path: Path,
    suffixes: tuple[str, ...],
    inline_test_marker: re.Pattern[str] | None = None,
) -> list[Path]:
    out: list[Path] = []
    for p in iter_repository_files(repo_path):
        if _skip(p) or p.suffix.lower() not in suffixes:
            continue
        stem = p.stem
        in_test_dir = any(part.lower() in _TEST_DIR_PARTS for part in p.parts[:-1])
        name_match = bool(_TEST_NAME_RE.search(stem)) or stem == "conftest"
        if in_test_dir:
            out.append(p)
            continue
        if name_match:
            # Outside a test directory the name alone is not evidence: package
            # modules such as ``oj/oj_test.py`` or ``pycryptoki/test_functions.py``
            # are production source that the hidden tests import. A Python file
            # matched by name only must contain test code to count as a test;
            # otherwise it stays source and its API reaches the contract.
            if p.suffix.lower() == ".py" and stem != "conftest":
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if not _PY_TEST_CODE_MARKER.search(text):
                    continue
            out.append(p)
            continue
        if inline_test_marker is not None:
            try:
                if inline_test_marker.search(p.read_text(encoding="utf-8", errors="replace")):
                    out.append(p)
            except OSError:
                pass
    return out


_GENERIC_TEST_ID = re.compile(
    r"\bfunc\s+(Test[A-Za-z0-9_]+)"  # go
    r"|\bvoid\s+(test[A-Za-z0-9_]+)\s*\("  # java methods
    r"|\b(?:it|test)\s*\(\s*['\"]([^'\"]+)['\"]"  # js/ts
    r"|\bTEST(?:_F|_P)?\s*\(\s*([A-Za-z0-9_]+)\s*,\s*([A-Za-z0-9_]+)\s*\)"  # gtest
)


def _generic_enumerate_tests(repo_path: Path, test_files: list[Path], language: str) -> list[str]:
    ids: list[str] = []
    for path in test_files:
        rel = str(path.relative_to(repo_path))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _GENERIC_TEST_ID.finditer(text):
            name = next((g for g in m.groups() if g), None)
            if name:
                ids.append(f"{rel}::{name}")
    return ids


_IMPORT_RE = re.compile(
    r"^\s*from\s+([\w.]+)\s+import\s+(.+)$"  # python: from x import a, b
    r"|^\s*import\s+([\w.]+)"  # python/go/java: import x
    r"|\buse\s+((?:crate|super|self|\w+)(?:::\w+)+)"  # rust: use a::b::c
    r"|\b(?:require|import)\s*\(?\s*['\"]([^'\"]+)['\"]"  # js/ts: require('x') / import 'x'
    r"|^\s*#\s*include\s+[\"<]([^\">]+)[\">]",  # c/cpp: #include "x"
    re.MULTILINE,
)


_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\s*\(")


_MEMBER_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]{2,})\b")


_TEST_KEYWORDS = {
    "assert",
    "assertEqual",
    "assertTrue",
    "assertFalse",
    "expect",
    "describe",
    "it",
    "test",
    "print",
    "println",
    "format",
    "panic",
    "unwrap",
    "len",
    "range",
    "self",
    "super",
    "return",
    "await",
    "async",
    "function",
    "const",
    "let",
    "var",
}


def scan_test_symbols(repo_path: Path, test_files: list[Path]) -> list[str]:
    """Language-agnostic: collect module tokens and called identifiers referenced
    by the test files. Used to (a) seed the heuristic profiler and (b) drive the
    coverage quality gate ("every test-touched symbol must appear in the doc")."""
    symbols: set[str] = set()
    for path in test_files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _IMPORT_RE.finditer(text):
            for g in m.groups():
                if not g:
                    continue
                # split python "import a, b" / dotted/scoped paths into leaf tokens
                for tok in re.split(r"[ ,]+", g.strip()):
                    tok = tok.split(" as ")[0].strip()
                    leaf = re.split(r"[.:/]+", tok)[-1].strip("\"'<>")
                    if leaf and leaf.isidentifier():
                        symbols.add(leaf)
        for m in _CALL_RE.finditer(text):
            name = m.group(1)
            if name not in _TEST_KEYWORDS and not name.lower().startswith("test"):
                symbols.add(name)
        for m in _MEMBER_RE.finditer(text):
            name = m.group(1)
            if name not in _TEST_KEYWORDS and not name.lower().startswith("test"):
                symbols.add(name)
    return sorted(symbols)


_RUST_INLINE_TEST_MARKER = re.compile(r"#\[(?:test|tokio::test|cfg\(test\))\]")


class PythonAdapter(PythonDependencyDeclarations, LanguageAdapter):
    """Discover and measure Python tests using one declared environment recipe."""

    language = "python"

    test_command: ClassVar[dict] = [
        "python3",
        "-m",
        "pytest",
        "-vv",
    ]  # expose per-test outcomes for passed_ptp

    source_suffixes = (".py",)

    def find_test_files(self, repo_path: Path) -> list[Path]:
        files = super().find_test_files(repo_path)
        contract = declared_unittest_discovery(repo_path)
        if contract:
            import fnmatch

            start = (repo_path / contract["start_dir"]).resolve()
            files.extend(
                path
                for path in iter_repository_files(repo_path)
                if path.suffix == ".py"
                and path.resolve().is_relative_to(start)
                and fnmatch.fnmatch(path.name, contract["pattern"])
            )
        # A declared test helper directory is part of the test payload, not
        # implementation to reconstruct. Do not promote arbitrary import roots
        # (such as src/ or the application package) into retained test code.
        root = repo_path.resolve()
        support_roots = [
            path
            for path in python_test_import_roots(repo_path, files)
            if any(
                re.fullmatch(r"tests?(?:[-_].+)?", part.lower())
                for part in path.relative_to(root).parts
            )
        ]
        if support_roots:
            files.extend(
                path
                for path in iter_repository_files(repo_path)
                if path.suffix == ".py"
                and any(
                    support == path.resolve().parent or support in path.resolve().parents
                    for support in support_roots
                )
            )
        return sorted(set(files))

    def _with_test_import_paths(self, repo_path: Path, command: list[str]) -> list[str]:
        paths = python_test_import_roots(repo_path, self.find_test_files(repo_path))
        if not paths:
            return command
        relative = [str(path.relative_to(repo_path.resolve())) for path in paths]
        prefix = f"export PYTHONPATH={shlex.quote(':'.join(relative))}:${{PYTHONPATH:-}}\n"
        if command[:2] == ["bash", "-lc"]:
            return [*command[:2], prefix + command[2]]
        return ["bash", "-lc", prefix + "exec " + shlex.join(command)]

    def can_narrow_to_budget(self) -> bool:
        """pytest exposes node ids, so ``--deselect`` holds the suite to budget
        -- but only when a budget was configured: ``test_command_for_files``
        emits the plain, unnarrowed command at ``limit <= 0``."""
        return int(getattr(self, "max_measured_tests", 0) or 0) > 0

    def runnable_test_files(
        self,
        repo_path: Path,
        test_files: list[Path],
    ) -> list[Path]:
        contract = declared_unittest_discovery(repo_path)
        if contract:
            import fnmatch

            start = (repo_path / contract["start_dir"]).resolve()
            return [
                path
                for path in test_files
                if path.resolve().is_relative_to(start)
                and fnmatch.fnmatch(path.name, contract["pattern"])
            ]
        configured_testpaths = _pytest_testpaths(repo_path)
        candidates: list[Path] = []
        for path in test_files:
            relative = path.relative_to(repo_path)
            if configured_testpaths and not any(
                relative == root or root in relative.parents for root in configured_testpaths
            ):
                continue
            directory_parts = {part.lower() for part in relative.parts[:-1]}
            if directory_parts & _PYTEST_SUPPORT_DIR_PARTS:
                continue
            if not _PYTEST_STANDARD_FILE_RE.match(relative.name):
                continue
            candidates.append(path)

        unit = [
            path
            for path in candidates
            if {part.lower() for part in path.relative_to(repo_path).parts[:-1]}
            & _PYTEST_UNIT_DIR_PARTS
        ]
        return unit or [
            path
            for path in candidates
            if not (
                {part.lower() for part in path.relative_to(repo_path).parts[:-1]}
                & _PYTEST_EXTERNAL_DIR_PARTS
            )
        ]

    def test_command_for_files(
        self,
        repo_path: Path,
        test_files: list[Path],
    ) -> list[str]:
        contract = declared_unittest_discovery(repo_path)
        if contract:
            return self._with_test_import_paths(
                repo_path,
                unittest_command(
                    contract,
                    int(getattr(self, "max_measured_tests", 0) or 0),
                ),
            )
        selected = self.runnable_test_files(repo_path, test_files)
        relative = [self._rel(repo_path, path) for path in selected]
        if not relative:
            return []
        # Explicit payload paths make generation-time measurement and the final
        # verifier execute the same suite. Only discovery-expanding addopts are
        # removed; unrelated pytest policy remains intact.
        addopts = _filtered_pytest_addopts(repo_path)
        limit = int(getattr(self, "max_measured_tests", 0) or 0)
        if limit <= 0:
            return self._with_test_import_paths(
                repo_path,
                [
                    "python3",
                    "-m",
                    "pytest",
                    "-vv",
                    "--continue-on-collection-errors",
                    "-o",
                    f"addopts={shlex.join(addopts)}",
                    *relative,
                ],
            )
        # Real pytest collection is the only source of truth for node ids:
        # static AST enumeration emits dotted module ids that pytest rejects,
        # and regex parametrize detection misses aliased/dynamic cases.
        # ``--continue-on-collection-errors``: one module that fails to import
        # must not abort the whole run. Every other file still executes and
        # the grader scores passed/expected instead of a flat zero.
        base = shlex.join(
            [
                "python3",
                "-m",
                "pytest",
                "-vv",
                "--continue-on-collection-errors",
                "-o",
                f"addopts={shlex.join(addopts)}",
                *relative,
            ]
        )
        covered = shlex.join(
            [
                "python3",
                "-m",
                "coverage",
                "run",
                "--source=.",
                "-m",
                "pytest",
                "-vv",
                "--continue-on-collection-errors",
                "-o",
                f"addopts={shlex.join(addopts)}",
                *relative,
            ]
        )
        collect = shlex.join(
            [
                "python3",
                "-m",
                "pytest",
                "-q",
                "-o",
                f"addopts={shlex.join(_pytest_collect_addopts(addopts))}",
                *relative,
            ]
        )
        # Round-robin across files so the budget spreads over the repo instead
        # of exhausting one file's deep tail. awk emits the complement (the ids
        # to deselect) directly: a scratch file would be shared mutable state
        # across concurrently built tasks, and would fail open when unwritable.
        roundrobin = (
            "awk -F'::' -v limit=%d '"  # noqa: UP031
            "{f=$1; n[f]++; idx[f,n[f]]=NR; all[NR]=$0; "
            "if(!(f in seen)){seen[f]=1; order[++m]=f}} "
            "END{d=1; c=0; while(c<limit){a=0; for(i=1;i<=m;i++){f=order[i]; "
            "if(d<=n[f]){keep[idx[f,d]]=1; c++; a=1; if(c>=limit) break}} "
            "if(!a) break; d++} "
            "for(r=1;r<=NR;r++) if(!(r in keep)) print all[r]}'" % limit
        )
        return self._with_test_import_paths(
            repo_path,
            [
                "bash",
                "-lc",
                "set -uo pipefail\n"
                f"run=({base})\n"
                'if [ -n "${COVERAGE_FILE:-}" ]; then '
                f"run=({covered}); fi\n"
                f"collect=({collect})\n"
                # Fail closed. A discarded collect exit code makes every collect
                # failure -- bad plugin, unparsed option, collection error -- look
                # exactly like an empty repo, so the budget is skipped and the whole
                # suite runs and reports success. Exit 5 is pytest's "no tests
                # collected", which is a legitimate payload, not a failure.
                'collected_output=$("${collect[@]}" --collect-only)\n'
                "collect_rc=$?\n"
                'if [ "$collect_rc" -ne 0 ] && [ "$collect_rc" -ne 5 ]; then\n'
                '  printf "%s\\n" "$collected_output" >&2\n'
                '  printf "[programgen] test collection failed with exit code %s\\n" '
                '"$collect_rc" >&2\n'
                '  exit "$collect_rc"\n'
                "fi\n"
                'mapfile -t collected < <(printf "%s\\n" "$collected_output" | '
                "sed -n '/::/p' | sed 's/[[:space:]]*$//')\n"
                f'if [ "${{#collected[@]}}" -gt {limit} ]; then\n'
                '  while IFS= read -r id; do run+=("--deselect=$id"); done '
                f'< <(printf "%s\\n" "${{collected[@]}}" | {roundrobin})\n'
                "fi\n"
                '"${run[@]}"; exit $?',
            ],
        )

    def enumerate_tests(self, repo_path: Path, test_files: list[Path]) -> list[str]:
        ids: list[str] = []
        for path in test_files:
            if path.name == "conftest.py":
                continue
            module = self._rel(repo_path, path)[:-3].replace("/", ".")
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
                    ids.append(f"{module}::{node.name}")
                elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    for sub in node.body:
                        if isinstance(sub, ast.FunctionDef) and sub.name.startswith("test"):
                            ids.append(f"{module}::{node.name}::{sub.name}")
        return ids

    _PY_PASS = re.compile(
        r"^(.+?::.+?)\s+PASSED(?:\s+\[\s*\d+%\])?\s*$",
        re.MULTILINE,
    )

    _PY_FAIL_VERBOSE = re.compile(
        r"^(.+?::.+?)\s+FAILED(?:\s+\[\s*\d+%\])?\s*$",
        re.MULTILINE,
    )

    _PY_FAIL_SUMMARY = re.compile(r"^FAILED\s+(\S+::\S+)", re.MULTILINE)

    def provision_command(self, repo_path: Path) -> list[str]:
        """Provision one deterministic Python install contract plus test deps."""
        test_files = self.find_test_files(repo_path)
        contract = infer_python_install_contract(repo_path, test_files)
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
            lock_constraint_bootstrap,
            lock_constraints,
        )

        locked, lock_issues = lock_constraints(repo_path)
        dependencies = self._dependency_inputs(repo_path)
        runtime_requirements = dependencies["runtime_files"]
        declared_test_files = dependencies["test_files"]
        test_dependencies = dependencies["requirements"]
        contract_commands = python_contract_provision_commands(
            contract,
            locked_constraints=locked if not lock_issues else (),
            test_extras=dependencies["extras"],
        )
        install_project: list[str] = []
        if contract.strategy == "editable-install":
            install_project.append(contract_commands.pop())
        cmds = contract_commands
        lock_bootstrap, _lock_issues = lock_constraint_bootstrap(repo_path)
        if lock_bootstrap:
            cmds.insert(0, lock_bootstrap)
        system_packages = self._declared_system_packages(
            repo_path,
            [*runtime_requirements, *declared_test_files],
            [
                *test_dependencies,
                *contract.project_dependencies,
                *contract.build_system_requires,
            ],
        )
        if system_packages:
            packages = " ".join(shlex.quote(package) for package in system_packages)
            cmds.insert(
                0,
                "apt-get update && "
                f"apt-get install -y --no-install-recommends {packages} && "
                "rm -rf /var/lib/apt/lists/*",
            )
        # Dependency files must be installed before editable metadata is built:
        # setup.py/PEP-517 hooks commonly import helpers declared there.
        for req in runtime_requirements:
            cmds.append(f"python3 -m pip install -r {shlex.quote(req)}")
        constraint_options = "".join(
            f" -c {shlex.quote(path)}" for path in dependencies["constraint_files"]
        )
        if declared_test_files:
            file_options = "".join(f" -r {shlex.quote(path)}" for path in declared_test_files)
            cmds.append(
                _pip_install_with_fallback(
                    constraint_options,
                    [f"-r {shlex.quote(path)}" for path in declared_test_files],
                    label="test requirement file",
                    batch=f"python3 -m pip install{constraint_options}{file_options}",
                )
            )
        plugin_specs = [
            spec
            for spec in pytest_plugin_requirements(repo_path, test_files)
            if _canonical_requirement_name(spec)
            not in {
                _canonical_requirement_name(existing)
                for existing in (*test_dependencies, *contract.project_dependencies)
            }
        ]
        if test_dependencies or plugin_specs:
            all_specs = list(dict.fromkeys((*test_dependencies, *plugin_specs)))
            specs = " ".join(shlex.quote(spec) for spec in all_specs)
            cmds.append(
                _pip_install_with_fallback(
                    constraint_options,
                    [shlex.quote(spec) for spec in all_specs],
                    label="test requirement",
                    batch=f"python3 -m pip install{constraint_options} {specs}",
                )
            )
        # Install the local project exactly once. The local backend owns runtime
        # metadata, including legacy setup.py and
        # Poetry declarations. Test extras/groups remain expanded above.
        cmds.extend(install_project)
        cmds.append(f"python3 -m pip install{constraint_options} pytest coverage")
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
            wrap_pip_commands,
        )

        cmds = [
            wrap_pip_commands(command)
            if not command.startswith("programgen_pip_install ")
            else command
            for command in cmds
        ]
        # The local install command scopes SCM fallback versions to the candidate
        # itself. Exporting them here changes third-party sdist metadata too
        # (for example black==20.8b1 becomes 0.0.0 and fails pip resolution).
        script = "set -e\n" + "\n".join(cmds)
        return ["bash", "-lc", script]

    def parse_passed_tests(self, output: str) -> list[str]:
        measured = parse_unittest_result(output)
        if measured is not None:
            return measured["passed"]
        return self._PY_PASS.findall(output)

    def parse_failed_tests(self, output: str) -> list[str]:
        measured = parse_unittest_result(output)
        if measured is not None:
            return measured["failed"] + measured["errors"]
        verbose = self._PY_FAIL_VERBOSE.findall(output)
        return verbose if verbose else self._PY_FAIL_SUMMARY.findall(output)


class RustAdapter(LanguageAdapter):
    language = "rust"
    test_command: ClassVar[dict] = ["cargo", "test"]
    source_suffixes = (".rs",)
    inline_test_marker = _RUST_INLINE_TEST_MARKER

    _TEST_FN = re.compile(r"#\[(?:test|tokio::test|cfg\(test\))\]")
    _FN = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)")

    def enumerate_tests(self, repo_path: Path, test_files: list[Path]) -> list[str]:
        ids: list[str] = []
        for path in test_files:
            rel = self._rel(repo_path, path)
            module = rel[:-3].replace("/", "::")
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for i, line in enumerate(lines):
                if self._TEST_FN.search(line):
                    for j in range(i + 1, min(i + 4, len(lines))):
                        m = self._FN.search(lines[j])
                        if m:
                            ids.append(f"{module}::{m.group(1)}")
                            break
        return ids

    def test_payloads(self, repo_path: Path, test_files: list[Path]) -> list[tuple[str, str]]:
        """Rust tests are usually inline `#[cfg(test)] mod tests {..}`. Extract only
        those blocks into sidecar files so the test_patch re-adds tests WITHOUT
        leaking the surrounding implementation."""
        out: list[tuple[str, str]] = []
        for path in test_files:
            text = path.read_text(encoding="utf-8", errors="replace")
            block = _extract_cfg_test_block(text)
            rel = self._rel(repo_path, path)
            if "tests" in path.parts and block is None:
                out.append((rel, text))  # dedicated integration test file
            elif block:
                sidecar = rel.removesuffix(".rs") + RUST_TEST_SIDECAR_SUFFIX
                out.append((sidecar, _rename_rust_test_module(block, rel)))
        return out

    _RUST_PASS = re.compile(r"^test\s+(\S+)\s+\.\.\.\s+ok\s*$", re.MULTILINE)

    def provision_command(self, repo_path: Path) -> list[str]:
        return ["cargo", "fetch"]

    def test_command_for(self, repo_path: Path) -> list[str]:
        return self.offline_test_command

    @property
    def offline_test_command(self) -> list[str]:
        return [*self.test_command, "--offline"]

    def parse_passed_tests(self, output: str) -> list[str]:
        return self._RUST_PASS.findall(output)


class NodeAdapter(LanguageAdapter):
    source_suffixes = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")

    def _package(self, repo_path: Path) -> dict:
        path = repo_path / "package.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _manager(self, repo_path: Path) -> str:
        package_manager = str(self._package(repo_path).get("packageManager") or "").lower()
        if package_manager.startswith("pnpm@") or (repo_path / "pnpm-lock.yaml").is_file():
            return "pnpm"
        if package_manager.startswith("yarn@") or (repo_path / "yarn.lock").is_file():
            return "yarn"
        return "npm"

    def test_command_for(self, repo_path: Path) -> list[str]:
        scripts = self._package(repo_path).get("scripts")
        if not isinstance(scripts, dict) or not str(scripts.get("test") or "").strip():
            return []
        manager = self._manager(repo_path)
        # Preserve the complete declared target list. Only unwrap a single
        # framework invocation; compound scripts and workspaces retain npm test.
        import shlex

        script = str(scripts["test"]).strip()
        # Coverage launchers do not define the test targets. Preserve all argv
        # after the actual framework while avoiding unrelated coverage floors.
        if not re.search(r"[;&|<>`$\n]", script):
            proxied = shlex.split(script)
            if proxied and proxied[0] in {"nyc", "c8"}:
                index = next(
                    (
                        index
                        for index, item in enumerate(proxied)
                        if item in {"jest", "vitest", "mocha", "ava", "tap"}
                    ),
                    None,
                )
                if index is not None:
                    script = shlex.join(proxied[index:])
        if not re.search(r"[;&|<>`$\n]", script):
            argv = shlex.split(script)
            if argv and argv[0] in {"jest", "vitest", "mocha", "ava", "tap"}:
                if argv[0] == "vitest" and "run" not in argv:
                    argv.insert(1, "run")
                if argv[0] == "jest":
                    argv += ["--runInBand", "--watch=false", "--coverage=false"]
                command = ["node_modules/.bin/" + argv[0], *argv[1:]]
                if argv[0] == "ava" and "--tap" not in command:
                    command.append("--tap")
                if argv[0] == "mocha":
                    command += ["--reporter", "json"]
                    source = Path(__file__).with_name("test_reports.py").read_text()
                    command = [
                        "python3",
                        "-c",
                        source,
                        json.dumps({"command": command, "reports": [], "format": "mocha-json"}),
                    ]
                if str(scripts.get("build") or "").strip():
                    return [
                        "bash",
                        "-c",
                        "set -e\n"
                        + shlex.join([manager, "run", "build"])
                        + "\nexec "
                        + shlex.join(command),
                    ]
                return command
        return [manager, "test"]

    def provision_command(self, repo_path: Path) -> list[str]:
        manager = self._manager(repo_path)
        if manager == "pnpm":
            install = "corepack enable && pnpm install --frozen-lockfile"
        elif manager == "yarn":
            install = "corepack enable && yarn install --immutable"
        elif (repo_path / "package-lock.json").is_file() or (
            repo_path / "npm-shrinkwrap.json"
        ).is_file():
            install = "npm ci --include=dev"
        else:
            install = "npm install --include=dev"
        return ["bash", "-lc", "set -e\n" + install]


class JavaAdapter(LanguageAdapter):
    language = "java"
    source_suffixes = (".java", ".kt")

    def find_test_files(self, repo_path: Path) -> list[Path]:
        return sorted(
            path
            for suffix in self.source_suffixes
            for path in repo_path.rglob("*" + suffix)
            if not _skip(path)
            and (
                "src/test" in path.as_posix()
                or re.match(r"(?:Test.+|.+Tests?|.+IT)\.(?:java|kt)$", path.name)
            )
        )

    def _runner(self, repo_path: Path) -> list[str]:
        if (repo_path / "pom.xml").is_file():
            return ["bash", "./mvnw"] if (repo_path / "mvnw").is_file() else ["mvn"]
        return ["bash", "./gradlew"] if (repo_path / "gradlew").is_file() else ["gradle"]

    def provision_command(self, repo_path: Path) -> list[str]:
        import shlex

        runner = self._runner(repo_path)
        if (repo_path / "pom.xml").is_file():
            # Surefire chooses providers lazily; go-offline alone does not fetch
            # them. Warm the real suite without making its warm-up verdict the
            # admission decision. The separate offline run counts every failure.
            command = [
                *runner,
                "-B",
                "-Dmaven.test.failure.ignore=true",
                "dependency:go-offline",
                "test",
            ]
        else:
            command = [*runner, "--no-daemon", "test"]
        prefetch = ""
        if not (repo_path / "pom.xml").is_file():
            init = "gradle.projectsEvaluated { gradle.rootProject.allprojects { p -> p.configurations.findAll { it.canBeResolved }.each { it.resolve() }; p.tasks.withType(org.gradle.api.tasks.testing.Test).configureEach { ignoreFailures = true } } }"
            prefetch = (
                "printf '%s' " + shlex.quote(init) + " > /tmp/programgen-gradle-prefetch.gradle\n"
            )
            command += ["--init-script", "/tmp/programgen-gradle-prefetch.gradle"]
        return [
            "bash",
            "-c",
            "set -e\nmkdir -p /root/.m2 /root/.gradle/caches/modules-2 /root/.gradle/wrapper /root/.gradle/jdks\n"
            + prefetch
            + shlex.join(command),
        ]

    def test_command_for(self, repo_path: Path) -> list[str]:
        import json

        runner = self._runner(repo_path)
        maven = (repo_path / "pom.xml").is_file()
        command = (
            [*runner, "-B", "-o", "test"]
            if maven
            else [*runner, "--offline", "--no-daemon", "test", "--rerun-tasks"]
        )
        report = (
            "**/target/surefire-reports/TEST-*.xml"
            if maven
            else "**/build/test-results/test/TEST-*.xml"
        )
        source = Path(__file__).with_name("test_reports.py").read_text()
        return [
            "python3",
            "-c",
            source,
            json.dumps({"command": command, "reports": [report], "format": "junit"}),
        ]


class JavascriptAdapter(NodeAdapter):
    language = "javascript"


class TypescriptAdapter(NodeAdapter):
    language = "typescript"


class GoAdapter(LanguageAdapter):
    language = "go"
    test_command: ClassVar[dict] = ["go", "test", "./..."]
    source_suffixes = (".go",)

    def test_command_for_files(self, repo_path: Path, test_files: list[Path]) -> list[str]:
        # Go runs the whole suite. This selection hook is shared by measurement
        # and payload collection, so both use the same per-test accounting.
        del repo_path, test_files
        script = Path(__file__).with_name("go_tests.py").read_text(encoding="utf-8")
        return ["python3", "-c", script]

    def provision_command(self, repo_path: Path) -> list[str]:
        return ["go", "mod", "download"] if (repo_path / "go.mod").is_file() else ["true"]


class NativeAdapter(LanguageAdapter):
    def __init__(self, *, max_measured_tests: int | None = None):
        super().__init__(max_measured_tests=max_measured_tests)
        self.build_profile = native_build_profile(self.language)

    def test_command_for(self, repo_path: Path) -> list[str]:
        native = native_build_profile(self.language)
        cmake_flags = " ".join(native["cmake_flags"])
        meson_flags = " ".join(native["meson_flags"])
        exports = _native_export_line(native)
        if (repo_path / "CMakeLists.txt").is_file():
            script = f"""set -e
{exports}
rm -rf .programgen-build
cmake -S . -B .programgen-build -DBUILD_TESTING=ON {cmake_flags}
cmake --build .programgen-build -j2
ctest --test-dir .programgen-build --output-on-failure"""
            return ["bash", "-lc", script]
        if (repo_path / "meson.build").is_file():
            script = f"""set -e
{exports}
if [ -d .programgen-build ]; then
  meson setup --reconfigure .programgen-build {meson_flags}
else
  meson setup .programgen-build {meson_flags}
fi
meson compile -C .programgen-build -j2
meson test -C .programgen-build --print-errorlogs"""
            return ["bash", "-lc", script]
        makefile = next(
            (
                repo_path / name
                for name in ("Makefile", "makefile", "GNUmakefile")
                if (repo_path / name).is_file()
            ),
            None,
        )
        if makefile is not None:
            content = makefile.read_text(encoding="utf-8", errors="replace")
            target = next(
                (
                    name
                    for name in ("test", "tests", "check", "test-all")
                    if re.search(rf"(?m)^{re.escape(name)}[ \t]*:", content)
                ),
                None,
            )
            if target is not None:
                return [
                    "bash",
                    "-lc",
                    f"""set -e
{exports}
make -j2
make {target}""",
                ]
        return []

    def provision_command(self, repo_path: Path) -> list[str]:
        native = native_build_profile(self.language)
        cmake_flags = " ".join(native["cmake_flags"])
        exports = _native_export_line(native)
        if (repo_path / "CMakeLists.txt").is_file():
            return [
                "bash",
                "-lc",
                f"""set -e
{exports}
rm -rf .programgen-build
cmake -S . -B .programgen-build -DBUILD_TESTING=ON {cmake_flags}
cmake --build .programgen-build -j2""",
            ]
        if (repo_path / "meson.build").is_file():
            return [
                "bash",
                "-lc",
                f"""set -e
{exports}
meson setup .programgen-build {" ".join(native["meson_flags"])}
meson compile -C .programgen-build -j2""",
            ]
        return ["bash", "-lc", f"set -e\n{exports}\nmake -j2"]


def _native_export_line(native: dict[str, object]) -> str:
    """Render native compiler/flag settings as shell-safe exports.

    ``shlex.quote('CFLAGS=-std=c11 -Wno-error')`` quotes the assignment's
    *name* and therefore turns it into a command token.  Quote only the value
    after the first ``=`` so whitespace remains part of one environment value.
    The explicit CC/CXX exports also make direct script execution
    independent of Dockerfile ``ENV`` inheritance.
    """
    assignments = [
        f"CC={shlex.quote(str(native['c_compiler']))}",
        f"CXX={shlex.quote(str(native['cxx_compiler']))}",
    ]
    for raw in native.get("make_variables", []):
        key, sep, value = str(raw).partition("=")
        if not sep or key in {"CC", "CXX"}:
            continue
        assignments.append(f"{key}={shlex.quote(value)}")
    return "export " + " ".join(assignments)


class CAdapter(NativeAdapter):
    language = "c"
    source_suffixes = (".c", ".h")


class CppAdapter(NativeAdapter):
    language = "cpp"
    source_suffixes = (".cc", ".cpp", ".cxx", ".h", ".hpp")


class MixedAdapter(NativeAdapter):
    language = "mixed"
    source_suffixes = (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp")


_ADAPTERS = {
    "python": PythonAdapter,
    "rust": RustAdapter,
    "javascript": JavascriptAdapter,
    "typescript": TypescriptAdapter,
    "go": GoAdapter,
    "java": JavaAdapter,
    "c": CAdapter,
    "cpp": CppAdapter,
    "c++": CppAdapter,
    "mixed": MixedAdapter,
}


def get_adapter(
    profile: ProjectProfile,
    repo_path: Path | None = None,
    *,
    max_measured_tests: int | None = None,
) -> LanguageAdapter:
    cls = _ADAPTERS.get(profile.language)
    if cls is not None:
        return cls(max_measured_tests=max_measured_tests)
    adapter = LanguageAdapter(max_measured_tests=max_measured_tests)
    adapter.language = profile.language or "generic"
    cmd = _DEFAULT_TEST_COMMANDS.get(profile.language)
    if cmd:
        adapter.test_command = cmd
    return adapter


_DEFAULT_TEST_COMMANDS = {
    "go": ["go", "test", "./..."],
    "javascript": ["npm", "test"],
    "typescript": ["npm", "test"],
    "java": ["mvn", "-q", "test"],
    "c": ["ctest"],
    "cpp": ["ctest"],
}


def _extract_cfg_test_block(text: str) -> str | None:
    """Return the `#[cfg(test)] mod ... { ... }` block (brace-matched) or None."""
    idx = text.find("#[cfg(test)]")
    if idx == -1:
        return None
    brace = text.find("{", idx)
    if brace == -1:
        return None
    depth = 0
    for i in range(brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[idx : i + 1]
    return text[idx:]


def _rename_rust_test_module(block: str, relative_path: str) -> str:
    """Give an injected inline-test module a deterministic collision-free name."""
    digest = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:10]
    module_name = f"programgen_hidden_tests_{digest}"
    return re.sub(
        r"(#\[cfg\(test\)\]\s*(?:#\[[^\]]+\]\s*)*mod\s+)[A-Za-z_][A-Za-z0-9_]*",
        rf"\g<1>{module_name}",
        block,
        count=1,
    )


def declared_unittest_discovery(repo: Path) -> dict | None:
    import yaml

    found = []
    root = repo.resolve()
    for path in sorted((root / ".github/workflows").glob("*")):
        if path.suffix not in {".yaml", ".yml"} or path.is_symlink():
            continue
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            continue
        for job in data["jobs"].values():
            if not isinstance(job, dict) or re.search(
                r"windows|macos", str(job.get("runs-on", "")), re.I
            ):
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                    continue
                if "unittest" in step["run"] and re.search(
                    r"(?m)^\s*(?:cd|pushd|source|export)\s|^\s*\.\s", step["run"]
                ):
                    return None
                for line in step["run"].splitlines():
                    try:
                        tokens = shlex.split(line, comments=True)
                    except ValueError:
                        if "unittest" in line:
                            return None
                        continue
                    if not tokens:
                        continue
                    # Installing pytest does not select pytest as the runner.
                    if tokens[0] in {"pytest", "tox", "nox"} or tokens[:3] in (
                        ["python", "-m", "pytest"],
                        ["python3", "-m", "pytest"],
                    ):
                        return None
                    if "unittest" not in tokens:
                        continue
                    if (
                        tokens[:4]
                        not in (
                            ["python", "-m", "unittest", "discover"],
                            ["python3", "-m", "unittest", "discover"],
                        )
                        or step.get("if")
                        or step.get("working-directory")
                        or data.get("defaults")
                        or job.get("defaults")
                    ):
                        return None
                    values = dict(start_dir=".", pattern="test*.py", top_level_dir=None)
                    positional = []
                    index = 4
                    while index < len(tokens):
                        token = tokens[index]
                        index += 1
                        if token in {"-v", "--verbose", "-q", "--quiet"}:
                            continue
                        options = {
                            "-s": "start_dir",
                            "--start-directory": "start_dir",
                            "-p": "pattern",
                            "--pattern": "pattern",
                            "-t": "top_level_dir",
                            "--top-level-directory": "top_level_dir",
                        }
                        option, separator, argument = token.partition("=")
                        if option in options:
                            if not separator:
                                if index >= len(tokens):
                                    return None
                                argument = tokens[index]
                                index += 1
                            values[options[option]] = argument
                        elif token.startswith("-") or re.search(r"[$`;&|<>]", token):
                            return None
                        else:
                            positional.append(token)
                    if len(positional) > 3:
                        return None
                    for key, value in zip(
                        ("start_dir", "pattern", "top_level_dir"), positional, strict=False
                    ):
                        if (
                            values[key]
                            != {
                                "start_dir": ".",
                                "pattern": "test*.py",
                                "top_level_dir": None,
                            }[key]
                        ):
                            return None
                        values[key] = value
                    pattern = values["pattern"]
                    if (
                        not pattern
                        or "/" in pattern
                        or "\\" in pattern
                        or re.search(r"[$`;&|<>]", pattern)
                    ):
                        return None
                    # Retain only ordinary test filenames in the closed-book
                    # payload; a broad source glob needs a separate contract.
                    if not (
                        (pattern.startswith("test") and pattern.endswith(".py"))
                        or pattern.endswith("_test.py")
                    ):
                        return None
                    for key in ("start_dir", "top_level_dir"):
                        value = values[key]
                        if value is None:
                            continue
                        if re.search(r"[$`;&|<>]", value):
                            return None
                        directory = (root / value).resolve()
                        if not directory.is_relative_to(root) or not directory.is_dir():
                            return None
                        values[key] = directory.relative_to(root).as_posix()
                    found.append(values)
    if not found or any(value != found[0] for value in found[1:]):
        return None
    return found[0]


RUNNER_SOURCE = """import json, os, sys, unittest
from collections import defaultdict

contract = json.loads(sys.argv[1])
limit = int(sys.argv[2])
coverage = None
if os.environ.get('COVERAGE_FILE'):
    from coverage import Coverage
    coverage = Coverage(source=['.'])
    coverage.start()

class Result(unittest.TextTestResult):
    outcomes = None
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}
    def record(self, test, outcome):
        identity = 'unittest::' + test.id()
        self.outcomes[identity] = outcome
        status = {'passed': 'PASSED', 'failed': 'FAILED', 'errors': 'ERROR', 'skipped': 'SKIPPED'}[outcome]
        print('\\n' + identity + ' ' + status, flush=True)
    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, 'passed')
    def addFailure(self, test, error):
        super().addFailure(test, error)
        self.record(test, 'failed')
    def addError(self, test, error):
        super().addError(test, error)
        self.record(test, 'errors')
    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record(test, 'skipped')
    def addExpectedFailure(self, test, error):
        super().addExpectedFailure(test, error)
        self.record(test, 'skipped')
    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.record(test, 'failed')
    def addSubTest(self, test, subtest, error):
        super().addSubTest(test, subtest, error)
        if error is not None:
            self.record(test, 'failed' if issubclass(error[0], test.failureException) else 'errors')

def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item

try:
    loader = unittest.TestLoader()
    suite = loader.discover(**contract)
    if loader.errors:
        for error in loader.errors:
            print(error, file=sys.stderr)
        print('[programgen] test collection failed with exit code 2', file=sys.stderr)
        raise SystemExit(2)
    tests = list(flatten(suite))
    if len({test.id() for test in tests}) != len(tests):
        raise RuntimeError('duplicate unittest identities cannot be measured independently')
    if limit > 0 and len(tests) > limit:
        groups = defaultdict(list)
        for index, test in enumerate(tests):
            groups[type(test).__module__].append(index)
        selected, depth = [], 0
        while len(selected) < limit:
            for indices in groups.values():
                if depth < len(indices):
                    selected.append(indices[depth])
                    if len(selected) == limit:
                        break
            depth += 1
        tests = [tests[index] for index in sorted(selected)]
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2, resultclass=Result).run(unittest.TestSuite(tests))
    payload = {name: sorted(identity for identity, value in result.outcomes.items() if value == name)
               for name in ('passed', 'failed', 'errors', 'skipped')}
    print('PROGRAMGEN_UNITTEST_RESULT=' + json.dumps(payload), flush=True)
    print('%d passed, %d failed, %d errors, %d skipped' % tuple(len(payload[name]) for name in ('passed', 'failed', 'errors', 'skipped')), flush=True)
    measured = sum(len(payload[name]) for name in ('passed', 'failed', 'errors'))
    raise SystemExit(5 if not measured else 0 if result.wasSuccessful() else 1)
finally:
    if coverage:
        coverage.stop()
        coverage.save()
"""


def unittest_command(contract: dict, limit: int) -> list[str]:
    return [
        "bash",
        "-lc",
        "exec "
        + shlex.join(
            [
                "python3",
                "-c",
                RUNNER_SOURCE,
                json.dumps(contract, sort_keys=True),
                str(limit),
            ]
        ),
    ]


def parse_unittest_result(output: str) -> dict | None:
    matches = re.findall(r"^PROGRAMGEN_UNITTEST_RESULT=(.+)$", output, re.M)
    if not matches:
        return None
    try:
        value = json.loads(matches[-1])
    except ValueError:
        return None
    if not isinstance(value, dict) or set(value) != {
        "passed",
        "failed",
        "errors",
        "skipped",
    }:
        return None
    if any(
        not isinstance(items, list) or any(not isinstance(item, str) or not item for item in items)
        for items in value.values()
    ):
        return None
    identities = [item for items in value.values() for item in items]
    return value if len(identities) == len(set(identities)) else None
