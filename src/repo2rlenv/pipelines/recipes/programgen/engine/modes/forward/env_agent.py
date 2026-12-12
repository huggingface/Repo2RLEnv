# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Bounded environment-only recipes; execution and admission remain host-owned."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import time
from dataclasses import replace
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import atomic_write_json

SCHEMA = "programgen.env-recipe.v1"
CACHE_TTL_SECONDS = 7 * 24 * 3600
_MANIFESTS = (
    "pyproject.toml",
    "requirements.txt",
    "setup.cfg",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain.toml",
    "go.mod",
    "go.sum",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    ".java-version",
    "settings.gradle",
    "settings.gradle.kts",
    "gradle.lockfile",
    "uv.lock",
    "poetry.lock",
    "requirements-dev.txt",
    "Pipfile",
    "Pipfile.lock",
    "setup.py",
    "CMakeLists.txt",
    "meson.build",
    "Makefile",
    ".nvmrc",
    ".node-version",
)
_COMMANDS = {
    "npm": {"ci", "install", "run", "rebuild"},
    "pnpm": {"install", "run", "rebuild"},
    "yarn": {"install", "run", "build"},
    "corepack": {"enable", "prepare"},
    "cargo": {"fetch", "build"},
    "go": {"mod"},
    "mvn": {"-B", "dependency:go-offline", "compile"},
    "gradle": {"--no-daemon", "dependencies", "testClasses", "classes"},
    "cmake": {"-S", "--build"},
    "meson": {"setup", "compile"},
    "make": {"-j2", "all"},
    "python3": {"-m"},
    "python": {"-m"},
}


def validate_recipe(value: dict, language: str) -> dict:
    allowed = {
        "schema_version",
        "language",
        "system_packages",
        "provision",
        "post_patch_build",
        "environment",
    }
    if (
        not isinstance(value, dict)
        or set(value) - allowed
        or value.get("schema_version") != SCHEMA
        or value.get("language") != language
    ):
        raise ValueError("invalid environment recipe schema or language")
    result = {"schema_version": SCHEMA, "language": language}
    packages = value.get("system_packages", [])
    if (
        not isinstance(packages, list)
        or len(packages) > 12
        or any(
            not isinstance(item, str) or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", item)
            for item in packages
        )
    ):
        raise ValueError("system_packages must contain bounded apt package names")
    result["system_packages"] = sorted(set(packages))
    for field in ("provision", "post_patch_build"):
        commands = value.get(field, [])
        if not isinstance(commands, list) or len(commands) > 8:
            raise ValueError("too many environment commands")
        for command in commands:
            if (
                not isinstance(command, str)
                or len(command) > 2000
                or re.search(r"[;&|<>`$\n\r]", command)
            ):
                raise ValueError(
                    "environment commands must be simple argv, without shell operators or writers"
                )
            argv = shlex.split(command)
            if not argv:
                raise ValueError("empty environment command")
            if argv[:2] in (["bash", "./mvnw"], ["bash", "./gradlew"]):
                argv = ["mvn" if argv[1] == "./mvnw" else "gradle", *argv[2:]]
            if len(argv) < 2 or argv[0] not in _COMMANDS or argv[1] not in _COMMANDS[argv[0]]:
                raise ValueError("command is not an approved dependency or build entrypoint")
            if argv[0] in {"python", "python3"} and argv[1:4] != ["-m", "pip", "install"]:
                raise ValueError("Python recipes may only install dependencies")
            if argv[0] in {"python", "python3"} and (
                len(argv) < 5
                or any(
                    not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9_,.-]+\])?(?:==[A-Za-z0-9.*+_-]+)?",
                        item,
                    )
                    for item in argv[4:]
                )
            ):
                raise ValueError(
                    "Python dependency repairs require package requirements, without installer overrides"
                )
            if argv[0] == "go" and argv[1:3] != ["mod", "download"]:
                raise ValueError("Go recipes may only download declared modules")
            if argv[0] == "mvn" and any(
                not item.startswith("-")
                and item not in {"dependency:go-offline", "test-compile", "compile"}
                for item in argv[1:]
            ):
                raise ValueError("Maven recipes may only fetch dependencies or compile")
            if (
                argv[0] in {"npm", "pnpm", "yarn"}
                and "run" in argv
                and argv[-1] not in {"build", "compile", "prepare"}
            ):
                raise ValueError("only declared build scripts may be invoked")
            if any(
                re.search(
                    r"(?:<testcase|reporter|--deselect|--ignore|--testPath|--grep|--invert|--updateSnapshot|skipTests=false|NDEBUG|BUILD_TESTING=OFF|CFLAGS=|CXXFLAGS=|--exclude|--filter|--upgrade|--force-reinstall)",
                    argument,
                    re.I,
                )
                for argument in argv
            ):
                raise ValueError("recipes must not write reports or change test selection")
        result[field] = list(commands)
    environment = value.get("environment", {})
    if not isinstance(environment, dict) or set(environment) - {
        "CI",
        "NODE_ENV",
        "GOPROXY",
        "CGO_ENABLED",
        "PKG_CONFIG_PATH",
        "CMAKE_PREFIX_PATH",
    }:
        raise ValueError("environment variable is outside the recipe allowlist")
    if any(
        not isinstance(item, str) or len(item) > 1000 or "\n" in item
        for item in environment.values()
    ):
        raise ValueError("invalid environment value")
    result["environment"] = dict(environment)
    if not (packages or result["provision"] or result["post_patch_build"] or environment):
        raise ValueError("empty environment repair")
    return result


def environment_failure(selection: dict) -> bool:
    if selection.get("passed"):
        return False
    kind = selection.get("failure_kind")
    text = str(selection.get("raw_output") or "").lower()
    if any(
        marker in text
        for marker in (
            "syntaxerror",
            "assertionerror",
            "cannot find symbol",
            "mismatched types",
            "syntax error",
            "error: expected",
            "segmentation fault",
            "environment-recipe-modified-repository",
        )
    ) or re.search(r"error\[e\d+\]", text):
        return False
    return kind in {
        "test_environment_failed",
        "test_collection_failed",
        "pytest_invocation_failed",
        "missing_system_dependency",
        "environment_build_failed",
        "unsupported-runtime",
    }


def recipe_key(repo: Path, url: str, language: str) -> str:
    digest = hashlib.sha256((SCHEMA + url + language + Path(__file__).read_text()).encode())
    for name in _MANIFESTS:
        path = repo / name
        if path.is_file():
            digest.update(name.encode() + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def cached_recipe(config, key: str, language: str) -> dict | None:
    path = config.env.recipe_cache_dir / (key + ".json")
    try:
        entry = json.loads(path.read_text())
        if (
            entry.get("schema_version") != SCHEMA
            or entry["key"] != key
            or not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("certificate_sha256") or ""))
            or not 0 <= time.time() - entry["verified_at"] <= CACHE_TTL_SECONDS
        ):
            return None
        return validate_recipe(entry["recipe"], language)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cache_certified_recipe(config, generation: dict, certificate_sha256: str) -> None:
    metadata = (generation.get("quality_inputs") or {}).get("environment_recipe") or {}
    recipe, key = metadata.get("agent_recipe"), metadata.get("cache_key")
    if not recipe or not key or not re.fullmatch(r"[a-f0-9]{64}", key):
        return
    recipe = validate_recipe(recipe, recipe.get("language"))
    path = config.env.recipe_cache_dir / (key + ".json")
    atomic_write_json(
        path,
        {
            "schema_version": SCHEMA,
            "key": key,
            "verified_at": time.time(),
            "recipe": recipe,
            "source": generation.get("source"),
            "certificate_sha256": certificate_sha256,
        },
    )
    path.chmod(0o600)


def integrity_shell(workdir: str = "/workspace/repo") -> str:
    return (
        "programgen_repo_status=$(git -c safe.directory="
        + shlex.quote(workdir)
        + " status --porcelain --untracked-files=normal) || "
        "{ echo environment-recipe-modified-repository >&2; exit 87; }; "
        'if [ ! -d .git ] || [ -n "$programgen_repo_status" ]; then '
        "echo environment-recipe-modified-repository >&2; exit 87; fi"
    )


def recipe_environment(recipe: dict) -> str:
    values = recipe.get("environment") or {}
    return "".join(
        "ENV " + key + "=" + shlex.quote(value) + "\n" for key, value in sorted(values.items())
    )


def repair_with_agent(
    config, state, static, env, selection, adapter, deadline, *, build_context_inputs=()
):
    """The host calls the existing measured checker after every proposed recipe."""
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_review import (
        _run_json_agent_session,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env import (
        append_environment_repair,
        build_repo_env,
        repo_selection_gate,
    )

    if (
        not config.env.repair_agent
        or not config.agent.run_agent
        or not environment_failure(selection)
    ):
        return env, selection
    key = recipe_key(static.repo_path, static.ref.url, env.language)
    cached = cached_recipe(config, key, env.language)
    agent_seconds = max(1, config.env.repair_timeout_seconds)
    proposal_feedback = ""
    baseline_provision = list(env.provision_command)
    baseline_command = list(env.test_command)
    baseline_count = int(selection.get("measured_test_count") or 0)
    manifests = "\n\n".join(
        name + ":\n" + (static.repo_path / name).read_text(errors="replace")[:6000]
        for name in _MANIFESTS
        if (static.repo_path / name).is_file()
    )[:35000]
    attempts = min(max(0, config.env.repair_attempts), 6)
    for attempt in range(attempts + bool(cached)):
        remaining = min(deadline - time.monotonic(), agent_seconds)
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
            preserve_previous,
        )

        before_log = state.logs_dir / f"environment_before_recipe_{attempt}.log"
        preserve_previous(before_log)
        state.log(
            before_log.name,
            str(selection.get("raw_output") or selection.get("failure_summary") or ""),
        )
        if attempt == 0 and cached:
            recipe, origin = cached, "certified-cache"
        else:
            prompt = (
                "Repair only this repository's dependency/build environment. Return one strict JSON object. "
                "You cannot edit repository files, tests, test arguments, reports, lock constraints or quality floors. "
                "Commands must be simple package-manager/build argv without shell syntax. "
                "Use only declared build scripts (build/compile/prepare). Tests run offline. "
                "Do not propose test filters, report writers, fake tools, network-enabled tests or source edits.\n"
                + json.dumps(
                    {
                        "schema_version": SCHEMA,
                        "language": env.language,
                        "system_packages": [],
                        "provision": [],
                        "post_patch_build": [],
                        "environment": {"CI": "true"},
                    }
                )
                + "\nOriginal command (immutable): "
                + shlex.join(baseline_command)
                + "\nManifest declarations:\n"
                + manifests
                + "\nActual checker feedback:\n"
                + str(selection.get("failure_kind"))
                + "\n"
                + str(selection.get("raw_output") or selection.get("failure_summary") or "")[
                    -12000:
                ]
                + "\nPrevious proposal feedback: "
                + proposal_feedback
            )
            agent = replace(
                config.agent,
                tools=(),
                tool_read_paths=None,
                timeout_seconds=max(1, int(remaining)),
                max_turns=min(config.agent.max_turns, 12),
            )
            response_started = time.monotonic()
            try:
                proposed = _run_json_agent_session(
                    config=agent,
                    state=state,
                    repo_path=static.repo_path,
                    prompt=prompt,
                    log_name=f"environment_agent_{attempt}.jsonl",
                    role="environment repair",
                )
            finally:
                agent_seconds -= time.monotonic() - response_started
            try:
                recipe = validate_recipe(proposed, env.language)
            except ValueError as error:
                proposal_feedback = str(error)
                state.write_json(
                    f"forward/environment_recipe_rejected_{attempt}.json",
                    {"reason": str(error), "recipe": proposed},
                )
                continue
            origin = "agent"
        # All commands are validated before reaching a Dockerfile; the model
        # cannot change the immutable original test command or its targets.
        effective_provision = baseline_provision
        extra = []
        for command in recipe["provision"]:
            argv = shlex.split(command)
            if env.language == "python" and argv[1:4] == ["-m", "pip", "install"]:
                effective_provision = append_environment_repair(
                    effective_provision,
                    {
                        "python": argv[4:],
                        "system": [],
                        "build_constraints": [],
                        "runtime_constraints": [],
                        "phase": "test" if env.built else "provision",
                    },
                )
            else:
                extra.append(command)
        # Missing build prerequisites run first; missing test dependencies run
        # after the declared installation so package-manager clean installs
        # cannot discard the inferred extras. Python retains frozen constraints.
        provision = ([] if env.built else extra) + [shlex.join(effective_provision)]
        if env.built:
            provision += extra
        provision += recipe["post_patch_build"]
        test_command = baseline_command
        if recipe["post_patch_build"]:
            test_command = [
                "bash",
                "-c",
                "set -e\n"
                + "\n".join(recipe["post_patch_build"])
                + "\nexec "
                + shlex.join(baseline_command),
            ]
        metadata = {
            "schema_version": SCHEMA,
            "agent_recipe": recipe,
            "cache_key": key,
            "origin": origin,
            "system_packages": sorted(
                set(recipe["system_packages"])
                | set(env.environment_recipe.get("system_packages", []))
            ),
            "environment": recipe["environment"],
            "original_test_command": baseline_command,
        }
        candidate = build_repo_env(
            config,
            state,
            static.ref,
            static.repo_path,
            static.profile,
            test_command,
            provision=["bash", "-c", "set -e\n" + "\n".join(provision)],
            runtime_manifest=env.runtime_manifest,
            build_context_inputs=build_context_inputs,
            environment_recipe=metadata,
            deadline=deadline,
        )
        measured = repo_selection_gate(
            config, state, static.repo_path, candidate, adapter=adapter, deadline=deadline
        )
        if (
            measured.get("passed")
            and baseline_count >= config.env.min_measured_tests
            and int(measured.get("measured_test_count") or 0) < baseline_count
        ):
            measured.update(
                passed=False,
                failure_kind="environment-repair-reduced-tests",
                failure_summary="Environment recipe reduced the observed test count",
            )
            state.write_json(
                "forward/selection.json",
                {
                    key: value
                    for key, value in measured.items()
                    if key not in {"raw_output", "coverage_traces"}
                },
            )
        state.write_json(
            f"forward/environment_recipe_attempt_{attempt}.json",
            {
                "origin": origin,
                "recipe": recipe,
                "selection": {
                    key: value
                    for key, value in measured.items()
                    if key not in {"raw_output", "coverage_traces"}
                },
            },
        )
        env, selection = candidate, measured
        if selection.get("passed") or not environment_failure(selection):
            break
    return env, selection
