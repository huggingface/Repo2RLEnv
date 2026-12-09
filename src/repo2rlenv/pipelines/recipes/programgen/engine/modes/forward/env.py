# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward env."""

from __future__ import annotations

import ast
import base64
import configparser
import gzip
import json
import re
import shlex
import shutil
import time
import tomllib
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from repo2rlenv.pipelines.recipes.programgen.engine.execution import (
    EnvironmentBuildRequest,
    ExecutionDrivers,
    prepare_execution_environment,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    native_build_profile,
    resolve_runtime,
    runtime_base_image,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    ProjectProfile,
    RepoEnv,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import EnvArtifacts, TestArtifacts
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    closed_book_artifact_check_sh,
    closed_book_artifact_sweep_sh,
    closed_book_payload_paths,
    shell_find_source_expression,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.measurement import (
    _build_and_verify_closed_book,
    _build_timeout_seconds,
    _classify_environment_build_failure,
    _docker_build,
    _inference_tag,
    _run_tests_measured,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
    HELPER_PATH,
)

if TYPE_CHECKING:
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
        LanguageAdapter,
    )


def check_target_dependencies(config, state, repo_path, env, *, deadline):
    """Reject installed copies of a Node target before specification generation.

    This reuses the final verifier's dependency check. The full source/history
    isolation check still runs on the final stripped image before publication.
    """
    package = repo_path / "package.json"
    if (
        env.language.lower() not in {"javascript", "typescript"}
        or not env.built
        or not package.is_file()
    ):
        return None
    name = json.loads(package.read_text()).get("name")
    if not name:
        return None
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import run
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import EXECUTION_LABEL
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import (
        source_isolation_command,
    )

    timeout = min(120, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("environment budget exhausted before dependency isolation preflight")
    container = "programgen-dependencies-" + uuid.uuid4().hex[:16]
    command = source_isolation_command((), name, repo=env.workdir, dependencies_only=True)
    try:
        result = run(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                container,
                "--label",
                f"{EXECUTION_LABEL}={state.root.name}",
                "--network",
                "none",
                env.image_tag,
                *command,
            ],
            check=False,
            timeout=timeout,
        )
        state.log("target_dependencies.log", result.stdout + "\n" + result.stderr)
        report = json.loads(result.stdout)
        state.write_json("target_dependencies.json", report)
        if result.returncode not in (0, 1) or result.returncode != (0 if report["passed"] else 1):
            raise RuntimeError("dependency isolation preflight failed to execute")
        return report
    finally:
        run(["docker", "rm", "-f", container], check=False, timeout=30)


def build_repo_env(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    profile: ProjectProfile,
    test_command: list[str],
    pypi_name: str | None = None,
    provision: list[str] | None = None,
    runtime_manifest: dict | None = None,
    build_context_inputs: tuple[str, ...] = (),
    deadline: float | None = None,
    environment_recipe: dict | None = None,
) -> RepoEnv:
    """Describe (and optionally build) an env where the repo's tests run.

    `provision` installs the package + its runtime/test dependencies into the image
    so the measured gate can actually run the suite (e.g. Python needs pytest, which
    is not in requirements.txt). Without it the gate cannot verify the repo.
    """
    state.start("forward_env")
    image_tag = f"pgwob/{ref.docker_name}:env"
    resolved_runtime = runtime_manifest or resolve_runtime(repo_path, profile, config.runtime)
    env = RepoEnv(
        image_tag=image_tag,
        workdir="/workspace/repo",
        test_command=test_command,
        repo=ref.url,
        commit=ref.commit,
        language=profile.language,
        user=ref.owner,
        pypi_name=pypi_name or _guess_pypi_name(repo_path, profile),
        runtime_dependencies=list(profile.risk_flags),
        provision_command=list(provision or []),
        runtime_manifest=resolved_runtime,
        environment_recipe=dict(environment_recipe or {}),
        built=False,
    )
    dockerfile = _env_dockerfile(profile, env, provision)
    forward_dir = state.root / "forward"
    forward_dir.mkdir(parents=True, exist_ok=True)
    (forward_dir / "Dockerfile.env").write_text(dockerfile)

    build_timeout_seconds = _build_timeout_seconds(env)
    if deadline is not None:
        import time

        remaining = max(0.001, deadline - time.monotonic())
        build_timeout_seconds = min(build_timeout_seconds or remaining, remaining)
    built = prepare_execution_environment(
        EnvironmentBuildRequest(
            config=config,
            repo_path=repo_path,
            env=env,
            state=state,
            dockerfile=dockerfile,
            build_context_inputs=build_context_inputs,
            timeout_seconds=build_timeout_seconds,
        ),
        drivers=ExecutionDrivers(
            environment_builder=_docker_build,
            docker_available=bool(shutil.which("docker")),
        ),
    )
    env = RepoEnv(**{**env.__dict__, "built": built})

    state.finish("forward_env", {"image_tag": image_tag, "built": env.built})
    return env


def annotate_selection_pool(
    selection: dict,
    *,
    max_measured_tests: int,
    adapter: LanguageAdapter | None = None,
) -> dict:
    """Tag an over-budget suite as hard instead of dropping it.

    The tag is applied after in-image measurement so downstream filters can
    analyze hard vs standard tasks. Publication and training recommendation
    remain available when other quality gates pass; the hard label is metadata.
    """
    count = int(selection.get("measured_test_count") or 0)
    over = max_measured_tests > 0 and count > max_measured_tests
    narrowable = adapter is not None and adapter.can_narrow_to_budget()
    if not over:
        reason = None
    elif narrowable:
        reason = "measured-test-limiter-ineffective"
    else:
        reason = "measured-test-count-over-limit"
    selection["pool"] = "hard" if over else "standard"
    selection["pool_reason"] = reason
    return selection


def repo_selection_gate(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    env: RepoEnv,
    injected_report: dict | None = None,
    adapter: LanguageAdapter | None = None,
    deadline: float | None = None,
) -> dict:
    """Gate on original unit-test pass-rate (>min) AND coverage (>min).

    `injected_report` lets tests supply a deterministic {passed, total, coverage}.
    Otherwise the repo's own tests are run inside the built image (measured); if no
    real run is possible (docker unavailable / build failed) the gate FAILS -- an
    unverified case is never admitted.
    """
    state.start("forward_gate")
    pass_min = config.env.unit_test_pass_rate_min
    cov_min = config.env.coverage_min
    min_tests = config.env.min_measured_tests

    report = injected_report
    mode = "injected"
    if report is None:
        report = (
            _run_tests_measured(config, repo_path, env, state)
            if deadline is None
            else _run_tests_measured(config, repo_path, env, state, deadline=deadline)
        )
        mode = "measured"

    if report is None and not env.built:
        build_log = state.logs_dir / "forward_env_build.log"
        build_output = (
            build_log.read_text(encoding="utf-8", errors="replace") if build_log.is_file() else ""
        )
        failure = (
            _classify_environment_build_failure(build_output)
            if build_output
            else {
                "failure_kind": "environment_build_unavailable",
                "failure_summary": "environment image was not built and no build log exists",
            }
        )
        report = {
            "passed": 0,
            "total": 0,
            "coverage": None,
            "raw_output": build_output,
            "note": "environment image build failed before measured tests",
            "build_log_path": str(build_log) if build_log.is_file() else None,
            **failure,
        }
        mode = "environment-build"

    if report is None:
        result = {
            "mode": "unverified",
            "pass_rate": None,
            "coverage": None,
            "coverage_method": None,
            "pass_rate_min": pass_min,
            "coverage_min": cov_min,
            "measured_test_count": None,
            "measured_passed_count": None,
            "min_measured_tests": min_tests,
            "passed": False,  # no real verification => not admissible
            "note": "no measured test run (docker unavailable or build failed)",
        }
    else:
        total = max(0, int(report.get("total", 0)))
        passed = int(report.get("passed", 0))
        pass_rate = passed / total if total else 0.0
        coverage = report.get("coverage")
        cov_method = report.get("coverage_method")
        failure_kind = report.get("failure_kind")
        failure_summary = report.get("failure_summary")
        coverage_required = env.language.lower() == "python" and cov_min > 0
        cov_ok = not coverage_required if coverage is None else float(coverage) >= cov_min
        if coverage_required and coverage is None and not failure_kind:
            failure_kind = "coverage-unavailable"
            failure_summary = "Python coverage data was not produced by the measured test run"
        if not failure_kind and total < min_tests:
            failure_kind = "measured-test-count-below-threshold"
            failure_summary = f"measured test count {total} is below required minimum {min_tests}"
        result = {
            "mode": mode,
            "pass_rate": round(pass_rate, 4),
            "coverage": coverage,
            "coverage_method": cov_method,
            "pass_rate_min": pass_min,
            "coverage_min": cov_min,
            "measured_test_count": total,
            "measured_passed_count": passed,
            "min_measured_tests": min_tests,
            "passed": total >= min_tests and pass_rate >= pass_min and cov_ok and not failure_kind,
            "note": report.get("note", ""),
            "failure_kind": failure_kind,
            "failure_summary": failure_summary,
            "failure_diagnosis": report.get("failure_diagnosis"),
            "build_log_path": report.get("build_log_path"),
            "raw_output": report.get("raw_output", ""),  # in-memory only; stripped from JSON
            "coverage_traces": report.get("coverage_traces"),  # in-memory only; for trace profiling
        }
    annotate_selection_pool(
        result,
        max_measured_tests=config.env.max_measured_tests,
        adapter=adapter,
    )
    state.write_json(
        "forward/selection.json",
        {k: v for k, v in result.items() if k not in ("raw_output", "coverage_traces")},
    )
    state.finish("forward_gate", {"passed": result["passed"], "mode": result["mode"]})
    return result


def prepare_inference_and_eval_images(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    env: RepoEnv,
    tests: TestArtifacts,
    profile: ProjectProfile,
    adapter: LanguageAdapter | None = None,
    repo_path: Path | None = None,
) -> EnvArtifacts:
    """Emit closed-book INFERENCE image + EVALUATION image (re-applies test_patch),
    a pre-cleanup script, and a build script. Builds images only if env.build_images."""
    state.start("forward_images")
    forward_dir = state.root / "forward"
    forward_dir.mkdir(parents=True, exist_ok=True)
    pre_cleanup_text = _pre_cleanup_sh(
        profile,
        target_distribution=env.pypi_name,
        test_payload_paths=closed_book_payload_paths(tests.test_manifest),
    )
    (forward_dir / "pre_cleanup.sh").write_text(pre_cleanup_text)
    # Reuse the exact command accepted by buildability; do not infer a second
    # install strategy while materializing the final task.
    provision = list(env.provision_command)
    if not provision and adapter is not None and repo_path is not None:
        # Direct create/test callers may not have gone through buildability; the
        # adapter deterministically derives the same persisted contract.
        provision = adapter.provision_command(repo_path)
    provision = provision or ["true"]
    inference_df = _inference_dockerfile(profile, env, config, provision)
    raw_python_install_contract = tests.test_manifest.get("python_install_contract")
    python_install_contract = (
        raw_python_install_contract if isinstance(raw_python_install_contract, dict) else {}
    )
    raw_test_command = tests.test_manifest.get("test_command")
    test_command = (
        [str(value) for value in raw_test_command]
        if isinstance(raw_test_command, list)
        else list(env.test_command or [])
    )
    build_context_inputs = tuple(
        str(value)
        for value in python_install_contract.get("build_context_inputs", [])
        if isinstance(value, str) and value
    )
    if python_install_contract:
        state.write_json(
            "forward/python_install_contract.json",
            python_install_contract,
        )
    eval_df = _eval_dockerfile(
        profile,
        env,
        config,
        include_python_contract=bool(python_install_contract),
    )
    (forward_dir / "Dockerfile.inference").write_text(inference_df)
    (forward_dir / "Dockerfile.eval").write_text(eval_df)

    inference_image = _inference_tag(env)
    eval_image = f"{env.image_tag.rsplit(':', 1)[0]}:eval"
    (forward_dir / "build_env.sh").write_text(_build_env_sh(inference_image, eval_image))
    (forward_dir / "build_env.sh").chmod(0o755)

    # Final-image verification gate: when enabled, actually BUILD the shipped
    # closed-book inference image (which runs pre_cleanup.sh) and re-run golden
    # OFFLINE. A task whose own golden cannot build/pass here is not shippable.
    final_image = None
    if config.env.build_images and shutil.which("docker") and repo_path is not None:
        final_image = _build_and_verify_closed_book(
            config=config,
            state=state,
            env=env,
            repo_path=repo_path,
            inference_df=inference_df,
            pre_cleanup_text=pre_cleanup_text,
            golden_patch=str(tests.test_manifest.get("golden_patch") or ""),
            forward_dir=forward_dir,
            threshold=config.env.final_image_golden_pass_rate_min,
            build_context_inputs=build_context_inputs,
            test_command=test_command,
            python_install_contract=python_install_contract or {},
            test_manifest=tests.test_manifest,
        )
    built = {
        "inference": bool(final_image and final_image.get("built")),
        "eval": False,
    }
    manifest = {
        "inference_image": inference_image,
        "evaluation_image": eval_image,
        "self_contained": True,
        "runtime_manifest": env.runtime_manifest,
        "block_network": config.env.block_network,
        "blocked_commands": config.env.blocked_commands,
        "pypi_name": env.pypi_name,
        "built": built,
        "final_image": final_image,
    }
    state.write_json("forward/images.json", manifest)
    state.finish("forward_images", manifest)
    return EnvArtifacts(
        inference_image=inference_image, evaluation_image=eval_image, manifest=manifest
    )


def _guess_pypi_name(repo_path: Path, profile: ProjectProfile) -> str | None:
    if profile.language != "python":
        return None
    pyproject = repo_path / "pyproject.toml"
    if pyproject.exists():
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib

        try:
            data = tomllib.loads(pyproject.read_text())
            return data.get("project", {}).get("name")
        except Exception:
            return None
    return None


_LANG_TOOLCHAIN = {
    "python": "RUN apt-get update && apt-get install -y python3 python3-pip python3-venv && rm -rf /var/lib/apt/lists/*\n",
    "rust": (
        "RUN apt-get update && apt-get install -y curl build-essential pkg-config && rm -rf /var/lib/apt/lists/*\n"
        "RUN curl https://sh.rustup.rs -sSf | sh -s -- -y --profile minimal\n"
        'ENV PATH="/root/.cargo/bin:${PATH}"\n'
    ),
    "go": "RUN apt-get update && apt-get install -y golang-go python3 && rm -rf /var/lib/apt/lists/*\n",
    "cpp": (
        "RUN apt-get update && apt-get install -y build-essential cmake meson ninja-build pkg-config "
        "&& rm -rf /var/lib/apt/lists/*\n"
    ),
    "c": (
        "RUN apt-get update && apt-get install -y build-essential cmake meson ninja-build pkg-config "
        "&& rm -rf /var/lib/apt/lists/*\n"
    ),
}


def _oneline(tokens: list[str]) -> str:
    """Join command tokens into ONE line safe for a Dockerfile `#` comment.

    test/provision commands can be a ``["bash", "-lc", "<multiline script>"]`` triple
    whose embedded newlines, once ``' '.join``-ed into a comment, spill onto un-prefixed
    lines that Docker then parses as bogus instructions (e.g. `unknown instruction: cmake`
    for C/C++ ctest scripts). Flattening newlines keeps the doc comment on one line.
    """
    return " ".join(tokens).replace("\n", " ")


_BUILD_CONFIG_NAMES = {
    "Cargo.toml",
    "Cargo.lock",  # rust
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "requirements-dev.txt",
    "Pipfile",
    "Pipfile.lock",
    "poetry.lock",
    "tox.ini",  # python
    "go.mod",
    "go.sum",  # go
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "tsconfig.json",  # js/ts
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",  # java
    "settings.gradle.kts",
    "CMakeLists.txt",
    "Makefile",
    "configure",
    "meson.build",  # c/cpp
    "rust-toolchain",
    "rust-toolchain.toml",
    ".python-version",
}


def _build_env_sh(inference_image: str, eval_image: str) -> str:
    return (
        "#!/bin/bash\n"
        "# Build the self-contained closed-book inference image (+ eval image) from\n"
        "# the committed task directory. No pre-built or pushed base image required.\n"
        "set -euo pipefail\n"
        'HERE="$(cd "$(dirname "$0")/.." && pwd)"   # task root\n'
        'INFERENCE_DOCKERFILE="$HERE/environment/Dockerfile.inference"\n'
        'if [ ! -f "$INFERENCE_DOCKERFILE" ]; then INFERENCE_DOCKERFILE="$HERE/environment/Dockerfile"; fi\n'
        f'docker build -t {inference_image} -f "$INFERENCE_DOCKERFILE" "$HERE/environment"\n'
        f'docker build -t {eval_image} -f "$HERE/tests/Dockerfile" "$HERE/tests"\n'
        f'echo "built {inference_image} and {eval_image}"\n'
    )


def _toolchain(profile: ProjectProfile, *, runtime_provided: bool = False) -> str:
    if profile.language in {"c", "cpp", "c++", "mixed"}:
        native = native_build_profile(profile.language, profile.build_system)
        compiler = native["compiler"]
        standard = native["standard"]
        return (
            # meson is a detected build system for this language, so it has to
            # be installed here: without it the emitted script can only report
            # `meson: command not found`.
            "RUN apt-get update && apt-get install -y build-essential cmake meson ninja-build pkg-config "
            "ccache && rm -rf /var/lib/apt/lists/*\n"
            f"ENV PROGRAMGEN_NATIVE_PROFILE={native['name']} PROGRAMGEN_NATIVE_COMPILER={compiler} "
            f"PROGRAMGEN_NATIVE_STANDARD={standard}\n"
        )
    if runtime_provided:
        packages = "build-essential pkg-config python3"
        if profile.language.lower() == "python":
            packages += " cmake ninja-build"
        if profile.language.lower() == "go":
            packages += " python3"
        return (
            f"RUN apt-get update && apt-get install -y {packages} && rm -rf /var/lib/apt/lists/*\n"
        )
    return _LANG_TOOLCHAIN.get(
        profile.language,
        "RUN apt-get update && apt-get install -y build-essential && rm -rf /var/lib/apt/lists/*\n",
    )


def _run_provision_line(provision: list[str] | None) -> str:
    """Render a provision token list as a single Dockerfile `RUN` instruction.

    Adapters return either plain token lists (["cargo", "fetch"]) or a
    ["bash", "-lc", "<multiline script>"] triple. A Dockerfile shell-form RUN is
    parsed line-by-line, so a multiline script token cannot be shell-quoted onto one
    RUN (its embedded newlines become bogus instructions). When the provision holds
    newlines we therefore emit JSON exec form (RUN ["bash","-lc","...\n..."]), which
    Docker parses as JSON and passes verbatim to bash -- no line-by-line shell parse.
    This preserves the adapter's script without changing its shell semantics."""
    if not provision:
        return "RUN true\n"
    if len(json.dumps(provision).encode()) > 60000:
        # Docker's legacy parser rejects physical lines above 64 KiB. Preserve
        # the complete argv rather than truncating a long dependency recipe.
        script = ("exec " + shlex.join(provision)).encode()
        payload = base64.b64encode(gzip.compress(script, mtime=0)).decode()
        chunks = [payload[start : start + 4096] for start in range(0, len(payload), 4096)]
        return (
            "RUN printf '%s' \\\n"
            + " \\\n".join(shlex.quote(chunk) for chunk in chunks)
            + " | base64 -d | gzip -d | bash\n"
        )
    if any("\n" in tok for tok in provision):
        return "RUN " + json.dumps(provision) + "\n"
    return f"RUN {shlex.join(provision)}\n"


def _dockerfile_comment(text: str) -> str:
    # Comments are subject to the legacy Docker parser's physical-line limit
    # too. Keep the diagnostic text, including very large selected test lists.
    return "".join("# " + text[start : start + 4096] + "\n" for start in range(0, len(text), 4096))


def _runtime_dockerfile_base(runtime_manifest: dict) -> tuple[str, str]:
    """Keep old Go toolchains without inheriting their retired apt repositories."""
    image = runtime_base_image(runtime_manifest)
    if runtime_manifest.get("runtime") == "go" and re.fullmatch(
        r"golang:\d+\.\d+(?:\.\d+)?", image
    ):
        return "programgen_go_runtime", (
            f"FROM {image} AS programgen_go_toolchain\n"
            "FROM debian:bookworm AS programgen_go_runtime\n"
            "COPY --from=programgen_go_toolchain /usr/local/go /usr/local/go\n"
            "ENV GOPATH=/go\n"
            "ENV PATH=/usr/local/go/bin:/go/bin:${PATH}\n"
            "RUN mkdir -p /go/src /go/bin && chmod 1777 /go /go/src /go/bin && go version\n"
        )
    return image, ""


def _env_dockerfile(
    profile: ProjectProfile, env: RepoEnv, provision: list[str] | None = None
) -> str:
    base_image, prelude = _runtime_dockerfile_base(env.runtime_manifest)
    return (
        prelude + f"FROM {base_image}\n"
        "ENV DEBIAN_FRONTEND=noninteractive\n"
        "ENV PIP_NO_CACHE_DIR=1\n"
        "RUN apt-get update && apt-get install -y bash ca-certificates git curl openssh-client procps && rm -rf /var/lib/apt/lists/*\n"
        + _toolchain(profile, runtime_provided=base_image != "ubuntu:22.04")
        + _recipe_setup(env)
        + f"WORKDIR {env.workdir}\n"
        "COPY repo/ .\n"
        + _run_provision_line(provision)
        + _recipe_guard(env)
        + _dockerfile_comment(f"test command: {_oneline(env.test_command)}")
    )


def _recipe_setup(env: RepoEnv) -> str:
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env_agent import (
        recipe_environment,
    )

    recipe = getattr(env, "environment_recipe", {})
    packages = recipe.get("system_packages") or []
    install = (
        (
            "RUN apt-get update && apt-get install -y --no-install-recommends "
            + shlex.join(packages)
            + " && rm -rf /var/lib/apt/lists/*\n"
        )
        if packages
        else ""
    )
    return recipe_environment(recipe) + install


def _recipe_guard(env: RepoEnv) -> str:
    if not getattr(env, "environment_recipe", {}):
        return ""
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env_agent import (
        integrity_shell,
    )

    return "RUN " + integrity_shell(env.workdir) + "\n"


def _pre_cleanup_sh(
    profile: ProjectProfile,
    *,
    target_distribution: str | None = None,
    test_payload_paths: tuple[str, ...] = (),
) -> str:
    """Strip the TARGET repo's own source + tests + git history + build caches,
    while PRESERVING build-config files and provisioned third-party dependency
    caches (~/.cargo/registry, site-packages, go module cache, node_modules,
    vendor). This keeps the inference workspace closed-book."""
    target_name = shlex.quote(target_distribution or "")
    source_names = shell_find_source_expression()
    explicit_payloads = " ".join(shlex.quote(path) for path in test_payload_paths)
    remove_payloads = (
        f"rm -rf -- {explicit_payloads} 2>/dev/null || true\n" if explicit_payloads else ""
    )
    java_cleanup = (
        "# Remove project bytecode and reusable project build outputs, retaining third-party dependencies.\n"
        "find . -type d \\( -name vendor -o -name node_modules \\) -prune -o -type d \\( -name target -o -name build -o -name .gradle \\) -prune -print0 | xargs -0 -r rm -rf\n"
        "find . -type d \\( -name vendor -o -name node_modules \\) -prune -o -type f -name '*.class' -print0 | xargs -0 -r rm -f\n"
        "rm -rf /root/.gradle/caches/build-cache-*\n"
        if profile.language == "java"
        else ""
    )
    return (
        "#!/bin/bash\n"
        "# programgen forward pre-cleanup: closed-book repo\n"
        "# (keep build config + provisioned deps; strip target-repo source/tests).\n"
        "set -euo pipefail\n"
        'ROOT="${1:-/workspace/repo}"\n'
        'cd "$ROOT"\n'
        "# 0. Remove the target distribution installed while provisioning deps. Both\n"
        "# editable and wheel installs can otherwise copy the answer into site-packages.\n"
        f"TARGET_DIST={target_name}\n"
        "for PROGRAMGEN_UNINSTALL_ATTEMPT in 1 2 3; do\n"
        '  python3 - "$ROOT" "$TARGET_DIST" <<\'PY\' > /tmp/programgen-target-dists.txt\n'
        "import importlib.metadata\n"
        "import json\n"
        "import re\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from urllib.parse import unquote, urlparse\n"
        "root = Path(sys.argv[1]).resolve()\n"
        "target = re.sub(r'[-_.]+', '-', sys.argv[2]).lower()\n"
        "for dist in importlib.metadata.distributions():\n"
        "    name = str(dist.metadata.get('Name') or '').strip()\n"
        "    try:\n"
        "        metadata_root = Path(dist.locate_file('')).resolve()\n"
        "        metadata_is_local = metadata_root == root or root in metadata_root.parents\n"
        "    except Exception:\n"
        "        metadata_is_local = False\n"
        "    try:\n"
        "        direct = json.loads(dist.read_text('direct_url.json') or '{}')\n"
        "        url = str(direct.get('url') or '')\n"
        "        source = Path(unquote(urlparse(url).path)).resolve() if url.startswith('file:') else None\n"
        "    except Exception:\n"
        "        source = None\n"
        "    normalized = re.sub(r'[-_.]+', '-', name).lower()\n"
        "    if name and not metadata_is_local and (source == root or (target and normalized == target)):\n"
        "        print(name)\n"
        "PY\n"
        "  sort -fu /tmp/programgen-target-dists.txt -o /tmp/programgen-target-dists.txt\n"
        "  if [ ! -s /tmp/programgen-target-dists.txt ]; then break; fi\n"
        "  xargs -r python3 -m pip uninstall -y < /tmp/programgen-target-dists.txt\n"
        "done\n"
        "# Fail closed if a local-project distribution survived uninstall.\n"
        'python3 - "$ROOT" "$TARGET_DIST" <<\'PY\'\n'
        "import importlib.metadata\n"
        "import json\n"
        "import re\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from urllib.parse import unquote, urlparse\n"
        "root = Path(sys.argv[1]).resolve()\n"
        "target = re.sub(r'[-_.]+', '-', sys.argv[2]).lower()\n"
        "leaks = []\n"
        "for dist in importlib.metadata.distributions():\n"
        "    name = str(dist.metadata.get('Name') or '').strip()\n"
        "    try:\n"
        "        metadata_root = Path(dist.locate_file('')).resolve()\n"
        "        metadata_is_local = metadata_root == root or root in metadata_root.parents\n"
        "    except Exception:\n"
        "        metadata_is_local = False\n"
        "    try:\n"
        "        direct = json.loads(dist.read_text('direct_url.json') or '{}')\n"
        "        url = str(direct.get('url') or '')\n"
        "        source = Path(unquote(urlparse(url).path)).resolve() if url.startswith('file:') else None\n"
        "    except Exception:\n"
        "        source = None\n"
        "    normalized = re.sub(r'[-_.]+', '-', name).lower()\n"
        "    if not metadata_is_local and (source == root or (target and normalized == target)):\n"
        "        leaks.append(name or str(dist))\n"
        "if leaks:\n"
        "    raise SystemExit('target distributions remain installed: ' + ', '.join(leaks))\n"
        "PY\n"
        "# 1. strip target-repo source + test files (build config kept)\n"
        f"find . -type f \\( {source_names} \\) "
        "-not -path './setup.py' -not -name build.gradle.kts -not -name settings.gradle.kts -not -path './vendor/*' "
        "-not -path './node_modules/*' -delete || true\n"
        + remove_payloads
        + "rm -rf tests test spec specs __tests__ 2>/dev/null || true\n"
        "# 2. strip build caches + editor/CI metadata (deps in ~/.cargo etc. kept)\n"
        "rm -rf target build dist .programgen-build .pytest_cache __pycache__ *.egg-info .github .idea 2>/dev/null || true\n"
        + java_cleanup
        + closed_book_artifact_sweep_sh()
        + "# 2b. strip editable-install residue that leaks the target package name/layout\n"
        "#     (`pip/pdm install -e .`): repo-local .pdm-build/*.egg-*, and the editable\n"
        "#     .pth pointers in site-packages that resolve back to this repo. Third-party\n"
        "#     dependency packages have their own dist-info and are untouched.\n"
        "rm -rf .pdm-build .pdm-python *.egg-link 2>/dev/null || true\n"
        'for SP in $(python3 -c "import site,sys;print(\\"\\\\n\\".join(set(site.getsitepackages()+[site.getusersitepackages()])))" 2>/dev/null); do\n'
        '  [ -d "$SP" ] || continue\n'
        '  find "$SP" -maxdepth 1 -name "__editable__*.pth" -delete 2>/dev/null || true\n'
        '  grep -rl "$ROOT" "$SP"/*.pth 2>/dev/null | xargs -r rm -f || true\n'
        "done\n"
        "# 2c. strip docs/examples + leftover EMPTY dirs:\n"
        "#     docs/*.rst can leak API usage; an empty package dir leaks the package\n"
        "#     name+layout. Build config (setup.py / pyproject / lockfiles / LICENSE)\n"
        "#     is kept; provisioned deps live outside $ROOT and are untouched.\n"
        "find . -type f \\( -name '*.md' -o -name '*.rst' \\) -delete 2>/dev/null || true\n"
        "find . -type d \\( -name docs -o -name doc -o -name examples -o -name example \\) "
        "-not -path './vendor/*' -not -path './node_modules/*' -exec rm -rf {} + 2>/dev/null || true\n"
        "find . -type d -empty -delete 2>/dev/null || true\n"
        + closed_book_artifact_check_sh()
        + "# 3. git history sanitization (fresh repo, no history to mine)\n"
        "rm -rf .git\n"
        "git init -q\n"
        "git config user.email closed-book@programgen.local\n"
        "git config user.name programgen\n"
        "git add -f -A\n"
        "git commit --allow-empty -qm 'programgen forward closed-book baseline'\n"
    )


def _inference_dockerfile(
    profile: ProjectProfile, env: RepoEnv, config: CreateConfig, provision: list[str]
) -> str:
    """Closed-book inference image, MULTI-STAGE so the target
    repo's source never survives in ANY layer of the final image.

    - builder stage: selected runtime base + toolchain, COPY the full repo, provision
      dependencies into the image, then strip source/tests/.git/build-caches +
      editable-install residue via pre_cleanup.
    - final stage: the same runtime base + toolchain, then COPY ONLY the already-cleaned
      workspace (build-config, no source) and the provisioned dependency dirs from
      the builder. Because the source is deleted BEFORE it is copied into the final
      stage, `docker save`/layer extraction on the shipped image cannot recover it
      (the builder stage, which did hold the source, is discarded).

    The provisioned deps stay, so the image is offline self-contained.
    """
    net = (
        "# network DISABLED at run time: docker run --network none\n"
        if config.env.block_network
        else ""
    )
    base_image, prelude = _runtime_dockerfile_base(env.runtime_manifest)
    toolchain = _toolchain(profile, runtime_provided=base_image != "ubuntu:22.04")
    base = (
        f"FROM {base_image}\n"
        "ENV DEBIAN_FRONTEND=noninteractive\n"
        "ENV PIP_NO_CACHE_DIR=1\n"
        # iptables is required for Harbor's ALLOWLIST network policy (egress locked to the
        # LLM proxy only, so the agent cannot pip-install the real package or clone the
        # source at inference time -- anti-hack). Without it Harbor errors on allowlist.
        # Cleanup and golden-reconstruction helpers need Python in both stages,
        # including Node, Rust, and Go images whose base does not provide it.
        "RUN apt-get update && apt-get install -y bash ca-certificates git curl iptables openssh-client procps python3 tmux asciinema && rm -rf /var/lib/apt/lists/*\n"
        + toolchain
        + _recipe_setup(env)
    )
    carry = "".join(
        f"COPY --from=builder {p} {p}\n"
        for p in _dep_carry_paths(env.language, env.runtime_manifest)
    )
    return (
        # ---- builder: full repo -> provision deps -> strip to closed-book ----
        prelude
        + base.replace(f"FROM {base_image}\n", f"FROM {base_image} AS builder\n", 1)
        + f"WORKDIR {env.workdir}\n"
        "# full original repo; deps provisioned into the image; then stripped.\n"
        "COPY repo/ .\n"
        + _run_provision_line(provision)
        + _recipe_guard(env)
        + "COPY pre_cleanup.sh /tmp/pre_cleanup.sh\n"
        f"RUN bash /tmp/pre_cleanup.sh {env.workdir}\n"
        # ---- final: copy ONLY the cleaned workspace + deps; NEVER the source ----
        "\n" + base + f"WORKDIR {env.workdir}\n"
        "# cleaned workspace (build-config only, source already stripped in builder)\n"
        f"COPY --from=builder --chown=0:0 {env.workdir} {env.workdir}\n"
        "# provisioned third-party dependencies (offline self-contained)\n"
        # COPY merges directories: without clearing the base image's package
        # metadata, a version removed in the builder can survive in the final
        # image alongside its replacement and mislead importlib.metadata/pip.
        + (
            "RUN rm -rf /usr/local/lib/python*/site-packages /usr/local/lib/python*/dist-packages\n"
            if env.language == "python"
            else ""
        )
        + carry
        + net
        + _dockerfile_comment(
            f"the agent reconstructs the repository from scratch here; test: {_oneline(env.test_command)}"
        )
    )


_DEP_CARRY_PATHS = {
    "python": ["/usr/local/lib", "/usr/local/bin"],
    "rust": ["/root/.cargo"],
    "go": ["/root/go"],
    # Carry third-party modules/toolchains, never Gradle's project build cache.
    "java": [
        "/root/.m2",
        "/root/.gradle/caches/modules-2",
        "/root/.gradle/wrapper",
        "/root/.gradle/jdks",
    ],
}


def _dep_carry_paths(
    language: str,
    runtime_manifest: dict | None = None,
) -> list[str]:
    runtime = str((runtime_manifest or {}).get("runtime") or "")
    if language == "rust" and runtime == "rust":
        return ["/usr/local/cargo", "/usr/local/rustup"]
    if language == "go" and runtime == "go":
        return ["/go"]
    return _DEP_CARRY_PATHS.get(language, [])


def _eval_dockerfile(
    profile: ProjectProfile,
    env: RepoEnv,
    config: CreateConfig,
    *,
    include_python_contract: bool = False,
) -> str:
    """Evaluation image built from the same closed-book inference recipe."""
    contract_copy = (
        "COPY python_install_contract.json /opt/programgen/python_install_contract.json\n"
        if include_python_contract
        else ""
    )
    return (
        f"FROM {_inference_tag(env)}\n"
        f"WORKDIR {env.workdir}\n"
        + contract_copy
        + "# at eval time: the model's reconstructed repo is copied into the workspace,\n"
        "# then tests/test.sh applies tests/test_patch.diff and runs the suite.\n"
        + _dockerfile_comment(f"test command: {_oneline(env.test_command)}")
    )


_IMPORTS = {
    "joblib": "joblib",
    "boto3": "boto3",
    "requests": "requests",
    "numpy": "numpy",
    "pandas": "pandas",
    "sklearn": "scikit-learn",
    "scipy": "scipy",
    "matplotlib": "matplotlib",
    "PIL": "Pillow",
    "yaml": "PyYAML",
    "dateutil": "python-dateutil",
    "pytz": "pytz",
    "mock": "mock",
    "nose": "nose",
    "hypothesis": "hypothesis",
    "responses": "responses",
    "dotenv": "python-dotenv",
    "flask": "Flask",
    "tqdm": "tqdm",
    "future": "future",
    "ecdsa": "ecdsa",
    "pymongo": "pymongo",
    "aiosqlite": "aiosqlite",
    "pint": "pint",
    "docutils": "docutils",
    "objgraph": "objgraph",
    "OpenGL": "PyOpenGL",
    "pytest_asyncio": "pytest-asyncio",
    "pytest_cov": "pytest-cov",
    "pytest_mock": "pytest-mock",
    "pytest_benchmark": "pytest-benchmark",
    "pytest_timeout": "pytest-timeout",
    "pytest_subtests": "pytest-subtests",
    "pytest_check": "pytest-check",
    "requests_mock": "requests-mock",
    "bs4": "beautifulsoup4",
    "Bio": "biopython",
    "aiohttp": "aiohttp",
    "click": "click",
    "netCDF4": "netCDF4",
    "xarray": "xarray",
    "geojson": "geojson",
    "pymysql": "PyMySQL",
    "pyodbc": "pyodbc",
    "editables": "editables",
    "pyroute2": "pyroute2",
}


_LIBRARIES = {
    "libXrender.so.1": "libxrender1",
    "libXext.so.6": "libxext6",
    "libSM.so.6": "libsm6",
    "libGL.so.1": "libgl1",
    "libgomp.so.1": "libgomp1",
    "libpq.so.5": "libpq5",
    "libglib-2.0.so.0": "libglib2.0-0",
    "libgthread-2.0.so.0": "libglib2.0-0",
    "libEGL.so.1": "libegl1",
    "libxkbcommon.so.0": "libxkbcommon0",
    "libasound.so.2": "libasound2",
    "libtk8.6.so": "libtk8.6",
}


_FIXTURES = {
    "mocker": "pytest-mock",
    "benchmark": "pytest-benchmark",
    "requests_mock": "requests-mock",
    "httpx_mock": "pytest-httpx",
    "aiohttp_client": "pytest-aiohttp",
    "aiohttp_server": "pytest-aiohttp",
}


_OPTIONS = {
    "--cov": "pytest-cov",
    "--cov-report": "pytest-cov",
    "--timeout": "pytest-timeout",
    "--benchmark-disable": "pytest-benchmark",
    "--benchmark-only": "pytest-benchmark",
    "--benchmark-skip": "pytest-benchmark",
    "--ds": "pytest-django",
    "--dist": "pytest-xdist",
}


_HEADERS = {
    "zlib.h": "zlib1g-dev",
    "bzlib.h": "libbz2-dev",
    "lzma.h": "liblzma-dev",
    "ffi.h": "libffi-dev",
    "openssl/ssl.h": "libssl-dev",
    "libpq-fe.h": "libpq-dev",
    "jpeglib.h": "libjpeg-dev",
    "png.h": "libpng-dev",
    "libxml/parser.h": "libxml2-dev",
    "libxslt/xslt.h": "libxslt1-dev",
    "libxml/xmlreader.h": "libxml2-dev",
    "libxml/xmlversion.h": "libxml2-dev",
    "libxml/xpath.h": "libxml2-dev",
    "portaudio.h": "portaudio19-dev",
    "lzo/lzo1x.h": "liblzo2-dev",
}


MAX_ENVIRONMENT_REPAIR_ROUNDS = 6


MAX_ENVIRONMENT_REPAIR_PREREQUISITES = 12


def _local_module(repo: Path, module: str) -> bool:
    # Include nested source layouts and generated extension declarations. A
    # missing module owned by this checkout must never be sourced from PyPI.
    for path in repo.rglob("*"):
        if any(part in {".git", ".venv", "venv", "node_modules"} for part in path.parts):
            continue
        if path.name in {module, module + ".py", module + ".pyx", module + ".pyi"}:
            return True

    # Dependency strings such as install_requires=['requests'] do not declare
    # a local module. Read only distribution/package/extension identity fields.
    def owns(value):
        if isinstance(value, (list, tuple)):
            return any(owns(item) for item in value)
        return isinstance(value, str) and (value == module or value.startswith(module + "."))

    def own_distribution(value):
        def canonical(name):
            return re.sub(r"[-_.]+", "-", name).lower()

        return isinstance(value, str) and canonical(value) in {
            canonical(module),
            canonical(_IMPORTS.get(module, module)),
        }

    setup = repo / "setup.py"
    if setup.is_file():
        try:
            tree = ast.parse(setup.read_text(errors="replace"))
            assigned = {
                target.id: statement.value
                for statement in tree.body
                if isinstance(statement, ast.Assign)
                for target in statement.targets
                if isinstance(target, ast.Name)
            }

            def literal(node, seen=()):
                if isinstance(node, ast.Name) and node.id in assigned and node.id not in seen:
                    return literal(assigned[node.id], (*seen, node.id))
                return ast.literal_eval(node)

            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = getattr(node.func, "id", getattr(node.func, "attr", ""))
                fields = {item.arg: item.value for item in node.keywords}
                probes = []
                if function == "setup":
                    probes.extend(
                        (fields[key], key == "name")
                        for key in ("name", "packages", "py_modules")
                        if key in fields
                    )
                if function in {
                    "Extension",
                    "Pybind11Extension",
                    "CppExtension",
                    "CUDAExtension",
                }:
                    value = fields.get("name", node.args[0] if node.args else None)
                    if value is not None:
                        probes.append((value, False))
                for value, distribution in probes:
                    try:
                        if (own_distribution if distribution else owns)(literal(value)):
                            return True
                    except (ValueError, TypeError):
                        pass
        except (SyntaxError, OSError):
            pass
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(errors="replace"))
            tool = data.get("tool", {})
            setuptools = tool.get("setuptools", {})
            if (
                own_distribution(data.get("project", {}).get("name"))
                or own_distribution(tool.get("poetry", {}).get("name"))
                or owns(setuptools.get("py-modules"))
                or owns(setuptools.get("packages"))
                or owns(tool.get("maturin", {}).get("module-name"))
                or any(
                    owns(item.get("name"))
                    for item in setuptools.get("ext-modules", [])
                    if isinstance(item, dict)
                )
            ):
                return True
        except (tomllib.TOMLDecodeError, OSError, AttributeError, TypeError):
            pass
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(repo / "setup.cfg", encoding="utf-8")
        if own_distribution(parser.get("metadata", "name", fallback="")) or owns(
            parser.get("options", "py_modules", fallback="").split()
        ):
            return True
    except (configparser.Error, OSError):
        pass
    cmake = repo / "CMakeLists.txt"
    return bool(
        cmake.is_file()
        and re.search(
            r"['\"]" + re.escape(module) + r"(?:\.[^'\"]*)?['\"]", cmake.read_text(errors="replace")
        )
    )


def _local_fixture(repo: Path, fixture: str) -> bool:
    for path in repo.rglob("*.py"):
        if any(part in {".git", ".venv", "venv", "node_modules"} for part in path.parts):
            continue
        text = path.read_text(errors="replace")
        if re.search(r"\bdef\s+" + re.escape(fixture) + r"\s*\(", text) or re.search(
            r"fixture\([^)]*name\s*=\s*[\"\']" + re.escape(fixture) + r"[\"\']", text
        ):
            return True
    return False


def plan_environment_repair(repo: Path, selection: dict, applied=(), *, language="python") -> dict:
    if language.lower() != "python":
        return _plan_language_environment_repair(repo, selection, applied, language.lower())
    if selection.get("passed") or selection.get("failure_kind") not in {
        "test_environment_failed",
        "test_collection_failed",
        "pytest_invocation_failed",
        "missing_system_dependency",
        "environment_build_failed",
    }:
        return {}
    text = str(selection.get("raw_output") or "")
    phase = (
        "provision"
        if selection.get("mode") == "environment-build"
        or selection.get("failure_kind") == "environment_build_failed"
        else "test"
    )
    python, system, build_constraints, runtime_constraints = set(), set(), set(), set()
    for module in re.findall(r"No module named ['\"]([^'\"]+)['\"]", text):
        if module not in _IMPORTS:
            continue
        if _local_module(repo, module):
            continue
        python.add(_IMPORTS[module])
    for fixture, package in _FIXTURES.items():
        if f"fixture '{fixture}' not found" in text and not _local_fixture(repo, fixture):
            python.add(package)
    for arguments in re.findall(r"unrecognized arguments:\s*([^\n]+)", text):
        for option in re.findall(r"--[a-zA-Z][a-zA-Z0-9-]*", arguments):
            if option in _OPTIONS:
                python.add(_OPTIONS[option])
    for library, package in _LIBRARIES.items():
        if library + ": cannot open shared object file" in text:
            system.add(package)
    if phase == "provision":
        for header, package in _HEADERS.items():
            if re.search(
                r"(?:fatal error:|cannot find)\s*[<\"\']?"
                + re.escape(header)
                + r"[>\"\']?(?::|\s).*?(?:No such file|not found)",
                text,
                re.I,
            ):
                system.add(package)
        if re.search(r"pg_config (?:executable not found|is required)", text, re.I):
            system.add("libpq-dev")
        if re.search(r"\bxslt-config\b[^\n]{0,120}(?:not found|No such file)", text, re.I):
            system.add("libxslt1-dev")
        # Only an isolated PEP 517 build traceback licenses this constraint.
        # Runtime setuptools and project requirements are kept unchanged.
        if "pip-build-env-" in text and re.search(
            r"ModuleNotFoundError: No module named ['\"]pkg_resources['\"]", text
        ):
            build_constraints.add("setuptools<81")
        # NumPy 2 made PyArray_Descr opaque. Old C extensions which directly
        # access elsize need the 1.x headers and a compatible measured runtime.
        # Require the actual C error AND isolated NumPy 2 header evidence.
        if (
            "pip-build-env-" in text
            and "numpy/_core/include" in text
            and re.search(r"PyArray_Descr[^\n]*has no member named [^\n]*elsize", text)
        ):
            build_constraints.add("numpy<2")
            runtime_constraints.add("numpy<2")
    python.difference_update(applied)
    system.difference_update(applied)
    build_constraints.difference_update(applied)
    runtime_constraints.difference_update(applied)
    if (
        not (python or system or build_constraints or runtime_constraints)
        or len(python) + len(system) + len(build_constraints) + len(runtime_constraints) > 4
    ):
        return {}
    if (
        len(set(applied) | python | system | build_constraints | runtime_constraints)
        > MAX_ENVIRONMENT_REPAIR_PREREQUISITES
    ):
        return {}
    return {
        "python": sorted(python),
        "system": sorted(system),
        "build_constraints": sorted(build_constraints),
        "runtime_constraints": sorted(runtime_constraints),
        "phase": phase,
        "reason": selection.get("failure_kind"),
        "evidence": "\n".join(
            line[:500]
            for line in text.splitlines()
            if any(
                marker in line
                for marker in (
                    "No module named",
                    "fatal error:",
                    "cannot open shared object",
                    "xslt-config",
                    "unrecognized arguments:",
                    "fixture ",
                    "pg_config",
                    "PyArray_Descr",
                    "numpy/_core/include",
                )
            )
        )[:8000],
    }


def _plan_language_environment_repair(repo: Path, selection: dict, applied, language: str) -> dict:
    """Infer prerequisites only from concrete dependency/build-tool failures."""
    if selection.get("passed"):
        return {}
    text = str(selection.get("raw_output") or "")
    lowered = text.lower()
    system, before, after = set(), [], []
    java_version = None
    node_constraint = None
    for header, package in _HEADERS.items():
        if re.search(
            r"(?:fatal error:|cannot find)\s*[<\"']?"
            + re.escape(header)
            + r"[>\"']?(?::|\s).*?(?:no such file|not found)",
            text,
            re.I,
        ):
            system.add(package)
    for library, package in _LIBRARIES.items():
        if library + ": cannot open shared object file" in text:
            system.add(package)
    if language in {"javascript", "typescript"}:
        if "ebadengine" in lowered or "unsupported engine" in lowered:
            requirement = re.search(
                r"required[^\n]*['\"]node['\"]\s*:\s*['\"]([^'\"]+)['\"]", lowered
            )
            if requirement and "node:" + requirement.group(1) not in applied:
                node_constraint = requirement.group(1)
        if "gyp err!" in lowered or re.search(r"node-gyp[^\n]*(?:not found|failed|error)", lowered):
            system.update({"python3", "make", "g++"})
        package_file = repo / "package.json"
        try:
            package = json.loads(package_file.read_text())
        except (OSError, ValueError):
            package = {}
        if re.search(r"cannot find module[^\n]*(?:[/\\]dist[/\\]|[/\\]build[/\\])", lowered) and (
            package.get("scripts") or {}
        ).get("build"):
            from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
                NodeAdapter,
            )

            command = shlex.join([NodeAdapter()._manager(repo), "run", "build"])
            after.append(command)
    elif language == "rust":
        if ("openssl-sys" in lowered or "openssl" in lowered) and any(
            marker in lowered
            for marker in ("could not find", "not found", "pkg_config_path", "no such file")
        ):
            system.update({"libssl-dev", "pkg-config"})
    elif language == "go":
        if "missing go.sum entry" in lowered:
            before.append("go mod download")
    elif language == "java":
        version = re.search(
            r"(?:release version\s+(\d+)\s+not supported|invalid target release:\s*(\d+))", lowered
        )
        requested = (version.group(1) or version.group(2)) if version else None
        binary = re.search(r"class file version\s+(\d+)", lowered)
        if not requested and binary and "unsupportedclassversionerror" in lowered:
            requested = str(int(binary.group(1)) - 44)
        if requested and "java:" + requested not in applied:
            java_version = requested
        if "offline" in lowered and any(
            marker in lowered
            for marker in ("cannot access", "not been downloaded", "could not resolve")
        ):
            from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
                JavaAdapter,
            )

            after.append(shlex.join(JavaAdapter().provision_command(repo)))
    system.difference_update(applied)
    before = [command for command in before if command not in applied]
    after = [command for command in after if command not in applied]
    if (
        not (system or before or after or java_version or node_constraint)
        or len(set(applied) | system | set(before) | set(after))
        > MAX_ENVIRONMENT_REPAIR_PREREQUISITES
    ):
        return {}
    return {
        "python": [],
        "system": sorted(system),
        "build_constraints": [],
        "runtime_constraints": [],
        "before": before,
        "after": after,
        "post_patch_build": [command for command in after if command.endswith(" run build")],
        "language": language,
        "java_version": java_version,
        "node_constraint": node_constraint,
        "phase": "provision" if selection.get("mode") == "environment-build" else "test",
        "reason": selection.get("failure_kind"),
        "evidence": text[-8000:],
    }


def append_environment_repair(provision: list[str], repair: dict) -> list[str]:
    script = provision[2] if provision[:2] == ["bash", "-lc"] else shlex.join(provision)
    commands = []
    for field, filename, variable in (
        (
            "build_constraints",
            "/tmp/programgen-build-constraints.txt",
            "PROGRAMGEN_BUILD_CONSTRAINT",
        ),
        (
            "runtime_constraints",
            "/tmp/programgen-runtime-repair-constraints.txt",
            "PROGRAMGEN_RUNTIME_REPAIR_CONSTRAINT",
        ),
    ):
        if not repair.get(field):
            continue
        # Both bounded repair rounds contribute constraints. Appending preserves
        # the earlier round when scripts are nested before original provisioning.
        writer = (
            "from pathlib import Path; "
            f'Path({filename!r}).open("a").write(' + repr("\n".join(repair[field]) + "\n") + ")"
        )
        commands.extend(["python3 -I -c " + shlex.quote(writer), f"export {variable}={filename}"])
    if repair["system"]:
        packages = shlex.join(repair["system"])
        commands.append(
            "apt-get update && apt-get install -y --no-install-recommends "
            + packages
            + " && rm -rf /var/lib/apt/lists/*"
        )
    if repair["python"]:
        # Freeze already-installed distributions as constraints: an inferred
        # missing test helper must not upgrade the project's measured runtime.
        install = (
            "import json,subprocess,sys,tempfile; from pathlib import Path; "
            "rows=json.loads(subprocess.check_output([sys.executable,'-m','pip','list','--format=json'],text=True)); "
            'directory=tempfile.TemporaryDirectory(); path=Path(directory.name)/"constraints.txt"; '
            'path.write_text("".join(row["name"]+"=="+row["version"]+"\\n" for row in rows)); '
            f'subprocess.run([sys.executable,"-I",{HELPER_PATH!r},sys.executable,"-m","pip","install","-c",str(path),'
            + ",".join(repr(package) for package in repair["python"])
            + "],check=True)"
        )
        commands.append("python3 -I -c " + shlex.quote(install))
    if repair.get("language", "python") != "python":
        return [
            "bash",
            "-c",
            "set -e\n"
            + "\n".join(commands + repair.get("before", []))
            + "\n"
            + script
            + "\n"
            + "\n".join(repair.get("after", [])),
        ]
    if repair.get("phase") == "provision":
        # Bootstrap the installer before invoking any inferred prerequisites;
        # original provisioning must not fail before repairs can execute.
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_dependencies import (
            pip_compat_bootstrap,
        )

        return [
            "bash",
            "-lc",
            "set -e\n" + pip_compat_bootstrap() + "\n" + "\n".join(commands) + "\n" + script,
        ]
    return ["bash", "-lc", script + "\n" + "\n".join(commands)]
