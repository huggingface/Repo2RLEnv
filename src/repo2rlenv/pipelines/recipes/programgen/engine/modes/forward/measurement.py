# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward measurement."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution import (
    ExecutionDrivers,
    MeasuredTestRequest,
    execute_measured_tests,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    EXECUTION_LABEL,
    docker_build_options,
    missing_docker_build_object,
    native_build_profile,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    RepoEnv,
    RuntimeConfig,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    canonical_repository_copy_ignore,
    copy_preserved_repository_paths,
)


def _inference_tag(env: RepoEnv) -> str:
    """The self-contained inference image tag derived from the env image tag."""
    base = env.image_tag.rsplit(":", 1)[0]
    return f"{base}:inference"


def _copy_repo_build_context(
    repo_path: Path,
    destination: Path,
    preserve_paths: tuple[str, ...] = (),
    *,
    include_git_metadata: bool = False,
) -> None:
    """Copy a canonical repository context, optionally with internal VCS metadata."""
    preserved = preserve_paths
    git_metadata = repo_path / ".git"
    if include_git_metadata and (git_metadata.exists() or git_metadata.is_symlink()):
        preserved = (*preserved, ".git")
    shutil.copytree(
        repo_path,
        destination,
        symlinks=True,
        ignore=canonical_repository_copy_ignore(repo_path),
    )
    copy_preserved_repository_paths(repo_path, destination, preserved)


def _run_docker_build_command(command: list[str], *, timeout_seconds=None):
    """Retry a diagnosed missing cache object once, within the original deadline."""
    started = time.monotonic()
    kwargs = {"capture_output": True, "text": True}
    if timeout_seconds is not None:
        kwargs["timeout"] = timeout_seconds
    first = subprocess.run(command, **kwargs)
    output = first.stdout + "\n" + first.stderr
    if not first.returncode or "--no-cache" in command or not missing_docker_build_object(output):
        return first
    previous = output + "\n[programgen] missing Docker cache object; retrying once without cache\n"
    if timeout_seconds is not None:
        remaining = timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout_seconds, output=previous)
        kwargs["timeout"] = remaining
    try:
        result = subprocess.run([*command[:2], "--no-cache", *command[2:]], **kwargs)
    except subprocess.TimeoutExpired as exc:
        partial = (
            exc.output.decode("utf-8", errors="replace")
            if isinstance(exc.output, bytes)
            else (exc.output or "")
        )
        exc.output = previous + partial
        raise
    result.stdout = previous + result.stdout
    return result


def _docker_name_from_tag(tag: str) -> str:
    """``pgwob/<docker_name>:env`` -> ``<docker_name>``."""
    name = tag.rsplit(":", 1)[0]
    return name.split("/", 1)[1] if "/" in name else name


def _docker_build(
    repo_path: Path,
    dockerfile: str,
    tag: str,
    state: StageState,
    *,
    build_context_inputs: tuple[str, ...] = (),
    timeout_seconds: int | None = None,
    runtime: RuntimeConfig | None = None,
) -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        _copy_repo_build_context(
            repo_path,
            ctx / "repo",
            preserve_paths=build_context_inputs,
            include_git_metadata=True,
        )
        (ctx / "Dockerfile").write_text(dockerfile)
        command = [
            "docker",
            "build",
            *docker_build_options(docker_name=_docker_name_from_tag(tag), runtime=runtime),
            "-t",
            tag,
            "-f",
            str(ctx / "Dockerfile"),
            str(ctx),
        ]
        try:
            proc = _run_docker_build_command(command, timeout_seconds=timeout_seconds)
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
            suffix = (
                f"\n[programgen] docker build timed out after {timeout_seconds}s"
                if timeout_seconds is not None
                else "\n[programgen] docker build timed out"
            )
            state.log("forward_env_build.log", stdout + "\n" + stderr + suffix)
            return False
        state.log("forward_env_build.log", proc.stdout + "\n" + proc.stderr)
        return proc.returncode == 0


def _build_and_verify_closed_book(
    *,
    config: CreateConfig,
    state: StageState,
    env: RepoEnv,
    repo_path: Path,
    inference_df: str,
    pre_cleanup_text: str,
    golden_patch: str,
    forward_dir: Path,
    threshold: float,
    test_command: list[str],
    python_install_contract: dict,
    test_manifest: dict,
    build_context_inputs: tuple[str, ...] = (),
) -> dict:
    """Build the shipped closed-book inference image (runs pre_cleanup.sh) and re-run
    the golden solution OFFLINE (--network none, matching anti-hack inference). Returns
    a verdict dict consumed by forward_quality_gate. A task whose OWN golden cannot build
    or cannot pass its own tests here is a task-side defect and must not be shipped.
    """
    import tempfile

    tag = _inference_tag(env)
    # The final inference image is another native build boundary.  Native
    # manifests carry a tighter build deadline than the broad create-runtime
    # deadline; for non-native/legacy manifests retain a bounded runtime
    # fallback instead of allowing a hung Docker build to occupy a worker
    # forever.
    build_timeout_seconds = _build_timeout_seconds(env)
    if build_timeout_seconds is None:
        try:
            runtime_timeout = int(config.runtime.timeout_seconds)
        except (TypeError, ValueError):
            runtime_timeout = 0
        build_timeout_seconds = runtime_timeout if runtime_timeout > 0 else None
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        _copy_repo_build_context(
            repo_path,
            ctx / "repo",
            preserve_paths=build_context_inputs,
            include_git_metadata=bool(getattr(env, "environment_recipe", {})),
        )
        (ctx / "pre_cleanup.sh").write_text(pre_cleanup_text)
        (ctx / "Dockerfile").write_text(inference_df)
        build_command = [
            "docker",
            "build",
            *docker_build_options(docker_name=_docker_name_from_tag(tag), runtime=config.runtime),
            "-t",
            tag,
            "-f",
            str(ctx / "Dockerfile"),
            str(ctx),
        ]
        try:
            build = _run_docker_build_command(build_command, timeout_seconds=build_timeout_seconds)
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
            output = stdout + "\n" + stderr
            state.log(
                "forward_final_image_build.log",
                output
                + f"\n[programgen] final image build timed out after {build_timeout_seconds}s",
            )
            return {
                "built": False,
                "passed": False,
                "golden_pass_rate": None,
                "reason": "final-image-build-timeout",
                "timeout_seconds": build_timeout_seconds,
                "stderr_tail": output.strip().splitlines()[-8:],
            }
    state.log("forward_final_image_build.log", build.stdout + "\n" + build.stderr)
    if build.returncode != 0:
        tail = (build.stdout + build.stderr).strip().splitlines()[-8:]
        return {
            "built": False,
            "passed": False,
            "golden_pass_rate": None,
            "reason": "final-image-build-failed",
            "stderr_tail": tail,
        }

    verdict = _golden_rerun_offline(
        config,
        state,
        tag,
        env.workdir,
        golden_patch,
        forward_dir,
        threshold,
        repo_path=repo_path,
        test_command=test_command,
        python_install_contract=python_install_contract,
        test_manifest=test_manifest,
        timeout_seconds=_golden_rerun_timeout_seconds(env),
        language=env.language,
    )
    return verdict


def _prepare_golden_readonly_mount(root: Path) -> None:
    """Make newly assembled verifier inputs readable across Docker/NFS UIDs."""
    # TemporaryDirectory starts at 0700. A root-squashed Docker bind mount
    # cannot traverse that directory, even when test.sh itself is executable.
    # Only these disposable payload copies are changed; never follow symlinks.
    for path in (root, *root.rglob("*")):
        if path.is_symlink():
            continue
        path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))


def _golden_rerun_offline(
    config: CreateConfig,
    state: StageState,
    tag: str,
    workdir: str,
    golden_patch: str,
    forward_dir: Path,
    threshold: float,
    *,
    repo_path: Path,
    test_command: list[str],
    python_install_contract: dict,
    test_manifest: dict,
    timeout_seconds: int | None = None,
    language: str | None = None,
) -> dict:
    """Apply golden.patch (+ golden_assets) and run the harbor verifier harness inside
    the built closed-book image with --network none; parse reward from /logs/verifier.
    Both the harness (test.sh + grader.py + tests.json + test_patch.diff) AND the
    golden_assets (binary test fixtures pre_cleanup.sh strips) are assembled here from
    the repo + manifest, because the published task's tests/ and solution/ dirs do not
    exist yet at gate time -- they are written by write_harbor_forward_task at publish,
    AFTER this gate."""
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.output import (
        _copy_golden_assets,
        assemble_forward_tests_dir,
    )

    name = f"pgwob-golden-{abs(hash((tag, workdir))) & 0xFFFFFFFF:x}"
    # Keep direct/legacy callers compatible with the historical 1500-second
    # deadline, while allowing the execution path to pass the native profile's
    # measured-test timeout explicitly.
    try:
        effective_timeout = int(timeout_seconds) if timeout_seconds is not None else 1500
    except (TypeError, ValueError):
        effective_timeout = 1500
    if effective_timeout <= 0:
        effective_timeout = 1500
    script = (
        "set -euo pipefail; cd " + shlex.quote(workdir) + "; "
        "if [ -s /g/golden.patch ]; then "
        "git apply --check /g/golden.patch; git apply /g/golden.patch; fi; "
        "[ -d /g/golden_assets ] && cp -r /g/golden_assets/. . 2>/dev/null; "
        "mkdir -p /logs/verifier; bash /tests/test.sh >/tmp/golden.log 2>&1; "
        "cat /logs/verifier/test-output.log /logs/verifier/metrics.json >&2 2>/dev/null || true; "
        "cat /logs/verifier/reward.txt 2>/dev/null"
    )
    with (
        tempfile.TemporaryDirectory() as gmount,
        tempfile.TemporaryDirectory() as tmount,
    ):
        gm = Path(gmount)
        (gm / "golden.patch").write_text(golden_patch)
        # Restore binary test fixtures pre_cleanup.sh strips (same set the published
        # solution/golden_assets ships), so tests depending on them can run offline.
        _copy_golden_assets(
            repo_path,
            list(test_manifest.get("test_binary_files", []) or []),
            gm / "golden_assets",
        )
        tests_src = assemble_forward_tests_dir(
            Path(tmount),
            forward_dir=forward_dir,
            test_command=test_command,
            python_install_contract=python_install_contract,
            test_manifest=test_manifest,
            language=language,
        )
        _prepare_golden_readonly_mount(gm)
        _prepare_golden_readonly_mount(tests_src)
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--label",
            f"{EXECUTION_LABEL}={_docker_name_from_tag(tag)}",
            "--network",
            "none",
            "-v",
            f"{gm}:/g:ro",
            "-v",
            f"{tests_src}:/tests:ro",
        ]
        cmd += [tag, "bash", "-c", script]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", timeout=effective_timeout
            )
        except subprocess.TimeoutExpired:
            subprocess.run(
                ["docker", "rm", "-f", name], capture_output=True, text=True, encoding="utf-8"
            )
            return {
                "built": True,
                "passed": False,
                "golden_pass_rate": None,
                "reason": "golden-timeout",
                "timeout_seconds": effective_timeout,
            }
    state.log("forward_final_image_golden.log", proc.stdout + "\n" + proc.stderr)
    reward = None
    for line in proc.stdout.strip().splitlines()[::-1]:
        line = line.strip()
        try:
            reward = float(line)
            break
        except ValueError:
            continue
    if reward is None:
        return {
            "built": True,
            "passed": False,
            "golden_pass_rate": None,
            "reason": "golden-ungradeable",
        }
    passed = reward >= threshold
    return {
        "built": True,
        "passed": passed,
        "golden_pass_rate": round(reward, 4),
        "reason": None if passed else "golden-below-threshold",
    }


def _golden_rerun_timeout_seconds(env: RepoEnv) -> int:
    """Resolve the offline golden-rerun deadline without changing legacy paths.

    Native tasks use the profile's measured-test deadline (normally 900s), so
    a final-image verification cannot outlive the test contract indefinitely.
    Non-native and old manifests retain the historical 1500s golden bound.
    """
    native = str(env.language).strip().lower() in {"c", "cpp", "c++", "mixed"}
    if native:
        return _measured_test_timeout_seconds(env)
    return 1500


def _measured_test_timeout_seconds(env: RepoEnv) -> int:
    """Resolve the deadline used by the measured-test runner.

    Native runtime manifests produced by :func:`resolve_runtime` include a
    ``build_profile.test_timeout_seconds`` value.  Older/reused manifests may
    not, so fall back to the profile's current contract (when the language is
    native) and finally to the historical runner default.  Invalid metadata is
    ignored rather than allowing an unsafe zero/negative subprocess timeout.
    """

    manifest = env.runtime_manifest if isinstance(env.runtime_manifest, dict) else {}
    profile = manifest.get("build_profile")
    value = profile.get("test_timeout_seconds") if isinstance(profile, dict) else None
    if value is None and str(env.language).lower() in {"c", "cpp", "c++", "mixed"}:
        value = native_build_profile(env.language).get("test_timeout_seconds")
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        timeout = 1200
    return timeout if timeout > 0 else 1200


def _build_timeout_seconds(env: RepoEnv) -> int | None:
    """Resolve the deadline used while constructing the measured environment.

    Native runtime manifests carry this value in ``build_profile``.  Older
    native manifests fall back to the current profile's 1200-second contract;
    non-native/legacy manifests return ``None`` so their historical Docker
    invocation remains unchanged.
    """
    manifest = env.runtime_manifest if isinstance(env.runtime_manifest, dict) else {}
    profile = manifest.get("build_profile")
    value = profile.get("build_timeout_seconds") if isinstance(profile, dict) else None
    native = str(env.language).lower() in {"c", "cpp", "c++", "mixed"}
    if value is None and native:
        value = native_build_profile(env.language).get("build_timeout_seconds")
    if value is None:
        return None
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        return None
    return timeout if timeout > 0 else None


def _run_tests_local(
    repo_path: Path,
    test_command: list[str],
    *,
    language: str | None = None,
    timeout_seconds: int = 900,
) -> dict | None:
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import isolated_process_env
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import run_isolated

    try:
        proc = run_isolated(
            test_command,
            cwd=repo_path,
            env=isolated_process_env(repo_path),
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired as exc:
        # Preserve partial test metrics while making the timeout explicit.  A
        # ``None`` result is interpreted by the selection gate as an entirely
        # unverified run, which loses the native profile's stage-specific
        # timeout evidence and obscures the root cause in diagnostics.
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
        text = (
            stdout
            + "\n"
            + stderr
            + f"\n[programgen] measured tests timed out after {timeout_seconds}s"
        )
        parsed = _parse_test_output(text, language=language) or {
            "passed": 0,
            "total": 0,
        }
        parsed.update(_classify_measured_failure(text, language=language))
        parsed["raw_output"] = text
        parsed["timeout"] = True
        return parsed
    text = proc.stdout + "\n" + proc.stderr
    if "[programgen] test exit code:" not in text:
        text += f"\n[programgen] test exit code: {proc.returncode}\n"
    return _parse_test_output(text, language=language)


def _python_measured_test_command(test_command: list[str] | None = None) -> str:
    selected = list(test_command or ["python3", "-m", "pytest", "-vv"])
    if selected[:2] == ["bash", "-lc"]:
        # Budget-limited suites arrive as the adapter's collector wrapper. It
        # already invokes pytest with the deterministic --deselect tail; only
        # inject coverage output around that wrapper.
        command = shlex.join(selected)
        coverage_file = "/tmp/programgen.coverage"
        return (
            f"rm -f {coverage_file}; COVERAGE_FILE={coverage_file} "
            f"{command}; pytest_rc=$?; "
            "printf '[programgen] test exit code: %s\\n' \"$pytest_rc\"; "
            f"COVERAGE_FILE={coverage_file} python3 -m coverage json --ignore-errors "
            "-o /tmp/cov.json --omit='*/tests/*,*/test/*,test_*.py,*_test.py,conftest.py,setup.py' "
            ">/dev/null 2>&1; "
            "python3 -c \"import json;d=json.load(open('/tmp/cov.json'));"
            "print('COVERAGE_PERCENT=%.4f' % d['totals']['percent_covered'])\" 2>/dev/null || true; "
            f"COVERAGE_FILE={coverage_file} python3 -m coverage json --ignore-errors "
            "-o /tmp/covall.json >/dev/null 2>&1; "
            "python3 -c \"import json;d=json.load(open('/tmp/covall.json'));"
            "print('COVTRACES_START');"
            "print(json.dumps({f:v['executed_lines'] for f,v in d['files'].items()}));"
            "print('COVTRACES_END')\" 2>/dev/null || true; exit $pytest_rc"
        )
    if len(selected) < 3 or selected[1:3] != ["-m", "pytest"]:
        raise ValueError(f"unsupported measured Python test command: {selected!r}")
    python = selected[0]
    measured = shlex.join(
        [python, "-m", "coverage", "run", "--source=.", "-m", "pytest", *selected[3:]]
    )
    coverage_file = "/tmp/programgen.coverage"
    return (
        f"rm -f {coverage_file}; "
        f"COVERAGE_FILE={coverage_file} {measured}; "
        "pytest_rc=$?; "
        "printf '[programgen] test exit code: %s\\n' \"$pytest_rc\"; "
        f"COVERAGE_FILE={coverage_file} {shlex.quote(python)} -m coverage json "
        "--ignore-errors -o /tmp/cov.json "
        "--omit='*/tests/*,*/test/*,test_*.py,*_test.py,conftest.py,setup.py' >/dev/null 2>&1; "
        "python3 -c \"import json;d=json.load(open('/tmp/cov.json'));"
        "print('COVERAGE_PERCENT=%.4f' % d['totals']['percent_covered'])\" 2>/dev/null || true; "
        f"COVERAGE_FILE={coverage_file} {shlex.quote(python)} -m coverage json "
        "--ignore-errors -o /tmp/covall.json >/dev/null 2>&1; "
        "python3 -c \"import json;d=json.load(open('/tmp/covall.json'));"
        "print('COVTRACES_START');"
        "print(json.dumps({f:v['executed_lines'] for f,v in d['files'].items()}));"
        "print('COVTRACES_END')\" 2>/dev/null || true; "
        "exit $pytest_rc"
    )


def _run_tests_measured(
    config: CreateConfig,
    repo_path: Path,
    env: RepoEnv,
    state: StageState,
    *,
    deadline: float | None = None,
) -> dict | None:
    """Run the repo's own tests in the configured local measured backend."""
    lang = env.language
    if lang == "python":
        # Scope coverage to the repo (--source=.) and drop test files, so we measure
        # the TARGET package's line coverage, not
        # the coverage of imported third-party site-packages, which otherwise dilutes
        # the total to a meaningless number.
        cmd = _python_measured_test_command(env.test_command)
        coverage_method = "coverage.py-line"
    else:
        cmd = shlex.join(env.test_command)
        coverage_method = "pass-rate-only"

    if getattr(env, "environment_recipe", {}):
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env_agent import (
            integrity_shell,
        )

        cmd += (
            "\nprogramgen_test_status=$?\n"
            + integrity_shell(env.workdir)
            + "\nexit $programgen_test_status"
        )

    # Native profiles carry an explicit test deadline.  Keep the historical
    # 1200-second default for non-native environments and for old manifests,
    # while honoring the profile whenever it is present in the runtime
    # contract.  This is deliberately resolved at the execution boundary so
    # metadata cannot claim a timeout that the runner silently ignores.
    timeout_seconds = _measured_test_timeout_seconds(env)
    if deadline is not None:
        import time

        timeout_seconds = min(timeout_seconds, max(0.001, deadline - time.monotonic()))
    measurement = execute_measured_tests(
        MeasuredTestRequest(
            config=config,
            repo_path=repo_path,
            env=env,
            state=state,
            command=cmd,
            timeout_seconds=timeout_seconds,
        ),
        drivers=ExecutionDrivers(
            docker_tests=_docker_run_tests,
            docker_available=bool(shutil.which("docker")),
        ),
    )
    text = measurement.text if measurement is not None else None
    if text is None:
        if config.env.block_network:
            return None
        # Optional local measurement still uses the same isolated tool boundary.
        local = _run_tests_local(
            repo_path,
            ["bash", "-c", cmd] if lang == "python" else env.test_command,
            language=lang,
            timeout_seconds=timeout_seconds,
        )
        if local is None:
            return None
        report = local
        report["coverage_method"] = coverage_method if lang == "python" else "pass-rate-only"
        report.setdefault("note", "measured natively (image not built)")
        # Timeout-aware local runs retain their partial output for diagnostics;
        # ordinary parsed reports have no raw stream and remain lightweight.
        report.setdefault("raw_output", "")
        return report

    report = _parse_test_output(text, language=lang)
    if report is None:
        report = {
            "passed": 0,
            "total": 0,
            **_classify_measured_failure(text, language=lang),
        }
    elif "[programgen] measured tests timed out" in text.lower():
        report.update(_classify_measured_failure(text, language=lang))
    cov = _parse_coverage_percent(text)
    report["coverage"] = (cov / 100.0) if cov is not None else None
    report["coverage_method"] = coverage_method if cov is not None else "pass-rate-only"
    report["note"] = measurement.note
    report["raw_output"] = text  # for passed_ptp parsing (adapter.parse_passed_tests)
    if "environment-recipe-modified-repository" in text:
        report.update(
            failure_kind="repository-modified",
            failure_summary="Environment repair modified repository files",
        )
    report["coverage_traces"] = _parse_coverage_traces(text)  # {rel_path: {executed lines}}
    return report


def _docker_run_tests(
    image_tag: str,
    workdir: str,
    cmd: str,
    state: StageState,
    timeout_seconds: int = 1200,
    *,
    network_none: bool = False,
) -> str | None:
    # Deterministic container name so a timed-out run can be force-removed; without a
    # timeout a hanging test suite (waits on stdin, infinite loop, network) blocks the
    # whole worker thread forever (observed on a C repo). --rm cleans up normal exits.
    name = f"pgwob-measure-{abs(hash((image_tag, workdir))) & 0xFFFFFFFF:x}"
    try:
        docker_command = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--label",
            f"{EXECUTION_LABEL}={_docker_name_from_tag(image_tag)}",
        ]
        if network_none:
            docker_command.extend(["--network", "none"])
        docker_command.extend(["-w", workdir, image_tag, "bash", "-c", cmd])
        proc = subprocess.run(
            # bash -c (NOT -lc): a login shell sources /etc/profile which RESETS PATH to a
            # bare default, dropping the toolchain paths the base image exports via ENV
            # (rust:bookworm -> /usr/local/cargo/bin, golang:bookworm -> /usr/local/go/bin).
            # That made `cargo test` / `go test` fail with "command not found". A non-login
            # shell inherits the container's ENV PATH so the toolchain is found; Python's
            # coverage/pytest live in /usr/local/bin (in the default PATH) so they are
            # unaffected either way.
            docker_command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        subprocess.run(
            ["docker", "rm", "-f", name], capture_output=True, text=True, encoding="utf-8"
        )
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
        output = (
            stdout
            + "\n"
            + stderr
            + f"\n[programgen] measured tests timed out after {timeout_seconds}s"
        )
        state.log("forward_measured_tests.log", output)
        return output
    text = proc.stdout + "\n" + proc.stderr
    state.log("forward_measured_tests.log", text)
    if not (proc.stdout or proc.stderr) and proc.returncode not in (0, 1, 101):
        return None
    if "[programgen] test exit code:" not in text:
        text += f"\n[programgen] test exit code: {proc.returncode}\n"
    return text


def _parse_coverage_traces(text: str) -> dict[str, set[int]] | None:
    """Parse the per-file executed-lines map emitted between COVTRACES markers by
    the measured coverage run. Returns {relative_path: {executed line numbers}} or
    None if absent/unparseable (callers fall back to static profiling)."""
    import re

    m = re.search(r"COVTRACES_START\n(.*?)\nCOVTRACES_END", text, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {str(k): set(v) for k, v in data.items() if isinstance(v, list)}


def _parse_coverage_percent(text: str) -> float | None:
    import re

    # pytest-cov style "TOTAL ... 87%". Some repos enable pytest-cov in their
    # own pytest config; that can consume/overwrite the outer coverage run and
    # leave our explicit marker at 0 with a "No data was collected" warning.
    table_matches = re.findall(r"(?m)^TOTAL\b[^\r\n]*\s([0-9]+(?:\.[0-9]+)?)%\s*$", text)
    table_percent = float(table_matches[-1]) if table_matches else None
    marker_matches = re.findall(r"COVERAGE_PERCENT=([0-9.]+)", text)
    if marker_matches:
        marker_percent = float(marker_matches[-1])
        if (
            marker_percent == 0.0
            and table_percent is not None
            and table_percent > 0.0
            and "no data was collected" in text.lower()
        ):
            return table_percent
        return marker_percent
    if table_percent is not None:
        return table_percent
    return None


def _classify_measured_failure(text: str, language: str | None = None) -> dict[str, str]:
    """Classify measured-test output without guessing native language from logs.

    The task profile already knows the repository language.  Using that fact is
    important: a Rust/Go/Python extension build can mention ``gcc`` or ``g++``
    without being a C/C++ task, while native output has useful stage-specific
    evidence that must be checked before generic ``error``/``failed`` markers.
    ``language`` remains optional for compatibility with callers that only need
    the generic (non-native) classifiers.
    """

    lowered = text.lower()
    lang = str(language or "").strip().lower()
    if re.search(
        r"fatal error:\s*[<\"']?[^\n]+\.h[>\"']?:[^\n]*(?:no such file|not found)", lowered
    ):
        return {
            "failure_kind": "missing_system_dependency",
            "failure_summary": _measured_failure_summary(text, ("fatal error:",)),
        }
    language_markers = {
        "javascript": ("cannot find module", "module not found", "gyp err!", "ebadengine"),
        "typescript": ("cannot find module", "module not found", "gyp err!", "ebadengine"),
        "java": (
            "could not resolve dependencies",
            "has not been downloaded",
            "cannot access",
            "release version",
            "unsupportedclassversionerror",
        ),
    }
    if any(marker in lowered for marker in language_markers.get(lang, ())):
        return {
            "failure_kind": "test_environment_failed",
            "failure_summary": _measured_failure_summary(text, language_markers[lang]),
        }
    if lang in {"c", "cpp", "c++", "mixed"}:
        # ``mixed`` profiles expose both sets of failure kinds.  For a single
        # aggregate log, retain the historical C-side prefix unless the caller
        # explicitly identifies the project as C++.
        prefix = "cpp" if lang in {"cpp", "c++"} else "c"
        stages = (
            (
                f"{prefix}-link",
                ("undefined reference", "ld returned", "cannot find -l"),
            ),
            (
                f"{prefix}-runtime",
                (
                    "segmentation fault",
                    "core dumped",
                    "double free",
                    "aborted",
                    "bus error",
                ),
            ),
            (
                f"{prefix}-test-timeout",
                ("[programgen] measured tests timed out",),
            ),
            (f"{prefix}-compile", ("error:", "failed")),
        )
        for kind, markers in stages:
            if any(marker in lowered for marker in markers):
                return {
                    "failure_kind": kind,
                    "failure_summary": _measured_failure_summary(text, markers),
                }

    # Non-native languages must never fall through a compiler-name heuristic.
    # Keep the generic timeout kind for compatibility with existing reports.
    if "[programgen] measured tests timed out" in lowered:
        markers = ("[programgen] measured tests timed out",)
        return {
            "failure_kind": "test_timeout",
            "failure_summary": _measured_failure_summary(text, markers),
        }
    if (
        "required by crate" in lowered
        and "was not found" in lowered
        and ("pkg_config_path" in lowered or "pkg-config" in lowered)
    ):
        markers = ("required by crate", "was not found", "pkg_config_path")
        return {
            "failure_kind": "missing_system_dependency",
            "failure_summary": _measured_failure_summary(text, markers),
        }
    if (
        "cannot set a minimum python version" in lowered
        and "higher than the interpreter version" in lowered
    ):
        markers = ("cannot set a minimum python version",)
        return {
            "failure_kind": "unsupported-runtime",
            "failure_summary": _measured_failure_summary(text, markers),
        }
    if "collected 0 items" in lowered and not any(
        marker in lowered
        for marker in (
            "error collecting",
            "errors during collection",
            "internalerror>",
            " error",
        )
    ):
        return {
            "failure_kind": "no-runnable-tests",
            "failure_summary": _measured_failure_summary(text, ("collected 0 items",)),
        }
    checks = (
        (
            "missing_system_dependency",
            (
                "could not find directory of openssl installation",
                "could not find openssl via pkg-config",
                "package openssl was not found in the pkg-config search path",
                "libssl-dev",
            ),
        ),
        (
            "provision_failed",
            (
                "[programgen] provision failed",
                "build backend is missing",
                "cannot be installed in editable mode",
            ),
        ),
        (
            "pytest_invocation_failed",
            (
                "unrecognized arguments",
                "python -m pytest: error:",
            ),
        ),
        (
            "test_environment_failed",
            (
                "modulenotfounderror",
                "no module named",
                "importerror while loading conftest",
                "fixture '",
            ),
        ),
        (
            "test_collection_failed",
            (
                "error collecting",
                "collected 0 items",
                "internalerror>",
                "errors during collection",
            ),
        ),
    )
    for kind, markers in checks:
        if any(marker in lowered for marker in markers):
            return {
                "failure_kind": kind,
                "failure_summary": _measured_failure_summary(text, markers),
            }
    return {
        "failure_kind": "test_output_unparsed",
        "failure_summary": _measured_failure_summary(text, ()),
    }


def _classify_environment_build_failure(text: str) -> dict[str, str]:
    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.outcomes import diagnose_failure

    diagnosis = diagnose_failure(text, phase="provision")
    if diagnosis.scope in {"backend", "source"}:
        return {
            "failure_kind": "infrastructure"
            if diagnosis.scope == "backend"
            else "package_index_unavailable",
            "failure_summary": "\n".join(diagnosis.evidence)[:1000],
            "failure_diagnosis": diagnosis.to_dict(),
        }
    lowered = text.lower()
    system_markers = (
        "pg_config executable not found",
        "pg_config is required",
        "command 'pg_config' not found",
        "could not find directory of openssl installation",
        "could not find openssl via pkg-config",
        "package openssl was not found in the pkg-config search path",
    )
    if any(marker in lowered for marker in system_markers):
        return {
            "failure_kind": "missing_system_dependency",
            "failure_summary": _measured_failure_summary(text, system_markers),
            "failure_diagnosis": diagnosis.to_dict(),
        }
    provision_markers = (
        "subprocess-exited-with-error",
        "error: failed building wheel",
        "error: metadata-generation-failed",
        "could not build wheels",
        "no matching distribution found",
    )
    return {
        "failure_kind": "environment_build_failed",
        "failure_summary": _measured_failure_summary(text, provision_markers),
        "failure_diagnosis": diagnosis.to_dict(),
    }


_FAILURE_SUMMARY_BEFORE = 40


_FAILURE_SUMMARY_AFTER = 10


_FAILURE_SUMMARY_LIMIT = 4096


def _measured_failure_summary(text: str, markers: tuple[str, ...]) -> str:
    """Keep the failure context, not just the marker line.

    A pip or pytest failure prints its root cause tens of lines *before* the
    generic marker (``subprocess-exited-with-error``, ``ERROR: ...``). The
    summary therefore keeps up to 40 lines before and 10 after the first
    marker hit (bounded to 4 KB); without a marker hit it keeps the tail.
    The full output stays in the stage log; this is the ledger evidence.
    """
    lines = [
        " ".join(line.strip().split())
        for line in text.splitlines()
        if line.strip() and not line.startswith("COVTRACES")
    ]
    lowered_markers = tuple(marker.lower() for marker in markers)
    hit: int | None = None
    for marker in lowered_markers:
        for index, line in enumerate(lines):
            if marker in line.lower():
                hit = index
                break
        if hit is not None:
            break
    if hit is None:
        if not lines:
            return "measured test output could not be parsed"
        window = lines[-(_FAILURE_SUMMARY_BEFORE + _FAILURE_SUMMARY_AFTER) :]
    else:
        window = lines[max(0, hit - _FAILURE_SUMMARY_BEFORE) : hit + _FAILURE_SUMMARY_AFTER + 1]
    summary = "\n".join(line[:500] for line in window)
    if len(summary) > _FAILURE_SUMMARY_LIMIT:
        # Keep the marker line: trim from the front of the window.
        summary = summary[-_FAILURE_SUMMARY_LIMIT:]
        summary = summary[summary.find("\n") + 1 :] if "\n" in summary else summary
    return summary or "measured test output could not be parsed"


def _failure_headline(summary: str) -> str:
    """First marker-bearing line of a multi-line summary (for one-line reasons)."""
    for line in str(summary or "").splitlines():
        if line.strip():
            return line.strip()[:240]
    return ""


def _parse_tap_output(text: str, exit_code: int | None) -> dict | None:
    """Count a complete top-level TAP stream without counting nested tests twice."""
    import re

    plans = re.findall(r"(?m)^1\.\.(\d+)(?:[ \t]+#[^\n]*)?[ \t]*$", text)
    points = re.findall(r"(?m)^(not ok|ok)(?=[ \t]|$)(?:[ \t]+(\d+)\b)?([^\r\n]*)$", text)
    if not re.search(r"(?m)^TAP version \d+[ \t]*$", text) and not (plans and points):
        return None
    complete = (
        len(plans) == 1
        and int(plans[0]) == len(points)
        and all(not number or int(number) == i for i, (_, number, _) in enumerate(points, 1))
        and not re.search(r"(?im)^[ \t]*Bail out!", text)
    )
    runnable = [
        status
        for status, _, description in points
        if not re.search(r"#[ \t]*(?:skip|todo)\b", description, re.IGNORECASE)
    ]
    passed = runnable.count("ok")
    if (
        not complete
        or exit_code not in (None, 0, 1)
        or (exit_code == 1 and passed == len(runnable))
    ):
        return {
            "passed": 0,
            "total": 0,
            "coverage": None,
            "failure_kind": "test_output_unparsed",
            "failure_summary": "TAP plan/results incomplete, inconsistent, bailed out, or process failed",
        }
    if not runnable:
        return {
            "passed": 0,
            "total": 0,
            "coverage": None,
            "failure_kind": "no-runnable-tests",
            "failure_summary": "TAP contains no runnable tests",
        }
    return {"passed": passed, "total": len(runnable), "coverage": None}


def _parse_test_output(text: str, *, language: str | None = None) -> dict | None:
    import re

    exit_codes = re.findall(r"\[programgen\]\s+test exit code:\s*(-?\d+)\b", text)
    exit_code = int(exit_codes[-1]) if exit_codes else None
    # npm pretest lint summaries can contain "0 errors" before real TAP output.
    tap = _parse_tap_output(text, exit_code)
    if tap is not None:
        if language in {"javascript", "typescript"} and tap.get("passed", 0) < tap.get("total", 0):
            failure = _classify_measured_failure(text, language=language)
            if failure.get("failure_kind") == "test_environment_failed":
                tap.update(failure)
        return tap

    # Cargo emits one summary per unit/integration/doc-test binary. Aggregate
    # all non-empty suites before the generic parser sees only the final one.
    cargo_summaries = re.findall(r"test result:\s+\w+\.\s+(\d+) passed;\s+(\d+) failed", text)
    if cargo_summaries:
        passed = sum(int(item[0]) for item in cargo_summaries)
        failed = sum(int(item[1]) for item in cargo_summaries)
        total = passed + failed
        if total:
            return {"passed": passed, "total": total, "coverage": None}

    # Parse concrete summaries before the wrapper marker. Coverage/reporting
    # commands used to hide pytest failures behind a final zero exit status.
    passed_matches = re.findall(r"(\d+) passed", text)
    failed_matches = re.findall(r"(\d+) failed", text)
    error_matches = re.findall(r"(\d+) errors?", text)
    skipped_matches = re.findall(r"(\d+) skipped", text)
    if passed_matches or failed_matches or error_matches:
        passed = int(passed_matches[-1]) if passed_matches else 0
        failed = int(failed_matches[-1]) if failed_matches else 0
        errors = int(error_matches[-1]) if error_matches else 0
        skipped = int(skipped_matches[-1]) if skipped_matches else 0
        if passed + failed + errors == 0 and skipped:
            return {
                "passed": 0,
                "total": 0,
                "coverage": None,
                "failure_kind": "no-runnable-tests",
                "failure_summary": f"all {skipped} collected tests were skipped",
            }
        result = {"passed": passed, "total": passed + failed + errors, "coverage": None}
        if exit_code is not None and exit_code not in (0, 1, 101):
            result.update(
                {
                    "failure_kind": "test_output_unparsed",
                    "failure_summary": f"test process exited before completing (exit code {exit_code})",
                }
            )
        if errors:
            failure = _classify_measured_failure(text, language=language)
            if failure.get("failure_kind") != "test_output_unparsed":
                result.update(failure)
        return result
    if skipped_matches:
        skipped = int(skipped_matches[-1])
        if skipped:
            return {
                "passed": 0,
                "total": 0,
                "coverage": None,
                "failure_kind": "no-runnable-tests",
                "failure_summary": f"all {skipped} collected tests were skipped",
            }
    # unittest summary: "Ran N tests" followed by either "OK" or
    # "FAILED (failures=X, errors=Y, ...)". Match pytest accounting by
    # excluding skipped/expected-failure tests from the pass-rate denominator.
    unittest_runs = re.findall(r"(?m)^Ran\s+(\d+)\s+tests?\b", text)
    unittest_statuses = re.findall(r"(?m)^(OK|FAILED)(?:\s+\(([^)]*)\))?\s*$", text)
    if unittest_runs and unittest_statuses:
        ran = int(unittest_runs[-1])
        _status, details = unittest_statuses[-1]
        counts = {
            key.strip().lower().replace("_", " "): int(value)
            for key, value in re.findall(r"([A-Za-z_ ]+?)=(\d+)", details)
        }
        excluded = counts.get("skipped", 0) + counts.get("expected failures", 0)
        failed = (
            counts.get("failures", 0)
            + counts.get("errors", 0)
            + counts.get("unexpected successes", 0)
        )
        total = max(0, ran - excluded)
        if total:
            return {"passed": max(0, total - failed), "total": total, "coverage": None}
    # Common project-local summaries, with either whitespace or pipes between
    # fields: "Total: 304 Passed: 304 Failed: 0".
    summary = re.search(
        r"(?im)^\s*Total:\s*(\d+)\s*(?:\|\s*)?Passed:\s*(\d+)\s*(?:\|\s*)?Failed:\s*(\d+)\s*$",
        text,
    )
    if summary:
        declared_total, passed, failed = map(int, summary.groups())
        if declared_total > 0 and passed + failed == declared_total:
            return {"passed": passed, "total": declared_total, "coverage": None}
    lowered = text.lower()
    # A multi-package Go run can contain tested, failed, and no-test packages.
    # Count concrete package summaries even when `go test` exits with 1 so a
    # real test failure is not retried as unparsed output.
    go_packages = [
        line
        for line in re.findall(r"(?m)^ok\s+\S+(?:\s+[^\n]+)?$", text)
        if "[no test files]" not in line.lower()
    ]
    go_failed_packages = re.findall(
        r"(?m)^FAIL\s+\S+\s+(?:\d+(?:\.\d+)?s|\[(?:build|setup) failed\])\s*$",
        text,
    )
    if (go_packages or go_failed_packages) and exit_code in (0, 1, None):
        return {
            "passed": len(go_packages),
            "total": len(go_packages) + len(go_failed_packages),
            "coverage": None,
        }
    no_tests_markers = (
        "collected 0 items",
        "no tests ran",
        "[no test files]",
        "no tests were found",
        "total tests: 0",
        "running 0 tests",
        "0 tests passed",
        "0 passed; 0 failed",
    )
    if any(marker in lowered for marker in no_tests_markers):
        return None
    ctest = re.search(
        r"(\d+)% tests passed,\s*(\d+) tests failed out of (\d+)",
        text,
        flags=re.IGNORECASE,
    )
    if ctest and int(ctest.group(3)) > 0:
        failed, total = int(ctest.group(2)), int(ctest.group(3))
        return {"passed": max(0, total - failed), "total": total, "coverage": None}
    meson_ok = re.search(r"(?m)^Ok:\s*(\d+)\s*$", text)
    meson_fail = re.search(r"(?m)^Fail:\s*(\d+)\s*$", text)
    if meson_ok and int(meson_ok.group(1)) + int(meson_fail.group(1) if meson_fail else 0) > 0:
        passed = int(meson_ok.group(1))
        failed = int(meson_fail.group(1)) if meson_fail else 0
        return {"passed": passed, "total": passed + failed, "coverage": None}
    return None
