# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated execution."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    EXECUTION_LABEL,
    docker_build_options,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    RepoEnv,
    RepoRef,
    RuntimeConfig,
)

BUILD_STEP_MARKER = "__PROGRAMGEN_BUILD_STEP__"
BUILD_STEP_FAILURE_MARKER = "__PROGRAMGEN_BUILD_STEP_FAILED__"

_EXECUTION_WORKSPACE = ContextVar("programgen_execution_workspace", default=None)


def current_execution_workspace() -> Path | None:
    return _EXECUTION_WORKSPACE.get()


@contextmanager
def execution_workspace(workspace: Path):
    """Carry worker ownership into probes/validation using temporary directories."""
    token = _EXECUTION_WORKSPACE.set(workspace.resolve())
    try:
        yield
    finally:
        _EXECUTION_WORKSPACE.reset(token)


def isolated_process_env(
    workspace: Path,
    overrides: Mapping[str, str] | None = None,
    *,
    prepare: bool = True,
) -> dict[str, str]:
    """Return an environment bounded to one untrusted execution workspace."""

    boundary = workspace.resolve()
    # Credentials belong to the controller, never candidate/reference tools.
    safe_keys = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM"}
    env = {key: value for key, value in os.environ.items() if key in safe_keys}
    # Console scripts may be launched by absolute path or pipx without activating
    # their venv. Validation must still find the Python/pytest installed with us.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", os.defpath)
    env.update(overrides or {})
    env["PROGRAMGEN_EXECUTION_ROOT"] = str(_EXECUTION_WORKSPACE.get() or boundary)

    # Candidate executables must not inherit repository-selection state from
    # ProgramGen. The ceiling also stops Git discovery at the task workspace.
    for key in tuple(env):
        if key.startswith("GIT_"):
            env.pop(key, None)

    home = boundary / ".programgen-home"
    isolated_dirs = {
        "HOME": home,
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_DATA_HOME": home / ".local" / "share",
        "GNUPGHOME": home / ".gnupg",
        "TMPDIR": boundary / ".programgen-tmp",
    }
    for key, path in isolated_dirs.items():
        if prepare:
            if not path.resolve().is_relative_to(boundary):
                raise ValueError(f"execution directory escapes workspace: {path}")
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o700)
        env[key] = str(path)

    env["GIT_CEILING_DIRECTORIES"] = str(boundary.parent)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("SSH_AUTH_SOCK", None)
    env.pop("SSH_AGENT_PID", None)
    env.pop("GPG_AGENT_INFO", None)
    return env


def docker_controller_env(workspace: Path) -> dict[str, str]:
    """Preserve Docker connection/auth settings only for trusted CLI drivers."""
    settings = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "DOCKER_API_VERSION",
        }
    }
    settings.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    return isolated_process_env(workspace, settings)


class CommandOutput(Protocol):
    stdout: str


class CommandRunner(Protocol):
    def __call__(self, args: list[str], *, timeout: int, check: bool = True) -> CommandOutput: ...


class DockerBuildRunner(Protocol):
    def __call__(self, args: list[str], *, cwd: Path, timeout: int, log_path: Path) -> Any: ...


class DockerTestRunner(Protocol):
    def __call__(
        self,
        image_tag: str,
        workdir: str,
        command: str,
        state: StageState,
        *,
        timeout_seconds: float,
        network_none: bool,
    ) -> str | None: ...


class EnvironmentBuilder(Protocol):
    def __call__(
        self,
        repo_path: Path,
        dockerfile: str,
        image_tag: str,
        state: StageState,
        *,
        build_context_inputs: tuple[str, ...],
        timeout_seconds: float | None,
        runtime: RuntimeConfig,
    ) -> bool: ...


@dataclass(frozen=True)
class ExecutionDrivers:
    """Explicit adapters to existing helpers, evaluated afresh for each recipe."""

    command: CommandRunner | None = None
    docker_build: DockerBuildRunner | None = None
    reset_output: Callable[[Path], None] | None = None
    docker_tests: DockerTestRunner | None = None
    environment_builder: EnvironmentBuilder | None = None
    docker_available: bool | None = None


@dataclass(frozen=True)
class ReferenceBuildRequest:
    ref: RepoRef
    runtime: RuntimeConfig | None
    build_script: str
    source_dir: Path
    out_dir: Path
    build_dir: Path
    dockerfile: str
    image_tag: str
    log_path: Path
    packages: tuple[str, ...]
    install_rust: bool
    build_timeout_seconds: int
    smoke_timeout_seconds: int | None = None
    runtime_manifest: dict[str, Any] | None = None


@dataclass(frozen=True)
class MeasuredTestRequest:
    config: CreateConfig
    repo_path: Path
    env: RepoEnv
    state: StageState
    command: str
    timeout_seconds: float


@dataclass(frozen=True)
class MeasuredTestOutput:
    """Raw measured evidence, never an acceptance decision or quality override."""

    text: str
    note: str


@dataclass(frozen=True)
class EnvironmentBuildRequest:
    config: CreateConfig
    repo_path: Path
    env: RepoEnv
    state: StageState
    dockerfile: str
    build_context_inputs: tuple[str, ...]
    timeout_seconds: float | None


@runtime_checkable
class ExecutionBackend(Protocol):
    def build_reference(self, request: ReferenceBuildRequest) -> Path: ...

    def run_measured_tests(self, request: MeasuredTestRequest) -> MeasuredTestOutput | None: ...


@runtime_checkable
class EnvironmentPreparation(Protocol):
    """Optional image preparation; source-based backends can omit this hook."""

    def prepare_environment(self, request: EnvironmentBuildRequest) -> bool: ...


class DockerExecutionBackend:
    def __init__(self, drivers: ExecutionDrivers):
        self.drivers = drivers

    def _docker_available(self) -> bool:
        return (
            self.drivers.docker_available
            if self.drivers.docker_available is not None
            else bool(shutil.which("docker"))
        )

    def build_reference(self, request: ReferenceBuildRequest) -> Path:
        run = self.drivers.command
        build = self.drivers.docker_build
        reset = self.drivers.reset_output
        if run is None or build is None or reset is None:
            raise ValueError(
                "Docker reference execution requires command, build and output drivers"
            )
        (request.build_dir / "Dockerfile").write_text(request.dockerfile)
        build(
            [
                "docker",
                "build",
                *docker_build_options(docker_name=request.ref.docker_name, runtime=request.runtime),
                "-t",
                request.image_tag,
                ".",
            ],
            cwd=request.build_dir,
            timeout=request.build_timeout_seconds,
            log_path=request.log_path,
        )
        cid = run(
            [
                "docker",
                "create",
                "--label",
                f"{EXECUTION_LABEL}={request.ref.docker_name}",
                request.image_tag,
            ],
            timeout=120,
        ).stdout.strip()
        try:
            reset(request.out_dir)
            run(["docker", "cp", f"{cid}:/out/.", str(request.out_dir)], timeout=300)
        finally:
            run(["docker", "rm", "-f", cid], check=False, timeout=120)
        return request.out_dir / "executable"

    def run_measured_tests(self, request: MeasuredTestRequest) -> MeasuredTestOutput | None:
        if not request.env.built or not self._docker_available():
            return None
        run = self.drivers.docker_tests
        if run is None:
            raise ValueError("Docker measurement requires a test execution driver")
        text = run(
            request.env.image_tag,
            request.env.workdir,
            request.command,
            request.state,
            timeout_seconds=request.timeout_seconds,
            network_none=request.config.env.block_network,
        )
        return (
            MeasuredTestOutput(text, "measured inside built env image")
            if text is not None
            else None
        )

    def prepare_environment(self, request: EnvironmentBuildRequest) -> bool:
        if not self._docker_available():
            return False
        build = self.drivers.environment_builder
        if build is None:
            raise ValueError("Docker environment preparation requires a build driver")
        return build(
            request.repo_path,
            request.dockerfile,
            request.env.image_tag,
            request.state,
            build_context_inputs=request.build_context_inputs,
            timeout_seconds=request.timeout_seconds,
            runtime=request.config.runtime,
        )


BackendFactory = Callable[[ExecutionDrivers], ExecutionBackend]


_BACKENDS: dict[str, BackendFactory] = {
    "docker": DockerExecutionBackend,
}


_BUILTINS = frozenset(_BACKENDS)


_REGISTRY_LOCK = threading.RLock()


def _backend_name(value: str) -> str:
    return str(value).strip().lower().replace("_", "-")


def registered_execution_backends() -> tuple[str, ...]:
    with _REGISTRY_LOCK:
        return tuple(sorted(_BACKENDS))


def normalize_execution_backend(value: str) -> str:
    name = _backend_name(value)
    if name not in registered_execution_backends():
        raise ValueError(
            f"runtime.backend must be one of {list(registered_execution_backends())}; unregistered backend {value!r}"
        )
    return name


def register_execution_backend(name: str, factory: BackendFactory) -> None:
    name = _backend_name(name)
    if not re.fullmatch(r"[a-z][a-z0-9.-]*", name):
        raise ValueError(f"invalid execution backend name: {name!r}")
    if not callable(factory):
        raise TypeError("execution backend factory must be callable")
    with _REGISTRY_LOCK:
        if name in _BACKENDS:
            raise ValueError(f"execution backend is already registered: {name}")
        _BACKENDS[name] = factory


def unregister_execution_backend(name: str) -> None:
    name = _backend_name(name)
    with _REGISTRY_LOCK:
        if name in _BUILTINS:
            raise ValueError(f"cannot unregister built-in execution backend: {name}")
        if name not in _BACKENDS:
            raise ValueError(f"execution backend is not registered: {name}")
        del _BACKENDS[name]


def get_execution_backend(name: str, drivers: ExecutionDrivers | None = None) -> ExecutionBackend:
    name = _backend_name(name)
    with _REGISTRY_LOCK:
        factory = _BACKENDS.get(name)
    if factory is None:
        raise ValueError(
            f"runtime.backend must be one of {list(registered_execution_backends())}; unregistered backend {name!r}"
        )
    backend = factory(drivers or ExecutionDrivers())
    if not isinstance(backend, ExecutionBackend):
        raise TypeError(
            f"execution backend {name!r} must implement build_reference and run_measured_tests"
        )
    return backend


def execute_reference_build(request: ReferenceBuildRequest, *, drivers: ExecutionDrivers) -> Path:
    return get_execution_backend(
        request.runtime.backend if request.runtime is not None else "docker", drivers
    ).build_reference(request)


def execute_measured_tests(
    request: MeasuredTestRequest, *, drivers: ExecutionDrivers
) -> MeasuredTestOutput | None:
    return get_execution_backend(request.config.runtime.backend, drivers).run_measured_tests(
        request
    )


def prepare_execution_environment(
    request: EnvironmentBuildRequest, *, drivers: ExecutionDrivers
) -> bool:
    # Older API callers use this pre-loader sentinel with injected measured
    # evidence to suppress image preparation. It is deliberately not a
    # registered execution backend and remains invalid in user configuration.
    if (
        _backend_name(request.config.runtime.backend) == "local"
        and "local" not in registered_execution_backends()
    ):
        return False
    backend = get_execution_backend(request.config.runtime.backend, drivers)
    return (
        backend.prepare_environment(request)
        if isinstance(backend, EnvironmentPreparation)
        else False
    )


@dataclass(frozen=True)
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class CommandError(RuntimeError):
    def __init__(self, result: CommandResult):
        self.result = result
        joined = " ".join(result.args)
        super().__init__(
            f"Command failed with exit code {result.returncode}: {joined}\n"
            f"stdout:\n{result.stdout}\n\nstderr:\n{result.stderr}"
        )


def run(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 600,
    check: bool = True,
) -> CommandResult:
    proc = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        text=True,
        encoding="utf-8",
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )
    result = CommandResult(
        args=args,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
    if check and result.returncode != 0:
        raise CommandError(result)
    return result
