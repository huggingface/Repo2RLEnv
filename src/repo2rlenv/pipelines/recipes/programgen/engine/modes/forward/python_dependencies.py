# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward python_dependencies."""

from __future__ import annotations

import ast
import base64
import configparser
import re
import shlex
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from packaging.requirements import InvalidRequirement, Requirement

HELPER_PATH = "/tmp/programgen-pip-compat-v1.py"


INSTALLER_SOURCE = """import os
from pathlib import Path
import subprocess
import sys
import tempfile

def constrained_build_install(command, run):
    constraint = os.environ.get('PROGRAMGEN_BUILD_CONSTRAINT')
    if not constraint or '--no-build-isolation' in command:
        return None
    if sys.version_info[:2] < (3, 9):
        print('[programgen] isolated build constraints require Python >=3.9', flush=True)
        return 1
    # A dedicated installer controls PEP 517 build dependencies only. It does
    # not upgrade pip/setuptools in the measured project's runtime environment.
    with tempfile.TemporaryDirectory(prefix='programgen-build-installer-') as directory:
        runner = str(Path(directory) / 'bin' / 'python')
        for setup in ([sys.executable, '-m', 'venv', directory],
                      [runner, '-m', 'pip', 'install', '--no-cache-dir', 'pip==25.3']):
            result = run(setup)
            if result.returncode:
                return result.returncode
        if command[:4] != [sys.executable, '-m', 'pip', 'install'] and command[:4] != ['python3', '-m', 'pip', 'install']:
            print('[programgen] unsupported constrained installer command', flush=True)
            return 1
        target = [runner, '-m', 'pip', '--python', sys.executable, 'install',
                  '--build-constraint', constraint] + command[4:]
        return run(target).returncode

def install(command, run=subprocess.run):
    for variable in ('PROGRAMGEN_RUNTIME_CONSTRAINT', 'PROGRAMGEN_RUNTIME_REPAIR_CONSTRAINT'):
        runtime_constraint = os.environ.get(variable)
        if runtime_constraint:
            command = list(command) + ['-c', runtime_constraint]
    constrained = constrained_build_install(command, run)
    if constrained is not None:
        return constrained
    result = run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    output = result.stdout or ''
    sys.stdout.write(output)
    sys.stdout.flush()
    if result.returncode == 0:
        return 0
    legacy = 'invalid metadata' in output.lower() and 'please use pip<24.1' in output.lower()
    if not legacy or not (3, 8) <= sys.version_info[:2] <= (3, 12):
        return result.returncode
    print('[programgen] legacy distribution metadata: retrying the unchanged requirements with pip<24.1', flush=True)
    changed = run([sys.executable, '-m', 'pip', 'install', 'pip<24.1'])
    if changed.returncode:
        return changed.returncode
    return run(command).returncode

if __name__ == '__main__':
    raise SystemExit(install(sys.argv[1:]))
"""


def pip_compat_bootstrap() -> str:
    payload = base64.b64encode(INSTALLER_SOURCE.encode()).decode()
    writer = (
        "import base64; from pathlib import Path; "
        f"Path({HELPER_PATH!r}).write_bytes(base64.b64decode({payload!r}))"
    )
    return (
        f"python3 -I -c {shlex.quote(writer)}\n"
        f'programgen_pip_install() {{ python3 -I {HELPER_PATH} "$@"; }}\n'
        "export -f programgen_pip_install"
    )


def wrap_pip_commands(command: str) -> str:
    return re.sub(
        r"(?<!programgen_pip_install )python3 -m pip install",
        "programgen_pip_install python3 -m pip install",
        command,
    )


_PYTEST_STANDARD_FILE_RE = re.compile(r"^(?:test_.*|.*_test)\.py$", re.IGNORECASE)


_PYTEST_SUPPORT_DIR_PARTS = {
    "test-tools",
    "test_tools",
    "data",
    "fixtures",
    "fixture",
    "resources",
    "samples",
    "testdata",
    "test_files",
}


_PYTEST_EXTERNAL_DIR_PARTS = {
    "acceptance",
    "e2e",
    "integration",
    "integrations",
    "live",
    "network",
    "system",
}


_PYTEST_UNIT_DIR_PARTS = {"unit", "unit_tests", "unittests"}


_PYTEST_DISCOVERY_EXPANDING_OPTIONS = {
    "--doctest-modules",
    "--pyargs",
}


_PYTEST_HARNESS_VALUE_OPTIONS = {
    "-n",
    "--cov",
    "--cov-config",
    "--cov-context",
    "--cov-fail-under",
    "--cov-report",
    "--dist",
    "--numprocesses",
}


_PYTEST_HARNESS_FLAG_OPTIONS = {
    "--cov-append",
    "--cov-branch",
    "--cov-reset",
    "--no-cov",
}


_PYTEST_VERBOSITY_WORD_FLAGS = {"--verbose", "--quiet"}


_PYTEST_VALUE_SHORT_OPTS = frozenset("kmnprcoW")


def _raw_pytest_addopts(repo_path: Path) -> list[str]:
    """The repository's declared pytest ``addopts`` tokens, unfiltered."""
    raw: str | list[str] | None = None
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        tool = data.get("tool") if isinstance(data, dict) else None
        pytest = tool.get("pytest") if isinstance(tool, dict) else None
        ini = pytest.get("ini_options") if isinstance(pytest, dict) else None
        if isinstance(ini, dict):
            candidate = ini.get("addopts")
            if isinstance(candidate, (str, list)):
                raw = candidate
    if raw is None:
        for name, section in (
            ("pytest.ini", "pytest"),
            ("setup.cfg", "tool:pytest"),
            ("tox.ini", "pytest"),
        ):
            path = repo_path / name
            if not path.is_file():
                continue
            parser = configparser.ConfigParser()
            try:
                parser.read(path, encoding="utf-8")
            except (OSError, configparser.Error):
                continue
            if parser.has_option(section, "addopts"):
                raw = parser.get(section, "addopts", raw=True)
                break
    try:
        return [str(value) for value in raw] if isinstance(raw, list) else shlex.split(raw or "")
    except ValueError:
        return []


def _pytest_ini_options(repo_path: Path) -> dict[str, str]:
    """Flat ``[pytest]`` / ``[tool.pytest.ini_options]`` keys (values as text)."""
    options: dict[str, str] = {}
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        tool = data.get("tool") if isinstance(data, dict) else None
        pytest = tool.get("pytest") if isinstance(tool, dict) else None
        ini = pytest.get("ini_options") if isinstance(pytest, dict) else None
        if isinstance(ini, dict):
            options.update({str(k): str(v) for k, v in ini.items()})
    for name, section in (
        ("pytest.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
        ("tox.ini", "pytest"),
    ):
        path = repo_path / name
        if not path.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(path, encoding="utf-8")
        except (OSError, configparser.Error):
            continue
        if parser.has_section(section):
            for key, value in parser.items(section):
                options.setdefault(key, value)
    return options


_PYTEST_PLUGIN_SIGNALS: dict[
    str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
] = {
    "pytest-cov": (("--cov", "--no-cov"), (), ("pytest_cov",), ()),
    "pytest-asyncio": (
        ("--asyncio-mode",),
        ("asyncio_mode", "asyncio_default_fixture_loop_scope"),
        ("pytest_asyncio",),
        ("pytest.mark.asyncio",),
    ),
    "pytest-django": (
        ("--reuse-db", "--create-db", "--ds", "--no-migrations", "--migrations"),
        ("django_settings_module", "django_find_project"),
        ("pytest_django",),
        ("pytest.mark.django_db", "django_db", "settings", "rf", "admin_client"),
    ),
    "pytest-mock": (
        (),
        ("mock_use_standalone_module", "mock_traceback_monkeypatch"),
        ("pytest_mock",),
        ("mocker",),
    ),
    "pytest-timeout": (
        ("--timeout", "--session-timeout"),
        ("timeout", "timeout_method", "timeout_func_only"),
        ("pytest_timeout",),
        ("pytest.mark.timeout",),
    ),
    "pytest-xdist": ((), (), ("xdist", "pytest_xdist"), ()),
    "pytest-benchmark": (
        ("--benchmark",),
        (),
        ("pytest_benchmark",),
        ("benchmark", "pytest.mark.benchmark"),
    ),
    "pytest-randomly": (("-p no:randomly", "--randomly"), (), ("pytest_randomly",), ()),
    "pytest-rerunfailures": (
        ("--reruns",),
        (),
        ("pytest_rerunfailures",),
        ("pytest.mark.flaky",),
    ),
    "pytest-env": ((), ("env",), ("pytest_env",), ()),
    "pytest-freezegun": ((), (), ("pytest_freezegun",), ("freezer",)),
    "pytest-httpserver": ((), (), ("pytest_httpserver",), ("httpserver",)),
    "pytest-httpx": ((), (), ("pytest_httpx",), ("httpx_mock",)),
    "pytest-lazy-fixture": ((), (), ("pytest_lazyfixture",), ("pytest.lazy_fixture",)),
    "pytest-order": ((), (), ("pytest_order",), ("pytest.mark.order",)),
    "pytest-dependency": ((), (), ("pytest_dependency",), ("pytest.mark.dependency",)),
    "pytest-recording": ((), (), ("pytest_recording",), ("pytest.mark.vcr",)),
    "pytest-regressions": (
        (),
        (),
        ("pytest_regressions",),
        ("data_regression", "file_regression", "num_regression"),
    ),
    "pytest-subtests": ((), (), ("pytest_subtests",), ("subtests",)),
    "pytest-snapshot": ((), (), ("pytest_snapshot",), ()),
    "pytest-socket": (
        ("--disable-socket", "--allow-hosts"),
        (),
        ("pytest_socket",),
        (),
    ),
    "pytest-check": ((), (), ("pytest_check",), ()),
    "pytest-datadir": ((), (), ("pytest_datadir",), ("datadir", "shared_datadir")),
    "pytest-cases": ((), (), ("pytest_cases",), ()),
    "pytest-bdd": ((), ("bdd_features_base_dir",), ("pytest_bdd",), ()),
    "pytest-trio": (
        ("--trio-mode",),
        ("trio_mode",),
        ("pytest_trio",),
        ("pytest.mark.trio",),
    ),
    "anyio": ((), (), (), ("pytest.mark.anyio", "anyio_backend")),
    "pytest-aiohttp": ((), (), ("pytest_aiohttp",), ("aiohttp_client",)),
    "pytest-qt": ((), ("qt_api",), ("pytestqt", "pytest_qt"), ("qtbot",)),
    "pytest-flask": ((), (), ("pytest_flask",), ()),
    "pytest-localserver": ((), (), ("pytest_localserver",), ("httpserver",)),
    "pytest-postgresql": ((), (), ("pytest_postgresql",), ("postgresql",)),
    "pytest-mypy-plugins": ((), (), ("pytest_mypy_plugins",), ()),
    "pytest-playwright": ((), (), ("pytest_playwright",), ("page",)),
    "hypothesis": ((), (), ("hypothesis",), ()),
    "freezegun": ((), (), ("freezegun",), ()),
    "responses": ((), (), ("responses",), ()),
    "requests-mock": ((), (), ("requests_mock",), ("requests_mock",)),
    "aioresponses": ((), (), ("aioresponses",), ()),
    "respx": ((), (), ("respx",), ("respx_mock",)),
    "time-machine": ((), (), ("time_machine",), ()),
    "syrupy": ((), (), ("syrupy",), ("snapshot",)),
    "parameterized": ((), (), ("parameterized",), ()),
    "mock": ((), (), ("mock",), ()),
    "six": ((), (), ("six",), ()),
    "testfixtures": ((), (), ("testfixtures",), ()),
    "factory-boy": ((), (), ("factory",), ()),
    "Faker": ((), (), ("faker",), ()),
    "httpretty": ((), (), ("httpretty",), ()),
    "pyfakefs": ((), (), ("pyfakefs",), ("fs",)),
}


_PYTEST_PLUGIN_SCAN_LIMIT = 200_000


def _local_pytest_module(repo_path: Path, module: str) -> Path | None:
    """Resolve local plugin/helper modules without importing repository code."""
    if not re.fullmatch(r"\w+(?:\.\w+)*", module):
        return None
    relative = Path(*module.split("."))
    root = repo_path.resolve()
    for base in (root, root / "src"):
        for path in (base / relative.with_suffix(".py"), base / relative / "__init__.py"):
            if path.is_file() and path.resolve().is_relative_to(root):
                return path.resolve()
    return None


def _pytest_local_fixtures(repo_path: Path, paths: Iterable[Path]) -> tuple[set[str], set[str]]:
    """Fixtures/options supplied by local plugins, including imported helpers."""
    pending = list(paths)
    seen: set[Path] = set()
    fixtures: set[str] = set()
    options: set[str] = set()
    budget = _PYTEST_PLUGIN_SCAN_LIMIT
    while pending and budget > 0:
        path = pending.pop().resolve()
        if path in seen or not path.is_file() or not path.is_relative_to(repo_path.resolve()):
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            budget -= len(text)
            tree = ast.parse(text)
        except (OSError, SyntaxError):
            continue
        fixture_aliases = {"fixture", "yield_fixture"}
        pytest_aliases = {"pytest"}
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name)
                    if alias.name == "pytest":
                        pytest_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    parent = path.parent
                    for _ in range(node.level - 1):
                        parent = parent.parent
                    try:
                        package = parent.relative_to(repo_path.resolve()).parts
                    except ValueError:
                        continue
                    if package[:1] == ("src",):
                        package = package[1:]
                    module = ".".join((*package, *module.split("."))).strip(".")
                modules.add(module)
                for alias in node.names:
                    modules.add(f"{module}.{alias.name}")
                    if module == "pytest" and alias.name in {"fixture", "yield_fixture"}:
                        fixture_aliases.add(alias.asname or alias.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(
                    isinstance(target, ast.Name) and target.id == "pytest_plugins"
                    for target in targets
                ):
                    try:
                        plugins = ast.literal_eval(node.value)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(plugins, str):
                        plugins = [plugins]
                    if isinstance(plugins, (list, tuple)):
                        modules.update(plugin for plugin in plugins if isinstance(plugin, str))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    callee = decorator.func if isinstance(decorator, ast.Call) else decorator
                    is_fixture = (
                        isinstance(callee, ast.Name) and callee.id in fixture_aliases
                    ) or (
                        isinstance(callee, ast.Attribute)
                        and isinstance(callee.value, ast.Name)
                        and callee.value.id in pytest_aliases
                        and callee.attr in {"fixture", "yield_fixture"}
                    )
                    if is_fixture:
                        name = node.name
                        if isinstance(decorator, ast.Call):
                            for keyword in decorator.keywords:
                                if (
                                    keyword.arg == "name"
                                    and isinstance(keyword.value, ast.Constant)
                                    and isinstance(keyword.value.value, str)
                                ):
                                    name = keyword.value.value
                        fixtures.add(name)
                if node.name == "pytest_addoption":
                    for call in ast.walk(node):
                        if (
                            isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Attribute)
                            and call.func.attr == "addoption"
                        ):
                            options.update(
                                arg.value
                                for arg in call.args
                                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                            )
        for module in modules:
            if local := _local_pytest_module(repo_path, module):
                pending.append(local)
    return fixtures, options


def pytest_plugin_requirements(repo_path: Path, test_files: Iterable[Path] = ()) -> list[str]:
    """Plugins and helper libraries the suite needs but rarely declares.

    Evidence comes from ``addopts``, pytest ini keys, ``pytest_plugins``
    declarations, imports in tests/conftest files, and well-known fixture or
    marker names. ``async def test_`` without a framework marker selects
    pytest-asyncio, the default runner for such suites.
    """
    addopts = _raw_pytest_addopts(repo_path)
    ini = _pytest_ini_options(repo_path)
    ini_keys = {key.lower() for key in ini}
    plugin_modules = []
    for index, token in enumerate(addopts):
        if token == "-p" and index + 1 < len(addopts):
            plugin_modules.append(addopts[index + 1])
        elif token.startswith("-p") and token != "-p":
            plugin_modules.append(token[2:])
    local_plugins = [
        path for module in plugin_modules if (path := _local_pytest_module(repo_path, module))
    ]
    global_fixtures, local_options = _pytest_local_fixtures(repo_path, local_plugins)
    addopts_text = " ".join(
        token for token in addopts if token.split("=", 1)[0] not in local_options
    )
    sources: list[Path] = list(test_files)
    conftests: list[Path] = []
    for conftest in repo_path.rglob("conftest.py"):
        if any(
            part in {".venv", "venv", "node_modules", ".git", "build", "site-packages"}
            for part in conftest.relative_to(repo_path).parts
        ):
            continue
        conftests.append(conftest)
    sources.extend(conftests)
    sources.extend(local_plugins)
    corpus: list[str] = []
    fixture_names: set[str] = set()
    local_by_path: dict[Path, set[str]] = {}
    seen: set[Path] = set()
    budget = _PYTEST_PLUGIN_SCAN_LIMIT
    for path in sources:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        corpus.append(text[:budget])
        used = set()
        for match in re.finditer(
            r"(?m)^\s*(?:async\s+)?def\s+test\w*\s*\(([^)]*)\)", text[:budget]
        ):
            used.update(
                token.strip().split(":")[0].split("=")[0].strip()
                for token in match.group(1).split(",")
            )
        if used:
            supplied = set(global_fixtures)
            for local in [
                resolved,
                *(p for p in conftests if resolved.is_relative_to(p.parent.resolve())),
            ]:
                if local not in local_by_path:
                    local_by_path[local] = _pytest_local_fixtures(repo_path, [local])[0]
                supplied.update(local_by_path[local])
            fixture_names.update(used - supplied - {"self", "cls"})
        budget -= min(len(text), budget)
        if budget <= 0:
            break
    text = "\n".join(corpus)
    modules: set[str] = {
        module.split(".")[0] for module in plugin_modules if not module.startswith("no:")
    }
    for match in re.finditer(r"(?m)^\s*(?:import\s+([\w.]+)|from\s+([\w.]+)\s+import)", text):
        modules.add((match.group(1) or match.group(2)).split(".")[0])
    for match in re.finditer(r"pytest_plugins\s*=\s*[\[(]?([^\])\n]+)", text):
        for item in re.findall(r"[\"']([\w.]+)[\"']", match.group(1)):
            modules.add(item.split(".")[0])
    markers = set(re.findall(r"pytest\.(?:mark\.\w+|lazy_fixture)", text))
    async_tests = re.search(r"(?m)^\s*async\s+def\s+test\w*\s*\(", text) is not None

    found: list[str] = []
    for dist, (opts, keys, mods, names) in _PYTEST_PLUGIN_SIGNALS.items():
        if (
            any(prefix in addopts_text for prefix in opts)
            or any(key in ini_keys for key in keys)
            or modules & set(mods)
            or any(
                (name in markers) if name.startswith("pytest.") else (name in fixture_names)
                for name in names
            )
        ):
            found.append(dist)
    if async_tests and not (
        {
            "pytest-asyncio",
            "anyio",
            "pytest-trio",
            "pytest-aiohttp",
            "pytest-twisted",
            "pytest-tornasync",
        }
        & set(found)
    ):
        found.append("pytest-asyncio")
    if (
        "pytest-django" in found
        and "django" not in modules
        and "django_settings_module" not in ini_keys
        and not any(prefix in addopts_text for prefix in ("--ds", "--reuse-db", "--create-db"))
    ):
        # A bare ``settings``/``client`` fixture name is too common to imply Django.
        found.remove("pytest-django")
    return list(dict.fromkeys(found))


def _filtered_pytest_addopts(repo_path: Path) -> list[str]:
    tokens = _raw_pytest_addopts(repo_path)
    filtered: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            if not token.startswith("-"):
                continue
        if token in _PYTEST_DISCOVERY_EXPANDING_OPTIONS:
            continue
        if token in _PYTEST_HARNESS_VALUE_OPTIONS:
            skip_next = True
            continue
        if (
            token in _PYTEST_HARNESS_FLAG_OPTIONS
            or any(token.startswith(f"{option}=") for option in _PYTEST_HARNESS_VALUE_OPTIONS)
            or re.fullmatch(r"-n(?:\d+|auto|logical)", token)
        ):
            continue
        if token == "--doctest-glob":
            skip_next = True
            continue
        if token.startswith("--doctest-glob="):
            continue
        filtered.append(token)
    return filtered


def _pytest_collect_addopts(addopts: list[str]) -> list[str]:
    """Drop verbosity tokens for the ``--collect-only`` pass.

    pytest verbosity is additive: a repo ``addopts`` carrying ``-v`` cancels the
    collector's own ``-q`` and degrades the output to an indented tree with no
    ``::`` node ids. The limiter would then see zero collected tests, never
    engage, and run the whole suite while still reporting success.

    ``-v``/``-q`` repeat arbitrarily (``-vvvv``) and bundle with other short
    flags (``-vs``), so they are stripped out of the cluster by shape rather
    than enumerated. Clusters opening with a value-taking short option are left
    whole: ``-rav`` is ``-r`` with the value ``av``, not ``-r -a -v``.
    ``--verbosity`` takes a value that may be negative, which must be dropped
    with the flag: an orphaned ``-1`` is an unrecognised option that aborts the
    collection pass into the same silent fail-open.
    """
    out: list[str] = []
    skip_next = False
    for token in addopts:
        if skip_next:
            skip_next = False
            if not token.startswith("-") or re.fullmatch(r"-\d+", token):
                continue
        cluster = re.fullmatch(r"-([a-zA-Z]+)", token)
        if cluster and cluster.group(1)[0] not in _PYTEST_VALUE_SHORT_OPTS:
            rest = [char for char in cluster.group(1) if char not in "vq"]
            if len(rest) != len(cluster.group(1)):
                if rest:
                    out.append("-" + "".join(rest))
                continue
        if token in _PYTEST_VERBOSITY_WORD_FLAGS or token.startswith("--verbosity="):
            continue
        if token == "--verbosity":
            skip_next = True
            continue
        out.append(token)
    return out


def _pytest_testpaths(repo_path: Path) -> tuple[Path, ...]:
    raw: str | list[str] | None = None
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        tool = data.get("tool") if isinstance(data, dict) else None
        pytest = tool.get("pytest") if isinstance(tool, dict) else None
        ini = pytest.get("ini_options") if isinstance(pytest, dict) else None
        if isinstance(ini, dict):
            candidate = ini.get("testpaths")
            if isinstance(candidate, (str, list)):
                raw = candidate
    if raw is None:
        for name, section in (
            ("pytest.ini", "pytest"),
            ("setup.cfg", "tool:pytest"),
            ("tox.ini", "pytest"),
        ):
            path = repo_path / name
            if not path.is_file():
                continue
            parser = configparser.ConfigParser()
            try:
                parser.read(path, encoding="utf-8")
            except (OSError, configparser.Error):
                continue
            if parser.has_option(section, "testpaths"):
                raw = parser.get(section, "testpaths", raw=True)
                break
    if raw is None:
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
            static_ci_pytest_paths,
        )

        raw = list(static_ci_pytest_paths(repo_path))
    values = [str(value) for value in raw] if isinstance(raw, list) else shlex.split(raw or "")
    paths: list[Path] = []
    for value in values:
        candidate = Path(value.strip().removeprefix("./"))
        if not value.strip() or candidate.is_absolute() or ".." in candidate.parts:
            continue
        paths.append(candidate)
    return tuple(dict.fromkeys(paths))


def _canonical_requirement_name(spec: str) -> str:
    name = re.split(r"[\s\[<>=!~;@]", str(spec).strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared_system_packages_for(
    repo_path: Path,
    requirement_files: list[str],
    requirement_specs: list[str],
    *,
    table: dict[str, tuple[str, ...]],
) -> list[str]:
    declared_lines: list[str] = []
    for relative in requirement_files:
        try:
            declared_lines.extend(
                (repo_path / relative).read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except OSError:
            continue
    declared_lines.extend(requirement_specs)
    declared = {
        _canonical_requirement_name(line.split("#", 1)[0])
        for line in declared_lines
        if line.strip() and not line.lstrip().startswith(("-", "#"))
    }
    packages: list[str] = []
    for requirement, required_packages in table.items():
        if _canonical_requirement_name(requirement) in declared:
            packages.extend(required_packages)
    return list(dict.fromkeys(packages))


def _pip_install_with_fallback(
    constraint_options: str, items: list[str], *, label: str, batch: str
) -> str:
    """Batch install; on failure install each item alone and record skips.

    A single unresolvable optional test helper used to fail the whole
    provisioning step. The skipped items are echoed with a stable marker so the
    ledger evidence shows exactly what was left out.
    """
    each = " ".join(items)
    return (
        f"{batch} || {{\n"
        f'  echo "[programgen] batch {label} install failed; installing one by one" >&2\n'
        f"  for programgen_item in {each}; do\n"
        f"    python3 -m pip install{constraint_options} $programgen_item"
        f' || echo "[programgen] skipped {label}: $programgen_item" >&2\n'
        f"  done\n"
        f"}}"
    )


class PythonDependencyDeclarations:
    """Selected dependency declarations shared by install inference and test adapters."""

    # Test dependencies commonly live outside requirements.txt. Prefer one
    # test-specific lock; use a dev lock only when no test lock exists. Extras
    # and dependency groups are handled separately. The runner is installed
    # after declared test locks/groups so compatible repository pins win.
    _TEST_REQ_FILES = (
        "requirements-test.txt",
        "requirements-tests.txt",
        "requirements.test.txt",
        "test-requirements.txt",
        "requirements/test.txt",
        "requirements/tests.txt",
        "tests/requirements.txt",
        "test/requirements.txt",
    )

    _DEV_REQ_FILES = (
        "requirements-dev.txt",
        "requirements.dev.txt",
        "dev-requirements.txt",
        "requirements/dev.txt",
    )

    _RUNTIME_REQ_FILES = ("requirements.txt", "requirements.in")

    _TEST_EXTRA_NAMES = ("dev", "test", "tests", "testing", "pytest")

    # Requirement name (as written in files/specs) -> Debian packages needed to
    # build it from source. Pure-wheel packages are not listed; only those that
    # historically failed with a missing header or ``pg_config``-style tool.
    _SYSTEM_REQUIREMENT_PACKAGES: ClassVar[dict] = {
        "multicorn": ("postgresql-server-dev-all",),
        "psycopg2": ("libpq-dev",),
        "psycopg": ("libpq-dev",),
        "asyncpg": ("libpq-dev",),
        "systemd-python": ("libsystemd-dev",),
        "mysqlclient": ("default-libmysqlclient-dev",),
        "python-ldap": ("libldap2-dev", "libsasl2-dev"),
        "hatch-jupyter-builder": ("nodejs", "npm"),
        "lxml": ("libxml2-dev", "libxslt1-dev"),
        "pillow": ("libjpeg-dev", "zlib1g-dev", "libfreetype6-dev"),
        "pycairo": ("libcairo2-dev",),
        "pygobject": ("libgirepository1.0-dev", "libcairo2-dev", "gir1.2-gtk-3.0"),
        "dbus-python": ("libdbus-1-dev", "libglib2.0-dev"),
        "pyzmq": ("libzmq3-dev",),
        "pycurl": ("libcurl4-openssl-dev",),
        "m2crypto": ("swig", "libssl-dev"),
        "pyaudio": ("portaudio19-dev",),
        "python-magic": ("libmagic1",),
        "pygraphviz": ("graphviz", "libgraphviz-dev"),
        "uwsgi": ("libpcre3-dev",),
        "pyodbc": ("unixodbc-dev",),
        "pymssql": ("freetds-dev",),
        "shapely": ("libgeos-dev",),
        "fiona": ("libgdal-dev", "gdal-bin"),
        "gdal": ("libgdal-dev", "gdal-bin"),
        "rasterio": ("libgdal-dev", "gdal-bin"),
        "pyproj": ("proj-bin", "libproj-dev"),
        "cartopy": ("libgeos-dev", "libproj-dev", "proj-bin"),
        "h5py": ("libhdf5-dev",),
        "tables": ("libhdf5-dev",),
        "netcdf4": ("libnetcdf-dev",),
        "pysam": ("zlib1g-dev", "libbz2-dev", "liblzma-dev"),
        "xmlsec": ("libxmlsec1-dev", "pkg-config"),
        "python-xmlsec": ("libxmlsec1-dev", "pkg-config"),
        "pyicu": ("libicu-dev",),
        "pyfftw": ("libfftw3-dev",),
        "sounddevice": ("libportaudio2",),
        "wxpython": ("libgtk-3-dev",),
        "plyvel": ("libleveldb-dev",),
        "python-rocksdb": ("librocksdb-dev",),
        "gmpy2": ("libgmp-dev", "libmpfr-dev", "libmpc-dev"),
        "pynacl": ("libsodium-dev",),
        "bsddb3": ("libdb-dev",),
        "pyscard": ("libpcsclite-dev", "swig"),
        "cairosvg": ("libcairo2",),
        "weasyprint": ("libpango-1.0-0", "libpangoft2-1.0-0"),
        "pdftotext": ("libpoppler-cpp-dev",),
        "wand": ("libmagickwand-dev",),
        "pytesseract": ("tesseract-ocr",),
        "simpleaudio": ("libasound2-dev",),
        "python-snappy": ("libsnappy-dev",),
        "pyenchant": ("libenchant-2-2",),
        "python-prctl": ("libcap-dev",),
        "pyspatialite": ("libsqlite3-dev",),
        "scikit-sparse": ("libsuitesparse-dev",),
        "pymc": ("libopenblas-dev",),
        "opencv-contrib-python-headless": ("libgl1",),
        "opencv-python": ("libgl1", "libglib2.0-0"),
        "pygame": (
            "libsdl2-dev",
            "libsdl2-image-dev",
            "libsdl2-mixer-dev",
            "libsdl2-ttf-dev",
        ),
        "cx-oracle": ("libaio1",),
        "cx_oracle": ("libaio1",),
    }

    def _dependency_inputs(self, repo_path: Path) -> dict:
        """Use the same selected declarations for provisioning and build isolation."""
        tox = read_tox_test_dependencies(repo_path)
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
            static_ci_test_requirements,
            static_make_test_requirements,
            static_nox_test_requirements,
            static_pipfile_test_requirements,
        )

        nox_requirements, _nox_issues = static_nox_test_requirements(repo_path)
        ci = static_ci_test_requirements(repo_path)
        make = static_make_test_requirements(repo_path)
        pipfile_requirements, pipfile_issues = static_pipfile_test_requirements(repo_path)
        if pipfile_issues:
            raise ValueError("; ".join(pipfile_issues))
        test_requirements = next(
            (
                req
                for req in (*self._TEST_REQ_FILES, *self._DEV_REQ_FILES)
                if (repo_path / req).is_file()
            ),
            None,
        )
        explicit_extras = tuple(dict.fromkeys((*tox.extras, *ci["extras"])))
        # A concrete test install is authoritative. The conventional dev/test
        # names are a fallback, not additional environments to merge into it.
        # In particular, a dev extra must not remove a marker from the chosen
        # requirements file by reinstalling its documentation tools unconditionally.
        has_explicit_test_install = bool(
            test_requirements
            or tox.requirement_files
            or ci["requirement_files"]
            or explicit_extras
            or ci["groups"]
        )
        selected_extras = explicit_extras if has_explicit_test_install else self._TEST_EXTRA_NAMES
        selected_groups = tuple(ci["groups"]) if has_explicit_test_install else None
        (
            _extras,
            extra_dependencies,
            dependency_group_dependencies,
            direct_test_dependencies,
        ) = self._pyproject_test_dependencies(
            repo_path,
            selected_extra_names=selected_extras,
            selected_group_names=selected_groups,
        )
        runtime_requirements = [
            req for req in self._RUNTIME_REQ_FILES if (repo_path / req).is_file()
        ]
        if not runtime_requirements and (repo_path / "python-requirements.txt").is_file():
            runtime_requirements = ["python-requirements.txt"]
        test_dependencies = list(
            dict.fromkeys(
                (
                    *extra_dependencies,
                    *dependency_group_dependencies,
                    *direct_test_dependencies,
                    *tox.requirements,
                    *nox_requirements,
                    *ci["requirements"],
                    *make["requirements"],
                    *pipfile_requirements,
                )
            )
        )
        return {
            "runtime_files": runtime_requirements,
            "test_files": list(
                dict.fromkeys(
                    [
                        *([test_requirements] if test_requirements else []),
                        *tox.requirement_files,
                        *ci["requirement_files"],
                    ]
                )
            ),
            "constraint_files": list(
                dict.fromkeys([*tox.constraint_files, *ci["constraint_files"]])
            ),
            "requirements": test_dependencies,
            "extras": selected_extras,
        }

    def _declared_system_packages(
        self,
        repo_path: Path,
        requirement_files: list[str],
        requirement_specs: list[str],
    ) -> list[str]:
        return _declared_system_packages_for(
            repo_path,
            requirement_files,
            requirement_specs,
            table=self._SYSTEM_REQUIREMENT_PACKAGES,
        )

    def _has_installable_package(self, repo_path: Path) -> bool:
        if any((repo_path / name).is_file() for name in ("setup.py", "setup.cfg")):
            return True
        pyproject = repo_path / "pyproject.toml"
        if not pyproject.is_file():
            return False
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (tomllib.TOMLDecodeError, OSError):
            return False
        if isinstance(data.get("project"), dict) or isinstance(data.get("build-system"), dict):
            return True
        tool = data.get("tool", {})
        return isinstance(tool, dict) and any(
            isinstance(tool.get(name), dict)
            for name in ("poetry", "flit", "hatch", "pdm", "setuptools")
        )

    def _pyproject_test_dependencies(
        self,
        repo_path: Path,
        *,
        selected_extra_names: tuple[str, ...] | None = None,
        selected_group_names: tuple[str, ...] | None = None,
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        pyproject = repo_path / "pyproject.toml"
        data: dict = {}
        if pyproject.exists():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            except (tomllib.TOMLDecodeError, OSError):
                data = {}
        project = data.get("project")
        project = project if isinstance(project, dict) else {}
        project_name = re.sub(r"[-_.]+", "-", str(project.get("name") or "").strip().lower())
        optional = project.get("optional-dependencies", {})
        groups = data.get("dependency-groups", {})

        def normalize_name(value: object) -> str:
            return re.sub(r"[-_.]+", "-", str(value).strip().lower())

        optional_names: dict[str, str] = {}
        group_names: dict[str, str] = {}
        if isinstance(optional, dict):
            optional_names.update({normalize_name(name): str(name) for name in optional})
        if isinstance(groups, dict):
            group_names.update({normalize_name(name): str(name) for name in groups})
        if selected_extra_names is None:
            selected_extra_names = tuple(
                dict.fromkeys(
                    (
                        *self._TEST_EXTRA_NAMES,
                        *read_tox_test_dependencies(repo_path).extras,
                    )
                )
            )
        include_uv_defaults = selected_group_names is None
        if selected_group_names is None:
            selected_group_names = self._TEST_EXTRA_NAMES
        extras = [
            optional_names[name]
            for name in map(normalize_name, selected_extra_names)
            if name in optional_names
        ]
        dependency_group_names = [
            group_names[normalize_name(name)]
            for name in selected_group_names
            if normalize_name(name) in group_names
        ]
        tool = data.get("tool", {})
        uv = tool.get("uv", {}) if isinstance(tool, dict) else {}
        uv_default_groups = uv.get("default-groups", []) if isinstance(uv, dict) else []
        if include_uv_defaults and isinstance(uv_default_groups, list):
            for name in uv_default_groups:
                normalized = normalize_name(name)
                if normalized in group_names:
                    dependency_group_names.append(group_names[normalized])
        dependency_group_names = list(dict.fromkeys(dependency_group_names))

        direct_test_dependencies: list[str] = []
        extra_dependencies: list[str] = []
        dependency_group_dependencies: list[str] = []

        requirement_re = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]+)\])?")

        def expand_requirement(requirement: str, stack: tuple[str, ...]) -> list[str]:
            match = requirement_re.match(requirement)
            if not match or not project_name:
                return [requirement]
            name = re.sub(r"[-_.]+", "-", match.group(1).lower())
            if name != project_name:
                return [requirement]
            requested = [
                value.strip() for value in (match.group(2) or "").split(",") if value.strip()
            ]
            expanded: list[str] = []
            for extra in requested:
                expanded.extend(expand_optional(extra, stack))
            return expanded

        def expand_optional(name: str, stack: tuple[str, ...] = ()) -> list[str]:
            key = str(name)
            marker = f"extra:{key.lower()}"
            if marker in stack or not isinstance(optional, dict):
                return []
            requirements = optional.get(key)
            if not isinstance(requirements, list):
                return []
            expanded: list[str] = []
            for requirement in requirements:
                if isinstance(requirement, str):
                    expanded.extend(expand_requirement(requirement, (*stack, marker)))
            return expanded

        def expand_group(name: str, stack: tuple[str, ...] = ()) -> list[str]:
            key = str(name)
            marker = f"group:{key.lower()}"
            if marker in stack or not isinstance(groups, dict):
                return []
            requirements = groups.get(key)
            if not isinstance(requirements, list):
                return []
            expanded: list[str] = []
            for requirement in requirements:
                if isinstance(requirement, str):
                    expanded.extend(expand_requirement(requirement, (*stack, marker)))
                elif isinstance(requirement, dict):
                    included = requirement.get("include-group")
                    if isinstance(included, str):
                        expanded.extend(expand_group(included, (*stack, marker)))
            return expanded

        for extra in extras:
            extra_dependencies.extend(expand_optional(extra))
        for group in dependency_group_names:
            dependency_group_dependencies.extend(expand_group(group))
        hatch = tool.get("hatch", {}) if isinstance(tool, dict) else {}
        envs = hatch.get("envs", {}) if isinstance(hatch, dict) else {}
        if isinstance(envs, dict):
            for env_name, env in envs.items():
                if str(env_name).lower() not in selected_group_names or not isinstance(env, dict):
                    continue
                dependencies = env.get("dependencies", [])
                if isinstance(dependencies, list):
                    for dependency in dependencies:
                        if isinstance(dependency, str):
                            direct_test_dependencies.extend(expand_requirement(dependency, ()))
        direct_test_dependencies.extend(self._poetry_test_dependencies(tool, selected_group_names))
        direct_test_dependencies.extend(
            self._setup_cfg_test_dependencies(repo_path, selected_extra_names)
        )
        direct_test_dependencies.extend(
            self._setup_py_test_dependencies(repo_path, selected_extra_names)
        )
        return (
            list(dict.fromkeys(extras)),
            list(dict.fromkeys(extra_dependencies)),
            list(dict.fromkeys(dependency_group_dependencies)),
            list(dict.fromkeys(direct_test_dependencies)),
        )

    def _poetry_test_dependencies(
        self, tool: object, selected_groups: tuple[str, ...] | None = None
    ) -> list[str]:
        poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
        if not isinstance(poetry, dict):
            return []
        dependency_tables: list[dict] = []
        selected_groups = self._TEST_EXTRA_NAMES if selected_groups is None else selected_groups
        legacy = poetry.get("dev-dependencies")
        if "dev" in selected_groups and isinstance(legacy, dict):
            dependency_tables.append(legacy)
        groups = poetry.get("group", {})
        if isinstance(groups, dict):
            for name, group in groups.items():
                if re.sub(
                    r"[-_.]+", "-", str(name).lower()
                ) not in selected_groups or not isinstance(group, dict):
                    continue
                dependencies = group.get("dependencies")
                if isinstance(dependencies, dict):
                    dependency_tables.append(dependencies)

        requirements: list[str] = []
        for dependencies in dependency_tables:
            for name, value in dependencies.items():
                requirement = self._poetry_requirement(str(name), value)
                if requirement:
                    requirements.append(requirement)
        return list(dict.fromkeys(requirements))

    @staticmethod
    def _poetry_requirement(name: str, value: object) -> str | None:
        if re.sub(r"[-_.]+", "-", name.lower()) == "python":
            return None
        extras: list[str] = []
        markers: str | None = None
        if isinstance(value, dict):
            raw_extras = value.get("extras")
            if isinstance(raw_extras, list):
                extras = [str(item) for item in raw_extras if str(item).strip()]
            raw_markers = value.get("markers")
            markers = str(raw_markers).strip() if raw_markers else None
            value = value.get("version", "*")
        if not isinstance(value, str):
            return None
        target = name + (f"[{','.join(extras)}]" if extras else "")
        spec = value.strip()
        if spec in {"", "*"}:
            requirement = target
        elif spec.startswith("^") or (spec.startswith("~") and not spec.startswith("~=")):
            from packaging.version import InvalidVersion, Version

            version = spec[1:].strip()
            try:
                parsed = Version(version)
            except InvalidVersion:
                return None
            # Read the release tuple rather than dropping non-numeric segments:
            # 0.0.1b5 has patch 1, so ^0.0.1b5 ends at 0.0.2, not 0.0.1.
            release = list(parsed.release)
            if spec.startswith("^"):
                index = next((i for i, number in enumerate(release) if number), len(release) - 1)
            else:
                index = min(1, len(release) - 1)
            upper_release = [*release[:index], release[index] + 1]
            upper_release += [0] * max(0, 3 - len(upper_release))
            upper = (f"{parsed.epoch}!" if parsed.epoch else "") + ".".join(map(str, upper_release))
            requirement = f"{target}>={version},<{upper}"
        elif spec[0] in "<>=!~":
            requirement = f"{target}{spec}"
        else:
            requirement = f"{target}=={spec}"
        return f"{requirement}; {markers}" if markers else requirement

    @classmethod
    def _setup_cfg_test_dependencies(
        cls, repo_path: Path, selected_extras: tuple[str, ...] | None = None
    ) -> list[str]:
        path = repo_path / "setup.cfg"
        if not path.is_file():
            return []
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(path, encoding="utf-8")
        except (OSError, configparser.Error):
            return []
        section = "options.extras_require"
        requirements: list[str] = cls._requirement_lines(
            parser.get("options", "tests_require", raw=True, fallback="")
        )
        if not parser.has_section(section):
            return requirements
        selected = {
            re.sub(r"[-_.]+", "-", name.lower())
            for name in (cls._TEST_EXTRA_NAMES if selected_extras is None else selected_extras)
        }
        for name, raw in parser.items(section, raw=True):
            if re.sub(r"[-_.]+", "-", name.lower()) not in selected:
                continue
            requirements.extend(cls._requirement_lines(raw))
        return list(dict.fromkeys(requirements))

    @classmethod
    def _setup_py_test_dependencies(
        cls, repo_path: Path, selected_extras: tuple[str, ...] | None = None
    ) -> list[str]:
        path = repo_path / "setup.py"
        if not path.is_file():
            return []
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            return []
        requirements: list[str] = []
        assignments = {}

        def literal(node, seen=frozenset()):
            if isinstance(node, ast.Name):
                if node.id in seen or node.id not in assignments:
                    raise ValueError("dynamic setup value")
                return literal(assignments[node.id], seen | {node.id})
            if isinstance(node, (ast.List, ast.Tuple)):
                return [literal(value, seen) for value in node.elts]
            if isinstance(node, ast.Dict):
                return {
                    literal(key, seen): literal(value, seen)
                    for key, value in zip(node.keys, node.values, strict=False)
                }
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                left, right = literal(node.left, seen), literal(node.right, seen)
                if isinstance(left, list) and isinstance(right, list):
                    return left + right
                raise ValueError("non-list setup concatenation")
            return ast.literal_eval(node)

        # Only module-level literal assignments are resolved. Do not execute
        # setup.py, functions, imports, or environment-dependent branches here.
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        assignments[target.id] = statement.value
        selected = {
            re.sub(r"[-_.]+", "-", name.lower())
            for name in (cls._TEST_EXTRA_NAMES if selected_extras is None else selected_extras)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            function_name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else ""
            )
            if function_name != "setup":
                continue
            for keyword in node.keywords:
                if keyword.arg not in {"extras_require", "tests_require"}:
                    continue
                try:
                    extras = literal(keyword.value)
                except (ValueError, TypeError):
                    continue
                if keyword.arg == "tests_require":
                    if isinstance(extras, str):
                        requirements.extend(cls._requirement_lines(extras))
                    elif isinstance(extras, (list, tuple)):
                        requirements.extend(
                            value.strip()
                            for value in extras
                            if isinstance(value, str) and value.strip()
                        )
                    continue
                if not isinstance(extras, dict):
                    continue
                for name, values in extras.items():
                    if isinstance(values, str):
                        values = cls._requirement_lines(values)
                    if re.sub(r"[-_.]+", "-", str(name).lower()) not in selected or not isinstance(
                        values, (list, tuple)
                    ):
                        continue
                    requirements.extend(
                        str(value).strip()
                        for value in values
                        if isinstance(value, str) and value.strip()
                    )
        return list(dict.fromkeys(requirements))

    @staticmethod
    def _requirement_lines(raw: str) -> list[str]:
        requirements: list[str] = []
        for line in raw.splitlines():
            requirement = re.split(r"\s+#", line, maxsplit=1)[0].strip()
            if requirement and not requirement.startswith(("#", "-r ")):
                requirements.append(requirement)
        return requirements


@dataclass(frozen=True)
class ToxTestDependencies:
    requirements: tuple[str, ...] = ()
    requirement_files: tuple[str, ...] = ()
    constraint_files: tuple[str, ...] = ()
    extras: tuple[str, ...] = ()


def read_tox_test_dependencies(repo_path: Path) -> ToxTestDependencies:
    path = repo_path / "tox.ini"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return ToxTestDependencies()
    if not parser.has_section("testenv"):
        return ToxTestDependencies()

    def expand(section: str, key: str, seen: tuple[tuple[str, str], ...] = ()) -> str:
        marker = (section, key)
        if marker in seen or len(seen) >= 16:
            return ""
        value = parser.get(section, key, raw=True, fallback="")

        def reference(match: re.Match[str]) -> str:
            return expand(match[1], match[2], (*seen, marker))

        return re.sub(r"\{\[([^\]]+)\]([^{}]+)\}", reference, value)

    requirements: list[str] = []
    files: list[str] = []
    constraints: list[str] = []
    root = repo_path.resolve()
    for raw in expand("testenv", "deps").splitlines():
        line = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
        if not line or line.startswith("#"):
            continue
        line = line.replace("{toxinidir}", ".").replace("{tox_root}", ".")
        # Unresolved factors/substitutions belong to a selected tox environment;
        # treating them as unconditional requirements installs conflicting pins.
        if "{" in line or "}" in line:
            continue
        match = re.match(r"^(?:-r\s*|--requirement(?:=|\s+))(.+)$", line)
        constraint = re.match(r"^(?:-c\s*|--constraint(?:=|\s+))(.+)$", line)
        if match or constraint:
            try:
                tokens = shlex.split((match or constraint)[1])
                if len(tokens) != 1:
                    continue
                candidate = (root / tokens[0]).resolve()
                relative = candidate.relative_to(root)
            except (ValueError, OSError):
                continue
            if candidate.is_file():
                (files if match else constraints).append(relative.as_posix())
            continue
        try:
            Requirement(line)
        except InvalidRequirement:
            continue
        requirements.append(line)

    extras = [
        value
        for value in re.split(r"[\s,]+", expand("testenv", "extras"))
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value)
    ]
    return ToxTestDependencies(
        tuple(dict.fromkeys(requirements)),
        tuple(dict.fromkeys(files)),
        tuple(dict.fromkeys(constraints)),
        tuple(dict.fromkeys(extras)),
    )
