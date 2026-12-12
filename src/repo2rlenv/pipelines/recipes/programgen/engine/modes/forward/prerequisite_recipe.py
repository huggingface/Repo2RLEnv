# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Static declarations and provenance; never execute CI or nox configuration."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import tomllib
from collections import defaultdict
from pathlib import Path

from packaging.markers import InvalidMarker, Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name


def _ci_poetry_extras(repo: Path, tokens: list[str]) -> tuple[list[str], bool]:
    """Translate a static Poetry install's extra selection without running it."""
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return [], False
    tool = data.get("tool", {})
    poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
    declared = poetry.get("extras", {}) if isinstance(poetry, dict) else {}
    project = data.get("project", {})
    optional = project.get("optional-dependencies", {}) if isinstance(project, dict) else {}
    names = {
        canonicalize_name(str(name)): str(name)
        for table in (declared, optional)
        if isinstance(table, dict)
        for name in table
    }
    selected, all_extras, index = [], False, 2
    while index < len(tokens):
        value = tokens[index]
        index += 1
        if value in {
            "--no-interaction",
            "--no-ansi",
            "--no-root",
            "--sync",
            "-q",
            "--quiet",
        }:
            continue
        if value == "--all-extras":
            all_extras = True
            continue
        if value in {"-E", "--extras"}:
            if index >= len(tokens):
                return [], False
            value = tokens[index]
            index += 1
        elif value.startswith("--extras="):
            value = value.split("=", 1)[1]
        else:
            return [], False
        for name in value.split():
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                return [], False
            normalized = canonicalize_name(name)
            if normalized not in names:
                return [], False
            selected.append(names[normalized])
    return list(names.values()) if all_extras else list(dict.fromkeys(selected)), True


def static_ci_test_requirements(repo: Path) -> dict:
    import yaml

    result = dict(
        requirements=[],
        requirement_files=[],
        constraint_files=[],
        extras=[],
        groups=[],
        issues=[],
    )
    for path in sorted((repo / ".github/workflows").glob("*")):
        if path.suffix not in {".yml", ".yaml"} or path.is_symlink():
            continue
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            result["issues"].append(str(path.relative_to(repo)) + ":unparsed-workflow")
            continue
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, dict):
            continue
        global_defaults = data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
        global_run = (
            global_defaults.get("run") if isinstance(global_defaults.get("run"), dict) else {}
        )
        for job_name, job in jobs.items():
            steps = job.get("steps") if isinstance(job, dict) else None
            if not isinstance(steps, list):
                continue
            if re.search(r"windows|macos", str(job.get("runs-on") or ""), re.I):
                continue
            runs = [
                step["run"]
                for step in steps
                if isinstance(step, dict) and isinstance(step.get("run"), str)
            ]
            if not (
                re.search(r"test|unit", str(job_name), re.I)
                or any(re.search(r"\b(?:pytest|unittest|tox|nox)\b", run) for run in runs)
            ):
                continue
            # A non-root working directory changes the meaning of every path.
            defaults = job.get("defaults") or {}
            run_defaults = defaults.get("run") if isinstance(defaults, dict) else {}
            run_defaults = run_defaults if isinstance(run_defaults, dict) else {}
            directory = run_defaults.get("working-directory") or global_run.get("working-directory")
            if directory and directory != ".":
                result["issues"].append(f"{path.name}:{job_name}:working-directory")
                continue
            for step in steps:
                if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                    continue
                if step.get("if") or step.get("working-directory"):
                    continue
                for line in step["run"].splitlines():
                    try:
                        tokens = shlex.split(line, comments=True)
                    except ValueError:
                        continue
                    if tokens[:2] == ["poetry", "install"]:
                        extras, valid = _ci_poetry_extras(repo, tokens)
                        if valid:
                            result["extras"].extend(extras)
                            poetry_data = tomllib.loads((repo / "pyproject.toml").read_text())
                            tool = poetry_data.get("tool", {})
                            poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
                            poetry = poetry if isinstance(poetry, dict) else {}
                            groups = poetry.get("group") or {}
                            if isinstance(groups, dict):
                                result["groups"].extend(
                                    str(name)
                                    for name, group in groups.items()
                                    if isinstance(group, dict) and not group.get("optional", False)
                                )
                            if isinstance(poetry.get("dev-dependencies"), dict):
                                result["groups"].append("dev")
                        else:
                            result["issues"].append(
                                f"{path.name}:{job_name}:unsupported-poetry-install"
                            )
                        continue
                    prefix = (
                        4
                        if tokens[:4]
                        in (
                            ["python", "-m", "pip", "install"],
                            ["python3", "-m", "pip", "install"],
                        )
                        else 2
                        if tokens[:2] in (["pip", "install"], ["pip3", "install"])
                        else 0
                    )
                    if not prefix:
                        continue
                    arguments = tokens[prefix:]
                    if any(re.search(r"[$`|;&<>]", value) for value in arguments):
                        # Version bounds are safe requirement syntax, but shell
                        # operators and substitutions are never interpreted.
                        try:
                            if any(
                                "$" in value
                                or "`" in value
                                or value in {"|", ";", "&&", "||", ">", "<"}
                                for value in arguments
                            ):
                                raise ValueError
                        except ValueError:
                            result["issues"].append(f"{path.name}:{job_name}:dynamic-install")
                            continue
                    specs, files, constraints, extras = [], [], [], []
                    failed = False
                    index = 0
                    while index < len(arguments):
                        value = arguments[index]
                        index += 1
                        if value in {"-U", "--upgrade", "--no-deps"}:
                            continue
                        if value in {"-e", "--editable"}:
                            if index >= len(arguments):
                                failed = True
                                break
                            value = arguments[index]
                            index += 1
                            if not re.fullmatch(r"\./?(?:\[[A-Za-z0-9_.,-]+\])?", value):
                                failed = True
                                break
                        if value in {"-r", "--requirement", "-c", "--constraint"}:
                            if index >= len(arguments):
                                failed = True
                                break
                            target = (repo / arguments[index]).resolve()
                            index += 1
                            if not target.is_relative_to(repo.resolve()) or not target.is_file():
                                failed = True
                                break
                            (files if value in {"-r", "--requirement"} else constraints).append(
                                str(target.relative_to(repo.resolve()))
                            )
                            continue
                        local = re.fullmatch(r"\./?(?:\[([A-Za-z0-9_.,-]+)\])?", value)
                        if local:
                            extras.extend((local[1] or "").split(",") if local[1] else [])
                            continue
                        try:
                            spec = Requirement(value)
                        except InvalidRequirement:
                            failed = True
                            break
                        if spec.url:
                            failed = True
                            break
                        if canonicalize_name(spec.name) not in {
                            "pip",
                            "setuptools",
                            "wheel",
                        }:
                            specs.append(value)
                    if failed:
                        result["issues"].append(f"{path.name}:{job_name}:unsupported-install")
                        continue
                    result["requirements"].extend(specs)
                    result["requirement_files"].extend(files)
                    result["constraint_files"].extend(constraints)
                    result["extras"].extend(extras)
    return {key: list(dict.fromkeys(values)) for key, values in result.items()}


def static_ci_pytest_paths(repo: Path) -> tuple[str, ...]:
    """Use explicit CI pytest paths only when every observed invocation agrees
    on a bounded, statically readable selection. Unknown commands keep discovery
    unchanged rather than guessing which tests to discard.
    """
    import yaml

    roots = []
    value_options = {
        "-k",
        "-m",
        "-o",
        "-c",
        "--override-ini",
        "--rootdir",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--junitxml",
        "--cov",
        "--cov-report",
        "--cov-config",
        "--durations",
        "--maxfail",
        "--tb",
        "-n",
        "--dist",
    }
    for path in sorted((repo / ".github/workflows").glob("*")):
        if path.suffix not in {".yml", ".yaml"} or path.is_symlink():
            continue
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            return ()
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            continue
        for job in data["jobs"].values():
            if not isinstance(job, dict):
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                    continue
                run = step["run"]
                if re.search(r"\b(?:tox|nox|unittest)\b|\bmake\s+(?:test|check|cover)\b", run):
                    return ()
                if not re.search(r"\bpytest\b", run):
                    continue
                if (
                    step.get("if")
                    or step.get("working-directory")
                    or job.get("defaults")
                    or data.get("defaults")
                    or re.search(r"[$`]|\bcd\s", run)
                ):
                    return ()
                for line in run.splitlines():
                    try:
                        tokens = shlex.split(line, comments=True)
                    except ValueError:
                        return ()
                    if "pytest" in tokens and any(
                        value in {"&&", "||", ";", "|"} for value in tokens
                    ):
                        return ()
                    prefix = (
                        1
                        if tokens[:1] == ["pytest"]
                        else 3
                        if tokens[:3] in (["python", "-m", "pytest"], ["python3", "-m", "pytest"])
                        else 0
                    )
                    if not prefix:
                        if "pytest" in tokens and not any(
                            value in {"pip", "pip3"} for value in tokens
                        ):
                            return ()
                        continue
                    selected = []
                    index = prefix
                    while index < len(tokens):
                        value = tokens[index]
                        index += 1
                        if value in value_options:
                            index += 1
                            if index > len(tokens):
                                return ()
                            continue
                        if value.startswith("-"):
                            continue
                        if value in {"&&", "||", ";", "|"} or any(char in value for char in "*?["):
                            return ()
                        candidate = (repo / value.split("::", 1)[0]).resolve()
                        if not candidate.exists() or not candidate.is_relative_to(repo.resolve()):
                            return ()
                        relative = candidate.relative_to(repo.resolve()).as_posix()
                        if relative == ".":
                            return ()
                        selected.append(relative)
                    if not selected:
                        return ()
                    roots.extend(selected)
    return tuple(dict.fromkeys(roots))


def static_make_test_requirements(repo: Path) -> dict:
    """Read literal common/test dependency lists, without invoking make."""
    path = repo / "Makefile"
    result = dict(requirements=[], issues=[])
    if not path.is_file() or path.is_symlink():
        return result
    text = re.sub(r"\\\r?\n", " ", path.read_text(errors="replace"))
    values = {}
    depth = 0
    names = {"PYDEPS_COMMON", "PYDEPS_TEST", "TEST_REQUIREMENTS", "TEST_DEPENDENCIES"}
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^\s*(?:ifeq|ifneq|ifdef|ifndef)\b", line):
            depth += 1
        elif re.match(r"^\s*endif\b", line):
            depth = max(0, depth - 1)
        if line.startswith("\t"):
            continue
        match = re.match(r"^\s*([A-Z_]+)\s*(\+=|:=|\?=|=)\s*(.*)$", line)
        if not match or match[1] not in names:
            continue
        name, operator, raw = match.groups()
        if depth or "$" in raw or "`" in raw:
            result["issues"].append(f"Makefile:{number}:{name}:dynamic-dependencies")
            continue
        try:
            requirements = shlex.split(raw, comments=True)
            for value in requirements:
                if Requirement(value).url:
                    raise InvalidRequirement("non-registry requirement")
        except (ValueError, InvalidRequirement):
            result["issues"].append(f"Makefile:{number}:{name}:unparsed-dependencies")
            continue
        if operator == "+=":
            values.setdefault(name, []).extend(requirements)
        elif operator != "?=" or name not in values:
            values[name] = requirements
    result["requirements"] = list(
        dict.fromkeys(value for items in values.values() for value in items)
    )
    return result


def declaration_files(repo: Path) -> list[Path]:
    names = {
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "noxfile.py",
        ".python-version",
        "uv.lock",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "Makefile",
    }
    paths = []
    for path in repo.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(repo)
        if any(
            part in {".git", ".venv", "venv", "node_modules", "__pycache__"}
            for part in relative.parts
        ):
            continue
        if (
            path.name in names
            or (
                "requirement" in path.name.lower()
                and path.suffix in {".txt", ".in", ".lock", ".pip"}
            )
            or (relative.parts[:2] == (".github", "workflows") and path.suffix in {".yml", ".yaml"})
        ):
            paths.append(path)
    return sorted(paths)


def static_nox_test_requirements(repo: Path) -> tuple[list[str], list[str]]:
    path = repo / "noxfile.py"
    if not path.is_file():
        return [], []
    try:
        tree = ast.parse(path.read_text(errors="replace"))
    except (OSError, SyntaxError):
        return [], ["noxfile.py:unparsed"]
    specs, unresolved = [], []
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name not in {"test", "tests", "unit", "unit_tests", "pytest"}:
            continue
        if not any(
            isinstance(d, (ast.Call, ast.Attribute))
            and (
                (
                    isinstance(d, ast.Call)
                    and isinstance(d.func, ast.Attribute)
                    and d.func.attr == "session"
                )
                or (isinstance(d, ast.Attribute) and d.attr == "session")
            )
            for d in function.decorator_list
        ):
            continue
        session = function.args.args[0].arg if function.args.args else None
        direct_calls = {
            id(statement.value)
            for statement in function.body
            if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
        }
        for call in ast.walk(function):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == session
                and call.func.attr == "install"
            ):
                continue
            if id(call) not in direct_calls:
                unresolved.append(f"noxfile.py:{call.lineno}:conditional-install")
                continue
            if call.keywords or any(
                not isinstance(arg, ast.Constant) or not isinstance(arg.value, str)
                for arg in call.args
            ):
                unresolved.append(f"noxfile.py:{call.lineno}:dynamic-install")
                continue
            values = [arg.value for arg in call.args]
            if any(value.startswith("-") for value in values):
                unresolved.append(f"noxfile.py:{call.lineno}:install-options")
                continue
            for value in values:
                if value == "." or value.startswith(".["):
                    continue  # The existing local install contract owns this.
                try:
                    requirement = Requirement(value)
                except InvalidRequirement:
                    unresolved.append(f"noxfile.py:{call.lineno}:unparsed-requirement")
                    continue
                if requirement.url:
                    unresolved.append(f"noxfile.py:{call.lineno}:direct-url")
                    continue
                specs.append(value)
    return list(dict.fromkeys(specs)), unresolved


def _lock_environment_marker(package: dict, manager: str) -> str:
    raw = package.get("resolution-markers") if manager == "uv.lock" else package.get("markers")
    if raw is None:
        return ""
    if manager == "poetry.lock" and isinstance(raw, dict):
        groups = package.get("groups")
        if (
            not isinstance(groups, list)
            or not groups
            or any(not isinstance(group, str) for group in groups)
            or not set(raw) <= set(groups)
        ):
            raise ValueError("unsupported group marker structure")
        # An omitted marker means unconditional membership in that group.
        # The version constraint applies to the union of the locked groups;
        # it still does not install a package that was not requested.
        if any(group not in raw for group in groups):
            return ""
        raw = list(raw.values())
        values = raw
    else:
        values = raw if manager == "uv.lock" and isinstance(raw, list) else [raw]
    if not values or any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("unsupported lock marker structure")
    markers = []
    for value in values:
        # Environment predicates can be preserved and evaluated by pip in the
        # target container. Extra/group predicates require graph selection and
        # must not be evaluated with the publisher's empty extra context.
        outside_strings = re.sub(r"'[^']*'|\"[^\"]*\"", "", value)
        if re.search(r"\b(?:extra|extras|dependency_groups)\b", outside_strings):
            raise ValueError("lock marker requires dependency graph context")
        markers.append(str(Marker(value)))
    return " or ".join("(" + marker + ")" for marker in markers)


def _pipfile_index_names(sources: object) -> set[str]:
    names = {"pypi"}
    if not isinstance(sources, list):
        raise ValueError("unsupported package sources")
    for source in sources:
        if (
            not isinstance(source, dict)
            or str(source.get("url", "")).rstrip("/")
            not in {
                "https://pypi.org/simple",
                "https://pypi.python.org/simple",
            }
            or source.get("verify_ssl") is False
        ):
            raise ValueError("unsupported package index")
        names.add(str(source.get("name", "pypi")))
    return names


def _pipfile_requirement(name: str, value: object, indexes: set[str]) -> str | None:
    if (
        isinstance(value, dict)
        and value.get("path") in (".", "./")
        and set(value) <= {"path", "editable"}
        and isinstance(value.get("editable", False), bool)
    ):
        # PythonInstallContract installs the root project from its source.
        # It is not an external dependency or a registry version to constrain.
        return None
    if isinstance(value, str):
        value = {"version": value}
    if not isinstance(value, dict) or set(value) - {
        "version",
        "extras",
        "markers",
        "index",
        "hashes",
    }:
        raise ValueError("unsupported dependency declaration")
    if value.get("index") is not None and value["index"] not in indexes:
        raise ValueError("unsupported dependency index")
    extras = value.get("extras", [])
    if not isinstance(extras, list) or any(not isinstance(extra, str) for extra in extras):
        raise ValueError("unsupported dependency extras")
    version = value.get("version", "*")
    if not isinstance(version, str):
        raise ValueError("unsupported dependency version")
    marker = _lock_environment_marker(value, "Pipfile.lock")
    requirement = Requirement(
        name
        + ("[" + ",".join(extras) + "]" if extras else "")
        + ("" if version == "*" else version)
        + ("; " + marker if marker else "")
    )
    if requirement.url:
        raise ValueError("non-registry dependency")
    return str(requirement)


def static_pipfile_test_requirements(repo: Path) -> tuple[list[str], list[str]]:
    """Read the standard runtime and development groups without invoking Pipenv."""
    path = repo / "Pipfile"
    if not path.is_file():
        return [], []
    requirements, issues = [], []
    try:
        if path.is_symlink():
            raise ValueError("symlinked declaration")
        data = tomllib.loads(path.read_text())
        indexes = _pipfile_index_names(data.get("source", []))
        for group in ("packages", "dev-packages"):
            packages = data.get(group, {})
            if not isinstance(packages, dict):
                raise ValueError("unsupported dependency group")
            for name, value in packages.items():
                try:
                    requirement = _pipfile_requirement(name, value, indexes)
                    if requirement is not None:
                        requirements.append(requirement)
                except (ValueError, TypeError, InvalidRequirement, InvalidMarker):
                    issues.append("Pipfile:" + str(name) + ":unsupported-dependency")
    except (OSError, ValueError, TypeError, AttributeError):
        issues.append("Pipfile:unparsed-declaration")
    return list(dict.fromkeys(requirements)), issues


def lock_constraints(repo: Path) -> tuple[list[str], list[str]]:
    versions = defaultdict(set)
    _pipfile_requirements, issues = static_pipfile_test_requirements(repo)
    sources = []
    for name in ("uv.lock", "poetry.lock", "Pipfile.lock"):
        path = repo / name
        if not path.is_file():
            continue
        sources.append(name)
        try:
            if name == "Pipfile.lock":
                if path.is_symlink():
                    raise ValueError("symlinked lock")
                data = json.loads(path.read_text())
                indexes = _pipfile_index_names(data.get("_meta", {}).get("sources", []))
                for group in ("default", "develop"):
                    for package_name, package in data.get(group, {}).items():
                        value = _pipfile_requirement(package_name, package, indexes)
                        if value is None:
                            continue
                        requirement = Requirement(value)
                        pins = list(requirement.specifier)
                        if len(pins) != 1 or pins[0].operator != "==" or "*" in pins[0].version:
                            raise ValueError("non-exact lock version")
                        marker = _lock_environment_marker(package, name)
                        versions[canonicalize_name(package_name)].add((pins[0].version, marker))
                continue
            data = tomllib.loads(path.read_text())
            for package in data.get("package", []):
                source = package.get("source") or {}
                if name == "uv.lock" and not source.get("registry"):
                    continue
                if name == "poetry.lock" and source.get("type") in {
                    "git",
                    "directory",
                    "file",
                    "url",
                }:
                    continue
                if package.get("name") and package.get("version"):
                    package_name = canonicalize_name(package["name"])
                    try:
                        marker = _lock_environment_marker(package, name)
                    except (ValueError, InvalidMarker):
                        issues.append(package_name + ":unsupported-lock-marker")
                        continue
                    versions[package_name].add((str(package["version"]), marker))
        except (OSError, ValueError, TypeError, AttributeError):
            issues.append(name + ":unparsed-lock")
    if len(sources) > 1:
        return [], ["multiple-lock-managers-require-explicit-selection"]
    constraints = []
    for name, values in sorted(versions.items()):
        if len({version for version, marker in values}) > 1 and any(
            not marker for version, marker in values
        ):
            issues.append(name + ":conditional-lock-versions")
            continue
        for version, marker in sorted(values):
            try:
                requirement = Requirement(name + "==" + version + ("; " + marker if marker else ""))
            except InvalidRequirement:
                issues.append(name + ":invalid-lock-version")
                continue
            constraints.append(str(requirement))
    return constraints, issues


def lock_constraint_bootstrap(repo: Path) -> tuple[str, list[str]]:
    constraints, issues = lock_constraints(repo)
    if not constraints or issues:
        return "", issues
    payload = "\n".join(constraints) + "\n"
    writer = (
        "from pathlib import Path; "
        'Path("/tmp/programgen-declared-runtime-constraints.txt").write_text(' + repr(payload) + ")"
    )
    return (
        "python3 -I -c " + shlex.quote(writer) + "\n"
        "export PROGRAMGEN_RUNTIME_CONSTRAINT=/tmp/programgen-declared-runtime-constraints.txt"
    ), issues


def recipe_provenance(repo: Path, *, provision: list[str], runtime: dict) -> dict:
    files = {
        str(path.relative_to(repo)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in declaration_files(repo)
    }
    nox, nox_issues = static_nox_test_requirements(repo)
    constraints, lock_issues = lock_constraints(repo)
    ci = static_ci_test_requirements(repo)
    make = static_make_test_requirements(repo)
    for name in ci["requirement_files"] + ci["constraint_files"]:
        files[name] = hashlib.sha256((repo / name).read_bytes()).hexdigest()
    value = dict(
        schema_version="programgen-prerequisite-recipe-v2",
        declarations=files,
        runtime=runtime,
        provision=provision,
        nox_test_requirements=nox,
        locked_constraints=constraints,
        ci_test_requirements=ci,
        make_test_requirements=make,
        unresolved_declarations=nox_issues + lock_issues + ci["issues"] + make["issues"],
    )
    value["sha256"] = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return value
