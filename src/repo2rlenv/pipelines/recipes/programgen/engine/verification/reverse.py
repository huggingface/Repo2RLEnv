# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Independent checks on PB quality evidence, without changing scoring inputs."""

from __future__ import annotations

import shlex

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import (
    _cleanroom_dockerfile,
    native_harbor_grader_sha256,
)
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.oracle_runtime import (
    inspect_native_reference,
)
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.reference_oracle import (
    programgen_reference_oracle,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import sha256_file
from repo2rlenv.pipelines.recipes.programgen.engine.models import ProjectProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
    canonical_test_id,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    _active_coverage_categories,
    lint_branch_archives,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import TaskArtifacts
from repo2rlenv.pipelines.recipes.programgen.engine.verification.checks import Checks
from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
    suite_inventory,
    verify_semantic_review,
)


def inspect_reverse(view: TaskArtifacts, generation: dict | None) -> dict:
    checks = Checks()
    quality, manifest = view.quality(), view.manifest()
    inventory = suite_inventory(view.catalog, view.branches)
    expected = len(inventory["records"])
    checks.number("catalog-test-floor", expected, 200)
    checks.require(
        "consistent-catalog-denominator",
        expected == quality.get("test_count") == manifest.get("tests", {}).get("test_count"),
    )
    checks.number("configured-test-floor", quality.get("min_tests"), 200)
    checks.number("configured-category-floor", quality.get("min_coverage_categories"), 8)
    for name in (
        "recommended_for_training",
        "training_eligible",
        "build_success",
        "sdk_health_check_pass",
        "gold_tests_pass",
        "dummy_tests_fail",
        "branch_publishable",
        "docs_sanitized",
        "cleanroom_leak_scan_pass",
    ):
        checks.require(name, quality.get(name) is True)
    checks.require(
        "agent-authored-tests",
        quality.get("generation_strategy") == "agent"
        and quality.get("test_generation_source") == "claude-code-sdk",
    )
    checks.require("no-rejected-branches", quality.get("branch_rejections") == {})
    lint = lint_branch_archives(view.branches)
    checks.number("assertion-lint", lint.get("pass_rate"), 0.90, maximum=1)
    checks.require(
        "lint-summary-recomputed", lint.get("pass_rate") == quality.get("assertion_lint_pass_rate")
    )
    checks.require(
        "original-consumer-contract",
        manifest.get("tests", {}).get("grader_sha256", native_harbor_grader_sha256())
        == native_harbor_grader_sha256()
        and (
            view.native
            or sha256_file(view.task / "tests/grader.py") == native_harbor_grader_sha256()
        ),
    )
    executable = view.task / (
        "cleanroom/workspace/executable" if view.native else "environment/oracle/executable"
    )
    checks.require(
        "reference-executable-bound",
        executable.is_file()
        and sha256_file(executable) == manifest.get("reference", {}).get("sha256"),
    )
    try:
        inspect_native_reference(
            executable, ["runtime"] if (executable.parent / "runtime").exists() else ()
        )
        checks.require("native-reference-policy", True)
    except (ValueError, OSError) as exc:
        checks.require("native-reference-policy", False, error=str(exc))
    if view.native:
        recipe = (view.task / "Dockerfile.task_cleanroom").read_text()
        bases = [
            shlex.split(line)[1]
            for line in recipe.splitlines()
            if line.strip().upper().startswith("FROM ")
        ]
        expected_recipe = _cleanroom_dockerfile(
            ProjectProfile(language=manifest.get("profile", {}).get("language", "")),
            builder_image=bases[0] if len(bases) == 1 else None,
        )
        checks.require(
            "native-image-isolation-policy", len(bases) == 1 and recipe == expected_recipe
        )
    else:
        daemon = view.task / "environment/oracle/programgen_reference_oracle.py"
        checks.require(
            "oracle-isolation-implementation", daemon.read_text() == programgen_reference_oracle()
        )
    generation = generation or {}
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import POLICY_VERSION

    checks.require(
        "current-isolation-policy", generation.get("policy", {}).get("policy") == POLICY_VERSION
    )

    checks.require(
        "generation-evidence",
        generation.get("schema_version") == "programgen.generation-evidence.v1",
    )
    checks.require(
        "scoring-payload-bound-to-generation",
        generation.get("scoring_files") == view.generation_contract(),
    )
    checks.require(
        "catalog-bound-to-generation",
        generation.get("catalog_sha256") == inventory["catalog_sha256"],
    )
    checks.require(
        "archives-bound-to-generation", generation.get("archives") == inventory["archives"]
    )
    checks.require(
        "source-commit-bound-to-generation",
        generation.get("source", {}).get("commit") == view.source().get("commit"),
    )
    inputs = generation.get("quality_inputs") or {}
    health = inputs.get("sdk_health_check") or {}
    checks.require(
        "agent-health-evidence", health.get("passed") is True and not health.get("skipped")
    )
    checks.require(
        "agent-generation-provenance",
        inputs.get("agent_provenance") == quality.get("agent_provenance")
        and bool(inputs.get("agent_provenance")),
    )
    validation = inputs.get("dummy_validation") or {}
    active_categories = _active_coverage_categories(
        view.catalog, validation, inputs.get("coverage_categories")
    )
    checks.number(
        "active-category-floor", len(active_categories), quality.get("min_coverage_categories") or 8
    )
    checks.require(
        "active-category-summary-recomputed",
        sorted(active_categories) == sorted(quality.get("coverage_categories") or []),
    )
    checks.require(
        "complete-branch-execution-evidence",
        isinstance(validation.get("branches"), dict)
        and set(validation["branches"]) == {row["branch"] for row in inventory["records"].values()},
    )
    for name, branch in (validation.get("branches") or {}).items():
        checks.require(
            "complete-gold-and-fresh:" + name,
            branch.get("branch_publishable") is True
            and branch.get("gold_complete_passed") is True
            and branch.get("gold_rerun_complete_passed") is True
            and not branch.get("missing_tests")
            and not branch.get("unexpected_tests")
            and not branch.get("rerun_missing_tests")
            and not branch.get("rerun_unexpected_tests"),
        )
        expected_ids = {row["id"] for row in inventory["records"].values() if row["branch"] == name}
        for phase in ("gold", "gold_rerun"):
            actual = [canonical_test_id(key) for key in (branch.get(phase, {}).get("tests") or {})]
            checks.require(
                "exact-executed-IDs:" + name + ":" + phase,
                all(actual.count(key) == 1 for key in expected_ids),
            )
    semantic_required = (
        generation.get("policy", {}).get("effective", {}).get("semantic_review") is True
        or inputs.get("semantic_review_required") is True
    )
    semantic = {"status": "not-requested", "required": False}
    if semantic_required:
        semantic = verify_semantic_review(
            inputs.get("semantic_review") or {},
            inventory,
            validation,
            minimum=max(200, quality.get("min_tests") or 200),
            categories=max(8, quality.get("min_coverage_categories") or 8),
        )
        semantic.update(required=True)
        checks.require(
            "independent-semantic-evidence", semantic["passed"], errors=semantic["errors"]
        )
    return checks.report(expected_denominator=expected, semantic=semantic, assertion_lint=lint)
