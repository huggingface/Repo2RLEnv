# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""The production quality floor, separate from configurable legacy diagnostics."""

from __future__ import annotations

import math
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.config import agent_provenance, normalize_mode
from repo2rlenv.pipelines.recipes.programgen.engine.models import CreateConfig

POLICY_VERSION = "programgen.production.v4-public-harbor"
PB_MIN_TESTS = 200
PB_MIN_CATEGORIES = 8
NL_MIN_TESTS = 20
NL_MIN_PASS_RATE = 0.90
NL_MIN_COVERAGE = 0.50
NL_MIN_FINAL_REWARD = 0.90
NL_MIN_DOCUMENT_WORDS = 600


def production_policy(config: CreateConfig) -> dict[str, Any]:
    """Validate effective settings without changing them or running generation."""
    mode = normalize_mode(config.mode)
    errors = []

    def require(name, value, expected=True):
        if value != expected:
            errors.append(f"{name} must be {expected!r} (effective: {value!r})")

    def floor(name, value, minimum, *, rate=False):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < minimum
            or (rate and value > 1)
        ):
            errors.append(
                f"{name} must be {'between ' + str(minimum) + ' and 1' if rate else 'at least ' + str(minimum)} (effective: {value!r})"
            )

    require("agent.run_agent", config.agent.run_agent)
    require("create.dry_run", config.dry_run, False)
    if mode == "reverse":
        tests = config.tests
        settings = {
            key: getattr(tests, key)
            for key in (
                "source",
                "min_tests",
                "min_agent_tests",
                "min_coverage_categories",
                "require_agent_tests",
                "validate_dummy",
                "strict_assertions",
                "sdk_health_check",
                "semantic_review",
            )
        }
        require("tests.source", tests.source, "agent")
        for name in (
            "require_agent_tests",
            "validate_dummy",
            "strict_assertions",
            "sdk_health_check",
        ):
            require("tests." + name, getattr(tests, name))
        floor("tests.min_tests", tests.min_tests, PB_MIN_TESTS)
        if tests.min_agent_tests is not None:
            floor("tests.min_agent_tests", tests.min_agent_tests, PB_MIN_TESTS)
        floor("tests.min_coverage_categories", tests.min_coverage_categories, PB_MIN_CATEGORIES)
        if tests.max_tests is not None and tests.max_tests < max(
            tests.min_tests or 0, tests.min_agent_tests or 0, PB_MIN_TESTS
        ):
            errors.append("tests.max_tests is below the required agent-test floor")
    else:
        env, docs = config.env, config.forward_docs
        settings = {
            key: getattr(env, key)
            for key in (
                "builder",
                "min_measured_tests",
                "max_measured_tests",
                "unit_test_pass_rate_min",
                "coverage_min",
                "final_image_golden_pass_rate_min",
                "build_images",
                "block_network",
            )
        }
        settings.update(
            {
                key: getattr(docs, key)
                for key in (
                    "min_document_words",
                    "max_document_words",
                    "require_core_indirect_coverage",
                )
            }
        )
        require("tests.source", config.tests.source, "repo")
        require("env.build_images", env.build_images)
        require("env.block_network", env.block_network)
        require("docs.require_core_indirect_coverage", docs.require_core_indirect_coverage)
        floor("env.min_measured_tests", env.min_measured_tests, NL_MIN_TESTS)
        floor(
            "env.unit_test_pass_rate_min", env.unit_test_pass_rate_min, NL_MIN_PASS_RATE, rate=True
        )
        floor("env.coverage_min", env.coverage_min, NL_MIN_COVERAGE, rate=True)
        floor(
            "env.final_image_golden_pass_rate_min",
            env.final_image_golden_pass_rate_min,
            NL_MIN_FINAL_REWARD,
            rate=True,
        )
        floor("docs.min_document_words", docs.min_document_words, NL_MIN_DOCUMENT_WORDS)
    provenance = agent_provenance(config.agent)
    return {
        "policy": POLICY_VERSION,
        "mode": mode,
        "passed": not errors,
        "errors": errors,
        "effective": settings,
        "agent": {key: provenance[key] for key in ("model", "runner", "backend")},
        "task_quality": "unverified",
    }


def require_production_policy(config: CreateConfig) -> dict[str, Any]:
    report = production_policy(config)
    if not report["passed"]:
        raise ValueError(
            f"{report['mode']} production configuration: " + "; ".join(report["errors"])
        )
    return report
