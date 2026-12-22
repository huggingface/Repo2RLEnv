"""Plan skill-specific workflows, sample NVIDIA's axes, then grade observable work."""

from __future__ import annotations

import hashlib
import json
import random
import re
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from repo2rlenv.campaigns.llm import metered_complete
from repo2rlenv.pipelines.recipes.skill2env import axes
from repo2rlenv.pipelines.recipes.terminal.draft import TerminalDraft

Label = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
Criterion = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=8, max_length=500, pattern=r"^[^\r\n]+$"),
]
Criteria = Annotated[list[Criterion], Field(min_length=1, max_length=3)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Combination(_Record):
    archetype: Label
    primary_verifier_pattern: Label
    persona: Label


class Workflow(_Record):
    name: str
    summary: str
    scenario: str
    skill_method: str
    assets: list[str]
    complications: list[str]
    oracle_plan: str
    verifier_strategy: str
    axis_pool: list[Combination] = Field(min_length=1, max_length=4)


class Plan(_Record):
    workflows: list[Workflow] = Field(max_length=2)


class Design(_Record):
    workflow: Workflow | None
    preferences: dict[str, str]
    documents: dict[str, str]
    filtered_reason: str | None = None


class Rubric(_Record):
    must_do: Criteria
    must_avoid: Criteria
    best_practice: Criteria

    def markdown(self) -> str:
        sections = []
        for heading, lines in (
            ("Must-do", self.must_do),
            ("Must-avoid", self.must_avoid),
            ("Best-practice", self.best_practice),
        ):
            sections.append(f"## {heading}\n" + "\n".join(f"- {item}" for item in lines))
        return "\n\n".join(sections) + "\n"


class _TestReport(_Record):
    passed: bool
    returncode: int
    statuses: dict[str, Literal["passed", "failed"]]


class SkillDraft(TerminalDraft):
    rubric: Rubric

    def validate_controls(self, baseline: Path, oracle: Path) -> None:
        """A zero from a broken verifier or an incomplete test run is inconclusive."""
        expected = {weight.name for weight in self.weights}
        for role, trial in (("nop", baseline), ("oracle", oracle)):
            try:
                data = (trial.parent / "verifier" / "result.json").read_bytes()
                report = _TestReport.model_validate_json(data, strict=True)
            except (OSError, ValueError) as exc:
                raise ValueError(
                    f"{role} lacks a complete pytest report. Ensure tests collect and run "
                    "even when the learner has produced no outputs."
                ) from exc
            observed = {key.rsplit("::", 1)[-1].split("[", 1)[0] for key in report.statuses}
            passed = role == "oracle"
            if (
                observed != expected
                or report.passed != passed
                or report.returncode != (0 if passed else 1)
                or all(status == "passed" for status in report.statuses.values()) != passed
            ):
                raise ValueError(
                    f"{role} must run the full test inventory. Expect at least one failed "
                    "test on the untouched workspace and every test passing for the reference."
                )

    @model_validator(mode="after")
    def private_material(self):
        if self.environment_setup.strip():
            raise ValueError("Use the fixed base with no environment_setup commands")
        if not self.environment_files:
            raise ValueError("Provide an inspectable initial state")
        reserved = {
            "tests",
            "solution",
            "solution.py",
            "solve.sh",
            "oracle.py",
            "test_outputs.py",
            "test.sh",
            "rubric.md",
            "task.toml",
            "instruction.md",
            "skill.md",
            "creator-result.json",
            ".dockerignore",
            "reward.txt",
            "reward.json",
        }
        for item in self.environment_files:
            parts = PurePosixPath(item.path.lower()).parts
            if parts[0] == "workspace":
                raise ValueError("Remove the workspace/ prefix. Paths are relative to /workspace.")
            if reserved.intersection(parts) or any(part.startswith(".env") for part in parts):
                raise ValueError("Private or reserved file in learner environment")
        if "sha256" in self.tests_python and re.search(r"\b[0-9a-fA-F]{64}\b", self.tests_python):
            raise ValueError(
                "Do not guess SHA-256 constants. Read /tests/fixture_sha256.json for original "
                "input digests or compute expected outputs independently."
            )
        return self

    def verifier_assets(self) -> dict[str, str]:
        assets = {"rubric.md": self.rubric.markdown()}
        if "/tests/fixture_sha256.json" in self.tests_python:
            digests = {
                item.path: hashlib.sha256(item.content.encode("utf-8")).hexdigest()
                for item in self.environment_files
            }
            assets["fixture_sha256.json"] = json.dumps(digests, sort_keys=True) + "\n"
        return assets


def prompt(name: str) -> str:
    return files(__package__).joinpath(name + ".md").read_text(encoding="utf-8")


def design(seed, *, model, ledger, receipt, operation_id, resume, sampling_seed):
    vocabulary = {
        "archetypes": axes.ARCHETYPE_EXAMPLES,
        "primary_verifier_patterns": axes.PRIMARY_VERIFIER_PATTERN_EXAMPLES,
        "personas": axes.PERSONA_EXAMPLES,
    }
    response = metered_complete(
        model,
        ledger=ledger,
        receipt=receipt,
        operation_id=operation_id,
        resume=resume,
        reservation_usd="0.75",
        max_tokens=6000,
        system=prompt("planner") + "\n" + json.dumps(vocabulary),
        user=json.dumps(seed["documents"], ensure_ascii=False),
        response_schema=Plan.model_json_schema(),
    )
    plan = Plan.model_validate_json(response.content)
    if not plan.workflows:
        return Design(
            workflow=None,
            preferences={},
            documents={},
            filtered_reason="No feasible offline workflow",
        )
    workflow = plan.workflows[0]
    rng = random.Random(f"{sampling_seed}:{seed['source']}")
    preference = axes.sample_axes([item.model_dump() for item in workflow.axis_pool], rng=rng)
    return Design(
        workflow=workflow,
        preferences=preference,
        documents=seed["documents"],
    )


def metadata(design: Design) -> dict:
    return {"requested_axes": design.preferences, "rubric": "tests/rubric.md"}
