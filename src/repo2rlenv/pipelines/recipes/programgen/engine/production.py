# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Bounded local generation, verified publication and resumable worker ownership."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timezone  # noqa: F401
from functools import lru_cache
from pathlib import Path
from typing import Any

if sys.platform != "win32":
    import fcntl

from repo2rlenv.pipelines.recipes.programgen.engine.config import (
    agent_provenance,
    load_produce_config,
    normalize_mode,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution import execution_workspace
from repo2rlenv.pipelines.recipes.programgen.engine.execution.probes import smoke_probe
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    EXECUTION_LABEL,
    RuntimeResolutionError,
    missing_docker_build_object,
    resolve_runtime,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.scheduling import bounded_results
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    atomic_write_json,
    jsonable,
    sha256_file,
)
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.inputs import (
    identity,
    normalize_candidate,
    read_candidates,
    read_hf_candidates,
)
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import (
    RepositoryOperationError,
    clone_at_ref,
    profile_project,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    BuildabilityResult,
    CreateConfig,
    ProduceConfig,
    ProjectProfile,
    RepoRef,
    RuntimeConfig,
    buildability_result_for_mode,
    buildability_result_to_record,
    static_result_to_record,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.registry import (
    ModeBuildContext,
    create_mode_build_config,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.reference import build_reference
from repo2rlenv.pipelines.recipes.programgen.engine.pipeline import (
    BuildabilityRejected,
    CandidateFlow,
    QualityRejected,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import (
    production_policy,
    require_production_policy,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.verify import certify_task

MAX_REPO_BYTES = 5 * 1024 * 1024 * 1024
MAX_REPO_FILES = 100_000


class _CheckoutRejected(ValueError):
    def __init__(self, reason: str, metadata: dict[str, Any]):
        self.reason = reason
        self.metadata = metadata
        super().__init__(reason)


def build_candidate(
    candidate: dict[str, Any],
    *,
    run_dir: Path,
    runtime: RuntimeConfig,
    smoke_timeout_seconds: int,
    modes: tuple[str, ...] = ("reverse",),
    base_config: CreateConfig | None = None,
) -> dict[str, Any]:
    """Run one shared static check, then each requested mode independently."""

    slug = _candidate_slug(candidate)
    candidate_dir = run_dir / "work" / slug
    log_dir = run_dir / "logs" / slug
    log_dir.mkdir(parents=True, exist_ok=True)
    normalized_modes = tuple(_normalize_build_mode(mode) for mode in modes)
    try:
        ref = _repo_ref_from_candidate(candidate)
        static_base = base_config or CreateConfig(
            repo=str(candidate.get("full_name") or f"{ref.owner}/{ref.name}")
        )
        static_config = replace(
            static_base,
            repo=str(candidate.get("full_name") or f"{ref.owner}/{ref.name}"),
            ref=ref.commit,
            state_dir=candidate_dir.parent,
            runtime=runtime,
            resume=True,
            agent=replace(static_base.agent, run_agent=False),
        )
        static_flow = CandidateFlow(
            static_config,
            resolved_ref=ref,
            state_root=candidate_dir,
        )

        def clone_for_static(resolved: RepoRef, destination: Path) -> None:
            clone_at_ref(resolved, destination, clean_existing=True)

        def validate_checkout(repo_path: Path) -> dict[str, Any]:
            repo_size, repo_files = _directory_stats(
                repo_path,
                byte_limit=MAX_REPO_BYTES + 1,
                file_limit=MAX_REPO_FILES + 1,
            )
            metadata = {
                "repo_size_bytes": repo_size,
                "repo_size_limit_bytes": MAX_REPO_BYTES,
                "repo_file_count": repo_files,
                "repo_file_limit": MAX_REPO_FILES,
            }
            if repo_size > MAX_REPO_BYTES:
                raise _CheckoutRejected(
                    f"repo-too-large-{repo_size}-bytes",
                    metadata,
                )
            if repo_files > MAX_REPO_FILES:
                raise _CheckoutRejected(
                    f"repo-too-many-files-{repo_files}",
                    metadata,
                )
            return metadata

        static = static_flow.static_check(
            candidate,
            shared=True,
            clone=clone_for_static,
            profile=profile_project,
            runtime_resolver=resolve_runtime,
            checkout_validator=validate_checkout,
        )
        static.metadata["smoke_timeout_seconds"] = smoke_timeout_seconds
        static.metadata["_reference_builder"] = build_reference
        static.metadata["_smoke_probe"] = smoke_probe
        binary = _select_binary(candidate, static.profile)
        mode_results: dict[str, BuildabilityResult] = {}
        for mode in normalized_modes:
            try:
                mode_config = create_mode_build_config(
                    mode,
                    ModeBuildContext(
                        candidate=candidate,
                        ref=ref,
                        state_dir=candidate_dir.parent,
                        runtime=runtime,
                        binary=binary,
                        base_config=base_config,
                    ),
                )
                flow = CandidateFlow(
                    mode_config,
                    resolved_ref=ref,
                    prepared_static=static,
                    state_root=candidate_dir,
                )
                mode_results[mode] = flow.check_buildability(static)
            except Exception as exc:
                if isinstance(exc, RepositoryOperationError):
                    kind = f"repository-{exc.code}"
                    retryable = True
                else:
                    kind, retryable = classify_build_failure(str(exc))
                mode_results[mode] = BuildabilityResult(
                    static=static,
                    mode=mode,
                    status="failed",
                    artifacts={"exception_type": type(exc).__name__},
                    reason=str(exc),
                    failure_kind=kind,
                    retryable=retryable,
                )

        result = _staged_build_record(
            candidate=candidate,
            static=static,
            binary=binary,
            mode_results=mode_results,
            requested_modes=normalized_modes,
            candidate_dir=candidate_dir,
        )
        (log_dir / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True))
        return result
    except _CheckoutRejected as exc:
        result = _reject(
            candidate,
            "checkout",
            exc.reason,
            log_dir,
            extra=exc.metadata,
        )
        shutil.rmtree(candidate_dir, ignore_errors=True)
        return result
    except RepositoryOperationError as exc:
        return _reject(
            candidate,
            "repository",
            str(exc),
            log_dir,
            extra={"repository_error": exc.to_record()},
            failure_kind=f"repository-{exc.code}",
            retryable=True,
        )
    except RuntimeResolutionError as exc:
        return _reject(
            candidate,
            "runtime",
            str(exc),
            log_dir,
            failure_kind=exc.kind,
            retryable=False,
        )
    except Exception as exc:
        kind, retryable = classify_build_failure(str(exc))
        return _reject(
            candidate,
            "exception",
            str(exc),
            log_dir,
            failure_kind=kind,
            retryable=retryable,
        )


def _repo_ref_from_candidate(candidate: dict[str, Any]) -> RepoRef:
    return RepoRef(
        owner=str(candidate["owner"]).lower(),
        name=str(candidate["name"]).lower(),
        url=str(candidate["clone_url"]),
        requested_ref=str(candidate["commit"]),
        commit=str(candidate["commit"]).lower(),
        default_branch=str(candidate.get("default_branch") or ""),
        execution_scope=str(candidate.get("_execution_scope") or ""),
    )


def _normalize_build_mode(mode: str) -> str:
    return str(mode or "").strip().lower().replace("-", "_")


def _mode_check_record(result: BuildabilityResult) -> dict[str, Any]:
    serialized = buildability_result_to_record(result)
    artifacts = serialized.get("artifacts")
    return {
        "status": result.status,
        **(artifacts if isinstance(artifacts, dict) else {}),
        "reason": result.reason,
        "failure_kind": result.failure_kind,
        "retryable": result.retryable,
        "disposition": (
            "passed"
            if result.accepted
            else "retryable_failure"
            if result.retryable
            else "terminal_failure"
        ),
        "buildability": serialized,
    }


def _staged_build_record(
    *,
    candidate: dict[str, Any],
    static,
    binary: str | None,
    mode_results: dict[str, BuildabilityResult],
    requested_modes: tuple[str, ...],
    candidate_dir: Path,
) -> dict[str, Any]:
    mode_checks = {mode: _mode_check_record(result) for mode, result in mode_results.items()}
    accepted = any(result.accepted for result in mode_results.values())
    failed = next(
        (
            mode_results[mode]
            for mode in requested_modes
            if mode in mode_results and not mode_results[mode].accepted
        ),
        None,
    )
    reverse = mode_results.get("reverse")
    with_mode_artifacts = reverse.artifacts if reverse is not None else {}
    with_artifacts = with_mode_artifacts if reverse is not None and reverse.accepted else {}
    build_manifest = (
        dict(with_artifacts.get("build_manifest"))
        if isinstance(with_artifacts.get("build_manifest"), dict)
        else {}
    )
    build_log = candidate_dir / "reference-build" / "reference_build.log"
    result = {
        "accepted": accepted,
        "schema_version": 2,
        "full_name": candidate["full_name"],
        "candidate": candidate,
        "commit": static.ref.commit,
        "language": static.profile.language,
        "build_system": static.profile.build_system,
        "binary": binary,
        "binary_name": with_artifacts.get("binary_name"),
        "executable": with_artifacts.get("executable"),
        "executable_sha256": with_artifacts.get("executable_sha256"),
        "build_manifest": build_manifest,
        "runtime_dependencies": list(with_artifacts.get("runtime_dependencies") or []),
        "runtime_manifest": static.runtime_manifest,
        "static_result": static_result_to_record(static),
        "buildability_results": {
            mode: buildability_result_to_record(item) for mode, item in mode_results.items()
        },
        "mode_checks": mode_checks,
        "executable_kind": build_manifest.get("executable_kind"),
        "build_log": str(build_log) if build_log.exists() else None,
        # Preserve clean-runtime rejection evidence without exposing a rejected
        # executable as an accepted build artifact.
        "smoke": with_mode_artifacts.get("smoke"),
        "built_at": _now(),
    }
    if not accepted and failed is not None:
        result.update(
            {
                "stage": "mode-check",
                "reason": failed.reason or "requested mode check failed",
                "failure_kind": failed.failure_kind,
                "retryable": failed.retryable,
                "disposition": ("retryable_failure" if failed.retryable else "terminal_failure"),
                "rejected_at": _now(),
            }
        )
    return result


def _mode_check_failure_retryable(failure_kind: str, reason: str) -> bool:
    if failure_kind == "infrastructure":
        return True
    _kind, retryable = classify_build_failure(reason)
    return retryable


_BUILD_STEP_FAILURE_KINDS = {
    "dependency": "build-dependency-unavailable",
    "configure": "build-configuration-unresolved",
    "compile": "candidate-build-failed",
    "artifact": "build-contract-unresolved",
    "build-contract-unresolved": "build-contract-unresolved",
}
_BUILD_STEP_FAILURE_MARKERS = (
    "__programgen_build_step_failed__",
    "__programgen_build_command_failed__",
)


def _classify_structured_build_failure(text: str) -> tuple[str, bool] | None:
    for marker in _BUILD_STEP_FAILURE_MARKERS:
        if marker not in text:
            continue
        match = re.search(
            rf"{re.escape(marker)}[^\r\n]*\bstep=([a-z][a-z0-9-]*)\b",
            text,
        )
        if match is None:
            return "build-contract-unresolved", False
        kind = _BUILD_STEP_FAILURE_KINDS.get(match.group(1), "build-contract-unresolved")
        return kind, False
    return None


def classify_build_failure(reason: str) -> tuple[str, bool]:
    text = str(reason or "").lower()
    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.outcomes import diagnose_failure

    diagnosis = diagnose_failure(text, phase="container-build")
    if diagnosis.scope == "backend":
        return "infrastructure", True
    if missing_docker_build_object(text):
        return "infrastructure", True
    if (
        "__programgen_environment_preflight_failed__" in text
        or "__programgen_build_phase_failed__ phase=environment" in text
    ):
        return "build-environment-unavailable", False
    if any(
        marker in text
        for marker in (
            "__programgen_build_phase_failed__ phase=source-copy",
            "__programgen_build_phase_failed__ phase=artifact-export",
        )
    ):
        return "infrastructure", True
    lifecycle_markers = (
        "kubernetes clean-runtime pod",
        "timed out waiting for kubernetes",
        "last phase=pending",
        "unschedulable",
        "evicted",
        "oomkilled",
        "diskpressure",
        "node.kubernetes.io",
    )
    if any(marker in text for marker in lifecycle_markers):
        return "infrastructure", True
    storage_integrity_markers = (
        "no space left on device",
        "read-only file system",
        "input/output error",
        "stale file handle",
        "bad checksum",
        "detected conflict:",
        "failure removing component",
        "could not remove 'component' file",
        "could not read component file",
        "could not rename 'component' file",
        "could not create component directory",
        "failed to unpack package",
        ".cargo-ok",
        "would be overwritten by checkout",
    )
    if any(marker in text for marker in storage_integrity_markers):
        return "infrastructure", True
    if "runtime bundle too large" in text:
        return "runtime-bundle-too-large", False
    structured_failure = _classify_structured_build_failure(text)
    if structured_failure is not None:
        return structured_failure
    retryable_markers = (
        "connection reset",
        "connecttimeouterror",
        "connect timeout",
        "connectionpool",
        "timed out after",
        "temporary failure",
        "service unavailable",
    )
    if any(marker in text for marker in retryable_markers):
        return "infrastructure", True
    if any(
        marker in text
        for marker in (
            "unable to read askpass response",
            "could not read username",
            "could not read password",
            "authentication failed",
            "terminal prompts disabled",
        )
    ):
        return "repository-auth_challenge", True
    if "repository not found" in text or "returned error: 404" in text:
        return "repository-not_found", True
    if "host key verification failed" in text:
        return "repository-host_key", True
    if "rate limit" in text or "returned error: 429" in text:
        return "repository-rate_limit", True
    if any(
        marker in text
        for marker in (
            "expected flush after ref listing",
            "could not resolve host",
            "failed to connect to github.com",
            "connection refused",
            "network is unreachable",
            "unexpected disconnect",
            "early eof",
        )
    ):
        return "repository-network", True
    if (
        "__programgen_build_command_failed__" in text
        or "__programgen_build_phase_failed__ phase=candidate-build" in text
        or "reference build did not produce /out/executable" in text
    ):
        return "build-contract-unresolved", False
    return "build-failed", False


def mode_check_status(record: dict[str, Any], mode: str) -> str:
    checks = record.get("mode_checks") if isinstance(record.get("mode_checks"), dict) else {}
    check = checks.get(mode) if isinstance(checks.get(mode), dict) else {}
    status = str(check.get("status") or "").strip().lower()
    if status == "failed" and check.get("retryable") is True:
        return "unknown"
    if status in {"passed", "failed"}:
        return status
    if mode == "reverse" and record.get("accepted") is True and record.get("executable"):
        return "passed"
    return "unknown"


def _directory_stats(path: Path, *, byte_limit: int, file_limit: int) -> tuple[int, int]:
    total = 0
    file_count = 0
    for root, _dirs, files in os.walk(path):
        root_path = Path(root)
        for filename in files:
            file_count += 1
            try:
                total += (root_path / filename).stat().st_size
            except OSError:
                continue
            if total > byte_limit or file_count > file_limit:
                return total, file_count
    return total, file_count


def _select_binary(candidate: dict[str, Any], profile: ProjectProfile) -> str | None:
    selected = str(candidate.get("binary") or "").strip()
    if profile.build_system in {"python", "npm"}:
        if selected in profile.candidate_binaries:
            return selected
        return profile.candidate_binaries[0] if profile.candidate_binaries else None
    if selected:
        return selected
    return profile.candidate_binaries[0] if profile.candidate_binaries else None


def _reject(
    candidate: dict[str, Any],
    stage: str,
    reason: str,
    log_dir: Path,
    *,
    extra: dict[str, Any] | None = None,
    failure_kind: str | None = None,
    retryable: bool = False,
) -> dict[str, Any]:
    result = {
        "accepted": False,
        "full_name": candidate.get("full_name"),
        "candidate": candidate,
        "stage": stage,
        "reason": reason,
        "failure_kind": failure_kind or stage,
        "retryable": retryable,
        "disposition": "retryable_failure" if retryable else "terminal_failure",
        "rejected_at": _now(),
    }
    if extra:
        result.update(extra)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True))
    return result


def _candidate_slug(candidate: dict[str, Any]) -> str:
    full_name = str(candidate.get("full_name") or "repo")
    commit = str(candidate.get("commit") or "unknown")[:7]
    return full_name.replace("/", "__").replace(".", "-").lower() + "." + commit


def _truncate(text: str | bytes, limit: int = 20_000) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[programgen: output truncated]\n"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _owned_processes(work: Path) -> list[int]:
    processes = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            if proc.joinpath("stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                continue
            try:
                owned = proc.joinpath("cwd").resolve(strict=True).is_relative_to(work)
            except OSError:
                # A live process can keep a deleted temporary directory as cwd.
                # Its inherited ownership marker must still be inspected.
                owned = False
            if not owned:
                # Agent Bash tools start a separate session and can chdir. Their
                # inherited private HOME/TMPDIR still identifies the workspace.
                environment = proc.joinpath("environ").read_bytes().split(b"\0")
                for entry in environment:
                    key, _, value = entry.partition(b"=")
                    if key in {b"PROGRAMGEN_EXECUTION_ROOT", b"HOME", b"TMPDIR"} and value:  # noqa: SIM102
                        if Path(os.fsdecode(value)).is_relative_to(work):
                            owned = True
                            break
            if owned:
                processes.append(int(proc.name))
        except (OSError, ValueError):
            # Processes outside our workspace may be unreadable, or disappear
            # between directory enumeration and inspection.
            continue
    return processes


def reap_resources(owner: dict) -> None:
    """Called only while holding the corresponding cross-process slot lock."""
    work = Path(owner["work"]).resolve()
    deadline = time.monotonic() + 10
    while processes := _owned_processes(work):
        for pid in processes:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"cannot reap previous worker processes in {work}")
        time.sleep(0.01)
    if shutil.which("docker"):
        command = [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label={EXECUTION_LABEL}={owner['docker_name']}",
        ]
        found = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", timeout=30, check=True
        )
        containers = found.stdout.split()
        if containers:
            subprocess.run(
                ["docker", "rm", "-f", *containers],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
                check=True,
            )


def produce_tasks(
    config: ProduceConfig,
    *,
    check: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    rows = (
        read_candidates(config.candidates, modes=config.modes)
        if config.candidates
        else read_hf_candidates(config.hf_inventory, modes=config.modes)
    )
    candidates = [normalize_candidate(row, config.mode) for row in rows]
    if config.modes:
        selected_modes = {normalize_mode(mode) for mode in config.modes}
        candidates = [row for row in candidates if normalize_mode(row["mode"]) in selected_modes]
    for candidate in candidates:
        try:
            base = _candidate_base(config, candidate)
        except ValueError:
            continue  # Report a configuration failure for this identity below.
        candidate["binary"] = candidate.get("binary") or base.binary
    if not candidates:
        raise ValueError("no candidates found")
    unique = {identity(candidate): candidate for candidate in candidates}
    summary = {
        "candidates": len(candidates),
        "promoted": 0,
        "failed": 0,
        "skipped": len(candidates) - len(unique),
    }
    if config.journal is not None:
        summary.update(rejected=0, errors=0)
    if check:
        records = []
        for candidate in unique.values():
            try:
                create = _effective_config(config, candidate)
                policy = production_policy(create)
                record = {**policy, "fingerprint": _config_fingerprint(create)}
            except ValueError as exc:
                record = {"passed": False, "errors": [str(exc)], "task_quality": "unverified"}
            records.append(
                {
                    **record,
                    "identity": identity(candidate),
                    "repo": candidate["full_name"],
                    "commit": candidate["commit"],
                    "binary": candidate.get("binary"),
                    "mode": normalize_mode(candidate["mode"]),
                }
            )
        summary["failed"] = sum(not row["passed"] for row in records)
        return {
            **summary,
            "check": "input-and-effective-configuration",
            "passed": summary["failed"] == 0,
            "task_quality": "unverified",
            "output": str(config.output.resolve()),
            "work_dir": str(config.work_dir.resolve()),
            "records": records,
        }
    config.output.mkdir(parents=True, exist_ok=True)
    config.work_dir.mkdir(parents=True, exist_ok=True)

    def run(candidate):
        try:
            return _produce_one(config, candidate)
        except Exception as exc:
            return _failure_record(exc)

    def started(candidate):
        if progress is not None:
            progress({"event": "start", "repo": candidate["full_name"], "mode": candidate["mode"]})

    def cleanup(pids):
        # Reap only slots owned by this invocation after the worker releases its
        # lock. Another controller may legitimately own other slots here.
        for path in (config.output / ".slots").glob("*.owner.json"):
            lock = path.with_name(path.name.replace(".owner.json", ".lock"))
            with lock.open("a+") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if path.exists():
                    owner = json.loads(path.read_text())
                    if owner.get("pid") in pids:
                        reap_resources(owner)
                        path.unlink()

    with closing(
        bounded_results(run, unique.values(), config.workers, started=started, cleanup=cleanup)
    ) as results:
        for candidate, record in results:
            record.update(
                candidate_key=candidate["candidate_key"],
                identity=identity(candidate),
                mode=candidate["mode"],
                repo=candidate["full_name"],
                commit=candidate["commit"],
            )
            status = record["status"]
            summary[status if status in {"promoted", "skipped"} else "failed"] += 1
            if config.journal is not None and status == "failed":
                summary["rejected" if record.get("expected_rejection") else "errors"] += 1
            _append(config.result_journal, record)
            if status == "promoted" or (status == "skipped" and record.get("verification")):
                # A crash may have committed the directory but not its ledger.
                # Only a validated receipt can reach this path on resume.
                _record_promoted(config.promoted, {**record, "status": "promoted"})
            if config.journal is not None and status == "failed":
                _append(config.output / "failed.jsonl", record)
            if progress is not None:
                progress({"event": "result", **record})
    return summary


def _failure_record(exc: Exception) -> dict[str, Any]:
    """Distinguish a rejected candidate from an unavailable service or a defect."""
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import RetryableAgentInterruption
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.retry import (
        _is_llm_api_backoff_failure_reason,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.outcomes import diagnose_failure
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.output import (
        UnpublishableTestsError,
    )

    text = str(exc)
    record = {
        "status": "failed",
        "error": text,
        "error_type": type(exc).__name__,
        "expected_rejection": False,
        "failure_kind": "execution-error",
    }
    diagnosis = diagnose_failure(text, phase="provision")
    if diagnosis.scope in {"backend", "source"}:
        record.update(failure_kind=diagnosis.kind, retryable=True)
    elif isinstance(exc, RetryableAgentInterruption):
        unavailable = _is_llm_api_backoff_failure_reason(text)
        record.update(
            failure_kind="model-service-unavailable" if unavailable else "generation-incomplete",
            expected_rejection=not unavailable,
            retryable=True,
        )
    elif isinstance(exc, BuildabilityRejected):
        kind = exc.result.failure_kind or "build-rejected"
        selection = exc.result.artifacts.get("selection") or {}
        diagnosis = selection.get("failure_diagnosis") or {}
        exception_type = exc.result.artifacts.get("exception_type")
        operational = (
            kind in {"infrastructure", "build-environment-unavailable"}
            or kind.startswith("repository-")
            or diagnosis.get("scope") in {"backend", "source", "service"}
        )
        unexpected = exception_type in {
            "TypeError",
            "AttributeError",
            "KeyError",
            "NameError",
            "AssertionError",
            "IndexError",
        }
        record.update(
            failure_kind=kind,
            expected_rejection=not operational and not unexpected,
            stage="build",
            retryable=exc.result.retryable,
            build_exception_type=exception_type,
        )
    elif isinstance(exc, (QualityRejected, UnpublishableTestsError)):
        record.update(
            failure_kind="quality-rejected",
            expected_rejection=True,
            stage="promote",
            retryable=False,
        )
    return record


def create_certified_task(config: CreateConfig) -> dict[str, Any]:
    """Use the same certified, atomic publication contract for one candidate."""
    from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import resolve_ref

    ref = resolve_ref(config.repo, config.ref)
    candidate = normalize_candidate(
        {
            "repo": f"{ref.owner}/{ref.name}",
            "commit": ref.commit,
            "mode": config.mode,
            "binary": config.binary,
        },
        config.mode,
    )
    candidate["clone_url"] = ref.url
    digest = hashlib.sha256(identity(candidate).encode()).hexdigest()
    final = config.output.resolve() / config.mode / digest
    if final.exists() and not (config.force or config.resume):
        raise FileExistsError(f"{final} already exists; pass --resume or --force")
    settings = config.output / ".slots/workers.json"
    workers = json.loads(settings.read_text())["workers"] if settings.exists() else 1
    batch = ProduceConfig(
        output=config.output,
        work_dir=config.state_dir / "create",
        promoted=config.output / "promoted.jsonl",
        journal=config.state_dir / "create/results.jsonl",
        workers=workers,
        mode=config.mode,
        create=config,
        resume=config.resume,
    )
    batch.output.mkdir(parents=True, exist_ok=True)
    batch.work_dir.mkdir(parents=True, exist_ok=True)
    record = _produce_one(batch, candidate, require_absent=not (config.force or config.resume))
    record.update(
        identity=identity(candidate),
        candidate_key=candidate["candidate_key"],
        repo=candidate["full_name"],
        commit=ref.commit,
        mode=config.mode,
    )
    _append(batch.result_journal, record)
    if record["status"] in {"promoted", "skipped"}:
        _record_promoted(batch.promoted, {**record, "status": "promoted"})
    return record


def _candidate_base(config: ProduceConfig, candidate: dict[str, Any]) -> CreateConfig:
    mode = normalize_mode(candidate["mode"])
    presets = {normalize_mode(key): value for key, value in config.create_configs.items()}
    if len(presets) != len(config.create_configs):
        raise ValueError("duplicate create_configs mode aliases")
    if presets:
        base = presets.get(mode)
    else:
        base = (
            config.create if config.create and normalize_mode(config.create.mode) == mode else None
        )
    if base is None or normalize_mode(base.mode) != mode:
        raise ValueError(
            f"candidate {candidate['full_name']} ({mode}) requires its own create_configs preset"
        )
    return base


def _effective_config(config: ProduceConfig, candidate: dict[str, Any]) -> CreateConfig:
    return replace(
        _candidate_base(config, candidate),
        repo=candidate["full_name"],
        ref=candidate["commit"],
        binary=candidate.get("binary"),
        mode=candidate["mode"].replace("_", "-"),
        resume=config.resume,
    )


def _config_fingerprint(config: CreateConfig) -> str:
    data = jsonable(config)
    for key in ("output", "native_output", "state_dir", "resume", "force"):
        data.pop(key, None)
    data["agent"].pop("api_key", None)
    # Environment-selected endpoints are effective settings too. Credentials
    # can rotate without rebuilding a task; changing the service cannot be
    # hidden behind an unchanged TOML file.
    data["effective_agent"] = agent_provenance(config.agent)
    data["effective_endpoint"] = config.agent.api_base_url or os.getenv("ANTHROPIC_BASE_URL")
    data["tool_image"] = os.getenv("REPO2RLENV_PROGRAMGEN_TOOL_IMAGE")
    data["implementation"] = _implementation_fingerprint()
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=1)
def _implementation_fingerprint() -> str:
    # Owned metering, provider and isolation adapters affect the effective run.
    root = Path(__file__).resolve().parent.parent
    files = {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _produce_one(
    config: ProduceConfig, candidate: dict[str, Any], *, require_absent: bool = False
) -> dict[str, Any]:
    key = identity(candidate)
    digest = hashlib.sha256(key.encode()).hexdigest()
    output = config.output.resolve()
    work = config.work_dir.resolve() / candidate["mode"] / digest
    final = output / candidate["mode"] / digest
    create = replace(_effective_config(config, candidate), state_dir=work / "state")
    require_production_policy(create)
    fingerprint = _config_fingerprint(create)
    # Output roots and effective policies must never share mutable stage state,
    # even when callers explicitly reuse a work_dir.
    scope = hashlib.sha256(str(output).encode()).hexdigest()[:16]
    work = work / scope / fingerprint
    create = replace(create, state_dir=work / "state")
    execution_scope = hashlib.sha256((key + str(final)).encode()).hexdigest()[:16]
    ref = RepoRef(
        candidate["owner"],
        candidate["name"],
        candidate["clone_url"],
        candidate["commit"],
        candidate["commit"],
        execution_scope=execution_scope,
    )
    owner = {"work": str(work), "docker_name": ref.docker_name, "pid": os.getpid()}
    with _lock(output / ".locks" / f"{digest}.lock"):
        with _slot(output, config.workers, owner):
            _recover_publication(final)
            if require_absent and final.exists():
                raise FileExistsError(f"{final} already exists; pass --resume or --force")
            receipt = _valid_receipt(final, key, fingerprint)
            if config.resume and receipt is not None and receipt["result"]["status"] == "promoted":
                return {**receipt["result"], "status": "skipped"}
            if not config.resume and work.exists():
                shutil.rmtree(work)
            _append(
                config.work_dir / "timeline.jsonl",
                {"event": "start", "identity": key, "time": time.time(), "pid": os.getpid()},
            )
            try:
                return _build_publish(config, candidate, create, work, final, key, fingerprint)
            finally:
                _append(
                    config.work_dir / "timeline.jsonl",
                    {"event": "end", "identity": key, "time": time.time(), "pid": os.getpid()},
                )


def _build_publish(config, candidate, create, work, final, key, fingerprint):
    work.mkdir(parents=True, exist_ok=True)
    # Re-run the build check on resume: its precheck/artifact contract validates
    # cached evidence. A stale journal never authorizes a publication or skip.
    scoped = {
        **candidate,
        "_execution_scope": hashlib.sha256((key + str(final)).encode()).hexdigest()[:16],
    }
    build = build_candidate(
        scoped,
        run_dir=work,
        runtime=create.runtime,
        smoke_timeout_seconds=60,
        modes=(candidate["mode"],),
        base_config=create,
    )
    result = buildability_result_for_mode(build, candidate["mode"])
    if result is None:
        raise RuntimeError(build.get("reason") or "missing buildability evidence")
    if not result.accepted:
        raise BuildabilityRejected(result)
    final.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{final.name}.", dir=final.parent))
    try:
        staged_config = replace(
            create, output=stage / "harbor", native_output=stage / "native", force=True
        )
        flow = CandidateFlow(
            staged_config, prepared_buildability=result, state_root=work / "promotion"
        )
        published = flow.run_result()
        if candidate["mode"] == "reverse" and staged_config.output_format == "both":
            _validate_task(
                stage / "native/tasks" / published.task_dir.name,
                candidate["mode"],
                "programbench-native",
            )
            _validate_task(
                stage / "harbor/programgen" / published.task_dir.name, candidate["mode"], "harbor"
            )
        else:
            _validate_task(published.task_dir, candidate["mode"], staged_config.output_format)
        relative = published.task_dir.relative_to(stage)
        record = published.record()
        record = _relocate_record(jsonable(record), stage, final)
        record["task_dir"] = str(final / relative)
        _relocate_metadata(stage, final)
        tasks = [published.task_dir]
        if candidate["mode"] == "reverse" and staged_config.output_format == "both":
            tasks = [
                stage / "native/tasks" / published.task_dir.name,
                stage / "harbor/programgen" / published.task_dir.name,
            ]
        certificates = {
            str(task.relative_to(stage)): certify_task(
                task,
                config=staged_config,
                work=work / "verification",
                owner=result.static.ref.docker_name,
            )
            for task in tasks
        }
        record["verification"] = certificates
        # Every payload is hashed, including archives, fixtures and golden files.
        files = _payload_hashes(stage)
        atomic_write_json(
            stage / ".publication.json",
            {
                "schema_version": 2,
                "identity": key,
                "config": fingerprint,
                "files": files,
                "result": jsonable(record),
            },
        )
        retired = final.with_name(f".{final.name}.retired")
        if retired.exists():
            shutil.rmtree(retired)
        if final.exists():
            final.replace(retired)
        stage.replace(final)
        if retired.exists():
            shutil.rmtree(retired)
        return record
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _recover_publication(final: Path):
    # A kill between the two rename operations leaves a complete retired task.
    # Restore it before validating the receipt or starting an expensive build.
    retired = final.with_name(f".{final.name}.retired")
    if retired.is_dir() and not final.exists():
        retired.replace(final)
    # Only this identity's output-lock holder may remove its staging trees.
    for abandoned in final.parent.glob(f".{final.name}.*"):
        if abandoned.is_dir():
            shutil.rmtree(abandoned)


def _validate_task(task: Path, mode: str, output_format: str):
    if mode == "reverse" and output_format == "programbench-native":
        from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
            validate_native_task,
        )

        validate_native_task(task)
        return
    if mode == "reverse":
        from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import (
            validate_harbor_task,
        )

        report = validate_harbor_task(task)
        if not report["passed"]:
            raise ValueError(f"incomplete publication: {report}")
        from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
            validate_test_archives,
        )

        validate_test_archives(task / "tests/tests.json", task / "tests/branches")
        return
    required = (
        "instruction.md",
        "task.toml",
        "quality_report.json",
        "environment/Dockerfile",
        "tests/test.sh",
        "tests/grader.py",
        "tests/tests.json",
        "tests/test_patch.diff",
        "solution/solve.sh",
        "solution/golden.patch",
    )
    missing = [name for name in required if not (task / name).is_file()]
    if missing:
        raise ValueError(f"incomplete publication: {missing}")


def _relocate_record(value, stage: Path, final: Path):
    if isinstance(value, str):
        return value.replace(str(stage), str(final))
    if isinstance(value, dict):
        return {key: _relocate_record(item, stage, final) for key, item in value.items()}
    if isinstance(value, list):
        return [_relocate_record(item, stage, final) for item in value]
    return value


def _relocate_metadata(stage: Path, final: Path):
    # Renderers record publication paths. Rebase their metadata before hashing;
    # executable, test and solution payload bytes are never rewritten.
    for path in stage.rglob("*"):
        if path.name not in {"task_manifest.json", "inference.md"} or not path.is_file():
            continue
        text = path.read_text()
        if str(stage) in text:
            path.write_text(text.replace(str(stage), str(final)))


def _payload_hashes(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path == root / ".publication.json":
            continue
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            # Oracle links can legitimately name a container-only path.
            result[name] = "symlink:" + os.readlink(path)
        elif path.is_file():
            result[name] = f"{path.stat().st_mode & 0o777:o}:" + sha256_file(path)
    return result


def _valid_receipt(root: Path, key: str, fingerprint: str):
    try:
        record = json.loads((root / ".publication.json").read_text())
        if (
            record.get("schema_version") != 2
            or record["identity"] != key
            or record["config"] != fingerprint
        ):
            return None
        certificates = record["result"].get("verification")
        if (
            not isinstance(certificates, dict)
            or not certificates
            or not all(
                isinstance(item, dict) and item.get("certified") is True
                for item in certificates.values()
            )
        ):
            return None
        if not record["files"] or _payload_hashes(root) != record["files"]:
            return None
        from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
            file_hashes,
            json_digest,
            read_object,
        )

        for relative, certificate in certificates.items():
            evidence = (root / relative / ".programgen-verification/certification").resolve()
            if not evidence.is_relative_to(root.resolve()):
                return None
            result_path = evidence / "result.json"
            if (
                sha256_file(result_path) != certificate.get("certificate_sha256")
                or json_digest(file_hashes(evidence)) != certificate.get("evidence_sha256")
                or read_object(result_path).get("certified") is not True
            ):
                return None
        task = Path(record["result"]["task_dir"])
        if not task.is_dir() or not task.resolve().is_relative_to(root.resolve()):
            return None
        return record
    except (OSError, KeyError, ValueError, TypeError):
        return None


@contextmanager
def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def _slot(output: Path, workers: int, owner: dict):
    directory = output / ".slots"
    directory.mkdir(exist_ok=True)
    held = None
    while held is None:
        # Reap every abandoned slot before admitting a worker. A candidate may
        # resume in a different slot; leaving its old owner record behind could
        # later kill the new attempt or let both attempts write the same state.
        with _lock(directory / "settings.lock"):
            _set_worker_limit(directory, workers)
            try:
                for index in range(workers):
                    stream = (directory / f"{index}.lock").open("a+")
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        stream.close()
                        continue
                    try:
                        previous = directory / f"{index}.owner.json"
                        if previous.exists():
                            reap_resources(json.loads(previous.read_text()))
                            previous.unlink()
                        if held is None:
                            held, record = stream, previous
                    finally:
                        if stream is not held:
                            stream.close()
                if held is not None:
                    atomic_write_json(record, owner)
            except BaseException:
                if held is not None:
                    held.close()
                raise
        if held is None:
            time.sleep(0.05)
    try:
        try:
            with execution_workspace(Path(owner["work"])):
                yield
        finally:
            reap_resources(owner)
            record.unlink()
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()


def _set_worker_limit(directory: Path, workers: int):
    """Called under settings.lock, immediately before reserving a worker slot."""
    settings = directory / "workers.json"
    previous = json.loads(settings.read_text())["workers"] if settings.exists() else None
    if previous == workers:
        return
    held = []
    try:
        for index in range(previous or 0):
            stream = (directory / f"{index}.lock").open("a+")
            held.append(stream)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    "workers can change only while this output directory is idle"
                ) from None
        # A smaller bound must also reap abandoned slots beyond its new range.
        for index in range(previous or 0):
            owner = directory / f"{index}.owner.json"
            if owner.exists():
                reap_resources(json.loads(owner.read_text()))
                owner.unlink()
        atomic_write_json(settings, {"workers": workers})
    finally:
        for stream in held:
            stream.close()


def _append(path: Path, record: dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(jsonable(record), sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _record_promoted(path: Path, record: dict[str, Any]):
    """Reconcile a certified publication once, including torn last writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        valid_end = 0
        found = False
        while line := stream.readline():
            try:
                previous = json.loads(line)
            except ValueError:
                # Interrupted append: preserve complete records and repair tail.
                if stream.read().strip():
                    raise ValueError(f"malformed promoted ledger: {path}") from None
                stream.seek(valid_end)
                stream.truncate()
                break
            found |= (
                previous.get("identity") == record.get("identity")
                and previous.get("verification") == record.get("verification")
                and previous.get("status") == "promoted"
            )
            valid_end = stream.tell()
        if not found:
            stream.seek(0, os.SEEK_END)
            if stream.tell():
                stream.seek(stream.tell() - 1)
                if stream.read(1) != "\n":
                    stream.write("\n")
            stream.write(json.dumps(jsonable(record), sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


__all__ = ["load_produce_config", "produce_tasks"]
