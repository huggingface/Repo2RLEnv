"""Check a declared requirement-to-test mapping against Harbor's step order."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints

from repo2rlenv.quality.loop.models import Record

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Requirement(Record):
    id: Text
    text: Text


class Retirement(Record):
    requirement: Text
    reason: Text


class Check(Record):
    id: Text
    requirement: Text | None = None
    test_class: Literal[
        "fail_to_pass", "pass_to_pass", "regression", "compatibility", "integration", "edge_case"
    ]
    origin: Text
    mandatory: StrictBool
    fails_before: StrictBool


class Step(Record):
    name: Text
    requirements: list[Requirement] = Field(default_factory=list)
    tests: list[Check] = Field(default_factory=list)
    carry: list[Text] = Field(default_factory=list)
    retired: list[Retirement] = Field(default_factory=list)


class Coverage(Record):
    steps: list[Step]


class StepResult(Record):
    name: Text
    tests: dict[str, Literal["PASSED", "FAILED", "ERROR", "SKIPPED"]]


class Results(Record):
    steps: list[StepResult]


def _first_failures(rows: list[dict], results: Path) -> dict:
    steps = Results.model_validate_json(results.read_bytes()).steps
    if [step.name for step in steps] != [row["step"] for row in rows]:
        raise ValueError("Results must list each named Harbor step once, in task order")

    passed = set()
    failures = {}
    for row, step in zip(rows, steps, strict=True):
        gates = {gate for ids in row["coverage"].values() for gate in ids}
        if gates != set(step.tests):
            raise ValueError(
                f"{step.name}: missing results {sorted(gates - step.tests.keys())}, "
                f"unexpected results {sorted(step.tests.keys() - gates)}"
            )
        for requirement, ids in row["coverage"].items():
            failed = {gate: step.tests[gate] for gate in ids if step.tests[gate] != "PASSED"}
            if not failed:
                passed.add(requirement)
            elif requirement not in failures:
                failures[requirement] = {
                    "step": step.name,
                    "tests": failed,
                    "regression": requirement in passed,
                }
    return failures


def step_coverage(task: Path, mapping: Path, *, results: Path | None = None) -> dict:
    config = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))
    names = [step["name"] for step in config.get("steps", [])]
    steps = Coverage.model_validate_json(mapping.read_bytes()).steps
    if not names or len(set(names)) != len(names) or names != [s.name for s in steps]:
        raise ValueError("Coverage must list each named Harbor step once, in task order")

    requirements: dict[str, str] = {}
    tests: dict[str, Check] = {}
    active: set[str] = set()
    rows = []
    problems = []
    for step in steps:
        for retirement in step.retired:
            if retirement.requirement not in active:
                problems.append(
                    f"{step.name}: cannot retire inactive requirement {retirement.requirement}"
                )
            active.discard(retirement.requirement)

        expected = {t.id for t in tests.values() if t.mandatory and t.requirement in active}
        carried = set(step.carry)
        if len(carried) != len(step.carry):
            problems.append(f"{step.name}: duplicate carried test")
        for missing in sorted(expected - carried):
            problems.append(f"{step.name}: missing earlier gate {missing}")
        for unknown in sorted(carried - expected):
            problems.append(f"{step.name}: unknown or inactive gate {unknown}")

        for requirement in step.requirements:
            if requirement.id in requirements:
                problems.append(f"{step.name}: duplicate requirement {requirement.id}")
                continue
            requirements[requirement.id] = requirement.text
            active.add(requirement.id)

        gates = expected & carried
        for test in step.tests:
            if test.id in tests:
                problems.append(f"{step.name}: duplicate test {test.id}")
                continue
            tests[test.id] = test
            if test.requirement is None and test.test_class != "pass_to_pass":
                problems.append(f"{step.name}: {test.id} lacks a requirement")
            elif test.requirement is not None and test.requirement not in active:
                problems.append(
                    f"{step.name}: {test.id} references unknown or inactive requirement {test.requirement}"
                )
            if test.test_class in {"fail_to_pass", "regression"} and not test.fails_before:
                problems.append(f"{step.name}: {test.id} must fail before the reference")
            if test.test_class in {"pass_to_pass", "compatibility"} and test.fails_before:
                problems.append(f"{step.name}: {test.id} must pass before the reference")
            if test.mandatory:
                gates.add(test.id)

        coverage = {key: [] for key in sorted(active)}
        for gate in sorted(gates):
            key = tests[gate].requirement
            if key in active:
                coverage[key].append(gate)
        for key, ids in coverage.items():
            if not ids:
                problems.append(f"{step.name}: no mandatory test for {key}")
        if not gates:
            problems.append(f"{step.name}: no mandatory tests")
        rows.append(
            {
                "step": step.name,
                "coverage": coverage,
                "carried": sorted(expected & carried),
                "retired": [r.model_dump() for r in step.retired],
            }
        )
    report = {"requirements": requirements, "steps": rows, "problems": problems}
    if results is not None and not problems:
        report["first_failures"] = _first_failures(rows, results)
    return report
