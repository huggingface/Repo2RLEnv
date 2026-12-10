# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes reverse tests."""

from __future__ import annotations

import json
import shutil
from collections import Counter
from dataclasses import replace
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    RetryableAgentInterruption,
    raise_for_retryable_agent_failure,
    raise_for_retryable_agent_response,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    run_agent_session as run_claude_code_session,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import (
    check_claude_sdk_health,
    generate_tests_prompt,
)
from repo2rlenv.pipelines.recipes.programgen.engine.config import agent_provenance
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
    python_runtime_executable,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    AgentConfig,
    CreateConfig,
    ReferenceBuild,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
    write_image_cli_behavior_branch,
    write_smoke_branch,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.reference import (
    _gold_probe_summary,
    _reference_executable_unusable_reason,
    observe_basic_commands,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    _active_coverage_categories,
    _adopt_agent_tests,
    _agent_declared_count,
    _agent_tests_meet_gate,
    _branch_names,
    _count_tests,
    _ignored_tests_from_tests_json,
    _merge_discarded_tests,
    _publish_agent_test_artifacts,
    _recover_existing_agent_tests,
    _required_agent_tests,
    _snapshot_agent_test_evidence,
    _test_generation_rejection_reason,
    _validate_branches,
    _validation_discarded_tests,
    lint_branch_archives,
)


def run_test_stage(
    *,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    build: ReferenceBuild | None,
) -> tuple[Path, Path, dict]:
    if not config.dry_run:
        _snapshot_agent_test_evidence(state)
    state.start("tests")
    tests_dir = state.root / "tests"
    branches_dir = tests_dir / "branches"
    tests_json = tests_dir / "tests.json"
    manifest_path = tests_dir / "test_manifest.json"
    tests_dir.mkdir(parents=True, exist_ok=True)
    test_agent_config = _test_agent_config(config)
    provenance = agent_provenance(test_agent_config)

    agent_manifest = None
    agent_errors: list[str] = []
    previous_attempt_feedback: str | None = None
    last_validation_rejection_reason: str | None = None
    accepted_attempt_lint: dict | None = None
    accepted_attempt_validation: dict | None = None
    accepted_semantic_review: dict | None = None
    sdk_health = {"passed": False, "error": "not-run"}
    if config.dry_run:
        tests_json.write_text(json.dumps({"branches": {}}, indent=2, sort_keys=True))
        manifest = {
            "status": "dry-run",
            "strategy": "dry-run",
            "branches": [],
            "test_count": 0,
            "agent_provenance": provenance,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
        state.finish("tests", {"dry_run": True})
        return branches_dir, tests_json, manifest

    reference_env = _reference_execution_env(build)
    startup_unusable_reason = (
        _reference_executable_unusable_reason(
            build.executable,
            execution_env=reference_env,
        )
        if build is not None
        else None
    )
    if startup_unusable_reason is not None:
        if branches_dir.exists():
            shutil.rmtree(branches_dir)
        branches_dir.mkdir(parents=True, exist_ok=True)
        tests_json.write_text(json.dumps({"branches": {}}, indent=2, sort_keys=True))
        manifest = {
            "status": "generated",
            "strategy": "agent-required",
            "test_generation_source": "none",
            "sdk_health_check": {
                "passed": False,
                "skipped": True,
                "error": startup_unusable_reason,
            },
            "agent_provenance": provenance,
            "training_eligible": False,
            "branches": [],
            "test_count": 0,
            "ignored_tests": [],
            "ignored_test_count": 0,
            "discarded_tests": [],
            "assertion_lint": {"pass_rate": 0.0, "total": 0, "passed": 0},
            "dummy_validation": {
                "enabled": config.tests.validate_dummy,
                "gold_passed": False,
                "dummy_failed": False,
                "branches": {},
            },
            "coverage": {"status": "reference-executable-unusable"},
            "known_limitations": startup_unusable_reason,
            "rejection_reason": f"reference-executable-unusable: {startup_unusable_reason}",
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
        state.write_json("tests/dummy_validation.json", manifest["dummy_validation"])
        state.finish(
            "tests",
            {
                "test_count": 0,
                "branches": [],
                "rejection_reason": manifest["rejection_reason"],
            },
        )
        return branches_dir, tests_json, manifest

    if config.resume:
        recovered_manifest = _recover_existing_agent_tests(
            tests_dir,
            manifest_path,
            branches_dir,
            tests_json,
            required_tests=None,
        )
        if recovered_manifest is not None:
            sdk_health = {"passed": True, "model": config.agent.model, "resumed": True}
            if config.tests.semantic_review:
                sdk_health = check_claude_sdk_health(
                    cwd=repo_path,
                    log_path=state.logs_dir / "test_agent_resume_health.jsonl",
                    config=test_agent_config,
                )
                if not sdk_health.get("passed"):
                    raise_for_retryable_agent_failure(sdk_health.get("error"))
            recovered_lint = lint_branch_archives(branches_dir)
            recovered_validation = _validate_branches(
                branches_dir,
                tests_json,
                build.executable if build else None,
                config.tests.validate_dummy,
                execution_env=reference_env,
            )
            recovered_active_count = _count_tests(tests_json)
            recovered_active_coverage = _active_coverage_categories(
                tests_json,
                recovered_validation,
                recovered_manifest.get("coverage_categories", []),
            )
            recovered_gate_manifest = {
                **recovered_manifest,
                "test_generation_source": "claude-code-sdk",
                "sdk_health_check": sdk_health,
                "test_count": recovered_active_count,
                "coverage_categories": recovered_active_coverage,
                "assertion_lint": recovered_lint,
                "dummy_validation": recovered_validation,
            }
            recovered_gate = _agent_tests_meet_gate(config, recovered_gate_manifest)
            semantic = None
            if recovered_gate and config.tests.semantic_review:
                semantic = _review_attempt(
                    config, state, tests_json, branches_dir, recovered_validation
                )
            if recovered_gate and (semantic is None or semantic["passed"]):
                recovered_manifest["coverage_categories"] = recovered_active_coverage
                agent_manifest = recovered_manifest
                accepted_attempt_lint = recovered_lint
                accepted_attempt_validation = recovered_validation
                accepted_semantic_review = semantic
            else:
                last_validation_rejection_reason = (
                    _semantic_rejection(semantic)
                    if semantic is not None
                    else _test_generation_rejection_reason(config, recovered_gate_manifest)
                )
                previous_attempt_feedback = _agent_attempt_feedback(
                    attempt=0,
                    source_label="Recovered existing agent artifacts",
                    required_tests=_required_agent_tests(config),
                    pre_validation_count=_agent_manifest_declared_test_count(recovered_manifest),
                    active_count=recovered_active_count,
                    lint_report=recovered_lint,
                    validation=recovered_validation,
                    rejection_reason=last_validation_rejection_reason,
                    attempt_dir=_agent_visible_attempt_dir(
                        tests_dir,
                        repo_path=repo_path,
                        agent_config=test_agent_config,
                    ),
                )
                state.log("test_agent_recovered_rejected.log", previous_attempt_feedback)

    if agent_manifest is None:
        if config.agent.run_agent and build is not None:
            sdk_health = (
                check_claude_sdk_health(
                    cwd=repo_path,
                    log_path=state.logs_dir / "test_agent_health.jsonl",
                    config=test_agent_config,
                )
                if config.tests.sdk_health_check
                else {"passed": True, "model": test_agent_config.model, "skipped": True}
            )
            if not sdk_health.get("passed"):
                raise_for_retryable_agent_failure(sdk_health.get("error"))
                raise RuntimeError(
                    "test agent health check failed: "
                    + str(sdk_health.get("error") or "unhealthy response")
                )
            if sdk_health.get("passed"):
                for attempt in range(max(1, config.tests.max_iters)):
                    _snapshot_agent_test_evidence(state)
                    attempt_manifest_path = _agent_attempt_manifest_path(tests_dir, attempt + 1)
                    attempt_dir = attempt_manifest_path.parent
                    if attempt_dir.exists() and not config.resume:
                        shutil.rmtree(attempt_dir)
                    elif attempt_dir.exists():
                        continuation_feedback = (
                            "Resume the interrupted attempt in the existing artifact "
                            f"workspace {attempt_dir}. Inspect and reuse its files before "
                            "creating or rewriting artifacts."
                        )
                        previous_attempt_feedback = "\n".join(
                            part
                            for part in (
                                previous_attempt_feedback,
                                continuation_feedback,
                            )
                            if part
                        )
                    attempt_dir.mkdir(parents=True, exist_ok=True)
                    result = run_claude_code_session(
                        prompt=generate_tests_prompt(
                            ref,
                            repo_path,
                            attempt_manifest_path,
                            min_tests=_required_agent_tests(config),
                            min_coverage_categories=config.tests.min_coverage_categories,
                            iteration=attempt + 1,
                            gold_executable=build.executable,
                            artifact_root=config.tests.artifact_root,
                            prompt_template=config.tests.prompt_template,
                            previous_attempt_feedback=previous_attempt_feedback,
                            gold_probe_summary=_gold_probe_summary(
                                build.executable,
                                execution_env=reference_env,
                            ),
                        ),
                        cwd=repo_path,
                        log_path=state.logs_dir / f"test_agent_{attempt + 1}.jsonl",
                        config=test_agent_config,
                        manifest_path=attempt_manifest_path,
                    )
                    raise_for_retryable_agent_response(result)
                    if not result.success:
                        error_text = result.error or "agent did not produce manifest"
                        if result.error:
                            agent_errors.append(str(result.error))
                        previous_attempt_feedback = _agent_runner_failure_feedback(
                            attempt=attempt + 1,
                            required_tests=_required_agent_tests(config),
                            error=error_text,
                            attempt_dir=_agent_visible_attempt_dir(
                                attempt_dir,
                                repo_path=repo_path,
                                agent_config=test_agent_config,
                            ),
                        )
                        state.log(
                            f"test_agent_{attempt + 1}_failed.log",
                            previous_attempt_feedback,
                        )
                        # Budget exhaustion is not a verdict on the files already
                        # written. Adopt into staging and apply the same full gate.
                        # Transport/auth/tool failures retain their existing handling.
                        if not _agent_budget_exhausted(error_text):
                            continue
                    staged_tests = attempt_dir / "adopted_tests.json"
                    staged_branches = attempt_dir / "adopted_branches"
                    agent_manifest = _adopt_agent_tests(
                        attempt_manifest_path, staged_branches, staged_tests
                    )
                    if agent_manifest is not None:
                        attempt_lint = lint_branch_archives(staged_branches)
                        attempt_validation = _validate_branches(
                            staged_branches,
                            staged_tests,
                            build.executable,
                            config.tests.validate_dummy,
                            execution_env=reference_env,
                        )
                        active_count = _count_tests(staged_tests)
                        active_coverage = _active_coverage_categories(
                            staged_tests,
                            attempt_validation,
                            agent_manifest.get("coverage_categories", []),
                        )
                        attempt_gate_manifest = {
                            **agent_manifest,
                            "test_generation_source": "claude-code-sdk",
                            "sdk_health_check": sdk_health,
                            "test_count": active_count,
                            "coverage_categories": active_coverage,
                            "assertion_lint": attempt_lint,
                            "dummy_validation": attempt_validation,
                        }
                        original_gate = _agent_tests_meet_gate(config, attempt_gate_manifest)
                        semantic = None
                        if original_gate and config.tests.semantic_review:
                            semantic = _review_attempt(
                                config, state, staged_tests, staged_branches, attempt_validation
                            )
                        if original_gate and (semantic is None or semantic["passed"]):
                            _publish_agent_test_artifacts(
                                staged_tests, staged_branches, branches_dir, tests_json
                            )
                            agent_manifest["tests_json"] = str(tests_json)
                            agent_manifest["branches_dir"] = str(branches_dir)
                            agent_manifest["coverage_categories"] = active_coverage
                            accepted_attempt_lint = attempt_lint
                            accepted_attempt_validation = attempt_validation
                            accepted_semantic_review = semantic
                            break
                        rejection_reason = (
                            _semantic_rejection(semantic)
                            if semantic is not None
                            else _test_generation_rejection_reason(config, attempt_gate_manifest)
                        )
                        last_validation_rejection_reason = rejection_reason
                        previous_attempt_feedback = _agent_attempt_feedback(
                            attempt=attempt + 1,
                            required_tests=_required_agent_tests(config),
                            pre_validation_count=_agent_manifest_declared_test_count(
                                agent_manifest
                            ),
                            active_count=active_count,
                            lint_report=attempt_lint,
                            validation=attempt_validation,
                            rejection_reason=rejection_reason,
                            attempt_dir=_agent_visible_attempt_dir(
                                attempt_dir,
                                repo_path=repo_path,
                                agent_config=test_agent_config,
                            ),
                        )
                        if _agent_behavior_surface_exhausted(agent_manifest):
                            previous_attempt_feedback += (
                                "\nThe agent declared behavior_surface_exhausted, but Program-Gen only treats "
                                "startup/import exhaustion as terminal when the pre-agent executable probe confirms "
                                "bare, --help, and --version all fail before argument parsing. Continue by testing "
                                "the reachable surfaces such as help/version, argument validation, config loading, "
                                "and local fixture/file error paths instead of stopping."
                            )
                        state.log(
                            f"test_agent_{attempt + 1}_rejected.log",
                            previous_attempt_feedback,
                        )
                    else:
                        previous_attempt_feedback = (
                            f"Attempt {attempt + 1} did not produce adoptable ProgramBench artifacts. "
                            f"Target active tests: {_required_agent_tests(config)}.\n"
                            "Previous attempt artifact workspace: "
                            f"{_agent_visible_attempt_dir(attempt_dir, repo_path=repo_path, agent_config=test_agent_config)}.\n"
                            "Inspect and reuse its partial tests and generation scripts; "
                            "repair the manifest and missing artifacts before generating replacements."
                            + (f"\nRunner error: {error_text}" if not result.success else "")
                        )
                        state.log(
                            f"test_agent_{attempt + 1}_rejected.log",
                            previous_attempt_feedback,
                        )
                    agent_manifest = None
            else:
                state.log(
                    "test_agent_health_failed.log",
                    sdk_health.get("error") or "SDK health check failed",
                )
        elif not config.agent.run_agent:
            sdk_health = {"passed": False, "error": "agent-disabled"}
        else:
            sdk_health = {"passed": False, "error": "missing-reference-build"}

    agent_used = agent_manifest is not None
    debug_fallback_manifest = None
    if not agent_used:
        _snapshot_agent_test_evidence(state)
        if branches_dir.exists():
            shutil.rmtree(branches_dir)
        branches_dir.mkdir(parents=True, exist_ok=True)
        tests_json.write_text(json.dumps({"branches": {}}, indent=2, sort_keys=True))
        if build is not None:
            debug_fallback_manifest = _write_debug_fallback_tests(
                repo_path=repo_path,
                build=build,
                tests_dir=tests_dir,
                execution_env=reference_env,
            )

    lint_report = (
        accepted_attempt_lint
        if accepted_attempt_lint is not None
        else lint_branch_archives(branches_dir)
    )
    validation = (
        accepted_attempt_validation
        if accepted_attempt_validation is not None
        else _validate_branches(
            branches_dir,
            tests_json,
            build.executable if build else None,
            config.tests.validate_dummy,
            execution_env=reference_env,
        )
    )
    manifest = {
        "status": "generated",
        "strategy": "agent" if agent_used else "agent-required",
        "test_generation_source": "claude-code-sdk" if agent_used else "none",
        "sdk_health_check": sdk_health,
        "agent_provenance": provenance,
        "training_eligible": False,
        "branches": _branch_names(tests_json),
        "test_count": _count_tests(tests_json),
        "assertion_lint": lint_report,
        "dummy_validation": validation,
        "coverage": {"status": "unavailable"},
    }
    if agent_errors:
        manifest["agent_errors"] = agent_errors
        manifest["last_agent_error"] = agent_errors[-1]
    if last_validation_rejection_reason is not None:
        manifest["last_validation_rejection_reason"] = last_validation_rejection_reason
    if agent_manifest is not None:
        manifest.update(agent_manifest)
        manifest["strategy"] = "agent"
        manifest["test_generation_source"] = "claude-code-sdk"
        manifest["sdk_health_check"] = sdk_health
        manifest["agent_provenance"] = provenance
        manifest["assertion_lint"] = lint_report
        manifest["dummy_validation"] = validation
    elif debug_fallback_manifest is not None:
        manifest["debug_fallback"] = debug_fallback_manifest
    manifest["agent_provenance"] = provenance
    manifest["test_count"] = _count_tests(tests_json)
    manifest["branches"] = _branch_names(tests_json)
    manifest["ignored_tests"] = _ignored_tests_from_tests_json(tests_json)
    manifest["ignored_test_count"] = len(manifest["ignored_tests"])
    manifest["discarded_tests"] = _merge_discarded_tests(
        manifest.get("discarded_tests", []),
        _validation_discarded_tests(validation),
    )
    manifest["coverage_categories"] = _active_coverage_categories(
        tests_json,
        validation,
        manifest.get("coverage_categories", []),
    )
    manifest["training_eligible"] = _agent_tests_meet_gate(config, manifest)
    if config.tests.semantic_review:
        manifest["semantic_review"] = accepted_semantic_review
        manifest["training_eligible"] = manifest["training_eligible"] and bool(
            accepted_semantic_review and accepted_semantic_review.get("passed")
        )
    if not manifest["training_eligible"]:
        manifest["rejection_reason"] = _test_generation_rejection_reason(config, manifest)
        if config.tests.semantic_review and not accepted_semantic_review:
            # A missing review is often a consequence of earlier generation or
            # execution failure. Preserve that cause instead of hiding it.
            original_reason = manifest["rejection_reason"]
            manifest["rejection_reason"] = (
                last_validation_rejection_reason or original_reason or "semantic-review-missing"
            )
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    state.write_json("tests/dummy_validation.json", validation)
    state.finish(
        "tests",
        {"test_count": manifest["test_count"], "branches": manifest["branches"]},
    )
    return branches_dir, tests_json, manifest


def _review_source_bound(config, state, catalog, branches):
    """Reject a provably insufficient source inventory before model review.

    The unchanged semantic verifier gives unresolved definitions zero credit.
    This is only a feasibility bound; resolving enough bodies never certifies
    their behavior, distinctness, execution or citations.
    """
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import atomic_write_json
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import json_digest
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
        suite_inventory,
    )

    inventory = suite_inventory(catalog, branches)
    unresolved = sorted(key for key, row in inventory["records"].items() if not row["sources"])
    upper_bound = len(inventory["records"]) - len(unresolved)
    minimum = max(200, config.tests.min_tests or 200, config.tests.min_agent_tests or 200)
    report = {
        "kind": "source-definition-precheck",
        "catalog_sha256": inventory["catalog_sha256"],
        "archives": inventory["archives"],
        "catalogued": len(inventory["records"]),
        "effective_upper_bound": upper_bound,
        "required": minimum,
        "unresolved_ids": unresolved,
        "feasible": upper_bound >= minimum,
        "semantic_review_performed": False,
    }
    path = state.root / "test-source-definition-checks" / (json_digest(report) + ".json")
    atomic_write_json(path, report)
    if upper_bound < minimum:
        return {**report, "passed": False, "evidence": str(path)}
    return None


def _review_attempt(config, state, catalog, branches, validation):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
        review_test_suite,
    )

    source_rejection = _review_source_bound(config, state, catalog, branches)
    if source_rejection is not None:
        return source_rejection
    try:
        return review_test_suite(
            catalog=catalog,
            branches=branches,
            validation=validation,
            config=config,
            workspace=state.root / "semantic-review",
        )
    except TimeoutError as exc:
        if str(exc) == "semantic review exhausted its shared attempt budget":
            # An unfinished audit says nothing about test quality. Preserve the
            # suite and its bound review parts for resume instead of spending a
            # generation attempt rewriting otherwise valid tests.
            raise RetryableAgentInterruption(str(exc)) from exc
        raise
    # Exceptions are incomplete audits or execution failures, never negative
    # judgments about the suite. Only a completed review returned above may
    # feed the existing test-repair loop.


def _semantic_rejection(report):
    if report.get("kind") == "source-definition-precheck":
        return (
            f"test-source-definition-floor: at most {report['effective_upper_bound']} tests have "
            f"resolvable source bodies; {report['required']} effective tests are required. "
            "No semantic review was performed. The existing verifier gives unresolved definitions zero credit. "
            "Repair catalog/name mismatches or emit explicit test definitions that match the actual collected IDs. "
            "Keep the catalog consistent with real gold/rerun/dummy executions; do not merely rename catalog rows. "
            "Example unresolved IDs: "
            + json.dumps(report["unresolved_ids"][:12], ensure_ascii=False)
            + ". Complete inventory: "
            + report["evidence"]
        )
    examples = list((report.get("excluded_ids") or {}).items())[:12]
    return (
        f"semantic-review-rejected: effective={report.get('effective_lower_bound', 0)}, "
        f"witnessed_categories={report.get('verified_coverage_category_count', 0)}; "
        + "; ".join(report.get("errors") or [])
        + "; concrete excluded IDs: "
        + json.dumps(examples, ensure_ascii=False)
        + ". Read the complete semantic-review evidence beside the tests state. "
        "Add genuinely distinct behaviors and strengthen their assertions; preserve the scoring catalog."
    )


def _test_agent_config(config: CreateConfig):
    return replace(
        config.agent,
        model=config.agent.model,
        timeout_seconds=config.tests.test_timeout_seconds or config.agent.timeout_seconds,
        max_turns=config.tests.test_max_turns or config.agent.max_turns,
    )


def _agent_visible_attempt_dir(
    attempt_dir: Path, *, repo_path: Path, agent_config: AgentConfig
) -> str:
    return str(attempt_dir)


def _write_debug_fallback_tests(
    *,
    repo_path: Path,
    build: ReferenceBuild,
    tests_dir: Path,
    execution_env: dict[str, str] | None = None,
) -> dict:
    debug_dir = tests_dir / "debug_fallback"
    debug_branches = debug_dir / "branches"
    debug_tests_json = debug_dir / "tests.json"
    debug_dir.mkdir(parents=True, exist_ok=True)
    fallback = write_image_cli_behavior_branch(
        repo_path=repo_path,
        branches_dir=debug_branches,
        tests_json_path=debug_tests_json,
    )
    if fallback is None:
        observations = observe_basic_commands(
            build.executable,
            execution_env=execution_env,
        )
        try:
            write_smoke_branch(
                branches_dir=debug_branches,
                tests_json_path=debug_tests_json,
                observations=observations,
            )
            fallback = {
                "strategy": "smoke-fallback",
                "branches": _branch_names(debug_tests_json),
                "test_count": _count_tests(debug_tests_json),
            }
        except ValueError as exc:
            fallback = {
                "strategy": "smoke-fallback-unavailable",
                "branches": [],
                "test_count": 0,
                "error": str(exc),
            }
    fallback["test_generation_source"] = "fallback"
    fallback["training_eligible"] = False
    fallback["rejection_reason"] = "fallback-tests-are-debug-only"
    fallback["debug_artifact_dir"] = str(debug_dir)
    return fallback


def _reference_execution_env(
    build: ReferenceBuild | None,
) -> dict[str, str] | None:
    if build is None or not isinstance(build.build_manifest, dict):
        return None
    manifest = build.build_manifest.get("runtime_manifest")
    if not isinstance(manifest, dict):
        return None
    runtime_executable = python_runtime_executable(manifest)
    if runtime_executable is None:
        return None
    return {"PROGRAMGEN_PYTHON": str(runtime_executable)}


def _agent_budget_exhausted(error: str) -> bool:
    return str(error).startswith(
        (
            "direct Messages agent reached max_turns=",
            "direct Messages session timed out after ",
        )
    )


def _agent_runner_failure_feedback(
    *,
    attempt: int,
    required_tests: int,
    error: str,
    attempt_dir: Path | str | None = None,
) -> str:
    text = str(error or "agent did not produce manifest").strip()
    lines = [
        f"Previous attempt {attempt} did not finish normally; existing artifacts still require validation.",
        f"Target active tests: {required_tests}.",
        f"Runner error: {text[:1000]}",
    ]
    if attempt_dir is not None:
        lines.append(f"Previous attempt artifact workspace: {attempt_dir}.")
        lines.append(
            "Inspect and reuse its partial tests and generation scripts before starting new work."
        )
    lowered = text.lower()
    if "prompt is too long" in lowered or ("context" in lowered and "too long" in lowered):
        lines.extend(
            [
                "The previous request exceeded the model/context limit before test artifacts were produced.",
                "For the next attempt, keep discovery extremely narrow: list files, read help/README usage only, then immediately write the generation script.",
                "Do not read large docs, source trees, existing test suites, generated logs, or broad fixtures before the initial artifacts exist.",
            ]
        )
    else:
        lines.append(
            "For the next attempt, reuse any prior valid artifacts when available; "
            "otherwise regenerate only what is needed to avoid the failure mode above."
        )
    return "\n".join(lines)


def _agent_behavior_surface_exhausted(manifest: dict) -> bool:
    coverage = manifest.get("coverage") if isinstance(manifest.get("coverage"), dict) else {}
    status_values = [
        manifest.get("behavior_surface_exhausted"),
        manifest.get("coverage_status"),
        coverage.get("status"),
        coverage.get("state"),
        manifest.get("known_limitations"),
        manifest.get("notes"),
    ]
    for value in status_values:
        if isinstance(value, bool) and value:
            return True
        if "behavior_surface_exhausted" in str(value or "").lower():
            return True
    return False


def _agent_manifest_declared_test_count(manifest: dict) -> int:
    for key in ("generated_test_count", "test_count", "generated_tests"):
        count = _agent_declared_count(manifest.get(key))
        if count is not None:
            return count
    return 0


def _agent_validation_failure_details(validation: dict) -> list[dict]:
    """Keep distinct hard failures visible ahead of already-pruned weak tests."""
    candidates = []
    for name, report in (validation.get("branches") or {}).items():
        if (
            not report.get("rejection_reason")
            and not report.get("ignored_tests")
            and report.get("branch_publishable") is not False
        ):
            continue
        gold = report.get("gold") or {}
        rerun = report.get("gold_rerun") or {}
        output = str(gold.get("output") or "") + "\n" + str(rerun.get("output") or "")
        if gold.get("missing_archive") or rerun.get("missing_archive"):
            priority = 0
        elif any(error in output for error in ("SyntaxError:", "IndentationError:", "TabError:")):
            priority = 1
        elif any(
            error in output
            for error in (
                "ModuleNotFoundError:",
                "ImportError:",
                "FileNotFoundError:",
                "command not found",
            )
        ):
            priority = 2
        elif any(
            report.get(key)
            for key in (
                "missing_tests",
                "unexpected_tests",
                "rerun_missing_tests",
                "rerun_unexpected_tests",
            )
        ):
            priority = 3
        elif report.get("timeout") or report.get("rerun_timeout"):
            priority = 4
        elif gold.get("returncode") not in (None, 0) or report.get("gold_complete_passed") is False:
            priority = 5
        elif (
            rerun.get("returncode") not in (None, 0)
            or report.get("gold_rerun_complete_passed") is False
        ):
            priority = 6
        elif report.get("rejection_reason") or report.get("branch_publishable") is False:
            priority = 7
        else:
            priority = 8

        def excerpt(value: object) -> str:
            text = str(value or "")
            if len(text) <= 1800:
                return text
            # Pytest's final summary often omits the actual exception. Preserve
            # its first context as well as the tail, without changing raw logs.
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if "Error:" in line or "command not found" in line:
                    context = "\n".join(lines[max(0, index - 2) : index + 3])[:1000]
                    return context + "\n...\n" + text[-700:]
            return text[-1800:]

        candidates.append(
            (
                priority,
                str(name),
                {
                    "branch": name,
                    "rejection_reason": report.get("rejection_reason"),
                    "missing_ids": (report.get("missing_tests") or [])[:4],
                    "unexpected_ids": (report.get("unexpected_tests") or [])[:4],
                    "rerun_missing_ids": (report.get("rerun_missing_tests") or [])[:4],
                    "rerun_unexpected_ids": (report.get("rerun_unexpected_tests") or [])[:4],
                    "ignored_examples": (report.get("ignored_tests") or [])[:3],
                    "gold_output_excerpt": excerpt(gold.get("output")),
                    "rerun_output_excerpt": excerpt(rerun.get("output")),
                },
            )
        )
    ordered = sorted(candidates, key=lambda item: (item[0], item[1]))
    selected, seen = [], set()
    for priority, name, detail in ordered:
        if priority < 8 and priority not in seen:
            selected.append((name, detail))
            seen.add(priority)
    selected = selected[:4]
    names = {name for name, _detail in selected}
    for _priority, name, detail in ordered:
        if len(selected) == 4:
            break
        if name not in names:
            selected.append((name, detail))
            names.add(name)
    return [detail for _name, detail in selected]


def _agent_attempt_feedback(
    *,
    attempt: int,
    required_tests: int,
    pre_validation_count: int,
    active_count: int,
    lint_report: dict,
    validation: dict,
    rejection_reason: str,
    attempt_dir: Path | str | None = None,
    source_label: str | None = None,
) -> str:
    reason_counts: Counter[str] = Counter()
    branch_ignored: Counter[str] = Counter()
    for branch, report in (validation.get("branches") or {}).items():
        ignored = report.get("ignored_tests") or []
        branch_ignored[str(branch)] += len(ignored)
        for item in ignored:
            for reason in item.get("reasons") or []:
                reason_id = str(reason.get("id") or "unknown")
                reason_counts[reason_id] += 1
    top_reasons = (
        ", ".join(f"{name}={count}" for name, count in reason_counts.most_common(8)) or "none"
    )
    top_branches = (
        ", ".join(f"{name}={count}" for name, count in branch_ignored.most_common(6) if count)
        or "none"
    )
    lint_rate = float(lint_report.get("pass_rate", 0.0) or 0.0)
    label = source_label or f"Previous attempt {attempt}"
    lines = [
        f"{label} failed Program-Gen validation.",
        f"Target active tests: {required_tests}.",
        f"Agent-declared/generated tests before validation: {pre_validation_count}.",
        f"Active tests after Program-Gen validation: {active_count}.",
        f"Rejection reason: {rejection_reason}.",
        f"Assertion lint pass rate: {lint_rate:.3f}.",
        f"Top validation reject reasons: {top_reasons}.",
        f"Branches with the most ignored tests: {top_branches}.",
    ]
    branch_rejections = [
        f"{name}={report.get('rejection_reason')}"
        for name, report in (validation.get("branches") or {}).items()
        if report.get("rejection_reason")
    ]
    if branch_rejections:
        lines.append("Branch publishability rejections: " + "; ".join(branch_rejections) + ".")
    if attempt_dir is not None:
        lines.append(f"Previous attempt artifact workspace: {attempt_dir}.")
        lines.append(
            f"Read complete validation evidence: {attempt_dir}/adopted_tests.validation.json."
        )
    details = [
        json.dumps(detail, ensure_ascii=False)
        for detail in _agent_validation_failure_details(validation)
    ]
    if details:
        lines.append(
            "Concrete validation failures (full details in the evidence file):\n"
            + "\n".join(details)
        )
    if active_count >= required_tests:
        lines.extend(
            [
                "The numeric target was met, but this attempt is still unpublishable. All branch integrity, gold, rerun, catalog and dummy requirements must also pass.",
                "Reuse valid prior work, then fix every listed rejection and collect the exact final catalog. Do not simply point the next manifest at the same rejected archives.",
            ]
        )
    else:
        lines.append(
            "Reuse prior artifacts when they are useful, but add or strengthen enough tests to meet the target."
        )
    lines.extend(
        [
            "Do not pad with exit-code-only, broad substring, file-exists-only, output-size-only, or trivial helper assertions.",
            "Renaming numbered input declarations (Data0 to Data1) without changing behavior is duplicate coverage, even when the output echoes the new name. Vary operations, types, structures and meaningful boundary values, and assert their transformed results.",
            "Prefer tests with exact stdout/stderr fragments, parseable structured output checks, fixture-specific content, and observable filesystem side effects that trivial dummy executables cannot satisfy.",
            "Collect the exact pytest/JUnit IDs; do not guess parameterized IDs or omit class names. Include every required fixture in each archive. Missing fixtures must fail loudly, never return early or skip assertions.",
            "Repair collection/syntax/runtime failures before expanding the suite. A module-level unexpected ID can be a collection error, not an ID normalization problem. Read the exception and validate the exact extracted archive in a fresh workspace.",
            "Build the catalog from each successful gold run's JUnit testcase classname + '.' + name. Keep the exact class and parameter suffix. Verify that all collected cases, including any uncatalogued extras, pass gold and fresh rerun before finalizing; changing only tests.json cannot repair a failing archive.",
        ]
    )
    return "\n".join(lines)


def _agent_attempt_manifest_path(tests_dir: Path, attempt: int) -> Path:
    return tests_dir / "agent_attempts" / f"attempt_{attempt}" / "test_manifest.json"
