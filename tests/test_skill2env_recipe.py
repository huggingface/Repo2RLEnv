from __future__ import annotations

import json
import tomllib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from repo2rlenv.emitter.bundle import inspect_bundle
from repo2rlenv.pipelines.recipes.catalog import get_recipe
from repo2rlenv.pipelines.recipes.skill2env import recipe
from repo2rlenv.pipelines.recipes.skill2env.pipeline import Skill2EnvPipeline
from repo2rlenv.pipelines.recipes.skill2env.source import load_skills
from repo2rlenv.pipelines.recipes.terminal.draft import emit_draft
from repo2rlenv.spec.input import SkillSource


@pytest.fixture
def skill(tmp_path):
    p = tmp_path / "skills" / "group" / "summaries"
    p.mkdir(parents=True)
    (p / "SKILL.md").write_text("# Logs\nSummarize a directory of daily log files.")
    (p / "references").mkdir()
    (p / "references" / "example.md").write_text("Count each distinct row once.")
    (p / ".env").write_text("PRIVATE=secret")
    (p / "helper.sh").write_text("never load executable content")
    (tmp_path / "skillhub_source_licenses.csv").write_text(
        "local_path,license\nSkillHub/skills/group/summaries/SKILL.md,MIT\n"
    )
    return p


def test_scoped_skill_input_and_deduplication(tmp_path, skill):
    other = tmp_path / "skills" / "z"
    other.mkdir()
    (other / "SKILL.md").write_bytes((skill / "SKILL.md").read_bytes())
    (seed,) = load_skills(SkillSource(path=tmp_path), limit=3)
    assert seed["content_license"] == "MIT"
    assert set(seed["documents"]) == {"SKILL.md", "references/example.md"}
    assert str(tmp_path) not in json.dumps(seed)
    assert [seed] == load_skills(
        SkillSource(path=tmp_path, include=["skills/group/summaries"]), limit=1
    )
    (skill / "references/example.md").write_text("Use the maximum counter per day.")
    (second,) = load_skills(SkillSource(path=skill), limit=1)
    assert second["source"] != seed["source"]
    assert second["content_license"] == "NOASSERTION"


@pytest.mark.parametrize("path", ["../other", "/absolute", "skills/group/summaries/helper.sh"])
def test_refuse_other_files_and_outside_paths(tmp_path, skill, path):
    with pytest.raises(ValueError):
        load_skills(SkillSource(path=tmp_path, include=[path]), limit=1)


def test_no_links_to_unreviewed_files(skill):
    link = skill / "references/more.md"
    try:
        link.symlink_to(skill / ".env")
    except OSError:
        pytest.skip("symlink creation not permitted")
    with pytest.raises(ValueError, match="symbolic links"):
        load_skills(SkillSource(path=skill), limit=1)


@pytest.mark.parametrize("bad", ["", "x" * 65537, "read\x00me", "sk-" + "a" * 40])
def test_reject_invalid_or_sensitive_source(skill, bad):
    (skill / "SKILL.md").write_text(bad)
    with pytest.raises(ValueError):
        load_skills(SkillSource(path=skill), limit=1)


def plan(skill, monkeypatch, workflows):
    def fake(model, **request):
        assert "SKILL.md" in request["user"]
        assert "never load" not in request["user"]
        return SimpleNamespace(content=json.dumps({"workflows": workflows}))

    monkeypatch.setattr(recipe, "metered_complete", fake)
    return recipe.design(
        load_skills(SkillSource(path=skill), limit=1)[0],
        model=None,
        ledger=None,
        receipt=None,
        operation_id="unit",
        resume=False,
        sampling_seed=24,
    )


def test_reproducible_sampler_drops_unselected_fallbacks(skill, monkeypatch):
    candidate = {
        "name": "aggregate",
        "summary": "Summarize logs",
        "scenario": "rollover",
        "skill_method": "deduplicate",
        "assets": ["logs"],
        "complications": ["duplicates"],
        "oracle_plan": "group",
        "verifier_strategy": "compare counts",
        "axis_pool": [
            {"archetype": key, "primary_verifier_pattern": "exact_state", "persona": "analyst"}
            for key in ("data_query", "repair_debug")
        ],
    }
    design = plan(skill, monkeypatch, [candidate])
    assert design == plan(skill, monkeypatch, [candidate])
    assert set(design.preferences) == {
        "archetype",
        "persona",
        "primary_verifier_pattern",
        "complexity",
        "expertise",
        "tone",
    }
    assert design.preferences["archetype"] in {"data_query", "repair_debug"}
    assert plan(skill, monkeypatch, []).filtered_reason
    with pytest.raises(ValidationError):
        plan(skill, monkeypatch, [{**candidate, "axis_pool": []}])


@pytest.fixture
def draft():
    return dict(
        environment_setup="",
        environment_files=[dict(path="events.txt", content="one\none\n", executable=False)],
        instruction="Write the number of distinct lines of events.txt to /workspace/count.txt.",
        tests_python="\n".join(f"def test_check_{i}():\n    assert {i} == {i}" for i in range(5)),
        weights=[dict(name=f"test_check_{i}", weight=0.2) for i in range(5)],
        solution_shell="#!/bin/bash\nsort -u events.txt | wc -l > count.txt\n",
        self_review="Only a fixture for the bundle writer.",
        rubric={
            "must_do": ["Count distinct lines."],
            "must_avoid": ["Do not count duplicates twice."],
            "best_practice": ["Stream large logs."],
        },
    )


def test_private_rubric_and_pinned_bundle(draft, tmp_path):
    task = emit_draft(
        recipe.SkillDraft.model_validate(draft),
        tmp_path,
        name="skill2env-example",
        org="tests",
        recipe=get_recipe("skill2env"),
        lineage={},
        timeout_sec=60,
        agent_user="user",
    )
    rubric = (task / "tests/rubric.md").read_text()
    assert [line for line in rubric.splitlines() if line.startswith("##")] == [
        "## Must-do",
        "## Must-avoid",
        "## Best-practice",
    ]
    assert "Stream large logs." not in (task / "instruction.md").read_text()
    assert not (task / "environment/rubric.md").exists()
    assert inspect_bundle(task)["integrity_passed"]
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["agent"]["network_mode"] == "no-network"
    assert config["metadata"]["repo2env"]["recipe"] == "skill2env"
    (task / "tests/rubric.md").write_text("tampered")
    assert not inspect_bundle(task)["integrity_passed"]


@pytest.mark.parametrize(
    "path",
    [
        "tests/payload",
        "rubric.md",
        "../secret",
        "workspace/report.csv",
        "solution.py",
        ".env.local",
        "SKILL.md",
    ],
)
def test_private_artifacts_cannot_be_learner_assets(draft, path):
    draft["environment_files"][0]["path"] = path
    with pytest.raises(ValidationError):
        recipe.SkillDraft.model_validate(draft)


def test_reject_setup_and_empty_rubric(draft):
    with pytest.raises(ValidationError):
        recipe.SkillDraft.model_validate({**draft, "environment_setup": "RUN echo unsupported"})
    draft["rubric"]["best_practice"] = []
    with pytest.raises(ValidationError):
        recipe.SkillDraft.model_validate(draft)


def test_no_model_or_worker_does_not_start(skill):
    spec = SimpleNamespace(
        pipeline=SimpleNamespace(recipe="skill2env"),
        source=SkillSource(path=skill),
        execution=None,
        llm=None,
    )
    with pytest.raises(ValueError, match="remote worker"):
        Skill2EnvPipeline(spec, options=None)


def test_input_hashes_use_exact_utf8_fixture_bytes(draft):
    import hashlib

    content = "東京\r\nMontréal\n"
    draft["environment_files"][0]["content"] = content
    draft["tests_python"] += "\n# Read /tests/fixture_sha256.json\n"
    assets = recipe.SkillDraft.model_validate(draft).verifier_assets()
    assert json.loads(assets["fixture_sha256.json"]) == {
        "events.txt": hashlib.sha256(content.encode("utf-8")).hexdigest()
    }
    draft["tests_python"] += "\nexpected_sha256 = '" + "a" * 64 + "'\n"
    with pytest.raises(ValidationError, match="Do not guess"):
        recipe.SkillDraft.model_validate(draft)


def test_full_control_evidence_required(draft, tmp_path):
    author = recipe.SkillDraft.model_validate(draft)
    nop = tmp_path / "nop" / "result.json"
    oracle = tmp_path / "oracle" / "result.json"
    for trial in (nop, oracle):
        (trial.parent / "verifier").mkdir(parents=True)
    statuses = {f"test_outputs::{w.name}": "passed" for w in author.weights}
    passing = {"passed": True, "returncode": 0, "statuses": statuses}
    failing = {
        "passed": False,
        "returncode": 1,
        "statuses": {**statuses, "test_outputs::test_check_0": "failed"},
    }
    ref = oracle.parent / "verifier/result.json"
    ref.write_text(json.dumps(passing))
    report = nop.parent / "verifier/result.json"
    with pytest.raises(ValueError, match="nop"):
        author.validate_controls(nop, oracle)
    for bad in (
        {"passed": False, "reason": "timeout"},
        {**failing, "returncode": 2},
        {**failing, "statuses": {"test_outputs::test_check_0": "failed"}},
        {**failing, "statuses": {**statuses, "test_outputs::test_check_0": "error"}},
        {**failing, "statuses": statuses},
        passing,
    ):
        report.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="nop"):
            author.validate_controls(nop, oracle)
    report.write_text(json.dumps(failing))
    author.validate_controls(nop, oracle)
    ref.write_text(json.dumps(failing))
    with pytest.raises(ValueError, match="oracle"):
        author.validate_controls(nop, oracle)


def test_cli_retries_invalid_controls_and_resumes_once(skill, draft, tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from pathlib import Path

    import yaml

    from repo2rlenv.campaigns.budget import BudgetLedger
    from repo2rlenv.cli import main
    from repo2rlenv.execution.harbor import TrialEvidence
    from repo2rlenv.pipelines.recipes.terminal import runner

    monkeypatch.setenv("REPO2RLENV_USAGE", "0")
    example = Path(__file__).parents[1] / "examples" / "owned-skill2env.yaml"
    config = yaml.safe_load(example.read_text())
    config["source"]["path"] = str(skill)
    config["output"]["destination"] = str(tmp_path / "exports")
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    ledger = BudgetLedger(campaign / "budget.sqlite3", limit_usd="10")
    receipt = campaign / "worker.json"
    receipt.write_text(
        json.dumps(
            {
                "state": "running",
                "ledger": str(ledger.path),
                "worker_id": "unit",
                "spec": {"provider": "daytona", "timeout_sec": 3600},
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
    )
    config["execution"].update(campaign_dir=str(campaign), worker_receipt=str(receipt))
    config_file = tmp_path / "example.yaml"
    config_file.write_text(yaml.safe_dump(config))
    for name in (
        "check_runtime_wheel",
        "prepare_docker",
        "runtime_python",
        "install_runtime",
        "connect_worker",
    ):
        monkeypatch.setattr(runner, name, lambda *args: "unit")

    def design(seed, **kwargs):
        return recipe.Design(
            workflow=None, preferences={"archetype": "data_query"}, documents=seed["documents"]
        )

    requests = []

    def author(model, **kwargs):
        assert "rubric" in kwargs["response_schema"]["required"]
        requests.append(json.loads(kwargs["user"]))
        return SimpleNamespace(content=json.dumps(draft))

    def trial(worker, task, output, *, agent, **kwargs):
        (output / "verifier").mkdir(parents=True)
        passed = agent == "oracle"
        statuses = {w["name"]: "passed" for w in draft["weights"]}
        if not passed:
            statuses["test_check_0"] = "failed"
        report = {"passed": passed, "returncode": 0 if passed else 1, "statuses": statuses}
        if not passed and len(requests) == 1:
            report = {"passed": False, "reason": "timeout"}
        (output / "verifier/result.json").write_text(json.dumps(report))
        return TrialEvidence(float(passed), None, output / "result.json", None)

    monkeypatch.setattr(recipe, "design", design)
    monkeypatch.setattr(runner, "metered_complete", author)
    monkeypatch.setattr(runner, "run_trial", trial)
    args = ["generate", "--config", str(config_file), "--json"]
    assert main(args) == 0
    assert "invalid_controls" in requests[1]["feedback"][0]
    (task,) = (tmp_path / "exports").glob("*/task.toml")
    assert (
        tomllib.loads(task.read_text())["metadata"]["repo2env"]["requested_axes"]["archetype"]
        == "data_query"
    )
    receipt.unlink()
    assert main([*args, "--resume"]) == 0
    assert len(requests) == 2
