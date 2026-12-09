# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Static project metadata, locked installation inference and Python runtime contracts."""

from __future__ import annotations

import ast
import configparser
import re
import shlex
import tomllib
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    EXCLUDED_REPOSITORY_PARTS,
    iter_repository_files,
    repository_path_is_excluded,
)

INSTALL_CONTRACT_SCHEMA = "programgen.python-install-contract.v7"


_BUILD_WHEELHOUSE = "/usr/local/lib/programgen-build-wheels"


_PYTHON_BUILD_VERSION_ENV = (
    "SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0",
    "PDM_BUILD_SCM_VERSION=0.0.0",
    "POETRY_DYNAMIC_VERSIONING_BYPASS=0.0.0",
    "UV_DYNAMIC_VERSIONING_BYPASS=0.0.0",
)


@dataclass(frozen=True)
class PythonInstallContract:
    strategy: str
    project_root: str
    package_roots: tuple[str, ...]
    build_backend: str | None
    build_system_requires: tuple[str, ...]
    editable: bool
    project_dependencies: tuple[str, ...] = ()
    editable_requires: tuple[str, ...] = ()
    runtime_strategy: str = "source-roots"
    runtime_build_inputs: tuple[str, ...] = ()
    build_context_inputs: tuple[str, ...] = ()
    distribution_name: str | None = None
    evidence: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    isolate_build_backend: bool = False
    schema_version: str = INSTALL_CONTRACT_SCHEMA

    @property
    def valid(self) -> bool:
        return (
            self.strategy in {"editable-install", "source-roots"}
            and self.runtime_strategy in {"editable-install", "source-roots"}
            and not self.errors
        )

    def to_dict(self) -> dict:
        return asdict(self)


def infer_python_install_contract(
    repo_path: Path,
    test_files: Iterable[Path] = (),
) -> PythonInstallContract:
    repo_path = repo_path.resolve()
    candidates = _project_candidates(repo_path)
    if len(candidates) > 1:
        return PythonInstallContract(
            strategy="unresolved",
            project_root=".",
            package_roots=(),
            build_backend=None,
            build_system_requires=(),
            editable=False,
            evidence=("multiple-installable-projects",),
            errors=(
                "multiple Python install targets found: "
                + ", ".join(str(path.relative_to(repo_path)) for path in candidates),
            ),
        )
    project = candidates[0] if candidates else repo_path
    project_root = _rel(repo_path, project)
    pyproject_data, pyproject_error = _read_pyproject(project / "pyproject.toml")
    setup_cfg = _read_setup_cfg(project / "setup.cfg")
    setup_info = _read_setup_py(project / "setup.py")

    evidence: list[str] = []
    errors: list[str] = []
    if pyproject_error:
        errors.append(pyproject_error)
    if (project / "pyproject.toml").is_file():
        evidence.append(f"{project_root}/pyproject.toml")
    if (project / "setup.cfg").is_file():
        evidence.append(f"{project_root}/setup.cfg")
    if (project / "setup.py").is_file():
        evidence.append(f"{project_root}/setup.py")

    build_system = (
        pyproject_data.get("build-system", {})
        if isinstance(pyproject_data.get("build-system"), dict)
        else {}
    )
    build_backend = str(build_system.get("build-backend") or "").strip() or None
    raw_requires = build_system.get("requires")
    build_requires = (
        tuple(
            str(item).strip()
            for item in raw_requires
            if isinstance(item, str) and str(item).strip()
        )
        if isinstance(raw_requires, list)
        else ()
    )
    project_metadata = (
        pyproject_data.get("project", {}) if isinstance(pyproject_data.get("project"), dict) else {}
    )
    raw_dependencies = project_metadata.get("dependencies")
    project_dependencies = (
        tuple(
            str(item).strip()
            for item in raw_dependencies
            if isinstance(item, str) and str(item).strip()
        )
        if isinstance(raw_dependencies, list)
        else ()
    )
    tool_metadata = pyproject_data.get("tool", {})
    poetry_metadata = tool_metadata.get("poetry", {}) if isinstance(tool_metadata, dict) else {}
    poetry_nonpackage = (
        isinstance(poetry_metadata, dict) and poetry_metadata.get("package-mode") is False
    )
    if poetry_nonpackage:
        # Non-package projects still declare runtime dependencies, but their
        # backend explicitly forbids building/installing the project itself.
        from packaging.requirements import InvalidRequirement, Requirement

        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
            PythonDependencyDeclarations,
        )

        dependencies = list(project_dependencies)
        declared = poetry_metadata.get("dependencies", {})
        if not isinstance(declared, dict):
            errors.append("non-package Poetry dependencies are not a table")
            declared = {}
        for name, value in declared.items():
            if str(name).lower() == "python" or (
                isinstance(value, dict) and value.get("optional") is True
            ):
                continue
            if isinstance(value, dict) and set(value) - {
                "version",
                "extras",
                "markers",
                "optional",
            }:
                errors.append("unresolved non-package Poetry dependency: " + str(name))
                continue
            requirement = PythonDependencyDeclarations._poetry_requirement(str(name), value)
            try:
                if not requirement:
                    raise InvalidRequirement("unresolved requirement")
                Requirement(requirement)
            except InvalidRequirement:
                errors.append("unresolved non-package Poetry dependency: " + str(name))
                continue
            dependencies.append(requirement)
        project_dependencies = tuple(dict.fromkeys(dependencies))
    installable = bool(candidates) or _has_install_metadata(project, pyproject_data)
    if installable and not build_backend:
        build_backend = "setuptools.build_meta:__legacy__"
    if installable and not build_requires:
        build_requires = ("setuptools>=61,<82", "wheel")
    (
        hatch_requires,
        hatch_build_context_inputs,
        hatch_contract_errors,
    ) = _hatch_build_contract(pyproject_data)
    errors.extend(hatch_contract_errors)
    build_requires = tuple(
        dict.fromkeys((*build_requires, *setup_info.get("setup_requires", ()), *hatch_requires))
    )

    editable_requires: tuple[str, ...] = ()
    if build_backend and build_backend.split(":", 1)[0] == "hatchling.build":
        # Hatchling exposes editable installs through the optional 'editables'
        # hook dependency. With --no-build-isolation pip will not provision it
        # for us, so it is part of the persisted contract rather than an
        # opportunistic retry.
        editable_requires = ("editables",)

    hatch_version_path = _hatch_version_path(pyproject_data)
    if hatch_version_path:
        evidence.append(f"hatch-version-path:{hatch_version_path}")
        if not (project / hatch_version_path).is_file():
            errors.append(
                f"declared Hatch version source does not exist: {project_root}/{hatch_version_path}"
            )
    distribution_name = _distribution_name(pyproject_data, setup_cfg, setup_info)
    build_context_inputs: list[str] = []
    for relative in hatch_build_context_inputs:
        source = project / relative
        repository_relative = _rel(repo_path, source)
        evidence.append(f"build-context-input:{repository_relative}")
        if not source.exists():
            errors.append(f"declared packaging input does not exist: {project_root}/{relative}")
            continue
        try:
            source.resolve().relative_to(project.resolve())
        except (OSError, ValueError):
            errors.append(
                f"declared packaging input escapes project root: {project_root}/{relative}"
            )
            continue
        build_context_inputs.append(repository_relative)
    unpinned_vcs = _unpinned_vcs_requirements(pyproject_data, build_requires)
    if unpinned_vcs:
        errors.append("unpinned VCS dependencies are not reproducible: " + ", ".join(unpinned_vcs))
    roots = _configured_package_roots(project, pyproject_data, setup_cfg, setup_info)
    if not roots:
        roots = _observed_package_roots(project, test_files)
    if not roots:
        # A repo-root layout is still an exact, persisted source root. It is not
        # the former opportunistic src-plus-root fallback.
        roots = ["."]
        evidence.append("default-project-root")
    roots = tuple(dict.fromkeys(_normalize_rel(str(root)) for root in roots))
    for root in roots:
        if not (project / root).exists() and root != ".":
            errors.append(f"declared package root does not exist: {project_root}/{root}")

    ambiguous_flat_layout = _ambiguous_setuptools_flat_layout(
        project, pyproject_data, setup_cfg, setup_info, build_backend
    )
    if ambiguous_flat_layout:
        errors.append(
            "setuptools flat-layout has multiple top-level import candidates "
            "without explicit package discovery: " + ", ".join(ambiguous_flat_layout)
        )

    dynamic = project_metadata.get("dynamic")
    dynamic_fields = (
        {str(value).strip().lower() for value in dynamic if isinstance(value, str)}
        if isinstance(dynamic, list)
        else set()
    )
    incomplete_pep621 = (
        bool(project_metadata)
        and not str(project_metadata.get("version") or "").strip()
        and "version" not in dynamic_fields
    )
    tool = pyproject_data.get("tool")
    uses_versioningit = (
        isinstance(tool, dict) and isinstance(tool.get("versioningit"), dict)
    ) or any(
        requirement.split(";", 1)[0].strip().lower().startswith("versioningit")
        for requirement in build_requires
    )
    force_source_roots = incomplete_pep621 or uses_versioningit or poetry_nonpackage
    if installable and not force_source_roots:
        strategy = "editable-install"
        editable = True
    else:
        strategy = "source-roots"
        editable = False
    if incomplete_pep621:
        evidence.append("incomplete-pep621-metadata:source-roots")
    if uses_versioningit:
        evidence.append("versioningit-without-vcs:source-roots")
    if poetry_nonpackage:
        evidence.append("poetry-non-package-mode:source-roots")
    runtime_strategy = strategy
    runtime_build_inputs = _runtime_build_inputs(
        project,
        pyproject_data,
        setup_cfg,
        setup_info,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
        lock_constraints,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
        PythonDependencyDeclarations,
    )

    locked, lock_issues = lock_constraints(repo_path)
    dependencies = PythonDependencyDeclarations()._dependency_inputs(repo_path)
    runtime_requirements = (
        *locked,
        *project_dependencies,
        *dependencies["requirements"],
        *_requirement_file_specs(
            repo_path,
            (
                *dependencies["runtime_files"],
                *dependencies["test_files"],
                *dependencies["constraint_files"],
            ),
        ),
    )
    isolate_build_backend = not lock_issues and _build_runtime_lock_conflict(
        build_requires,
        runtime_requirements,
    )
    if isolate_build_backend:
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name

        if distribution_name and any(
            canonicalize_name(Requirement(requirement).name) == canonicalize_name(distribution_name)
            for requirement in build_requires
        ):
            errors.append("isolated build tool is the target distribution")
        evidence.append("build-tools-isolated-from-runtime-lock")
    return PythonInstallContract(
        strategy=strategy if not errors else "unresolved",
        project_root=project_root,
        package_roots=roots,
        build_backend=build_backend,
        build_system_requires=build_requires,
        editable=editable,
        project_dependencies=project_dependencies,
        editable_requires=editable_requires,
        runtime_strategy=runtime_strategy,
        runtime_build_inputs=runtime_build_inputs,
        build_context_inputs=tuple(dict.fromkeys(build_context_inputs)),
        distribution_name=distribution_name,
        evidence=tuple(evidence or ["source-layout"]),
        errors=tuple(errors),
        isolate_build_backend=isolate_build_backend,
    )


def _build_runtime_lock_conflict(build_requires: Iterable[str], locked: Iterable[str]) -> bool:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    requirements = []
    try:
        requirements = [Requirement(value) for value in build_requires]
        pins = [Requirement(value) for value in locked]
    except InvalidRequirement:
        return False  # The declaration validation retains the original error.
    # setuptools and wheel also import packaging. A runtime pin on that
    # transitive tool must not choose the local build backend's version.
    # Keep the project's dependency untouched and use the cached build tools.
    if any(
        canonicalize_name(item.name) in {"setuptools", "wheel"} for item in requirements
    ) and any(
        canonicalize_name(pin.name) == "packaging"
        and any(specifier.operator in {"==", "===", "<", "<=", "~="} for specifier in pin.specifier)
        for pin in pins
    ):
        return True
    for requirement in requirements:
        for pin in pins:
            if canonicalize_name(pin.name) != canonicalize_name(requirement.name):
                continue
            versions = [
                specifier.version
                for specifier in pin.specifier
                if specifier.operator == "==" and "*" not in specifier.version
            ]
            if any(
                not requirement.specifier.contains(version, prereleases=True)
                for version in versions
            ):
                return True
    return False


def _requirement_file_specs(repo_path: Path, files: Iterable[str]) -> tuple[str, ...]:
    """Read selected local requirement includes without executing or fetching."""
    from packaging.requirements import InvalidRequirement, Requirement

    root = repo_path.resolve()
    pending = [root / name for name in files]
    seen: set[Path] = set()
    requirements: list[str] = []
    while pending:
        path = pending.pop().resolve()
        if path in seen or not path.is_relative_to(root) or not path.is_file():
            continue
        seen.add(path)
        text = path.read_text(encoding="utf-8", errors="replace").replace("\\\n", "")
        for raw in text.splitlines():
            line = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
            include = re.match(r"^(?:-[rc]\s*|--(?:requirement|constraint)(?:=|\s+))(.+)$", line)
            if include:
                try:
                    names = shlex.split(include[1])
                except ValueError:
                    continue
                if len(names) == 1:
                    pending.append(path.parent / names[0])
                continue
            try:
                requirements.append(str(Requirement(line)))
            except InvalidRequirement:
                continue
    return tuple(dict.fromkeys(requirements))


def python_contract_provision_commands(
    contract: PythonInstallContract,
    *,
    locked_constraints: Iterable[str] = (),
    test_extras: Iterable[str] = (),
) -> list[str]:
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
        HELPER_PATH,
        pip_compat_bootstrap,
        wrap_pip_commands,
    )

    if not contract.valid:
        raise ValueError("; ".join(contract.errors) or "invalid Python install contract")
    # setuptools 82 removed pkg_resources, which is still imported by many
    # released repositories and their tests. Keep the build frontend modern
    # while retaining that compatibility API unless a project explicitly
    # declares a newer setuptools requirement below.
    # A repository lock is authoritative for the runtime bootstrap too. Adding
    # our compatibility default to an explicit newer pin makes pip reject an
    # otherwise valid environment before the project's build tools can load.
    setuptools = next(
        (
            requirement
            for requirement in locked_constraints
            if requirement.startswith("setuptools==")
        ),
        "setuptools<82",
    )
    commands = [
        pip_compat_bootstrap(),
        f"python3 -m pip install -U pip {shlex.quote(setuptools)} wheel",
    ]
    if contract.strategy == "editable-install":
        build_requirements = tuple(
            dict.fromkeys((*contract.build_system_requires, *contract.editable_requires))
        )
        requirements = " ".join(shlex.quote(requirement) for requirement in build_requirements)
        if requirements and contract.isolate_build_backend:
            # Cache only third-party build tools as wheels. The same cache is
            # carried with /usr/local/lib into the offline inference image.
            commands.append(f"mkdir -p {_BUILD_WHEELHOUSE}")
            commands.append(
                f"python3 -m pip wheel --no-cache-dir --wheel-dir {_BUILD_WHEELHOUSE} pip==25.3"
            )
            commands.append(
                f"python3 -m pip wheel --no-cache-dir --wheel-dir {_BUILD_WHEELHOUSE} {requirements}"
            )
        elif requirements:
            commands.append(f"python3 -m pip install {requirements}")
    if contract.project_dependencies and contract.strategy != "editable-install":
        dependencies = " ".join(
            shlex.quote(dependency) for dependency in contract.project_dependencies
        )
        commands.append(f"python3 -m pip install {dependencies}")
    if contract.strategy == "editable-install":
        target = shlex.quote(contract.project_root)
        version_environment = " ".join(_PYTHON_BUILD_VERSION_ENV)
        build_options = "--no-build-isolation"
        if contract.isolate_build_backend:
            version_environment += f" PIP_NO_INDEX=1 PIP_FIND_LINKS={_BUILD_WHEELHOUSE}"
            build_options = ""
        # Resolve runtime requirements separately from the local editable
        # build, retaining dependency isolation and the authoritative lock.
        wheelhouse_guard = ""
        if contract.isolate_build_backend:
            wheelhouse_guard = (
                "import re; from pathlib import Path; "
                "canonical=lambda name:re.sub(r'[-_.]+','-',name).lower(); "
                "targets={canonical(item.get('metadata',{}).get('name','')) for item in report.get('install',[])}; "
                "assert targets and '' not in targets, 'missing local distribution identity'; "
                f"assert not any(canonical(path.name.split('-')[0]) in targets for path in Path({_BUILD_WHEELHOUSE!r}).glob('*.whl')), 'target distribution in build wheel cache'; "
            )
        # The backend report is authoritative even when setup.py computes
        # extras from files or expressions that cannot be read statically.
        # pip evaluates standalone requirements with extra='', so forwarding
        # `dependency; extra == 'test'` unchanged silently omits test helpers.
        # Resolve selected extra markers in this interpreter, keeping every
        # dependency version constraint and never installing the local target
        # from an index to satisfy a self-referencing extra.
        dependency_script = (
            "import json,subprocess,sys\n"
            "from pip._vendor.packaging.requirements import Requirement\n"
            "from pip._vendor.packaging.utils import canonicalize_name\n"
            "report=json.load(open(sys.argv[1], encoding='utf-8'))\n"
            + wheelhouse_guard
            + "\n"
            + f"requested={{canonicalize_name(name) for name in {tuple(test_extras)!r}}}\n"
            "requirements=[]\n"
            "for item in report.get('install', []):\n"
            "    metadata=item.get('metadata', {})\n"
            "    name=canonicalize_name(metadata.get('name', ''))\n"
            "    provided={canonicalize_name(value) for value in metadata.get('provides_extra', [])}\n"
            "    selected={''} | (provided & requested)\n"
            "    parsed=[Requirement(value) for value in metadata.get('requires_dist', [])]\n"
            "    while True:\n"
            "        added=set()\n"
            "        for requirement in parsed:\n"
            "            if requirement.marker is not None and not any(requirement.marker.evaluate({'extra': extra}) for extra in selected):\n"
            "                continue\n"
            "            if canonicalize_name(requirement.name)==name:\n"
            "                if requirement.url or (requirement.specifier and not requirement.specifier.contains(metadata.get('version', ''), prereleases=True)):\n"
            "                    raise ValueError('local extra requires a different target distribution')\n"
            "                extras={canonicalize_name(value) for value in requirement.extras}\n"
            "                if not extras <= provided:\n"
            "                    raise ValueError('local extra refers to an undeclared extra')\n"
            "                added.update(extras - selected)\n"
            "        if not added:\n"
            "            break\n"
            "        selected.update(added)\n"
            "    for requirement in parsed:\n"
            "        if canonicalize_name(requirement.name)==name:\n"
            "            continue\n"
            "        if requirement.marker is None or any(requirement.marker.evaluate({'extra': extra}) for extra in selected):\n"
            "            requirement.marker=None\n"
            "            requirements.append(str(requirement))\n"
            "requirements=list(dict.fromkeys(requirements))\n"
            f"subprocess.run([sys.executable, '-I', {HELPER_PATH!r}, sys.executable, '-m', 'pip', 'install', *requirements], check=True) if requirements else None\n"
        )
        dependency_install = shlex.quote("exec(" + repr(dependency_script) + ")")
        commands.append(
            "(\n"
            'programgen_install_report="$(mktemp)"\n'
            "trap 'rm -f \"$programgen_install_report\"' EXIT\n"
            f"{version_environment} "
            f"python3 -m pip install -e {target} {build_options} "
            '--no-deps --report "$programgen_install_report"\n'
            f'python3 -c {dependency_install} "$programgen_install_report"\n'
            ")"
        )
    return [wrap_pip_commands(command) for command in commands]


def python_contract_runtime_shell(
    contract: PythonInstallContract,
    *,
    root_expression: str = "$PWD",
) -> str:
    if not contract.valid:
        detail = "; ".join(contract.errors) or "invalid Python install contract"
        return f"echo {shlex.quote(detail)} >&2\nexit 86"
    project = _shell_path(root_expression, contract.project_root)
    if contract.runtime_strategy == "editable-install":
        commands: list[str] = []
        for relative in contract.runtime_build_inputs:
            path = _runtime_path_expression(project, relative)
            commands.append(f'[ -e {path} ] || {{ mkdir -p "$(dirname {path})"; : > {path}; }}')
        version_environment = " ".join(_PYTHON_BUILD_VERSION_ENV)
        build_options = "--no-build-isolation"
        if contract.isolate_build_backend:
            version_environment += f" PIP_NO_INDEX=1 PIP_FIND_LINKS={_BUILD_WHEELHOUSE}"
            build_options = ""
        commands.append(
            f"{version_environment} "
            "SETUPTOOLS_SCM_WRITE_TO_SOURCE=1 "
            f'python3 -m pip install -e "{project}" '
            f"{build_options} --no-deps"
        )
        return "{\n  " + ";\n  ".join(commands) + ";\n}"
    roots = [_shell_path(project, root) for root in contract.package_roots]
    joined = ":".join(roots)
    prior = "$" + "{PYTHONPATH:-}"
    return f'export PYTHONPATH="{joined}:{prior}"'


def _hatch_build_contract(
    pyproject: dict,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    tool = pyproject.get("tool")
    hatch = tool.get("hatch") if isinstance(tool, dict) else None
    if not isinstance(hatch, dict):
        return (), (), ()

    requirements: list[str] = []
    inputs: list[str] = []
    errors: list[str] = []

    def add_requirements(table: object) -> None:
        if not isinstance(table, dict):
            return
        values = table.get("dependencies")
        if isinstance(values, list):
            requirements.extend(
                str(value).strip() for value in values if isinstance(value, str) and value.strip()
            )

    def add_force_includes(table: object) -> None:
        if not isinstance(table, dict):
            return
        force_include = table.get("force-include")
        if not isinstance(force_include, dict):
            return
        for value in force_include:
            raw = str(value).strip()
            candidate = Path(raw)
            if not raw or candidate.is_absolute() or ".." in candidate.parts:
                errors.append(f"unsafe Hatch force-include source: {raw!r}")
                continue
            inputs.append(_normalize_rel(raw))

    build = hatch.get("build")
    if isinstance(build, dict):
        add_requirements(build)
        add_force_includes(build)
        hooks = build.get("hooks")
        if isinstance(hooks, dict):
            for hook in hooks.values():
                add_requirements(hook)
        targets = build.get("targets")
        if isinstance(targets, dict):
            for target in targets.values():
                add_requirements(target)
                add_force_includes(target)
                if isinstance(target, dict):
                    target_hooks = target.get("hooks")
                    if isinstance(target_hooks, dict):
                        for hook in target_hooks.values():
                            add_requirements(hook)

    metadata = hatch.get("metadata")
    if isinstance(metadata, dict):
        hooks = metadata.get("hooks")
        if isinstance(hooks, dict):
            for hook in hooks.values():
                add_requirements(hook)

    return (
        tuple(dict.fromkeys(requirements)),
        tuple(dict.fromkeys(inputs)),
        tuple(dict.fromkeys(errors)),
    )


def _requirement_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [requirement for item in value for requirement in _requirement_strings(item)]
    if isinstance(value, dict):
        return [
            requirement
            for key, item in value.items()
            if str(key) != "include-group"
            for requirement in _requirement_strings(item)
        ]
    return []


def _unpinned_vcs_requirements(
    pyproject: dict,
    build_requires: tuple[str, ...],
) -> tuple[str, ...]:
    requirements = list(build_requires)
    project = pyproject.get("project")
    if isinstance(project, dict):
        requirements.extend(_requirement_strings(project.get("dependencies")))
        requirements.extend(_requirement_strings(project.get("optional-dependencies")))
    requirements.extend(_requirement_strings(pyproject.get("dependency-groups")))
    tool = pyproject.get("tool")
    hatch = tool.get("hatch") if isinstance(tool, dict) else None
    if isinstance(hatch, dict):
        requirements.extend(_requirement_strings(hatch.get("envs")))

    unpinned: list[str] = []
    for requirement in requirements:
        marker_free = requirement.split(";", 1)[0].strip()
        lowered = marker_free.lower()
        if "git+" not in lowered:
            continue
        vcs_url = marker_free[lowered.index("git+") + 4 :].split("#", 1)[0]
        tail = vcs_url.rsplit("/", 1)[-1]
        if "@" not in tail or not tail.rsplit("@", 1)[1].strip():
            unpinned.append(requirement)
    return tuple(dict.fromkeys(unpinned))


_SETUPTOOLS_FLAT_LAYOUT_IGNORED = {
    "benchmark",
    "benchmarks",
    "doc",
    "docs",
    "example",
    "examples",
    "script",
    "scripts",
    "test",
    "tests",
    "tool",
    "tools",
}


def _ambiguous_setuptools_flat_layout(
    project: Path,
    pyproject: dict,
    setup_cfg: configparser.ConfigParser,
    setup_info: dict,
    build_backend: str | None,
) -> tuple[str, ...]:
    if not build_backend or not build_backend.startswith("setuptools.build_meta"):
        return ()
    if (project / "setup.py").is_file():
        # Arbitrary setup.py package selection cannot be proven absent statically.
        return ()
    tool = pyproject.get("tool")
    setuptools = tool.get("setuptools") if isinstance(tool, dict) else None
    if isinstance(setuptools, dict) and any(
        key in setuptools for key in ("packages", "py-modules", "package-dir")
    ):
        return ()
    if setup_cfg.has_section("options") and any(
        setup_cfg.has_option("options", option)
        for option in ("packages", "py_modules", "package_dir")
    ):
        return ()
    if setup_info.get("package_selection_explicit"):
        return ()
    if (project / "src").is_dir():
        return ()

    candidates: list[str] = []
    try:
        children = list(project.iterdir())
    except OSError:
        return ()
    for child in children:
        if child.name.startswith(".") or child.name.lower() in _SETUPTOOLS_FLAT_LAYOUT_IGNORED:
            continue
        if (
            child.is_file()
            and child.suffix == ".py"
            and child.name
            not in {
                "conftest.py",
                "setup.py",
            }
        ):
            candidates.append(child.stem)
        elif child.is_dir() and ((child / "__init__.py").is_file() or any(child.glob("*.py"))):
            candidates.append(child.name)
    unique = tuple(sorted(set(candidates)))
    return unique if len(unique) > 1 else ()


def _hatch_version_path(pyproject_data: dict) -> str | None:
    tool = pyproject_data.get("tool")
    hatch = tool.get("hatch") if isinstance(tool, dict) else None
    version = hatch.get("version") if isinstance(hatch, dict) else None
    raw = version.get("path") if isinstance(version, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    return _normalize_rel(raw.strip())


def _shell_path(root: str, relative: str) -> str:
    if relative in {"", "."}:
        return root
    return f"{root.rstrip('/')}/{relative}"


def _runtime_path_expression(project: str, relative: str) -> str:
    return f'"{project}"/{shlex.quote(relative)}'


_PYTHON_SOURCE_EXCLUDED_PARTS = EXCLUDED_REPOSITORY_PARTS - {"vendor"}


def _project_candidates(repo_path: Path) -> list[Path]:
    if _has_install_metadata(repo_path, _read_pyproject(repo_path / "pyproject.toml")[0]):
        return [repo_path]
    candidates: list[Path] = []
    for marker in ("pyproject.toml", "setup.cfg", "setup.py"):
        for path in repo_path.glob(f"*/{marker}"):
            project = path.parent
            data = _read_pyproject(project / "pyproject.toml")[0]
            if _has_install_metadata(project, data):
                candidates.append(project)
    return sorted(set(candidates))


def _has_install_metadata(project: Path, pyproject_data: dict) -> bool:
    if (project / "setup.py").is_file():
        return True
    setup_cfg = _read_setup_cfg(project / "setup.cfg")
    if setup_cfg.get("metadata", "name", fallback="").strip() or setup_cfg.has_section("options"):
        return True
    if isinstance(pyproject_data.get("project"), dict):
        return True
    if isinstance(pyproject_data.get("build-system"), dict):
        return True
    tool = pyproject_data.get("tool")
    return isinstance(tool, dict) and any(
        isinstance(tool.get(name), dict)
        for name in ("poetry", "flit", "hatch", "pdm", "setuptools", "uv")
    )


def _read_pyproject(path: Path) -> tuple[dict, str | None]:
    if not path.is_file():
        return {}, None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {}, f"cannot parse {path.name}: {exc}"
    return data if isinstance(data, dict) else {}, None


def _read_setup_cfg(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    if path.is_file():
        try:
            parser.read(path, encoding="utf-8")
        except (OSError, configparser.Error):
            return configparser.ConfigParser()
    return parser


def _read_setup_py(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return {}
    result: dict = {}
    build_inputs = tuple(
        dict.fromkeys(
            value for node in ast.walk(tree) if (value := _setup_py_read_path(node)) is not None
        )
    )
    if build_inputs:
        result["build_inputs"] = build_inputs
    if any(
        isinstance(node, ast.Call)
        and _call_name(node.func).split(".")[-1] in {"Extension", "cythonize"}
        for node in ast.walk(tree)
    ):
        result["native_extension"] = True
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = _call_name(node.func)
        if func_name not in {"setup", "setuptools.setup"}:
            continue
        for keyword in node.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                result["name"] = str(keyword.value.value)
            elif keyword.arg == "package_dir" and isinstance(keyword.value, ast.Dict):
                values = []
                for value in keyword.value.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        values.append(value.value)
                result["package_roots"] = values
            elif keyword.arg == "setup_requires" and isinstance(
                keyword.value, (ast.List, ast.Tuple)
            ):
                result["setup_requires"] = tuple(
                    str(value.value)
                    for value in keyword.value.elts
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                )
            elif keyword.arg == "packages" and isinstance(keyword.value, ast.Call):
                finder = _call_name(keyword.value.func)
                if finder.endswith("find_packages") or finder.endswith("find_namespace_packages"):
                    where = None
                    if keyword.value.args and isinstance(keyword.value.args[0], ast.Constant):
                        where = keyword.value.args[0].value
                    for option in keyword.value.keywords:
                        if option.arg == "where" and isinstance(option.value, ast.Constant):
                            where = option.value.value
                    if isinstance(where, str):
                        result.setdefault("package_roots", []).append(where)
        break
    return result


def _setup_py_read_path(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    name = _call_name(node.func)
    value: object | None = None
    if name == "open" and node.args:
        if isinstance(node.args[0], ast.Constant):
            value = node.args[0].value
    elif name.split(".")[-1] in {"read_text", "read_bytes"}:
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
        if (
            isinstance(receiver, ast.Call)
            and _call_name(receiver.func) in {"Path", "pathlib.Path"}
            and receiver.args
            and isinstance(receiver.args[0], ast.Constant)
        ):
            value = receiver.args[0].value
    elif node.args and isinstance(node.args[0], ast.Constant):
        # setup.py frequently wraps open() in local helpers such as
        # open_file()/str_from_file(). A literal in-repo README argument is still
        # deterministic build metadata regardless of the helper's name.
        candidate = node.args[0].value
        if isinstance(candidate, str) and Path(candidate).suffix.lower() in {
            ".md",
            ".rst",
        }:
            value = candidate
    return str(value) if isinstance(value, str) and value.strip() else None


def _runtime_build_inputs(
    project: Path,
    pyproject: dict,
    setup_cfg: configparser.ConfigParser,
    setup_info: dict,
) -> tuple[str, ...]:
    """Persist metadata-only files needed to repeat an editable install.

    Closed-book cleanup intentionally removes documentation. Some build
    metadata nevertheless reads a README while generating distribution
    metadata. We persist only statically declared, in-repository documentation
    paths and recreate an empty placeholder at verifier time; source/version
    files are never synthesized by this contract.
    """
    values: list[str] = []
    project_metadata = pyproject.get("project")
    if isinstance(project_metadata, dict):
        for field in ("readme", "license"):
            raw = project_metadata.get(field)
            if isinstance(raw, str):
                values.append(raw)
            elif isinstance(raw, dict) and isinstance(raw.get("file"), str):
                values.append(raw["file"])
    tool = pyproject.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        readme = poetry.get("readme")
        if isinstance(readme, str):
            values.append(readme)
        elif isinstance(readme, list):
            values.extend(str(value) for value in readme if isinstance(value, str))
    if setup_cfg.has_section("metadata"):
        for option in ("long_description", "license_file", "license_files"):
            if not setup_cfg.has_option("metadata", option):
                continue
            raw = setup_cfg.get("metadata", option, raw=True).strip()
            if option == "long_description":
                prefix, separator, payload = raw.partition(":")
                if not separator or prefix.strip().lower() != "file":
                    continue
                raw = payload
            for line in raw.replace(",", "\n").splitlines():
                if line.strip():
                    values.append(line.strip())
    values.extend(str(value) for value in setup_info.get("build_inputs", ()))

    normalized: list[str] = []
    for value in values:
        candidate = Path(value.strip())
        if (
            not value.strip()
            or candidate.is_absolute()
            or ".." in candidate.parts
            or candidate.suffix.lower() not in {".md", ".rst"}
        ):
            continue
        relative = _normalize_rel(value)
        if (project / relative).is_file():
            normalized.append(relative)
    return tuple(dict.fromkeys(normalized))


def _distribution_name(
    pyproject: dict,
    setup_cfg: configparser.ConfigParser,
    setup_info: dict,
) -> str | None:
    project = pyproject.get("project")
    if isinstance(project, dict) and str(project.get("name") or "").strip():
        return str(project["name"]).strip()
    poetry = (
        pyproject.get("tool", {}).get("poetry", {})
        if isinstance(pyproject.get("tool"), dict)
        else {}
    )
    if isinstance(poetry, dict) and str(poetry.get("name") or "").strip():
        return str(poetry["name"]).strip()
    if setup_cfg.has_option("metadata", "name"):
        return setup_cfg.get("metadata", "name").strip() or None
    return str(setup_info.get("name") or "").strip() or None


def _configured_package_roots(
    project: Path,
    pyproject: dict,
    setup_cfg: configparser.ConfigParser,
    setup_info: dict,
) -> list[str]:
    roots: list[str] = []
    tool = pyproject.get("tool") if isinstance(pyproject.get("tool"), dict) else {}
    setuptools = tool.get("setuptools") if isinstance(tool, dict) else {}
    if isinstance(setuptools, dict):
        package_dir = setuptools.get("package-dir")
        if isinstance(package_dir, dict):
            roots.extend(str(value) for value in package_dir.values() if str(value).strip())
        packages = setuptools.get("packages")
        if isinstance(packages, dict):
            find = packages.get("find")
            if isinstance(find, dict):
                where = find.get("where")
                if isinstance(where, list):
                    roots.extend(str(value) for value in where)
                elif isinstance(where, str):
                    roots.append(where)
    hatch = tool.get("hatch") if isinstance(tool, dict) else {}
    if isinstance(hatch, dict):
        wheel = (
            hatch.get("build", {}).get("targets", {}).get("wheel", {})
            if isinstance(hatch.get("build"), dict)
            else {}
        )
        packages = wheel.get("packages") if isinstance(wheel, dict) else None
        if isinstance(packages, list):
            roots.extend(_package_parent(str(value)) for value in packages)
    uv = tool.get("uv") if isinstance(tool, dict) else {}
    if isinstance(uv, dict):
        backend = uv.get("build-backend")
        if isinstance(backend, dict) and isinstance(backend.get("module-root"), str):
            roots.append(backend["module-root"])
    if setup_cfg.has_option("options", "package_dir"):
        raw = setup_cfg.get("options", "package_dir")
        for line in raw.splitlines():
            value = line.partition("=")[2].strip() if "=" in line else line.strip()
            if value:
                roots.append(value)
    if setup_cfg.has_option("options.packages.find", "where"):
        roots.extend(
            item.strip()
            for item in setup_cfg.get("options.packages.find", "where").splitlines()
            if item.strip()
        )
    roots.extend(str(value) for value in setup_info.get("package_roots", []))
    return roots


def _observed_package_roots(project: Path, test_files: Iterable[Path]) -> list[str]:
    if (project / "src").is_dir() and any(
        path.suffix == ".py"
        for path in iter_repository_files(
            project / "src",
            excluded_parts=_PYTHON_SOURCE_EXCLUDED_PARTS,
        )
    ):
        return ["src"]
    if any(
        child.is_dir()
        and child.name not in {"tests", "test", "docs", "examples"}
        and ((child / "__init__.py").is_file() or any(child.glob("*.py")))
        for child in project.iterdir()
    ):
        return ["."]
    if any(
        child.is_file()
        and child.suffix == ".py"
        and child.name not in {"setup.py", "conftest.py"}
        and not child.name.startswith("test_")
        for child in project.iterdir()
    ):
        return ["."]
    return []


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _package_parent(value: str) -> str:
    path = Path(value)
    if len(path.parts) <= 1:
        return "."
    return str(Path(*path.parts[:-1]))


def _normalize_rel(value: str) -> str:
    normalized = str(Path(value.strip()))
    return "." if normalized in {"", "."} else normalized


def _rel(root: Path, path: Path) -> str:
    try:
        value = str(path.resolve().relative_to(root.resolve()))
    except (OSError, ValueError):
        value = str(path)
    return "." if value in {"", "."} else value


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _skip_source(path: Path, repo_path: Path) -> bool:
    return repository_path_is_excluded(
        path,
        repo_path,
        excluded_parts=_PYTHON_SOURCE_EXCLUDED_PARTS,
    )
