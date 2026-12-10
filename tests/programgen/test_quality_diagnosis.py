from __future__ import annotations

import pytest

from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    write_quality_report,
)


@pytest.mark.parametrize(
    "docs, reason",
    [
        (
            {"included": ["usage.md"], "leak_scan_pass": False},
            "cleanroom-documentation-leak-scan-failed",
        ),
        ({"included": [], "leak_scan_pass": True}, "cleanroom-usage-documentation-missing"),
    ],
)
def test_documentation_failure_is_not_misreported_as_bad_tests(tmp_path, docs, reason):
    report = write_quality_report(
        path=tmp_path / "quality.json",
        build_success=True,
        test_count=399,
        assertion_lint={"pass_rate": 1.0},
        docs_manifest=docs,
        dummy_validation={"dummy_failed": True, "gold_passed": True, "branch_publishable": True},
        min_tests=200,
        min_coverage_categories=8,
        generated_tests={
            "strategy": "agent",
            "test_generation_source": "claude-code-sdk",
            "sdk_health_check": {"passed": True},
            "training_eligible": True,
            "coverage_categories": [f"category_{index}" for index in range(8)],
        },
    )
    assert report["gold_tests_pass"] and report["dummy_tests_fail"]
    assert not report["recommended_for_training"]
    assert report["rejection_reason"] == reason
