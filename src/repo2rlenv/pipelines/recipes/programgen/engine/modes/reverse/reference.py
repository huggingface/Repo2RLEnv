# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes reverse reference."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    run_agent_session as run_claude_code_session,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import build_gold_prompt
from repo2rlenv.pipelines.recipes.programgen.engine.execution import (
    BUILD_STEP_FAILURE_MARKER,
    BUILD_STEP_MARKER,
    CommandError,
    CommandResult,
    ExecutionDrivers,
    ReferenceBuildRequest,
    execute_reference_build,
    isolated_process_env,
    run,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.probes import (
    probe_output_fields,
    reference_artifact_rejection_reason,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    native_build_profile,
    runtime_setup_command,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import (
    TrivialityAssessment,
    assess_triviality,
    clone_at_ref,
    profile_project,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    ObservedCommand,
    ProjectProfile,
    ReferenceBuild,
    RepoRef,
    RuntimeConfig,
)


def run_resolve_stage(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
) -> tuple[Path, ProjectProfile, TrivialityAssessment]:
    state.start("resolve")
    repo_path = state.root / "repo"
    if not (config.dry_run and repo_path.exists()):
        clone_at_ref(ref, repo_path)
    profile = profile_project(repo_path)
    assessment = assess_triviality(profile)
    candidate_report = {
        "repo": ref,
        "profile": profile,
        "triviality": assessment,
        "recommended": not assessment.is_trivial,
    }
    state.write_json("candidate_report.json", candidate_report)
    state.finish(
        "resolve",
        {"instance_id": ref.instance_id, "recommended": not assessment.is_trivial},
    )
    if assessment.is_trivial and not config.allow_trivial:
        reasons = ", ".join(assessment.reasons)
        raise ValueError(
            "input was rejected by ProgramBench-style candidate checks "
            f"({reasons}); set [create].allow_trivial=true in config to force generation"
        )
    return repo_path, profile, assessment


def run_build_stage(
    *,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    profile: ProjectProfile,
    runtime_manifest: dict | None = None,
    smoke_timeout_seconds: int | None = None,
) -> ReferenceBuild | None:
    state.start("build")
    build_dir = state.root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = build_dir / "build_manifest.json"

    if config.dry_run:
        manifest_path.write_text(
            json.dumps(
                {"status": "dry-run", "binary_candidates": profile.candidate_binaries},
                indent=2,
            )
        )
        state.finish("build", {"dry_run": True})
        return None

    if config.executable is not None:
        build = _provided_reference_build(
            executable=config.executable,
            build_dir=build_dir,
            binary_name=config.binary or config.executable.name,
        )
        manifest_path.write_text(
            json.dumps(
                {
                    "status": "built",
                    "source": "provided",
                    "binary_name": build.binary_name,
                    "sha256": build.sha256,
                    "build_script": build.build_script,
                    "runtime_dependencies": build.runtime_dependencies,
                },
                indent=2,
                sort_keys=True,
            )
        )
        state.finish(
            "build",
            {
                "sha256": build.sha256,
                "binary_name": build.binary_name,
                "source": "provided",
            },
        )
        return build

    sdk_error = None
    if config.agent.run_agent:
        initial_manifest_mtime = (
            manifest_path.stat().st_mtime_ns if manifest_path.exists() else None
        )
        result = run_claude_code_session(
            prompt=build_gold_prompt(ref, repo_path, manifest_path),
            cwd=repo_path,
            log_path=state.logs_dir / "build_agent.jsonl",
            config=config.agent,
            manifest_path=manifest_path,
        )
        if not result.success:
            current_manifest_mtime = (
                manifest_path.stat().st_mtime_ns if manifest_path.exists() else None
            )
            # A changed manifest is an explicit agent contract, even if the
            # model/transport subsequently failed.  Do not turn an invalid or
            # incomplete contract into a silent heuristic build.
            if (
                current_manifest_mtime is not None
                and current_manifest_mtime != initial_manifest_mtime
            ):
                try:
                    candidate_manifest = json.loads(manifest_path.read_text())
                    validate_build_manifest(
                        candidate_manifest,
                        fallback_binary=config.binary or ref.name,
                    )
                except ManifestValidationError as exc:
                    state.log(
                        "build_manifest_rejection.json",
                        json.dumps(exc.as_dict(), indent=2, sort_keys=True),
                    )
                    state.finish(
                        "build",
                        {
                            "status": "rejected",
                            "reason": exc.code,
                            "manifest_errors": exc.errors,
                        },
                    )
                    raise
                except (OSError, json.JSONDecodeError) as exc:
                    error = ManifestValidationError(
                        [{"field": "manifest", "reason": f"invalid JSON: {exc}"}]
                    )
                    state.log(
                        "build_manifest_rejection.json",
                        json.dumps(error.as_dict(), indent=2, sort_keys=True),
                    )
                    state.finish("build", {"status": "rejected", "reason": error.code})
                    raise error from exc
            state.log(
                "build_agent_fallback.log",
                result.error or "agent did not produce manifest; using heuristic fallback",
            )
            sdk_error = result.error
        else:
            try:
                sdk_manifest = json.loads(manifest_path.read_text())
                # Validate before constructing a Dockerfile.  In particular,
                # an agent's explanatory prose must never become an apt
                # package or an output path.  Validation failures are
                # terminal for this agent-produced contract; silently
                # switching to a heuristic build would hide the evidence and
                # could build a different program than the model described.
                sdk_manifest = validate_build_manifest(
                    sdk_manifest,
                    fallback_binary=config.binary or ref.name,
                )
                build = build_reference_from_manifest(
                    repo_path=repo_path,
                    ref=ref,
                    manifest=sdk_manifest,
                    binary=config.binary,
                    work_dir=state.root,
                    runtime=config.runtime,
                    runtime_manifest=runtime_manifest,
                    smoke_timeout_seconds=smoke_timeout_seconds,
                )
                manifest = {
                    "status": "built",
                    "source": build.source,
                    "binary_name": build.binary_name,
                    "sha256": build.sha256,
                    "build_script": build.build_script,
                    "runtime_dependencies": build.runtime_dependencies,
                    "sdk_manifest_used": True,
                }
                manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
                state.finish(
                    "build",
                    {
                        "sha256": build.sha256,
                        "binary_name": build.binary_name,
                        "source": build.source,
                    },
                )
                return build
            except ManifestValidationError as exc:
                state.log(
                    "build_manifest_rejection.json",
                    json.dumps(exc.as_dict(), indent=2, sort_keys=True),
                )
                state.finish(
                    "build",
                    {
                        "status": "rejected",
                        "reason": exc.code,
                        "manifest_errors": exc.errors,
                    },
                )
                raise
            except (json.JSONDecodeError, OSError) as exc:
                # A file written by the agent but not parseable is also an
                # invalid contract, not an absent manifest.
                if manifest_path.exists():
                    error = ManifestValidationError(
                        [{"field": "manifest", "reason": f"invalid JSON: {exc}"}]
                    )
                    state.log(
                        "build_manifest_rejection.json",
                        json.dumps(error.as_dict(), indent=2, sort_keys=True),
                    )
                    state.finish(
                        "build",
                        {"status": "rejected", "reason": error.code},
                    )
                    raise error from exc
                sdk_error = str(exc)
                state.log("build_manifest_fallback.log", f"{exc}\n")
            except Exception as exc:
                sdk_error = str(exc)
                state.log("build_manifest_fallback.log", f"{exc}\n")

    build = build_reference(
        repo_path=repo_path,
        ref=ref,
        profile=profile,
        binary=config.binary,
        work_dir=state.root,
        runtime=config.runtime,
        runtime_manifest=runtime_manifest,
        smoke_timeout_seconds=smoke_timeout_seconds,
    )
    manifest = {
        "status": "built",
        "source": build.source,
        "binary_name": build.binary_name,
        "sha256": build.sha256,
        "build_script": build.build_script,
        "heuristic_fallback_used": True,
        "runtime_dependencies": build.runtime_dependencies,
        "sdk_error": sdk_error,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    state.finish("build", {"sha256": build.sha256, "binary_name": build.binary_name})
    return build


def _provided_reference_build(
    *, executable: Path, build_dir: Path, binary_name: str
) -> ReferenceBuild:
    source = executable.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"provided executable does not exist: {source}")
    out_dir = build_dir / "provided"
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / "executable"
    shutil.copy2(source, dest)
    dest.chmod(0o755)
    runtime_dependencies: list[str] = []
    runtime = source.parent / "runtime"
    if runtime.is_dir():
        runtime_dest = out_dir / "runtime"
        if runtime_dest.exists():
            shutil.rmtree(runtime_dest)
        shutil.copytree(runtime, runtime_dest)
        runtime_dependencies.append("runtime")
    return ReferenceBuild(
        executable=dest,
        sha256=sha256_file(dest),
        build_script="# provided executable; no source build was required\n",
        binary_name=binary_name,
        source="provided",
        runtime_dependencies=runtime_dependencies,
        build_manifest={"strategy": "provided", "source_path": str(source)},
    )


def _contained_probe_argv(
    argv: list[str], *, cwd: Path, environment: dict[str, str] | None = None
) -> list[str]:
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import contained_argv

    contained, _flag = contained_argv(
        argv, cwd=cwd, read_roots=(Path(argv[0]).resolve().parent,), environment=environment
    )
    return contained


def _run_contained_probe(argv: list[str], **kwargs):
    from repo2rlenv.pipelines.recipes.programgen.tool_isolation import cleanup, launcher_environment

    environment = kwargs.pop("env")
    kwargs.setdefault("encoding", "utf-8" if kwargs.get("text") else None)
    contained = _contained_probe_argv(argv, cwd=kwargs["cwd"], environment=environment)
    try:
        return subprocess.run(contained, env=launcher_environment(contained, environment), **kwargs)
    finally:
        cleanup(contained)


def _gold_probe_summary(
    executable: Path,
    *,
    timeout_seconds: int = 5,
    max_chars: int = 600,
    execution_env: dict[str, str] | None = None,
) -> str:
    lines: list[str] = []
    probe_env = isolated_process_env(executable.parent, execution_env)
    for args in ([], ["--help"], ["--version"]):
        label = "bare" if not args else " ".join(args)
        try:
            completed = _run_contained_probe(
                [str(executable), *args],
                cwd=executable.parent,
                text=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout_seconds,
                check=False,
                env=probe_env,
            )
            observed = probe_output_fields(completed.stdout, completed.stderr)
            stdout = _compact_probe_text(observed["stdout"], max_chars=max_chars)
            stderr = _compact_probe_text(observed["stderr"], max_chars=max_chars)
            lines.append(
                f"- {label}: returncode={completed.returncode}; stdout={stdout!r}; stderr={stderr!r}"
                f"; stdout_bytes={observed['stdout_bytes']}; stdout_sha256={observed['stdout_sha256']}"
                f"; stderr_bytes={observed['stderr_bytes']}; stderr_sha256={observed['stderr_sha256']}"
            )
        except subprocess.TimeoutExpired:
            lines.append(f"- {label}: timed out after {timeout_seconds}s")
        except OSError as exc:
            lines.append(f"- {label}: failed to execute: {exc}")
    return "\n".join(lines)


def _compact_probe_text(text: str, *, max_chars: int) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3] + "..."


def _reference_executable_unusable_reason(
    executable: Path,
    *,
    timeout_seconds: int = 5,
    execution_env: dict[str, str] | None = None,
) -> str | None:
    artifact_reason = reference_artifact_rejection_reason(executable)
    if artifact_reason is not None:
        return artifact_reason
    probes: list[tuple[list[str], subprocess.CompletedProcess[bytes] | None, str | None]] = []
    probe_env = isolated_process_env(executable.parent, execution_env)
    for args in ([], ["--help"], ["--version"]):
        try:
            completed = _run_contained_probe(
                [str(executable), *args],
                cwd=executable.parent,
                text=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout_seconds,
                check=False,
                env=probe_env,
            )
            probes.append((args, completed, None))
        except subprocess.TimeoutExpired:
            return None
        except OSError as exc:
            probes.append((args, None, str(exc)))

    outputs = [_probe_output(completed, error) for _args, completed, error in probes]
    if not outputs or not all(_looks_like_startup_import_failure(output) for output in outputs):
        return None
    fingerprints = {_startup_failure_fingerprint(output) for output in outputs}
    fingerprints.discard("")
    if len(fingerprints) > 1:
        return None
    detail = next(
        (fingerprint for fingerprint in fingerprints if fingerprint),
        "startup/import failure before argument parsing",
    )
    return f"gold executable fails during startup/import for bare, --help, and --version: {detail}"


def _probe_output(completed: subprocess.CompletedProcess[bytes] | None, error: str | None) -> str:
    if error is not None:
        return error
    if completed is None:
        return ""
    observed = probe_output_fields(completed.stdout, completed.stderr)
    return "\n".join(observed[name] for name in ("stdout", "stderr") if observed[name])


def _looks_like_startup_import_failure(output: str) -> bool:
    lowered = output.lower()
    if "usage" in lowered and "traceback" not in lowered:
        return False
    startup_markers = (
        "traceback",
        "modulenotfounderror",
        "importerror",
        "cannot import name",
        "no module named",
        "pydantic_core",
        "compiled for cpython",
        "undefined symbol",
        "cannot open shared object file",
        "glibc",
        "wrong elf class",
    )
    return any(marker in lowered for marker in startup_markers)


def _startup_failure_fingerprint(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    preferred_markers = (
        "ModuleNotFoundError",
        "ImportError",
        "cannot import name",
        "No module named",
        "pydantic_core",
        "compiled for cpython",
        "undefined symbol",
        "cannot open shared object file",
        "GLIBC",
        "wrong ELF class",
    )
    for line in reversed(lines):
        if any(marker in line for marker in preferred_markers):
            return line[:500]
    for line in reversed(lines):
        if "Traceback" not in line:
            return line[:500]
    return ""


GO_VERSION = "1.23.0"


class ManifestValidationError(ValueError):
    """Structured rejection for an agent-supplied build manifest."""

    code = "invalid-build-manifest"

    def __init__(self, errors: list[dict[str, str]]):
        self.errors = errors
        summary = "; ".join(
            f"{item.get('field', 'manifest')}: {item.get('reason', 'invalid')}" for item in errors
        )
        super().__init__(f"{self.code}: {summary}")

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "errors": list(self.errors)}


_DEBIAN_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")


_SAFE_BASENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


_SAFE_RELATIVE_PATH_RE = re.compile(r"^[A-Za-z0-9._+@%:=,-]+(?:/[A-Za-z0-9._+@%:=,-]+)*$")


def _manifest_error(field: str, reason: str) -> dict[str, str]:
    return {"field": field, "reason": reason}


def validate_build_manifest(
    manifest: object,
    *,
    fallback_binary: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize the build contract before any Docker/K8s work.

    Agent prose must never reach an ``apt-get`` command or a path join.  The
    returned copy contains only validated values and a safe default output
    path for older manifests that omitted the field.
    """

    errors: list[dict[str, str]] = []
    if not isinstance(manifest, dict):
        raise ManifestValidationError([_manifest_error("manifest", "must be a JSON object")])

    commands = manifest.get("build_commands")
    if not isinstance(commands, list) or not commands:
        errors.append(_manifest_error("build_commands", "must be a non-empty list of strings"))
    elif any(not isinstance(command, str) or not command.strip() for command in commands):
        errors.append(_manifest_error("build_commands", "every item must be a non-empty string"))

    packages = manifest.get("system_packages", [])
    if not isinstance(packages, list):
        errors.append(_manifest_error("system_packages", "must be a list of Debian package names"))
    else:
        for index, package in enumerate(packages):
            if not isinstance(package, str) or not _DEBIAN_PACKAGE_RE.fullmatch(package.strip()):
                errors.append(
                    _manifest_error(
                        f"system_packages[{index}]",
                        "must be a legal Debian package name without whitespace, operators, or prose",
                    )
                )

    binary_name = manifest.get("binary_name") or fallback_binary
    if not isinstance(binary_name, str) or not _SAFE_BASENAME_RE.fullmatch(binary_name):
        errors.append(
            _manifest_error(
                "binary_name",
                "must be a safe executable basename without whitespace, slashes, or traversal",
            )
        )
    elif binary_name in {".", ".."} or ".." in binary_name:
        errors.append(_manifest_error("binary_name", "must not contain traversal"))

    expected = manifest.get("expected_output_path") or "/out/executable"
    if not isinstance(expected, str) or not expected.startswith("/out/"):
        errors.append(_manifest_error("expected_output_path", "must be an absolute /out/... path"))
    else:
        parts = expected.split("/")[2:]
        if (
            not parts
            or any(part in {"", ".", ".."} for part in parts)
            or not all(_SAFE_BASENAME_RE.fullmatch(part) for part in parts)
        ):
            errors.append(
                _manifest_error("expected_output_path", "contains an unsafe path component")
            )

    runtime_dependencies = manifest.get("runtime_dependencies", [])
    if not isinstance(runtime_dependencies, list):
        errors.append(_manifest_error("runtime_dependencies", "must be a list of relative paths"))
    else:
        for index, dependency in enumerate(runtime_dependencies):
            if (
                not isinstance(dependency, str)
                or dependency.startswith("/")
                or not _SAFE_RELATIVE_PATH_RE.fullmatch(dependency)
                or any(part in {".", ".."} for part in dependency.split("/"))
            ):
                errors.append(
                    _manifest_error(
                        f"runtime_dependencies[{index}]",
                        "must be a safe relative path inside the build output",
                    )
                )

    if errors:
        raise ManifestValidationError(errors)

    normalized = dict(manifest)
    normalized["build_commands"] = list(commands)
    normalized["system_packages"] = [str(package).strip() for package in packages]
    normalized["binary_name"] = str(binary_name)
    normalized["expected_output_path"] = str(expected)
    normalized["runtime_dependencies"] = list(runtime_dependencies)
    return normalized


def _build_step_protocol() -> str:
    return f"""set -Eeuo pipefail
programgen_build_step=build-contract-unresolved
programgen_enter_build_step() {{
  programgen_build_step="$1"
  printf '%s step=%s\n' {shlex.quote(BUILD_STEP_MARKER)} "$programgen_build_step" >&2
}}
programgen_build_step_failed() {{
  local returncode="$?"
  printf '%s step=%s returncode=%s\n' {shlex.quote(BUILD_STEP_FAILURE_MARKER)} "$programgen_build_step" "$returncode" >&2
  exit "$returncode"
}}
trap programgen_build_step_failed ERR
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_logged_docker_build(
    args: list[str], *, cwd: Path, timeout: int, log_path: Path
) -> CommandResult:
    """Run a docker build and keep its complete output on disk.

    The ledger record only carries a bounded failure summary; the full log is
    what makes a build failure attributable later (missing system library,
    toolchain, network, storage). The raised error names the log path.
    """
    try:
        result = run(args, cwd=cwd, timeout=timeout, check=False)
        output = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        output = f"{stdout}\n{stderr}\n[programgen] docker build timed out after {timeout}s\n"
        _write_build_log(log_path, args, output)
        raise
    _write_build_log(log_path, args, output)
    returncode = int(getattr(result, "returncode", 0) or 0)
    if returncode != 0:
        tail = "\n".join(output.splitlines()[-60:])
        raise CommandError(
            CommandResult(
                args=args,
                returncode=returncode,
                stdout=f"[programgen] full build log: {log_path}\n{tail}",
                stderr="",
            )
        )
    return result


def _write_build_log(log_path: Path, args: list[str], output: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("$ " + " ".join(args) + "\n" + output)
    except OSError:
        pass


def _reset_output_directory(out_dir: Path) -> None:
    """Replace exactly one build output path without following a stale symlink."""
    if out_dir.is_symlink() or (out_dir.exists() and not out_dir.is_dir()):
        out_dir.unlink()
    elif out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=False)


def build_reference(
    *,
    repo_path: Path,
    ref: RepoRef,
    profile: ProjectProfile,
    binary: str | None,
    work_dir: Path,
    runtime: RuntimeConfig | None = None,
    runtime_manifest: dict[str, Any] | None = None,
    smoke_timeout_seconds: int | None = None,
) -> ReferenceBuild:
    build_dir = work_dir / "reference-build"
    src_copy = build_dir / "src"
    out_dir = build_dir / "out"
    build_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    if src_copy.exists():
        shutil.rmtree(src_copy)
    ignore = shutil.ignore_patterns(".git", "target", "node_modules", ".venv", "__pycache__")
    shutil.copytree(repo_path, src_copy, ignore=ignore, symlinks=True)

    script = build_script_for(
        profile,
        binary,
        ref.name,
        runtime_manifest=runtime_manifest,
        repo_path=src_copy,
    )
    (build_dir / "build_gold.sh").write_text(script)
    execute_reference_build(
        ReferenceBuildRequest(
            ref=ref,
            runtime=runtime,
            build_script=script,
            source_dir=src_copy,
            out_dir=out_dir,
            build_dir=build_dir,
            dockerfile=build_dockerfile_for(profile, src_copy),
            image_tag=f"programgen-build/{ref.docker_name}:gold",
            log_path=work_dir / "logs" / "reference_build.log",
            packages=tuple(_packages_for_profile(profile, src_copy)),
            install_rust=profile.language == "rust",
            runtime_manifest=runtime_manifest,
            build_timeout_seconds=_reference_build_timeout(profile, runtime_manifest, runtime),
            smoke_timeout_seconds=smoke_timeout_seconds,
        ),
        drivers=_reference_execution_drivers(),
    )

    executable = out_dir / "executable"
    if not executable.exists():
        raise RuntimeError("reference build did not produce /out/executable")
    executable.chmod(0o755)
    return ReferenceBuild(
        executable=executable,
        sha256=sha256_file(executable),
        build_script=script,
        binary_name=binary
        or (profile.candidate_binaries[0] if profile.candidate_binaries else ref.name),
        source="built",
        runtime_dependencies=_runtime_dependencies(out_dir),
        build_manifest={
            "strategy": "heuristic",
            "build_system": profile.build_system,
            "executable_kind": _executable_kind(profile),
            "runtime_manifest": runtime_manifest,
            "smoke": _load_smoke_result(out_dir),
        },
    )


def build_reference_from_manifest(
    *,
    repo_path: Path,
    ref: RepoRef,
    manifest: dict[str, Any],
    binary: str | None,
    work_dir: Path,
    runtime: RuntimeConfig | None = None,
    runtime_manifest: dict[str, Any] | None = None,
    smoke_timeout_seconds: int | None = None,
) -> ReferenceBuild:
    manifest = validate_build_manifest(
        manifest,
        fallback_binary=binary or ref.name,
    )
    commands = [
        sanitize_manifest_command(str(cmd), repo_path)
        for cmd in manifest.get("build_commands", [])
        if str(cmd).strip()
    ]
    build_dir = work_dir / "reference-build-manifest"
    src_copy = build_dir / "src"
    out_dir = build_dir / "out"
    build_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    if src_copy.exists():
        shutil.rmtree(src_copy)
    ignore = shutil.ignore_patterns(".git", "target", "node_modules", ".venv", "__pycache__")
    shutil.copytree(repo_path, src_copy, ignore=ignore, symlinks=True)

    script = build_script_from_manifest(
        manifest,
        commands,
        str(manifest["binary_name"]),
    )
    (build_dir / "build_gold.sh").write_text(script)
    packages, install_rust = _packages_for_manifest(manifest, commands)
    execute_reference_build(
        ReferenceBuildRequest(
            ref=ref,
            runtime=runtime,
            build_script=script,
            source_dir=src_copy,
            out_dir=out_dir,
            build_dir=build_dir,
            dockerfile=_manifest_build_dockerfile(manifest),
            image_tag=f"programgen-build/{ref.docker_name}:manifest-gold",
            log_path=work_dir / "logs" / "reference_build_manifest.log",
            packages=tuple(packages),
            install_rust=install_rust,
            runtime_manifest=runtime_manifest,
            build_timeout_seconds=_reference_build_timeout(
                runtime_manifest=runtime_manifest or manifest, runtime=runtime
            ),
            smoke_timeout_seconds=smoke_timeout_seconds,
        ),
        drivers=_reference_execution_drivers(),
    )
    executable = out_dir / "executable"
    if not executable.exists():
        raise RuntimeError("manifest build did not produce /out/executable")
    executable.chmod(0o755)
    return ReferenceBuild(
        executable=executable,
        sha256=sha256_file(executable),
        build_script=script,
        binary_name=str(manifest["binary_name"]),
        source="built",
        runtime_dependencies=[str(dep) for dep in manifest.get("runtime_dependencies", [])],
        build_manifest={
            **manifest,
            "runtime_manifest": runtime_manifest,
            "smoke": _load_smoke_result(out_dir),
        },
    )


def _manifest_build_dockerfile(manifest: dict[str, Any]) -> str:
    packages = [
        "bash",
        "ca-certificates",
        "curl",
        "git",
        "build-essential",
        "pkg-config",
        "cmake",
        "python3",
    ]
    commands = [str(cmd) for cmd in manifest.get("build_commands", [])]
    toolchains = infer_manifest_toolchains(commands)
    for pkg in manifest.get("system_packages", []):
        package = str(pkg).strip()
        if not package:
            continue
        if "go" in toolchains and package in {"go", "golang", "golang-go"}:
            continue
        packages.append(package)
    if "go" in toolchains:
        packages.extend(["wget", "tar"])
    if "meson" in toolchains:
        packages.extend(["meson", "ninja-build"])
    package_line = " ".join(shlex.quote(pkg) for pkg in dict.fromkeys(packages))
    rust_setup = ""
    if "rust" in toolchains:
        rust_setup = (
            "\nRUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs "
            "| sh -s -- -y\n"
            'ENV PATH="/root/.cargo/bin:${PATH}"\n'
        )
    go_setup = _go_toolchain_setup() if "go" in toolchains else ""
    return f"""FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends {package_line} \\
    && rm -rf /var/lib/apt/lists/*
{go_setup}{rust_setup}WORKDIR /src
COPY src/ /src/
COPY build_gold.sh /build_gold.sh
RUN chmod +x /build_gold.sh && /build_gold.sh
"""


def sanitize_manifest_command(command: str, repo_path: Path) -> str:
    return command.replace(str(repo_path.resolve()), "/src")


def infer_manifest_toolchains(commands: list[str]) -> set[str]:
    joined = "\n".join(commands)
    result: set[str] = set()
    if "cargo " in joined or joined.strip().startswith("cargo"):
        result.add("rust")
    if "go build" in joined or "go test" in joined or joined.strip().startswith("go "):
        result.add("go")
    if re.search(r"(?m)(?:^|[;&|\s])meson(?:\s|$)", joined):
        result.add("meson")
    return result


def _reference_execution_drivers() -> ExecutionDrivers:
    """Preserve explicit command/logging dependencies for both reference recipes."""
    return ExecutionDrivers(
        command=run,
        docker_build=_run_logged_docker_build,
        reset_output=_reset_output_directory,
    )


def _base_build_packages() -> list[str]:
    return [
        "bash",
        "ca-certificates",
        "curl",
        "git",
        "build-essential",
        "pkg-config",
        "cmake",
        "python3",
        "python3-pip",
        "python3-venv",
        "tar",
        "gzip",
        "libcurl4-openssl-dev",
        "libedit-dev",
        "libffi-dev",
        "libncurses-dev",
        "libreadline-dev",
        "libsqlite3-dev",
        "libssl-dev",
        "libxml2-dev",
        "libyaml-dev",
        "zlib1g-dev",
    ]


def _packages_for_profile(profile: ProjectProfile, repo_path: Path | None = None) -> list[str]:
    packages = _base_build_packages()
    if profile.language == "go":
        packages.append("golang-go")
    if profile.build_system == "npm":
        packages.extend(["nodejs", "npm"])
    if profile.build_system == "meson":
        packages.extend(["meson", "ninja-build"])
    if profile.build_system == "autotools":
        packages.extend(["autoconf", "automake", "libtool", "bison", "flex"])
    if profile.language == "rust":
        packages.extend(_rust_system_packages(repo_path))
    return packages


def _native_profile(profile: ProjectProfile) -> dict[str, Any] | None:
    if profile.language not in {"c", "cpp", "c++", "mixed"}:
        return None
    return native_build_profile(profile.language, profile.build_system)


def _reference_build_timeout(
    profile: ProjectProfile | None = None,
    runtime_manifest: dict[str, Any] | None = None,
    runtime: RuntimeConfig | None = None,
) -> int:
    """Resolve the deadline enforced by Docker reference-image builds.

    Native manifests carry an explicit profile deadline.  Older manifests may
    omit it, so use the current native profile when the project profile is
    available, then the runtime deadline, and finally the historical bound.
    """
    manifest = runtime_manifest if isinstance(runtime_manifest, dict) else {}
    profile_data = manifest.get("build_profile")
    value = profile_data.get("build_timeout_seconds") if isinstance(profile_data, dict) else None
    if (
        value is None
        and profile is not None
        and profile.language
        in {
            "c",
            "cpp",
            "c++",
            "mixed",
        }
    ):
        value = native_build_profile(profile.language, profile.build_system).get(
            "build_timeout_seconds"
        )
    if value is None and runtime is not None:
        value = runtime.timeout_seconds
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        timeout = 3600
    return timeout if timeout > 0 else 3600


def _native_export_line(native: dict[str, Any] | None) -> str:
    """Render native compiler variables as shell-safe exports.

    Make assignments with flags contain spaces (for example
    ``CFLAGS=-std=c11 -Wno-error``); placing those raw tokens before ``make``
    makes the shell try to execute ``-Wno-error``.  Splitting the key/value and
    quoting only the value preserves the assignment while also making the
    generated script usable outside the Dockerfile ENV layer.
    """
    if not native:
        return "true"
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


def _packages_for_manifest(manifest: dict[str, Any], commands: list[str]) -> tuple[list[str], bool]:
    packages = _base_build_packages()
    packages.extend(str(pkg) for pkg in manifest.get("system_packages", []) if str(pkg).strip())
    toolchains = infer_manifest_toolchains(commands)
    if "go" in toolchains:
        packages.append("golang-go")
    if "meson" in toolchains:
        packages.extend(["meson", "ninja-build"])
    return packages, "rust" in toolchains


def build_script_from_manifest(
    manifest: dict[str, Any], commands: list[str], binary_name: str
) -> str:
    body = "\n".join(commands)
    expected = str(manifest.get("expected_output_path") or "").strip()
    quoted_binary = shlex.quote(binary_name)
    copy_expected = ""
    if expected and expected != "/out/executable":
        copy_expected = f"\nif [ -f {shlex.quote(expected)} ]; then cp {shlex.quote(expected)} /out/executable; fi\n"
    return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step build-contract-unresolved
mkdir -p /out
{body}
programgen_enter_build_step artifact
{copy_expected}
if [ ! -f /out/executable ]; then
  candidate=$(find . -type f -perm -111 -name {quoted_binary} -print -quit)
  if [ -z "$candidate" ]; then
    candidate=$(find . -type f -perm -111 ! -path '*/.git/*' -print -quit)
  fi
  test -n "$candidate"
  cp "$candidate" /out/executable
fi
chmod +x /out/executable
"""


def _rust_system_packages(repo_path: Path | None) -> list[str]:
    """Provision known native Cargo dependencies from the declared graph.

    Cargo.lock includes transitive build dependencies such as prost-build and
    bindgen. Cargo.toml also covers repositories without a committed lockfile
    and dependencies renamed at the workspace or target level.
    """
    if repo_path is None:
        return []
    crates: set[str] = set()

    def visit(value: Any) -> None:
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            if key in {"dependencies", "build-dependencies", "dev-dependencies"}:
                if isinstance(child, dict):
                    for alias, detail in child.items():
                        name = detail.get("package", alias) if isinstance(detail, dict) else alias
                        crates.add(str(name))
            elif isinstance(child, dict):
                visit(child)

    for name in ("Cargo.lock", "Cargo.toml"):
        for path in repo_path.rglob(name):
            if path.is_symlink() or not path.is_file():
                continue
            if any(
                part in {"target", ".git", "node_modules"}
                for part in path.relative_to(repo_path).parts
            ):
                continue
            try:
                if path.stat().st_size > 5 * 1024 * 1024:
                    continue
                data = tomllib.loads(path.read_text())
            except (OSError, UnicodeError, tomllib.TOMLDecodeError):
                continue
            if name == "Cargo.lock":
                crates.update(
                    str(item.get("name", ""))
                    for item in data.get("package", [])
                    if isinstance(item, dict)
                )
            else:
                visit(data)
    return sorted(
        package for package, dependencies in RUST_SYSTEM_PACKAGES.items() if crates & dependencies
    )


RUST_SYSTEM_PACKAGES: dict[str, set[str]] = {
    "protobuf-compiler": {
        "prost-build",
        "tonic-build",
        "tonic-prost-build",
        "protobuf-codegen",
    },
    "libclang-dev": {"bindgen", "clang-sys", "llvm-sys"},
    "llvm-dev": {"llvm-sys", "inkwell"},
    "libssl-dev": {"openssl-sys"},
    "libasound2-dev": {"alsa-sys", "cpal"},
    "libglib2.0-dev": {"glib-sys", "gobject-sys", "gio-sys"},
    "libxkbcommon-dev": {"xkbcommon", "xkbcommon-dl", "xkbcommon-sys"},
    "libgtk-3-dev": {"gtk-sys", "gdk-sys"},
    "libgtk-4-dev": {"gtk4-sys", "gdk4-sys"},
    "libadwaita-1-dev": {"libadwaita-sys"},
    "libwebkit2gtk-4.1-dev": {"webkit2gtk-sys", "javascriptcore-rs-sys"},
    "libsoup-3.0-dev": {"soup3-sys"},
    "libsoup2.4-dev": {"soup2-sys"},
    "libayatana-appindicator3-dev": {"libappindicator-sys"},
    "librsvg2-dev": {"librsvg", "librsvg-sys"},
    "libpango1.0-dev": {"pango-sys"},
    "libcairo2-dev": {"cairo-sys-rs"},
    "libatk1.0-dev": {"atk-sys"},
    "libgdk-pixbuf-2.0-dev": {"gdk-pixbuf-sys"},
    "libdbus-1-dev": {"libdbus-sys"},
    "libudev-dev": {"libudev-sys"},
    "libfontconfig-dev": {
        "fontconfig-sys",
        "servo-fontconfig-sys",
        "yeslogic-fontconfig-sys",
    },
    "libfreetype-dev": {"freetype-sys", "servo-freetype-sys"},
    "libwayland-dev": {"wayland-sys", "wayland-client", "smithay-client-toolkit"},
    "libxcb1-dev": {"x11rb", "xcb"},
    "libxcb-render0-dev": {"x11rb", "xcb"},
    "libxcb-shape0-dev": {"x11rb", "xcb"},
    "libxcb-xfixes0-dev": {"x11rb", "xcb"},
    "libx11-dev": {"x11-dl", "x11"},
    "libxi-dev": {"x11-dl"},
    "libxrandr-dev": {"x11-dl"},
    "libxcursor-dev": {"x11-dl"},
    "libgl1-mesa-dev": {
        "glutin_glx_sys",
        "glutin_egl_sys",
        "gl_generator",
        "khronos-egl",
    },
    "libegl1-mesa-dev": {"glutin_egl_sys", "khronos-egl"},
    "libvulkan-dev": {"ash-window"},
    "libsdl2-dev": {"sdl2-sys"},
    "libzstd-dev": {"zstd-sys"},
    "libbz2-dev": {"bzip2-sys"},
    "liblzma-dev": {"lzma-sys"},
    "libsnappy-dev": {"snappy-sys"},
    "librocksdb-dev": {"librocksdb-sys"},
    "libleveldb-dev": {"leveldb-sys"},
    "libpq-dev": {"pq-sys"},
    "libsqlite3-dev": {"libsqlite3-sys"},
    "default-libmysqlclient-dev": {"mysqlclient-sys"},
    "libhidapi-dev": {"hidapi"},
    "libusb-1.0-0-dev": {"libusb1-sys", "rusb"},
    "libgstreamer1.0-dev": {"gstreamer-sys"},
    "libgstreamer-plugins-base1.0-dev": {
        "gstreamer-base-sys",
        "gstreamer-app-sys",
        "gstreamer-video-sys",
    },
    "libpulse-dev": {"libpulse-sys"},
    "libsodium-dev": {"libsodium-sys", "libsodium-sys-stable"},
    "libgmp-dev": {"gmp-mpfr-sys", "rug"},
    "libmpfr-dev": {"gmp-mpfr-sys"},
    "nasm": {"rav1e", "ravif", "nasm-rs"},
    "libavcodec-dev": {"ffmpeg-sys-next", "ffmpeg-sys"},
    "libavformat-dev": {"ffmpeg-sys-next", "ffmpeg-sys"},
    "libavutil-dev": {"ffmpeg-sys-next", "ffmpeg-sys"},
    "libswscale-dev": {"ffmpeg-sys-next", "ffmpeg-sys"},
    "libopus-dev": {"opus-sys", "audiopus_sys"},
    "libvpx-dev": {"vpx-sys"},
    "libjpeg-dev": {"mozjpeg-sys"},
    "libpng-dev": {"libpng-sys"},
    "libwebp-dev": {"libwebp-sys"},
    "libcap-dev": {"caps"},
    "libseccomp-dev": {"libseccomp-sys"},
    "libbpf-dev": {"libbpf-sys"},
    "libelf-dev": {"libbpf-sys"},
    "libpcap-dev": {"pcap"},
    "libsystemd-dev": {"libsystemd-sys", "systemd"},
    "libpam0g-dev": {"pam-sys"},
    "libkrb5-dev": {"libgssapi-sys"},
    "libevdev-dev": {"evdev-sys"},
    "libinput-dev": {"input-sys"},
    "libonig-dev": {"onig_sys"},
    "libpcre2-dev": {"pcre2-sys"},
    "libmagic-dev": {"magic-sys"},
    "libarchive-dev": {"libarchive"},
    "libtesseract-dev": {"tesseract-sys"},
    "libleptonica-dev": {"leptonica-sys"},
    "libopencv-dev": {"opencv"},
    "libgeos-dev": {"geos-sys"},
    "libproj-dev": {"proj-sys"},
    "libgdal-dev": {"gdal-sys"},
    "libhdf5-dev": {"hdf5-sys"},
    "libnetcdf-dev": {"netcdf-sys"},
    "libfftw3-dev": {"fftw-sys"},
    "libopenblas-dev": {"openblas-src", "blas-src"},
    "liblapack-dev": {"lapack-src"},
    "libnghttp2-dev": {"libnghttp2-sys"},
    "libssh2-1-dev": {"libssh2-sys"},
    "libexpat1-dev": {"expat-sys"},
    "libfuse3-dev": {"fuser", "fuse"},
    "libsecret-1-dev": {"secret-service"},
    "libspeechd-dev": {"speech-dispatcher-sys"},
    "libpipewire-0.3-dev": {"pipewire-sys"},
    "libjack-jackd2-dev": {"jack-sys"},
    "libsamplerate0-dev": {"samplerate-sys"},
    "libsndfile1-dev": {"sndfile-sys"},
    "libnotify-dev": {"notify-rust"},
    "libgpgme-dev": {"gpgme-sys"},
    "libgit2-dev": set(),  # libgit2-sys vendors its own copy
    "libz-dev": {"libz-sys"},
}


def _same_filesystem_build_dirs() -> str:
    """Keep caches, temp files and build outputs on the source filesystem.

    Cargo, Go and rustup rename/hard-link files between their cache and the
    build output; when those live on different mounts (overlay upper dir vs a
    tmpfs or bind mount) the build fails with "Invalid cross-device link".
    """
    return (
        'export PROGRAMGEN_BUILD_ROOT="${PROGRAMGEN_BUILD_ROOT:-$PWD/.programgen-build}"\n'
        'mkdir -p "$PROGRAMGEN_BUILD_ROOT/tmp" "$PROGRAMGEN_BUILD_ROOT/target" '
        '"$PROGRAMGEN_BUILD_ROOT/go-build" "$PROGRAMGEN_BUILD_ROOT/go-mod"\n'
        'export TMPDIR="$PROGRAMGEN_BUILD_ROOT/tmp"\n'
        'export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PROGRAMGEN_BUILD_ROOT/target}"\n'
        'export GOTMPDIR="$PROGRAMGEN_BUILD_ROOT/tmp" GOCACHE="$PROGRAMGEN_BUILD_ROOT/go-build" '
        'GOMODCACHE="$PROGRAMGEN_BUILD_ROOT/go-mod"\n'
    )


def _rust_wrapper_setup(repo_path: Path | None) -> str:
    """Skip an absent optional compiler cache, retaining every other wrapper."""
    configured: dict[str, str] = {}
    if repo_path is not None:
        # Cargo prefers the extensionless config if both files exist.
        for name in ("config", "config.toml"):
            path = repo_path / ".cargo" / name
            if not path.is_file() or path.is_symlink():
                continue
            try:
                data = tomllib.loads(path.read_text())
            except (OSError, UnicodeError, tomllib.TOMLDecodeError):
                continue
            build = data.get("build", {})
            if isinstance(build, dict):
                for field, variable in (
                    ("rustc-wrapper", "RUSTC_WRAPPER"),
                    ("rustc-workspace-wrapper", "RUSTC_WORKSPACE_WRAPPER"),
                ):
                    value = build.get(field)
                    if isinstance(value, str):
                        configured[variable] = value
            break
    lines = []
    for variable in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
        fallback = shlex.quote(configured.get(variable, ""))
        lines.extend(
            [
                f"programgen_optional_wrapper=${{{variable}-{fallback}}}",
                'case "${programgen_optional_wrapper##*/}" in',
                "  sccache|cachepot)",
                '    if ! command -v "$programgen_optional_wrapper" >/dev/null 2>&1; then',
                f"      export {variable}=",
                "    fi ;;",
                "esac",
            ]
        )
    return "\n".join(lines) + "\n"


def build_dockerfile_for(profile: ProjectProfile, repo_path: Path | None = None) -> str:
    common = """FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \\
    bash ca-certificates curl git build-essential pkg-config cmake meson ninja-build python3 python3-pip python3-venv nodejs npm \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY src/ /src/
COPY build_gold.sh /build_gold.sh
RUN chmod +x /build_gold.sh && /build_gold.sh
"""
    if profile.build_system == "autotools":
        common = common.replace(
            "nodejs npm ", "nodejs npm autoconf automake libtool bison flex ", 1
        )
    if profile.language == "go":
        return common.replace(
            "bash ca-certificates curl git build-essential pkg-config cmake meson ninja-build python3 python3-pip python3-venv nodejs npm \\",
            "bash ca-certificates curl git build-essential pkg-config cmake meson ninja-build python3 python3-pip python3-venv nodejs npm wget tar \\",
        ).replace("WORKDIR /src", f"{_go_toolchain_setup()}WORKDIR /src")
    if profile.language == "rust":
        packages = _rust_system_packages(repo_path)
        if packages:
            common = common.replace("nodejs npm ", "nodejs npm " + shlex.join(packages) + " ", 1)
        channel = rust_toolchain_channel(repo_path)
        return common.replace(
            "&& rm -rf /var/lib/apt/lists/*",
            "&& rm -rf /var/lib/apt/lists/*\n"
            "RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs "
            f"| sh -s -- -y --default-toolchain {shlex.quote(channel)}\n"
            'ENV PATH="/root/.cargo/bin:${PATH}"',
        )
    native = _native_profile(profile)
    if native:
        standard = native["standard"]
        # C and C++ must keep their own compilers: assigning one to both breaks
        # every mixed-language CMake project.
        return common.replace(
            "WORKDIR /src",
            f"ENV CC={native['c_compiler']} CXX={native['cxx_compiler']} "
            f"PROGRAMGEN_NATIVE_PROFILE={native['name']} "
            f"PROGRAMGEN_NATIVE_STANDARD={standard}\nWORKDIR /src",
        )
    return common


def rust_toolchain_channel(repo_path: Path | None) -> str:
    """Channel declared by rust-toolchain(.toml), else stable.

    Nightly and beta channels are legitimate declarations: the reference
    build installs exactly that channel instead of rejecting the repository.
    """
    if repo_path is None:
        return "stable"
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import _rust_toolchain

    channel, _source = _rust_toolchain(repo_path, "stable")
    channel = channel.strip()
    if not re.fullmatch(
        r"(?:stable|beta|nightly|\d+\.\d+(?:\.\d+)?)(?:-\d{4}-\d{2}-\d{2})?(?:-[A-Za-z0-9_.-]+)?",
        channel,
    ):
        return "stable"
    return channel


def _go_module_dir(repo_path: Path | None) -> str:
    """Relative directory holding go.mod when it is not at the repository root."""
    if repo_path is None or (repo_path / "go.mod").is_file():
        return ""
    candidates = []
    for path in repo_path.rglob("go.mod"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.parent.relative_to(repo_path)
        if any(
            part in {".git", "node_modules", "vendor", "testdata", "examples", "example"}
            for part in relative.parts
        ):
            continue
        candidates.append(relative)
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (len(item.parts), str(item)))
    return str(candidates[0])


def _go_embed_frontend_dirs(repo_path: Path | None, module_dir: str = "") -> list[str]:
    """Directories named by ``//go:embed`` that are absent and buildable with npm."""
    if repo_path is None:
        return []
    root = repo_path / module_dir if module_dir else repo_path
    if not root.is_dir():
        return []
    missing: list[str] = []
    for go_file in root.rglob("*.go"):
        if go_file.is_symlink() or any(
            part in {".git", "node_modules", "vendor"} for part in go_file.relative_to(root).parts
        ):
            continue
        try:
            if go_file.stat().st_size > 2 * 1024 * 1024:
                continue
            text = go_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in re.finditer(r"(?m)^\s*//go:embed\s+(.+)$", text):
            for pattern in match.group(1).split():
                pattern = pattern.strip("\"'")
                top = pattern.split("/")[0].rstrip("*")
                if not top or top.startswith("."):
                    continue
                target = go_file.parent / top
                if target.exists():
                    continue
                for frontend in (go_file.parent, root):
                    if (frontend / "package.json").is_file():
                        relative = str(frontend.relative_to(root)) or "."
                        if relative not in missing:
                            missing.append(relative)
                        break
    return missing


def _go_toolchain_setup() -> str:
    return f"""ENV GOLANG_VERSION={GO_VERSION}
RUN curl -fsSL "https://go.dev/dl/go${{GOLANG_VERSION}}.linux-amd64.tar.gz" -o /tmp/go.tgz \\
    && rm -rf /usr/local/go \\
    && tar -C /usr/local -xzf /tmp/go.tgz \\
    && rm /tmp/go.tgz
ENV GOROOT=/usr/local/go
ENV PATH="/usr/local/go/bin:${{PATH}}"
"""


def _runtime_dependencies(out_dir: Path) -> list[str]:
    excluded = {"executable", "smoke.json", "smoke-probes"}
    return (
        sorted(path.name for path in out_dir.iterdir() if path.name not in excluded)
        if out_dir.exists()
        else []
    )


def _load_smoke_result(out_dir: Path) -> dict[str, Any] | None:
    path = out_dir / "smoke.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _executable_kind(profile: ProjectProfile) -> str:
    if profile.build_system == "python":
        return "python_wrapper"
    if profile.build_system == "npm":
        return "ts_build_wrapper" if profile.language == "typescript" else "node_wrapper"
    return "native_binary"


def _split_python_entry(entry: str) -> tuple[str, str]:
    if entry.startswith("py:module_func:"):
        return "module_func", entry.removeprefix("py:module_func:")
    if entry.startswith("py:module:"):
        return "module", entry.removeprefix("py:module:")
    if entry.startswith("py:file:"):
        return "file", entry.removeprefix("py:file:")
    return "module", entry


def _split_node_entry(entry: str) -> str:
    if entry.startswith("node:"):
        return entry.removeprefix("node:")
    if entry.startswith("npm-bin:"):
        _name, _sep, path = entry.removeprefix("npm-bin:").partition("=")
        return path or _name
    return entry


def _cmake_artifact_copy_script(preferred_names: list[str]) -> str:
    # The codemodel lists project targets, unlike a filesystem search which also
    # finds CMake's compiler/ABI checks and executable helper scripts.
    script = """import json
import os
from pathlib import Path
import shutil
import sys

preferred = json.loads(sys.argv[1])
source_root = Path.cwd().resolve()
build = source_root / "build"
reply = build / ".cmake/api/v1/reply"
indexes = sorted(reply.glob("index-*.json"))
if not indexes:
    raise SystemExit("no CMake codemodel reply")
index = json.loads(indexes[-1].read_text())
model_ref = index.get("reply", {}).get("codemodel-v2", {})
if "jsonFile" not in model_ref:
    raise SystemExit("CMake codemodel is unavailable")
model = json.loads((reply / model_ref["jsonFile"]).read_text())
choices = {}
for configuration in model.get("configurations", []):
    for target_ref in configuration.get("targets", []):
        target = json.loads((reply / target_ref["jsonFile"]).read_text())
        if target.get("type") != "EXECUTABLE":
            continue
        for artifact in target.get("artifacts", []):
            path = (build / artifact["path"]).resolve()
            if path.is_relative_to(source_root) and path.is_file() and os.access(path, os.X_OK):
                choices[str(path)] = (target["name"], path)
selected = None
for name in preferred:
    matches = [item for item in choices.values() if item[0] == name or item[1].name == name]
    if len(matches) == 1:
        selected = matches[0]
        break
    if len(matches) > 1:
        raise SystemExit("ambiguous CMake executable artifacts for " + name)
if selected is None:
    if len(choices) != 1:
        raise SystemExit("expected an identifiable CMake executable target; found: "
                         + ", ".join(sorted(item[0] for item in choices.values())))
    selected = next(iter(choices.values()))
destination = Path("/out/executable")
shutil.copyfile(selected[1], destination)
destination.chmod(0o755)
print("__PROGRAMGEN_REFERENCE_ARTIFACT__ target=" + selected[0]
      + " path=" + str(selected[1].relative_to(source_root)))
"""
    return (
        "python3 -c " + shlex.quote(script) + " " + shlex.quote(json.dumps(preferred_names)) + "\n"
    )


def _rust_artifact_selector() -> str:
    """Select a CLI reported by Cargo, never a chmod-executable shared library."""
    return """import json, os, sys
candidates = []
for line in sys.stdin:
    try:
        item = json.loads(line)
    except ValueError:
        continue
    target = item.get("target") or {}
    executable = item.get("executable")
    if (item.get("reason") == "compiler-artifact"
            and "bin" in target.get("kind", [])
            and not (item.get("profile") or {}).get("test")
            and executable and os.path.isfile(executable)
            and os.access(executable, os.X_OK)):
        candidates.append((target.get("name", ""), executable))
if not candidates:
    sys.exit("ProgramGen: Cargo produced no runnable binary target")
print(sorted(set(candidates))[0][1])
"""


def build_script_for(
    profile: ProjectProfile,
    binary: str | None,
    repo_name: str,
    *,
    runtime_manifest: dict[str, Any] | None = None,
    repo_path: Path | None = None,
) -> str:
    if profile.build_system == "python":
        entry = binary or (profile.candidate_binaries[0] if profile.candidate_binaries else "")
        kind, target = _split_python_entry(entry)
        if not target:
            raise RuntimeError("python project did not expose an executable entrypoint")
        manifest = {"runtime": "python", "version": "3.10", **(runtime_manifest or {})}
        runtime_version = str(manifest.get("version") or "").strip()
        version_parts = runtime_version.split(".")
        required_python = ".".join(version_parts[:2]) if len(version_parts) >= 2 else ""
        toolchain_root = str(manifest.get("toolchain_root") or "").strip()
        python_setup = (
            runtime_setup_command(
                manifest,
                toolchain_root=Path("/tmp/programgen-python-tools"),
                scratch_root=Path("/tmp/programgen-python-build"),
            )
            if required_python
            else "true"
        )
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
{python_setup}
mkdir -p /out/runtime/site-packages /out/runtime/src
programgen_enter_build_step dependency
python3 -m pip install --upgrade pip setuptools wheel >/tmp/programgen-pip-upgrade.log 2>&1 || true
if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f setup.cfg ]; then
  if ! python3 -m pip install --no-warn-script-location --target /out/runtime/site-packages . >/tmp/programgen-pip-install.log 2>&1; then
    echo "programgen: Python package installation failed" >&2
    tail -n 80 /tmp/programgen-pip-install.log >&2 || true
    false
  fi
elif [ -f requirements.txt ]; then
  if ! python3 -m pip install --no-warn-script-location --target /out/runtime/site-packages -r requirements.txt >/tmp/programgen-pip-install.log 2>&1; then
    echo "programgen: Python requirements installation failed" >&2
    tail -n 80 /tmp/programgen-pip-install.log >&2 || true
    false
  fi
fi
programgen_enter_build_step artifact
# Carry the exact managed interpreter used for installation into every consumer.
# Never resolve the reference against an unrelated host Python at generation time.
python3 - <<'PYBUNDLE'
from pathlib import Path
import json, shutil, sys
prefix = Path(sys.base_prefix)
if prefix == Path('/usr'):
    raise RuntimeError('Reference Python must use a relocatable managed runtime')
shutil.copytree(prefix, '/out/runtime/python',
                ignore=shutil.ignore_patterns('site-packages', '__pycache__'), symlinks=True)
Path('/out/runtime/python-version.json').write_text(json.dumps({{'version': sys.version}}))
PYBUNDLE
tar --exclude='.git' --exclude='__pycache__' --exclude='.venv' --exclude='venv' -cf - . | tar -C /out/runtime/src -xf -
cat > /out/executable <<'PYWRAP'
#!/usr/bin/env bash
set -euo pipefail
DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ENTRY_KIND={shlex.quote(kind)}
ENTRY_TARGET={shlex.quote(target)}
PROGRAMGEN_REQUIRED_PYTHON={shlex.quote(required_python)}
PROGRAMGEN_TOOLCHAIN_ROOT={shlex.quote(toolchain_root)}
export PYTHONPATH="$DIR/runtime/site-packages:$DIR/runtime/src"
programgen_python_from_toolchain() {{
  local toolchain_python_root="$1"
  local candidate
  [ -n "$PROGRAMGEN_REQUIRED_PYTHON" ] || return 1
  [ -d "$toolchain_python_root" ] || return 1
  for candidate in "$toolchain_python_root"/cpython-"$PROGRAMGEN_REQUIRED_PYTHON"-*/bin/python"$PROGRAMGEN_REQUIRED_PYTHON" "$toolchain_python_root"/cpython-"$PROGRAMGEN_REQUIRED_PYTHON".*-*/bin/python"$PROGRAMGEN_REQUIRED_PYTHON"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}}
programgen_find_python() {{
  local candidate search_root
  if [ -x "$DIR/runtime/python/bin/python3" ]; then
    printf '%s\\n' "$DIR/runtime/python/bin/python3"
    return 0
  fi
  if [ -n "${{PROGRAMGEN_PYTHON:-}}" ]; then
    printf '%s\n' "$PROGRAMGEN_PYTHON"
    return 0
  fi
  if [ -n "$PROGRAMGEN_REQUIRED_PYTHON" ]; then
    candidate="$(command -v "python$PROGRAMGEN_REQUIRED_PYTHON" || true)"
    if [ -n "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  fi
  case "$PROGRAMGEN_TOOLCHAIN_ROOT" in
    /*)
      candidate="$(programgen_python_from_toolchain "$PROGRAMGEN_TOOLCHAIN_ROOT/python" || true)"
      if [ -n "$candidate" ]; then
        printf '%s\n' "$candidate"
        return 0
      fi
      ;;
  esac
  search_root="$DIR"
  while [ "$search_root" != "/" ]; do
    if [ -n "$PROGRAMGEN_TOOLCHAIN_ROOT" ]; then
      candidate="$(programgen_python_from_toolchain "$search_root/$PROGRAMGEN_TOOLCHAIN_ROOT/python" || true)"
      if [ -n "$candidate" ]; then
        printf '%s\n' "$candidate"
        return 0
      fi
    fi
    search_root="$(dirname "$search_root")"
  done
  echo "programgen: required reference Python $PROGRAMGEN_REQUIRED_PYTHON is unavailable; rebuild the reference with its bundled runtime" >&2
  return 127
}}
PYTHON_BIN="$(programgen_find_python)"
test -x "$PYTHON_BIN"
if [ -n "$PROGRAMGEN_REQUIRED_PYTHON" ]; then
  "$PYTHON_BIN" -c 'import sys; assert ".".join(map(str, sys.version_info[:2])) == sys.argv[1], "reference Python version mismatch"' "$PROGRAMGEN_REQUIRED_PYTHON"
fi
case "$ENTRY_KIND" in
  module_func)
    module="${{ENTRY_TARGET%:*}}"
    func="${{ENTRY_TARGET##*:}}"
    exec "$PYTHON_BIN" -c '
import sys
# -c preserves caller stdin; remove the implicit working-directory import.
sys.path = [path for path in sys.path if path]
import importlib
module_name, func_name = sys.argv[1], sys.argv[2]
sys.argv = [module_name, *sys.argv[3:]]
func = getattr(importlib.import_module(module_name), func_name)
result = func()
raise SystemExit(0 if result is None else result)
' "$module" "$func" "$@"
    ;;
  module)
    exec "$PYTHON_BIN" -c '
import sys
sys.path = [path for path in sys.path if path]
import runpy
module_name = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_module(module_name, run_name="__main__", alter_sys=True)
' "$ENTRY_TARGET" "$@"
    ;;
  file)
    exec "$PYTHON_BIN" "$DIR/runtime/src/$ENTRY_TARGET" "$@"
    ;;
  *)
    echo "unknown python entry kind: $ENTRY_KIND" >&2
    exit 127
    ;;
esac
PYWRAP
chmod +x /out/executable
test -s /out/executable
size_kb=$(du -sk /out/runtime | awk '{{print $1}}')
if [ "$size_kb" -gt 153600 ]; then
  echo "runtime bundle too large: $size_kb KiB" >&2
  exit 1
fi
"""
    if profile.build_system == "npm":
        entry = _split_node_entry(
            binary or (profile.candidate_binaries[0] if profile.candidate_binaries else "")
        )
        if not entry:
            raise RuntimeError("npm project did not expose an executable entrypoint")
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out/runtime/app
tar --exclude='.git' --exclude='node_modules' --exclude='coverage' -cf - . | tar -C /out/runtime/app -xf -
cd /out/runtime/app
programgen_enter_build_step dependency
if [ -f package-lock.json ]; then
  npm ci --ignore-scripts=false || npm install --ignore-scripts=false
elif [ -f npm-shrinkwrap.json ]; then
  npm ci --ignore-scripts=false || npm install --ignore-scripts=false
else
  npm install --ignore-scripts=false
fi
programgen_enter_build_step compile
npm run build --if-present
programgen_enter_build_step artifact
test -f {shlex.quote(entry)}
cat > /out/executable <<'NODEWRAP'
#!/usr/bin/env bash
set -euo pipefail
DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec node "$DIR/runtime/app/{entry}" "$@"
NODEWRAP
chmod +x /out/executable
size_kb=$(du -sk /out/runtime | awk '{{print $1}}')
if [ "$size_kb" -gt 204800 ]; then
  echo "runtime bundle too large: $size_kb KiB" >&2
  exit 1
fi
"""
    if profile.language == "go":
        target = binary or (profile.candidate_binaries[0] if profile.candidate_binaries else ".")
        module_dir = _go_module_dir(repo_path)
        frontend_dirs = _go_embed_frontend_dirs(repo_path, module_dir)
        enter_module = f"cd {shlex.quote(module_dir)}\n" if module_dir else ""
        frontend_build = "".join(
            f"programgen_enter_build_step dependency\n"
            f"(cd {shlex.quote(directory)} && (npm ci --ignore-scripts=false || npm install --ignore-scripts=false) && npm run build --if-present)\n"
            for directory in frontend_dirs
        )
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out
{_same_filesystem_build_dirs()}{enter_module}{frontend_build}programgen_selected_go_root=$(go env GOROOT)
export GOROOT="$programgen_selected_go_root"
export PATH="$GOROOT/bin:$PATH"
test -n "${{GOROOT:-}}"
programgen_go_bin=$(readlink -f "$(command -v go)")
programgen_go_root_bin=$(readlink -f "$GOROOT/bin/go")
test "$programgen_go_bin" = "$programgen_go_root_bin"
case "$(go env GOTOOLDIR)" in
  "$GOROOT"/pkg/tool/*) ;;
  *) echo "ProgramGen Go tool directory is outside GOROOT" >&2; false ;;
esac
go version
export CGO_ENABLED="${{CGO_ENABLED:-1}}"
programgen_enter_build_step dependency
go mod download all
if [ -n "{target}" ] && [ "{target}" != "{repo_name}" ]; then
  programgen_enter_build_step compile
  go build -o /out/executable "{target}" || go build -o /out/executable .
else
  programgen_enter_build_step build-contract-unresolved
  pkg=$(go list -f '{{{{if eq .Name "main"}}}}{{{{.ImportPath}}}}{{{{end}}}}' ./... | awk 'NF && !seen++ {{print}}')
  test -n "$pkg"
  programgen_enter_build_step compile
  go build -o /out/executable "$pkg"
fi
programgen_enter_build_step artifact
chmod +x /out/executable
"""
    if profile.language == "rust":
        target = binary or (
            profile.candidate_binaries[0] if profile.candidate_binaries else repo_name
        )
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out
{_same_filesystem_build_dirs()}{_rust_wrapper_setup(repo_path)}\
programgen_enter_build_step dependency
cargo fetch
programgen_enter_build_step compile
if cargo build --release --bin "{target}"; then
  programgen_enter_build_step artifact
  cp "$CARGO_TARGET_DIR/release/{target}" /out/executable
else
  candidate=$(cargo build --release --message-format=json | python3 -c {shlex.quote(_rust_artifact_selector())})
  programgen_enter_build_step build-contract-unresolved
  test -n "$candidate"
  programgen_enter_build_step artifact
  cp "$candidate" /out/executable
fi
chmod +x /out/executable
"""
    if profile.build_system == "autotools":
        exports = _native_export_line(_native_profile(profile))
        target = shlex.quote(binary or repo_name)
        name = shlex.quote(Path(binary or repo_name).name)
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out
{exports}
if [ ! -f configure ]; then
  autoreconf -fi
fi
./configure --disable-shared
programgen_enter_build_step compile
make -j"$(nproc)"
programgen_enter_build_step artifact
candidate={target}
if [ ! -f "$candidate" ] || [ ! -x "$candidate" ]; then
  candidate=$(find . -type f -perm -111 -name {name} ! -path '*/.git/*' -print -quit)
fi
test -n "$candidate"
cp "$candidate" /out/executable
chmod +x /out/executable
"""
    if profile.build_system == "cmake":
        native = _native_profile(profile)
        flags = " ".join(native["cmake_flags"]) if native else ""
        preferred = [binary] if binary else [*profile.candidate_binaries, repo_name]
        artifact_copy = _cmake_artifact_copy_script(preferred)
        exports = _native_export_line(native)
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out build/.cmake/api/v1/query
touch build/.cmake/api/v1/query/codemodel-v2
{exports}
programgen_enter_build_step dependency
python3 -m pip install --no-cache-dir "cmake>=3.27,<4" >/tmp/programgen-cmake-install.log 2>&1 || true
programgen_enter_build_step configure
cmake -S . -B build {flags}
programgen_enter_build_step compile
cmake --build build -j"$(nproc)"
programgen_enter_build_step artifact
{artifact_copy}
"""
    if profile.build_system == "meson":
        native = _native_profile(profile)
        flags = " ".join(native["meson_flags"]) if native else ""
        exports = _native_export_line(native)
        target = shlex.quote(binary or repo_name)
        return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step configure
mkdir -p /out
{exports}
programgen_enter_build_step dependency
if [ -d build/meson-private ]; then
  meson setup --reconfigure build {flags}
else
  meson setup build {flags}
fi
programgen_enter_build_step compile
meson compile -C build -j"$(nproc)"
programgen_enter_build_step artifact
candidate=$(find build . -type f -perm -111 -name {target} -print -quit)
if [ -z "$candidate" ]; then
  candidate=$(find build . -type f -perm -111 -print -quit)
fi
test -n "$candidate"
cp "$candidate" /out/executable
chmod +x /out/executable
"""
    native = _native_profile(profile)
    exports = _native_export_line(native)
    return f"""#!/bin/bash
{_build_step_protocol()}programgen_enter_build_step build-contract-unresolved
mkdir -p /out
{exports}
programgen_enter_build_step compile
make -j"$(nproc)" || make
programgen_enter_build_step artifact
candidate=$(find . -type f -perm -111 -name "{binary or repo_name}" -print -quit)
if [ -z "$candidate" ]; then
  candidate=$(find . -type f -perm -111 ! -path '*/.git/*' -print -quit)
fi
test -n "$candidate"
cp "$candidate" /out/executable
chmod +x /out/executable
"""


PROBES = [
    ("no_args", []),
    ("help_long", ["--help"]),
    ("help_short", ["-h"]),
    ("version_long", ["--version"]),
    ("version_short", ["-V"]),
    ("invalid_flag", ["--programgen-invalid-flag"]),
]


def observe_basic_commands(
    executable: Path,
    timeout: int = 10,
    max_output: int = 20_000,
    *,
    execution_env: dict[str, str] | None = None,
) -> list[ObservedCommand]:
    observations: list[ObservedCommand] = []
    seen_args: set[tuple[str, ...]] = set()
    probe_root = executable.parent / "basic-observations"
    for name, args in PROBES:
        obs = _observe(
            executable,
            name,
            args,
            cwd=probe_root / name,
            timeout=timeout,
            max_output=max_output,
            execution_env=execution_env,
        )
        if obs is None:
            continue
        observations.append(obs)
        seen_args.add(tuple(args))

    for name, args in _probes_from_help(observations):
        key = tuple(args)
        if key in seen_args:
            continue
        obs = _observe(
            executable,
            name,
            args,
            cwd=probe_root / name,
            timeout=timeout,
            max_output=max_output,
            execution_env=execution_env,
        )
        if obs is not None:
            observations.append(obs)
            seen_args.add(key)
    return observations


def _observe(
    executable: Path,
    name: str,
    args: list[str],
    *,
    cwd: Path,
    timeout: int,
    max_output: int,
    execution_env: dict[str, str] | None = None,
) -> ObservedCommand | None:
    try:
        cwd.mkdir(parents=True, exist_ok=True)
        proc = _run_contained_probe(
            [str(executable), *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=isolated_process_env(cwd, execution_env),
            timeout=timeout,
        )
        return ObservedCommand(
            name=name,
            args=args,
            returncode=proc.returncode,
            stdout=_truncate(proc.stdout, max_output),
            stderr=_truncate(proc.stderr, max_output),
        )
    except subprocess.TimeoutExpired:
        return None
    except UnicodeDecodeError:
        # Debug smoke tests express text expectations. Binary observations
        # cannot be represented faithfully here; keep probing help/version.
        return None
    except OSError:
        return None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[programgen: output truncated]\n"


def _probes_from_help(
    observations: list[ObservedCommand], limit: int = 8
) -> list[tuple[str, list[str]]]:
    help_text = "\n".join(
        obs.stdout + obs.stderr
        for obs in observations
        if "help" in obs.name and obs.returncode in (0, 1, 2)
    )
    result: list[tuple[str, list[str]]] = []
    for match in re.finditer(r"(?<![\w-])(--[a-zA-Z][\w-]*|-[a-zA-Z])(?:[,\s]|$)", help_text):
        flag = match.group(1)
        if flag in {"--help", "-h", "--version", "-V"}:
            continue
        result.append((f"flag_{len(result)}", [flag]))
        if len(result) >= limit:
            break
    return result
