from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import CreateConfig, RepoRef
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import SpecArtifacts
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import (
    TestArtifacts as SuiteArtifacts,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse import mode
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    write_quality_report,
)
from repo2rlenv.pipelines.recipes.programgen.engine.pipeline import RepairCoordinator


def report(path, docs, *, build_success=True):
    return write_quality_report(
        path=path,
        build_success=build_success,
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
            "coverage_categories": [str(i) for i in range(8)],
        },
    )


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_docs_repair_reuses_validated_tests_and_preserves_failed_evidence(
    tmp_path, monkeypatch, repair_succeeds
):
    config = replace(CreateConfig(repo="example/cli"), resume=True, max_repair_attempts=1)
    handler = mode.ReverseMode(
        config,
        StageState(tmp_path),
        RepoRef("example", "cli", "https://example.test/cli", "a" * 40, "a" * 40),
    )
    original = tmp_path / "docs/docs_manifest.json"
    original.parent.mkdir()
    original.write_text("the original failed manifest")
    reference = SimpleNamespace(repo_path=tmp_path / "repo", profile=object())
    tests = SuiteArtifacts(test_manifest={"test_count": 399})
    acquire_tests = Mock(return_value=tests)
    monkeypatch.setattr(handler, "reference_from_buildability", lambda _: reference)
    monkeypatch.setattr(handler, "acquire_tests", acquire_tests)
    monkeypatch.setattr(
        handler,
        "build_spec",
        lambda *args: SpecArtifacts(
            docs_manifest={"included": ["usage.md"], "leak_scan_pass": False}
        ),
    )
    monkeypatch.setattr(
        handler,
        "quality_gate",
        lambda ref, suite, spec, env: report(tmp_path / "quality.json", spec.docs_manifest),
    )
    calls = []

    def extract(**kwargs):
        calls.append(kwargs)
        assert not kwargs["config"].resume
        assert kwargs["repair_feedback"] == "cleanroom-documentation-leak-scan-failed"
        assert kwargs["state"].root.is_relative_to(tmp_path / "docs-repairs")
        return (
            [Path("usage.md")],
            Path("assets"),
            {"included": ["usage.md"], "leak_scan_pass": repair_succeeds},
        )

    monkeypatch.setattr(mode, "run_docs_stage", extract)
    outcome = RepairCoordinator(1).run(handler, SimpleNamespace(accepted=True))
    assert acquire_tests.call_count == 1
    assert outcome.promotion.tests is tests
    assert outcome.promotion.reference is reference
    assert len(calls) == 1
    assert outcome.repair_count == 1
    assert outcome.quality.accepted is repair_succeeds
    if not repair_succeeds:
        assert outcome.quality.status == "terminal"
        assert outcome.quality.report["failure_kind"] == "repair-exhausted"
    assert original.read_text() == "the original failed manifest"


def test_docs_failure_does_not_hide_a_failed_build(tmp_path):
    result = report(
        tmp_path / "quality.json", {"included": [], "leak_scan_pass": False}, build_success=False
    )
    assert not result["documentation_repairable"]
    assert not result["recommended_for_training"]
