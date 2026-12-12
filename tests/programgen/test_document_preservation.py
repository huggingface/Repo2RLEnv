from dataclasses import replace
from types import SimpleNamespace

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CapabilityDoc,
    CreateConfig,
    ProjectProfile,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward import docs


def test_oversized_spec_keeps_late_behavior_and_markdown_instead_of_word_truncation(
    tmp_path, monkeypatch
):
    config = CreateConfig(repo="example/library")
    config = replace(config, forward_docs=replace(config.forward_docs, max_document_words=100))
    api = "## Behavior\n\n" + "Described behavior. " * 100 + "\n\nPreserve timer attributes.\n"
    node = (
        "## Errors\n\n" + "Error cases. " * 60 + "\n\nDo not format messages without arguments.\n"
    )
    cap = CapabilityDoc("Timers", final=api, draft=node)
    # API coverage is a separate stage; this exercises the real final renderer
    # with a deliberately small cap and requirements beyond both old cutoffs.
    monkeypatch.setattr(docs, "ensure_document_contract", lambda text, _: (text, {}, False))
    result = docs._finalize_document_spec(
        config=config,
        state=StageState(tmp_path / "state"),
        ref=RepoRef("example", "library", "https://example.test/repo", None, "a" * 40),
        repo_path=tmp_path,
        profile=ProjectProfile(language="python", build_system="python"),
        repo_env=SimpleNamespace(workdir="/workspace/repo"),
        runtime_deps=[],
        overview="Library overview",
        capabilities=[cap],
        unit_tests=[],
        repo_profile=SimpleNamespace(),
        source="claude-code-sdk",
        finish_stage=False,
    )
    assert api.strip() in result.document
    assert node.strip() in result.document
    assert result.docs_manifest["pool"] == "hard"
    assert result.docs_manifest["pool_reason"] == "document-contract-exceeds-budget"
    assert not result.docs_manifest["length_ok"]
    assert result.document == (tmp_path / "state/forward/document.md").read_text()


def test_capability_failure_preserves_budget_diagnosis(tmp_path, monkeypatch):
    import pytest

    from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
        RetryableAgentInterruption,
    )

    error = "requested $4.081920, remaining $0.81 (in_flight_reservations)"
    monkeypatch.setattr(
        docs.agent_runner,
        "run_agent_session",
        lambda **kwargs: SimpleNamespace(success=False, output="", error=error),
    )
    with pytest.raises(RetryableAgentInterruption, match="in_flight_reservations"):
        docs._run_capability_session(
            CreateConfig(repo="example/library"),
            StageState(tmp_path / "state"),
            tmp_path,
            tmp_path / "capability.json",
            "Write a capability document",
            "writer.jsonl",
        )
