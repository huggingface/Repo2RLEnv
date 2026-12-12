# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward mode."""

from __future__ import annotations

import json
import re
import shlex
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import runtime_fingerprint
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import (
    clone_at_ref,
    profile_project,
    run_static_check,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    BuildabilityResult,
    CreateConfig,
    PromotionResult,
    QualityDecision,
    RepoEnv,
    StaticResult,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import (
    EnvArtifacts,
    ReferenceArtifacts,
    SpecArtifacts,
    TaskMode,
    TestArtifacts,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    ARTIFACT_CONTRACT_VERSION,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.docs import (
    generate_document,
    repair_document,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env import (
    annotate_selection_pool,
    build_repo_env,
    check_target_dependencies,
    prepare_inference_and_eval_images,
    repo_selection_gate,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.output import (
    write_harbor_forward_task,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.profiles import profile_repository
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_api import (
    python_import_contract_digest,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    INSTALL_CONTRACT_SCHEMA,
    infer_python_install_contract,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import get_adapter
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_payloads import (
    collect_repo_tests,
    filter_passed_ptp,
)


class ForwardSelectionFailed(RuntimeError):
    def __init__(self, selection: dict):
        self.selection = selection
        super().__init__("forward selection gate failed")


def is_terminal_rejection(reason: str | None) -> bool:
    """Return whether a quality reason cannot be fixed by prose repair.

    Document/test budget overflows are retained as hard-pool metadata and remain
    training-eligible when other gates pass, so they are not terminal rejections.
    """
    del reason
    return False


def _selection_failure_retryable(selection: dict[str, Any]) -> bool:
    failure_kind = str(selection.get("failure_kind") or "").strip().lower()
    if failure_kind != "provision_failed":
        return False
    raw_output = str(selection.get("raw_output") or "").lower()
    return (
        "/toolchains/" in raw_output
        and "failed to create file" in raw_output
        and ("no such file or directory" in raw_output or "os error 2" in raw_output)
    )


def _load_precheck_artifact(
    path: Path | None,
    commit: str,
    *,
    test_command: list[str],
    provision_command: list[str],
    runtime_manifest: dict,
    selection_policy: dict,
) -> dict:
    if path is None:
        return {}
    artifact_path = path.expanduser()
    if not artifact_path.is_file():
        return {}
    try:
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if artifact.get("schema_version") != 8:
        return {}
    if str(artifact.get("commit") or "").lower() != str(commit).lower():
        return {}
    manifest = artifact.get("runtime_manifest")
    if not isinstance(manifest, dict):
        return {}
    if manifest.get("fingerprint") != runtime_fingerprint(manifest):
        return {}
    if manifest.get("fingerprint") != runtime_manifest.get("fingerprint"):
        return {}
    artifact_policy = artifact.get("selection_policy")
    if artifact_policy != selection_policy:
        # Schema v6 predates the measured-test upper bound.  It remains safe to
        # reuse only when the recorded count is already within today's bound;
        # otherwise force a fresh measurement rather than silently exceeding the cap.
        legacy = isinstance(artifact_policy, dict) and artifact_policy.get("version") == 6
        recorded = int((artifact.get("selection") or {}).get("measured_test_count") or 0)
        legacy_matches = legacy and all(
            artifact_policy.get(key) == value
            for key, value in selection_policy.items()
            if key not in {"version", "max_measured_tests"}
        )
        # ``0`` is the operator's "no cap", so it may not read as a bound of
        # zero that every recorded count exceeds.
        cap = int(selection_policy.get("max_measured_tests") or 0)
        if not legacy_matches or (cap > 0 and recorded > cap):
            return {}
    selection = artifact.get("selection")
    if not isinstance(selection, dict) or not selection.get("passed"):
        return {}
    if artifact.get("test_command") != test_command:
        return {}
    artifact_provision = artifact.get("provision_command")
    if not isinstance(artifact_provision, list) or not all(
        isinstance(item, str) for item in artifact_provision
    ):
        return {}
    if artifact_provision != provision_command:
        return {}
    raw_path = Path(str(artifact.get("raw_output_path") or ""))
    traces_path = Path(str(artifact.get("coverage_traces_path") or ""))
    if not raw_path.is_file() or not traces_path.is_file():
        return {}
    try:
        traces = json.loads(traces_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(traces, dict):
        return {}
    return artifact


def _selection_from_precheck(artifact: dict) -> dict:
    selection = dict(artifact.get("selection") or {})
    raw_path = Path(str(artifact.get("raw_output_path") or ""))
    traces_path = Path(str(artifact.get("coverage_traces_path") or ""))
    selection["raw_output"] = (
        raw_path.read_text(encoding="utf-8", errors="replace") if raw_path.is_file() else ""
    )
    traces = {}
    if traces_path.is_file():
        loaded = json.loads(traces_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            traces = {
                str(name): set(lines) for name, lines in loaded.items() if isinstance(lines, list)
            }
    selection["coverage_traces"] = traces or None
    selection["mode"] = "prechecked"
    selection["note"] = "reused measured build-check artifact"
    return selection


def reconcile_test_denominator(manifest: dict, *, measured_count: int) -> None:
    """Align the published denominator with what the image actually ran.

    This reconciles lengths, NOT membership: ``unit_test`` stays the complete
    static enumeration (``enumerated_test_count`` counts it) because downstream
    doc generation reads it as "which tests exist", and the in-image limiter
    keeps a round-robin subset spread across files that no host-side prefix can
    reproduce. Only ``passed_ptp`` is clamped, so the pass list can never exceed
    the denominator it is scored against.
    """
    manifest["enumerated_test_count"] = len(manifest.get("unit_test") or [])
    manifest["test_count"] = measured_count
    manifest["test_count_source"] = "measured-suite"
    if measured_count <= 0:
        return  # a missing measurement is not evidence of zero tests
    passed = manifest.get("passed_ptp") or []
    if len(passed) > measured_count:
        manifest["passed_ptp"] = passed[:measured_count]


def _selection_policy(config) -> dict[str, Any]:
    return {
        "version": 7,
        "unit_test_pass_rate_min": config.env.unit_test_pass_rate_min,
        "coverage_min": config.env.coverage_min,
        "min_measured_tests": config.env.min_measured_tests,
        "max_measured_tests": config.env.max_measured_tests,
        "offline_measured_tests": config.env.block_network,
    }


def _write_precheck_artifact(
    *,
    config,
    state,
    static: StaticResult,
    repo_env: RepoEnv,
    selection: dict[str, Any],
    test_command: list[str],
) -> Path:
    raw_path = state.log(
        "forward_precheck.log",
        str(selection.get("raw_output") or ""),
    )
    traces_path = state.write_json(
        "forward_coverage_traces.json",
        selection.get("coverage_traces") or {},
    )
    selection_record = {
        key: value
        for key, value in selection.items()
        if key not in {"raw_output", "coverage_traces"}
    }
    return state.write_json(
        "forward_precheck.json",
        {
            "schema_version": 8,
            "candidate_key": static.candidate.get("candidate_key"),
            "repo": static.ref.url,
            "commit": static.ref.commit,
            "runtime_manifest": static.runtime_manifest,
            "selection_policy": _selection_policy(config),
            "selection": selection_record,
            "raw_output_path": str(raw_path),
            "coverage_traces_path": str(traces_path),
            "test_command": test_command,
            "provision_command": list(repo_env.provision_command),
            "environment_recipe": repo_env.environment_recipe,
        },
    )


def _repo_env_from_record(record: dict[str, Any]) -> RepoEnv:
    return RepoEnv(
        image_tag=str(record.get("image_tag") or ""),
        workdir=str(record.get("workdir") or ""),
        test_command=[str(item) for item in record.get("test_command", [])],
        repo=str(record.get("repo") or ""),
        commit=str(record.get("commit") or ""),
        language=str(record.get("language") or "unknown"),
        user=str(record.get("user") or "root"),
        runtime_dependencies=[str(item) for item in record.get("runtime_dependencies", [])],
        pypi_name=(str(record["pypi_name"]) if record.get("pypi_name") is not None else None),
        provision_command=[str(item) for item in record.get("provision_command", [])],
        runtime_manifest=(
            dict(record.get("runtime_manifest"))
            if isinstance(record.get("runtime_manifest"), dict)
            else {}
        ),
        built=bool(record.get("built")),
        environment_recipe=dict(record.get("environment_recipe") or {}),
    )


class ForwardMode(TaskMode):
    name = "forward"

    def static_check(
        self,
        *,
        candidate: dict[str, Any] | None = None,
    ) -> StaticResult:
        return run_static_check(
            self.config,
            self.state,
            self.ref,
            candidate=candidate,
            clone=clone_at_ref,
            profile=profile_project,
        )

    def check_buildability(self, static: StaticResult) -> BuildabilityResult:
        adapter = get_adapter(
            static.profile,
            static.repo_path,
            max_measured_tests=self.config.env.max_measured_tests,
        )
        test_files = adapter.find_test_files(static.repo_path)
        runnable_test_files = adapter.runnable_test_files(
            static.repo_path,
            test_files,
        )
        test_command = adapter.test_command_for_files(
            static.repo_path,
            runnable_test_files,
        )
        if not test_command or not runnable_test_files:
            return BuildabilityResult(
                static=static,
                mode="forward",
                status="failed",
                reason=f"no declared runnable tests for {static.profile.language}",
                failure_kind="no-runnable-tests",
            )
        install_contract = None
        if static.profile.language == "python":
            from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
                lock_constraints,
            )

            _declared_constraints, lock_issues = lock_constraints(static.repo_path)
            if lock_issues:
                return BuildabilityResult(
                    static=static,
                    mode="forward",
                    status="failed",
                    reason="; ".join(lock_issues),
                    failure_kind="prerequisite-declaration-unresolved",
                    artifacts={"unresolved_declarations": lock_issues},
                )
            install_contract = infer_python_install_contract(
                static.repo_path,
                test_files,
            )
            if not install_contract.valid:
                return BuildabilityResult(
                    static=static,
                    mode="forward",
                    status="failed",
                    artifacts={
                        "python_install_contract": install_contract.to_dict(),
                    },
                    reason="; ".join(install_contract.errors),
                    failure_kind="python-install-contract-unresolved",
                )
        provision_command = adapter.provision_command(static.repo_path)
        policy = _selection_policy(self.config)
        precheck = _load_precheck_artifact(
            self.config.precheck_artifact,
            static.ref.commit,
            test_command=test_command,
            provision_command=provision_command,
            runtime_manifest=static.runtime_manifest,
            selection_policy=policy,
        )
        if precheck:
            provision_command = list(precheck["provision_command"])
        # All provisioning, measured tests and both repair rounds share one
        # configured attempt budget. A new image must not reset that budget.
        deadline = time.monotonic() + max(1, self.config.runtime.timeout_seconds)
        repo_env = build_repo_env(
            self.config,
            self.state,
            static.ref,
            static.repo_path,
            static.profile,
            test_command,
            provision=provision_command,
            runtime_manifest=static.runtime_manifest,
            build_context_inputs=(
                install_contract.build_context_inputs if install_contract is not None else ()
            ),
            deadline=deadline,
        )
        selection = (
            _selection_from_precheck(precheck)
            if precheck
            else repo_selection_gate(
                self.config,
                self.state,
                static.repo_path,
                repo_env,
                adapter=adapter,
                deadline=deadline,
            )
        )
        environment_repairs = []
        if not precheck:
            from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env import (
                MAX_ENVIRONMENT_REPAIR_ROUNDS,
                append_environment_repair,
                plan_environment_repair,
            )

            applied = set()
            # Import loaders reveal one missing prerequisite at a time. Continue
            # only while the planner supplies new evidence-backed prerequisites,
            # within both the original deadline and a finite package/round budget.
            for _ in range(MAX_ENVIRONMENT_REPAIR_ROUNDS):
                if time.monotonic() >= deadline:
                    break
                repair = (
                    plan_environment_repair(static.repo_path, selection, applied)
                    if static.profile.language.lower() == "python"
                    else plan_environment_repair(
                        static.repo_path, selection, applied, language=static.profile.language
                    )
                )
                if not repair:
                    break
                if repair.get("node_constraint"):
                    from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
                        RuntimeResolutionError,
                        _select_node_version,
                        resolve_runtime,
                    )

                    constraint = repair["node_constraint"]
                    try:
                        version = _select_node_version(
                            constraint, self.config.runtime.node_versions
                        )
                        runtime = resolve_runtime(
                            static.repo_path,
                            static.profile,
                            replace(self.config.runtime, node_versions=(version,)),
                        )
                        if runtime["version"] != version:
                            raise RuntimeResolutionError(
                                "unsupported-runtime",
                                "Node engine repair conflicts with the repository's version pin",
                            )
                    except RuntimeResolutionError as error:
                        selection.update(
                            passed=False,
                            failure_kind="prerequisite-declaration-unresolved",
                            failure_summary=str(error),
                        )
                        break
                    runtime["source"] += ";dependency-engine-diagnostic"
                    runtime["fingerprint"] = runtime_fingerprint(runtime)
                    static = replace(static, runtime_manifest=runtime)
                    applied.add("node:" + constraint)
                if repair.get("java_version"):
                    version = repair["java_version"]
                    if version not in self.config.runtime.java_versions or ".java-version" in str(
                        static.runtime_manifest.get("source")
                    ):
                        selection.update(
                            passed=False,
                            failure_kind="prerequisite-declaration-unresolved",
                            failure_summary="Compiler requires Java "
                            + version
                            + " but the declared runtime matrix/pin does not permit that repair",
                        )
                        break
                    runtime = {
                        **static.runtime_manifest,
                        "version": version,
                        "constraint": version,
                        "source": str(static.runtime_manifest.get("source"))
                        + ";compiler-diagnostic",
                        "fingerprint": "",
                    }
                    runtime["fingerprint"] = runtime_fingerprint(runtime)
                    static = replace(static, runtime_manifest=runtime)
                    applied.add("java:" + version)
                environment_repairs.append(repair)
                applied.update(
                    repair["python"]
                    + repair["system"]
                    + repair.get("build_constraints", [])
                    + repair.get("runtime_constraints", [])
                    + repair.get("before", [])
                    + repair.get("after", [])
                )
                self.state.log(
                    "environment_repairs.json",
                    json.dumps(environment_repairs, indent=2),
                )
                self.state.log(
                    f"environment_before_repair_{len(environment_repairs)}.log",
                    str(selection.get("raw_output") or ""),
                )
                provision_command = append_environment_repair(
                    list(repo_env.provision_command), repair
                )
                if repair.get("post_patch_build"):
                    test_command = [
                        "bash",
                        "-c",
                        "set -e\n"
                        + "\n".join(repair["post_patch_build"])
                        + "\nexec "
                        + shlex.join(test_command),
                    ]
                repo_env = build_repo_env(
                    self.config,
                    self.state,
                    static.ref,
                    static.repo_path,
                    static.profile,
                    test_command,
                    provision=provision_command,
                    runtime_manifest=static.runtime_manifest,
                    build_context_inputs=install_contract.build_context_inputs
                    if install_contract
                    else (),
                    deadline=deadline,
                    environment_recipe={
                        "schema_version": "programgen.env-recipe.v1",
                        "origin": "deterministic-rules",
                        "system_packages": sorted(
                            {package for item in environment_repairs for package in item["system"]}
                        ),
                        "repairs": environment_repairs,
                    },
                )
                selection = repo_selection_gate(
                    self.config,
                    self.state,
                    static.repo_path,
                    repo_env,
                    adapter=adapter,
                    deadline=deadline,
                )
            if not selection.get("passed"):
                from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env_agent import (
                    repair_with_agent,
                )

                repo_env, selection = repair_with_agent(
                    self.config,
                    self.state,
                    static,
                    repo_env,
                    selection,
                    adapter,
                    deadline,
                    build_context_inputs=install_contract.build_context_inputs
                    if install_contract
                    else (),
                )
                test_command = list(repo_env.test_command)
        if selection.get("passed"):
            dependency_check = check_target_dependencies(
                self.config,
                self.state,
                static.repo_path,
                repo_env,
                deadline=deadline,
            )
            if dependency_check is not None:
                selection["target_dependencies"] = dependency_check
                if not dependency_check["passed"]:
                    selection.update(
                        passed=False,
                        failure_kind="target-dependency-copy",
                        failure_summary="Installed dependencies contain the target implementation; source isolation would fail",
                    )
        # Also covers the reuse branch: a stale artifact whose test_command and
        # policy still match is replayed verbatim, pool key and all -- including
        # when it has none. Only a blank reason is filled: this call site can
        # see the test budget and nothing else, so recomputing over a recorded
        # reason would silently drop what another producer of the key wrote.
        if not selection.get("pool_reason"):
            annotate_selection_pool(
                selection,
                max_measured_tests=self.config.env.max_measured_tests,
                adapter=adapter,
            )
        artifact_path = (
            self.config.precheck_artifact
            if precheck and self.config.precheck_artifact is not None
            else _write_precheck_artifact(
                config=self.config,
                state=self.state,
                static=static,
                repo_env=repo_env,
                selection=selection,
                test_command=test_command,
            )
        )
        selection_record = {
            key: value
            for key, value in selection.items()
            if key not in {"raw_output", "coverage_traces"}
        }
        artifacts = {
            "environment_repairs": environment_repairs,
            "python_install_contract": (
                install_contract.to_dict() if install_contract is not None else {}
            ),
            "_adapter": adapter,
            "_repo_env": repo_env,
            "_selection": selection,
            "artifact": str(artifact_path),
            "state_dir": str(self.state.root),
            "runtime_fingerprint": static.runtime_manifest.get("fingerprint"),
            "selection": selection_record,
            "repo_env": asdict(repo_env),
            "test_command": list(test_command),
            "provision_command": list(repo_env.provision_command),
        }
        if static.profile.language.lower() == "python":
            from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.prerequisite_recipe import (
                recipe_provenance,
            )

            recipe = recipe_provenance(
                static.repo_path,
                provision=list(repo_env.provision_command),
                runtime=static.runtime_manifest,
            )
            artifacts["prerequisite_recipe"] = recipe
            self.state.write_json("forward/prerequisite_recipe.json", recipe)
        if not selection.get("passed"):
            return BuildabilityResult(
                static=static,
                mode="forward",
                status="failed",
                artifacts=artifacts,
                reason=str(selection.get("failure_summary") or "forward selection gate failed"),
                failure_kind=str(selection.get("failure_kind") or "selection-gate-failed"),
                retryable=_selection_failure_retryable(selection),
            )
        return BuildabilityResult(
            static=static,
            mode="forward",
            status="passed",
            artifacts=artifacts,
        )

    def reference_from_buildability(
        self,
        buildability: BuildabilityResult,
    ) -> ReferenceArtifacts:
        existing = buildability.artifacts.get("_reference")
        if isinstance(existing, ReferenceArtifacts):
            return existing
        static = buildability.static
        adapter = buildability.artifacts.get("_adapter")
        if adapter is None:
            adapter = get_adapter(
                static.profile,
                static.repo_path,
                max_measured_tests=self.config.env.max_measured_tests,
            )
        repo_env = buildability.artifacts.get("_repo_env")
        if not isinstance(repo_env, RepoEnv):
            repo_env_record = buildability.artifacts.get("repo_env")
            if not isinstance(repo_env_record, dict):
                raise ValueError("forward buildability is missing RepoEnv")
            repo_env = _repo_env_from_record(repo_env_record)
        selection = buildability.artifacts.get("_selection")
        if not isinstance(selection, dict):
            artifact_path = Path(str(buildability.artifacts.get("artifact") or ""))
            test_command = buildability.artifacts.get("test_command")
            if not isinstance(test_command, list):
                test_files = adapter.find_test_files(static.repo_path)
                test_command = adapter.test_command_for_files(
                    static.repo_path,
                    test_files,
                )
            artifact = _load_precheck_artifact(
                artifact_path,
                static.ref.commit,
                test_command=[str(value) for value in test_command],
                # This path restores an already accepted build and its exact
                # persisted environment; it is not admitting a new build using
                # today's inferred recipe. Validate the sidecar against that
                # environment, so an inference improvement does not invalidate
                # every previously measured build during a worker restart.
                provision_command=list(repo_env.provision_command),
                runtime_manifest=static.runtime_manifest,
                selection_policy=_selection_policy(self.config),
            )
            if not artifact:
                raise ValueError("forward buildability precheck could not be restored")
            selection = _selection_from_precheck(artifact)
        repo_profile = profile_repository(
            self.config,
            self.state,
            static.repo_path,
            static.profile,
            adapter,
            coverage_traces=selection.get("coverage_traces"),
        )
        reference = ReferenceArtifacts(
            repo_path=static.repo_path,
            profile=static.profile,
            repo_env=repo_env,
            extra={
                "selection": selection,
                "repo_profile": repo_profile,
                "adapter": adapter,
            },
        )
        buildability.artifacts["_reference"] = reference
        return reference

    def acquire_reference(self) -> ReferenceArtifacts:
        static = self.static_check()
        result = self.check_buildability(static)
        if not result.accepted:
            selection = result.artifacts.get("_selection")
            if isinstance(selection, dict):
                raise ForwardSelectionFailed(selection)
            raise RuntimeError(result.reason or "forward buildability failed")
        return self.reference_from_buildability(result)

    def acquire_tests(self, reference: ReferenceArtifacts) -> TestArtifacts:
        tests = collect_repo_tests(
            self.config,
            self.state,
            reference.repo_path,
            reference.profile,
            reference.extra["adapter"],
        )
        if reference.repo_env.environment_recipe:
            tests.test_manifest["test_command"] = list(reference.repo_env.test_command)
            tests.test_manifest["environment_recipe"] = reference.repo_env.environment_recipe
            tests.test_manifest["test_payload_contract"]["test_command"] = list(
                reference.repo_env.test_command
            )
        # Narrow passed_ptp to the tests the ORIGINAL impl actually passed in the
        # real image. raw_output comes from the measured gate.
        raw = reference.extra["selection"].get("raw_output", "")
        if raw:
            passed = reference.extra["adapter"].parse_passed_tests(raw)
            failed = reference.extra["adapter"].parse_failed_tests(raw)
            filter_passed_ptp(tests.test_manifest, passed, failed)
        reconcile_test_denominator(
            tests.test_manifest,
            measured_count=int(reference.extra["selection"].get("measured_test_count") or 0),
        )
        if reference.profile.language == "python":
            profiled_contract = list(reference.extra["repo_profile"].test_import_contract)
            payload_contract = list(tests.test_manifest.get("test_import_contract") or [])
            profile_digest = (
                python_import_contract_digest(profiled_contract) if profiled_contract else None
            )
            payload_digest = (
                python_import_contract_digest(payload_contract) if payload_contract else None
            )
            tests.test_manifest["profile_test_import_contract_digest"] = profile_digest
            tests.test_manifest["test_import_contract_matches_profile"] = (
                profile_digest == payload_digest
            )
        return tests

    def build_spec(self, reference: ReferenceArtifacts, tests: TestArtifacts) -> SpecArtifacts:
        return generate_document(
            self.config,
            self.state,
            self.ref,
            reference.repo_path,
            reference.profile,
            reference.extra["repo_profile"],
            tests=tests,
            repo_env=reference.repo_env,
        )

    def repair_spec(
        self,
        reference: ReferenceArtifacts,
        tests: TestArtifacts,
        previous: SpecArtifacts,
        repair_report: dict[str, Any],
    ) -> SpecArtifacts:
        return repair_document(
            self.config,
            self.state,
            self.ref,
            reference.repo_path,
            reference.profile,
            reference.extra["repo_profile"],
            previous,
            repair_report,
            tests=tests,
            repo_env=reference.repo_env,
        )

    def reuse_environment_after_spec_repair(
        self,
        repair_report: dict[str, Any],
    ) -> bool:
        # evaluate_quality marks only documentation defects as repairable;
        # buildability or image failures are terminal and never reach this hook.
        del repair_report
        return True

    def prepare_environment(self, reference, tests, spec) -> EnvArtifacts:
        return prepare_inference_and_eval_images(
            self.config,
            self.state,
            self.ref,
            reference.repo_env,
            tests,
            reference.profile,
            adapter=reference.extra["adapter"],
            repo_path=reference.repo_path,
        )

    def quality_gate(self, reference, tests, spec, env) -> dict:
        final_image = None
        manifest = getattr(env, "manifest", None)
        if isinstance(manifest, dict):
            final_image = manifest.get("final_image")
        return forward_quality_gate(
            self.config,
            self.state,
            reference,
            tests,
            spec,
            reference.extra["selection"],
            reference.extra["repo_profile"],
            final_image=final_image,
        )

    def evaluate_quality(
        self,
        promotion: PromotionResult,
        *,
        attempt: int = 0,
    ) -> QualityDecision:
        report = self.quality_gate(
            promotion.reference,
            promotion.tests,
            promotion.spec,
            promotion.environment,
        )
        if bool(report.get("recommended_for_training")):
            return QualityDecision(
                status="accepted",
                report=report,
                attempt=attempt,
            )
        selection = report.get("selection") if isinstance(report.get("selection"), dict) else {}
        document = report.get("document") if isinstance(report.get("document"), dict) else {}
        leak = report.get("leak_scan") if isinstance(report.get("leak_scan"), dict) else {}
        feedback: list[str] = []
        if not bool(report.get("doc_source_ok", True)):
            feedback.append(
                "document must be regenerated by the configured agent; deterministic prose is not allowed"
            )
        if not bool(report.get("doc_covers_direct")):
            feedback.append("document must cover every direct component")
        if report.get("missing_instruction_imports"):
            feedback.append("document must include every exact hidden-test import contract")
        if bool(leak.get("leaked")):
            feedback.append("document must remove source-code leakage")
        if not bool(document.get("meets_min_words", document.get("length_ok", True))):
            feedback.append("document must meet the minimum length")
        if document.get("missing_sections"):
            feedback.append("document must include all required sections")
        if bool(document.get("critic_leak")):
            feedback.append("document must remove critic-note leakage")
        buildability_evidence_failed = (
            not bool(selection.get("passed", True))
            or int(report.get("test_count") or 0) <= 0
            or not bool(report.get("test_patch_present"))
            or not bool(report.get("python_install_contract_passed", True))
            or not bool(report.get("test_import_contract_matches_profile", True))
            or bool(report.get("unresolved_local_imports"))
            or bool(report.get("missing_profile_imports"))
        )
        return QualityDecision(
            status=("repairable" if feedback and not buildability_evidence_failed else "terminal"),
            report=report,
            feedback=tuple(feedback),
            attempt=attempt,
        )

    def write_output(self, reference, tests, spec, env, quality):
        return write_harbor_forward_task(
            self.config, self.state, self.ref, reference, tests, spec, env, quality
        )


_LEAK_BODY_FRACTION = 0.6


_REQUIRED_SECTIONS = (
    "## Project Overview",
    "## Environment & Project Structure",
    "## Install / Reconstruction Contract",
    "## API Usage Guide",
    "## Detailed Implementation Nodes",
)


_CRITIC_LEAK = re.compile(r"(?im)^#{1,4}\s*(critic|repair)\s*notes?\b")


def contract_body_complete(document: str) -> tuple[bool, list[str]]:
    """Validate the *body* of the reconstruction contract, not its heading.

    A heading-only document used to satisfy the section substring check.  Keep
    this validator deliberately structural and language-agnostic: Python
    contracts expose provision commands, while native contracts expose a
    build/runtime profile.  Both must name how tests are started (or explicitly
    state that the historical command is unavailable).
    """
    marker = "## Install / Reconstruction Contract"
    if marker not in document:
        return False, ["install-contract"]
    body = document.split(marker, 1)[1]
    next_heading = re.search(r"\n##\s+", body)
    if next_heading:
        body = body[: next_heading.start()]
    body = body.strip()
    missing: list[str] = []
    if not body:
        return False, ["install-command", "test-startup"]
    has_install = bool(
        re.search(
            r"(?im)^\s*-\s*\*\*(?:Install command|Provision commands|Install strategy|Build/runtime profile)",
            body,
        )
        or re.search(
            r"(?im)\b(?:pip install|apt(?:-get)? install|cargo build|cmake|make|meson)\b",
            body,
        )
    )
    if not has_install:
        missing.append("install-command")
    has_startup = bool(
        re.search(r"(?im)^\s*-\s*\*\*Test startup\*\*\s*:\s*\S", body)
        or re.search(r"(?im)^\s*-\s*\*\*Test command\*\*\s*:\s*\S", body)
    )
    if not has_startup:
        missing.append("test-startup")
    return not missing, missing


def forward_quality_gate(
    config: CreateConfig,
    state: StageState,
    reference: ReferenceArtifacts,
    tests: TestArtifacts,
    spec: SpecArtifacts,
    selection: dict,
    repo_profile,
    final_image: dict | None = None,
) -> dict:
    document = spec.document or ""
    coverage = (spec.docs_manifest or {}).get("coverage") or {}
    direct_total = int(coverage.get("direct_total", 0))
    public_import_total = int(coverage.get("public_import_total", 0))
    # A document with no documented direct components is vacuously "covered" but
    # carries no signal -> not trainable. Require real coverage.
    doc_covers_direct = bool(coverage.get("covered")) and direct_total > 0

    leak = _scan_leak(document, reference.repo_path, repo_profile)
    enumerated_test_count = int(
        tests.test_manifest.get(
            "enumerated_test_count",
            tests.test_manifest.get("test_count", 0),
        )
    )
    test_file_count = len(tests.test_manifest.get("test_files", []) or [])
    measured_test_count = int(selection.get("measured_test_count") or 0)
    min_measured_tests = int(selection.get("min_measured_tests") or config.env.min_measured_tests)
    test_count = measured_test_count
    test_patch_present = bool(str(tests.test_manifest.get("test_patch") or "").strip())
    tests_publishable = test_count >= min_measured_tests and test_patch_present
    raw_max_measured = getattr(config.env, "max_measured_tests", None)
    # ``or`` would read an explicit 0 -- the operator's "no cap" -- as the
    # default 500, and the floor may only lift a cap that is actually on.
    max_measured_tests = 500 if raw_max_measured is None else int(raw_max_measured)
    if max_measured_tests > 0:
        max_measured_tests = max(max_measured_tests, min_measured_tests)
    # The upper bound is a pool boundary, not an admissibility rule: the
    # selection gate tagged an over-budget suite at measurement time, and hard
    # tasks are still published with the tag. This is a pure fallback for a
    # selection that never reached that gate, and it delegates to the same
    # decision function so the two read points cannot drift apart. The verdict
    # is written back, because the selection ships alongside this report. The
    # guard keys on ``pool_reason`` -- the same field the reuse path fills --
    # so a reason recorded by another producer is never annotated away here.
    if not selection.get("pool_reason"):
        annotate_selection_pool(selection, max_measured_tests=max_measured_tests)
    # Keep test-measurement and document-budget pools as separate evidence.  A
    # document can be over its deterministic contract budget even when the
    # measured test suite is ordinary (and vice versa), so collapsing the two
    # at the producer boundary loses the reason needed by downstream filters.
    test_pool = str(selection.get("pool") or "standard")
    test_pool_reason = selection.get("pool_reason")
    docs_manifest = spec.docs_manifest if isinstance(spec.docs_manifest, dict) else {}
    document_pool = str(docs_manifest.get("pool") or "standard")
    document_pool_reason = docs_manifest.get("pool_reason")
    # The document-contract reason is the stronger downstream classification:
    # it must survive any later selection retagging.  Test hard-pool evidence is
    # still exported independently for analysis and filtering.
    if document_pool == "hard" or document_pool_reason:
        pool = "hard"
        pool_reason = document_pool_reason or "document-contract-exceeds-budget"
    elif test_pool == "hard" or test_pool_reason:
        # A legacy/replayed selection may carry the reason without the pool
        # field (or vice versa).  Treat either half of a hard test-pool pair as
        # authoritative rather than emitting ``pool=standard`` with a hard
        # reason attached.
        pool = "hard"
        pool_reason = test_pool_reason or "measured-test-count-over-limit"
    else:
        pool = test_pool
        pool_reason = test_pool_reason
    selection_ok = bool(selection.get("passed"))

    # Structure / quality of the instruction document itself.
    missing_sections = [s for s in _REQUIRED_SECTIONS if s not in document]
    contract_ok, missing_contract_fields = contract_body_complete(document)
    sections_ok = not missing_sections and contract_ok
    word_count = len(document.split())
    min_words = int(getattr(config.forward_docs, "min_document_words", 0) or 0)
    raw_max_words = getattr(config.forward_docs, "max_document_words", None)
    max_words = 12000 if raw_max_words is None else max(0, int(raw_max_words))
    meets_min_words = word_count >= min_words
    within_max_words = max_words <= 0 or word_count <= max_words
    # length_ok remains the combined budget signal for metadata/filters; the
    # upper bound alone must not block training recommendation (hard pool).
    length_ok = meets_min_words and within_max_words
    critic_leak = bool(_CRITIC_LEAK.search(document))
    doc_source = str((spec.docs_manifest or {}).get("source") or "")
    agent_docs_required = bool(
        getattr(config.forward_docs, "use_agent", True) and config.agent.run_agent
    )
    doc_source_ok = not agent_docs_required or doc_source.startswith("claude-code-sdk")
    missing_symbols = list(coverage.get("missing_symbols", []))
    missing_public_imports = list(coverage.get("missing_public_imports", []))
    unresolved_local_imports = list(coverage.get("unresolved_local_imports", []))
    missing_profile_imports = list(coverage.get("missing_profile_imports", []))
    missing_instruction_imports = list(coverage.get("missing_instruction_imports", []))
    missing_signatures = list(coverage.get("missing_signatures", []))
    test_import_contract_passed = bool(coverage.get("test_import_contract_passed", True))

    is_python = reference.profile.language == "python"
    raw_install_contract = tests.test_manifest.get("python_install_contract")
    install_contract = raw_install_contract if isinstance(raw_install_contract, dict) else {}
    install_contract_ok = not is_python or (
        install_contract.get("schema_version") == INSTALL_CONTRACT_SCHEMA
        and install_contract.get("strategy") in {"editable-install", "source-roots"}
        and not install_contract.get("errors")
        and install_contract.get("runtime_strategy") in {"editable-install", "source-roots"}
    )
    payload_contract = list(tests.test_manifest.get("test_import_contract") or [])
    profile_contract = list(getattr(repo_profile, "test_import_contract", []) or [])
    payload_digest = python_import_contract_digest(payload_contract) if payload_contract else None
    profile_digest = python_import_contract_digest(profile_contract) if profile_contract else None
    test_import_contract_matches_profile = not is_python or (
        payload_digest is not None
        and payload_digest == profile_digest
        and tests.test_manifest.get(
            "test_import_contract_matches_profile",
            True,
        )
    )

    test_payload_contract = tests.test_manifest.get("test_payload_contract")
    test_payload_contract = test_payload_contract if isinstance(test_payload_contract, dict) else {}
    nonportable_paths = list(test_payload_contract.get("nonportable_absolute_paths") or [])
    unresolved_commands = list(test_payload_contract.get("unresolved_external_commands") or [])
    test_payload_contract_ok = (
        test_payload_contract.get("schema_version") == "programgen.test-payload-contract.v1"
        and bool(test_payload_contract.get("test_command"))
        and not nonportable_paths
        and not unresolved_commands
    )

    # Preserve the committed final-image verification gate. Export/replay does
    # not fabricate this evidence: None means the gate was explicitly not run,
    # while any recorded failed verification remains terminal for publication.
    final_image_ok = final_image is None or bool(final_image.get("passed"))

    recommended = (
        doc_source_ok
        and doc_covers_direct
        and not leak["leaked"]
        and selection_ok
        and tests_publishable
        and install_contract_ok
        and test_import_contract_passed
        and test_import_contract_matches_profile
        and sections_ok
        and meets_min_words
        and not critic_leak
        and test_payload_contract_ok
        and final_image_ok
    )

    rejection_reason = None
    if not recommended:
        rejection_checks = (
            (not doc_source_ok, "agent-document-required"),
            (bool(nonportable_paths), "nonportable-test-path"),
            (bool(unresolved_commands), "unresolved-external-test-command"),
            (not test_payload_contract_ok, "test-payload-contract-invalid"),
            (not install_contract_ok, "python-install-contract-invalid"),
            (not test_import_contract_passed, "test-import-contract-invalid"),
            (
                not test_import_contract_matches_profile,
                "test-import-contract-mismatch",
            ),
            (bool(unresolved_local_imports), "unresolved-local-test-import"),
            (bool(missing_profile_imports), "test-import-missing-from-profile"),
            (
                bool(missing_instruction_imports),
                "test-import-missing-from-instruction",
            ),
            (test_count < min_measured_tests, "insufficient-measured-tests"),
            (not test_patch_present, "missing-test-patch"),
            (not selection_ok, "selection-gate-failed"),
            (direct_total <= 0, "no-direct-components"),
            (not doc_covers_direct, "document-coverage-incomplete"),
            (bool(missing_signatures), "document-signature-coverage-incomplete"),
            (bool(leak["leaked"]), "source-leak-detected"),
            (not sections_ok, "instruction-sections-missing"),
            (not meets_min_words, "instruction-too-short"),
            (critic_leak, "critic-notes-leaked"),
        )
        if final_image is not None and not final_image_ok:
            rejection_reason = final_image.get("reason") or "final-image-unverified"
        else:
            rejection_reason = next(
                (reason for failed, reason in rejection_checks if failed),
                "quality-gate-failed",
            )

    report = {
        "quality_schema_version": "programgen.forward-quality.v4",
        "artifact_contract_version": ARTIFACT_CONTRACT_VERSION,
        "recommended_for_training": recommended,
        "mode": "forward",
        "final_image": final_image,
        "doc_covers_direct": doc_covers_direct,
        "direct_total": direct_total,
        "public_import_total": public_import_total,
        "missing_direct": coverage.get("missing_direct", []),
        "missing_symbols": missing_symbols,
        "missing_public_imports": missing_public_imports,
        "missing_signatures": missing_signatures,
        "unresolved_local_imports": unresolved_local_imports,
        "missing_profile_imports": missing_profile_imports,
        "missing_instruction_imports": missing_instruction_imports,
        "external_imports": list(coverage.get("external_imports", [])),
        "test_support_imports": list(coverage.get("test_support_imports", [])),
        "test_import_contract_total": int(coverage.get("test_import_contract_total", 0)),
        "test_import_contract_passed": test_import_contract_passed,
        "test_import_contract_digest": payload_digest,
        "profile_test_import_contract_digest": profile_digest,
        "test_import_contract_matches_profile": (test_import_contract_matches_profile),
        "test_payload_contract": test_payload_contract,
        "test_payload_contract_passed": test_payload_contract_ok,
        "nonportable_absolute_paths": nonportable_paths,
        "unresolved_external_commands": unresolved_commands,
        "python_install_contract": install_contract,
        "python_install_contract_passed": install_contract_ok,
        "leak_scan": leak,
        "test_count": test_count,
        "measured_test_count": measured_test_count,
        "min_measured_tests": min_measured_tests,
        "max_measured_tests": max_measured_tests,
        "pool": pool,
        "pool_reason": pool_reason,
        "document_pool": document_pool,
        "document_pool_reason": document_pool_reason,
        "test_pool": test_pool,
        "test_pool_reason": test_pool_reason,
        "enumerated_test_count": enumerated_test_count,
        "test_file_count": test_file_count,
        "test_patch_present": test_patch_present,
        "tests_publishable": tests_publishable,
        "rejection_reason": rejection_reason,
        "test_count_source": ("measured-suite"),
        # drop internal-only keys (raw pytest output; coverage_traces sets) that are
        # not JSON-serializable / not meant for the shipped quality report.
        "selection": {
            k: v for k, v in selection.items() if k not in ("raw_output", "coverage_traces")
        },
        "doc_source": doc_source,
        "agent_docs_required": agent_docs_required,
        "doc_source_ok": doc_source_ok,
        "document": {
            "word_count": word_count,
            "min_words": min_words,
            "max_words": max_words,
            "meets_min_words": meets_min_words,
            "within_max_words": within_max_words,
            "length_ok": length_ok,
            "sections_present": [s for s in _REQUIRED_SECTIONS if s in document],
            "missing_sections": missing_sections,
            "missing_contract_fields": missing_contract_fields,
            "critic_leak": critic_leak,
        },
    }
    state.write_json("forward/quality_report.json", report)
    return report


def _scan_leak(document: str, repo_path: Path, repo_profile) -> dict:
    """Flag if a component's source appears largely verbatim in the document.

    The document is *meant* to expose API signatures and behavior; it must not
    paste full implementations. We measure the fraction of a component's
    non-trivial source lines that appear verbatim in the document. A high
    fraction means the implementation (not just the interface) was leaked.
    """
    doc_set = {ln.strip() for ln in document.splitlines() if ln.strip()}
    findings: list[dict] = []
    checked = 0
    seen_src: set[str] = set()
    for comp in repo_profile.direct + repo_profile.core_indirect:
        if checked >= 50:
            break
        src = _resolve_source(repo_path, comp, repo_profile.language)
        if src is None or not src.exists() or str(src) in seen_src:
            continue
        seen_src.add(str(src))
        checked += 1
        body = [
            ln.strip()
            for ln in src.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(ln.strip()) > 8 and not _is_signature_line(ln.strip())
        ]
        if len(body) < 2:
            continue
        leaked_lines = sum(1 for ln in body if ln in doc_set)
        fraction = leaked_lines / len(body)
        if fraction >= _LEAK_BODY_FRACTION:
            findings.append(
                {
                    "component": comp.import_path,
                    "reason": "verbatim-source-body",
                    "fraction": round(fraction, 2),
                }
            )
    return {
        "leaked": bool(findings),
        "findings": findings,
        "components_checked": checked,
    }


def _is_signature_line(line: str) -> bool:
    """Interface lines are legitimately allowed in the document: declarations
    (def/class/fn/pub/decorator) AND bare attribute type annotations
    (`name: type` / `name: type = default`). The latter matter for type-stub
    classes (e.g. a LogRecord subclass whose whole body is `color: str`) -- those
    annotations ARE the API contract the document must expose, not leaked logic."""
    if line.startswith(
        (
            "def ",
            "class ",
            "pub ",
            "fn ",
            "pub fn ",
            "async def ",
            "@",
            "import ",
            "from ",
            "use ",
            "#include",
            "package ",  # import/use lines are hints, not logic
        )
    ):
        return True
    return bool(_ANNOTATION_LINE.match(line))


_ANNOTATION_LINE = re.compile(r"^[A-Za-z_]\w*\s*:\s*[^=]+(=.*)?$")


def _resolve_source(repo_path: Path, comp, language: str) -> Path | None:
    """Map a component (whose import_path may end in a symbol) back to its source
    file. Language-agnostic: try the metadata module, then progressively strip the
    trailing symbol segment, against common source suffixes."""
    md = getattr(comp, "metadata", {}) or {}
    candidates: list[str] = []
    if md.get("module"):
        candidates.append(str(md["module"]))
    norm = comp.import_path.replace("::", ".")
    parts = norm.split(".")
    for cut in range(len(parts), 0, -1):
        candidates.append(".".join(parts[:cut]))
    suffixes = (".py", ".rs", ".go", ".js", ".ts", ".java", ".c", ".cc", ".cpp", ".h")
    for cand in candidates:
        rel = cand.replace(".", "/")
        for suffix in suffixes:
            for p in (
                repo_path / f"{rel}{suffix}",
                repo_path / rel / f"__init__{suffix}",
            ):
                if p.exists():
                    return p
    return None
