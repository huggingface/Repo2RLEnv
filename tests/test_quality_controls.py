from __future__ import annotations

import json

import pytest

from repo2rlenv.cli import main
from repo2rlenv.emitter import HarborTask, write_harbor_task
from repo2rlenv.quality.controls import control_report
from repo2rlenv.quality.loop.artifacts import parse_task

pytest.importorskip("harbor")


@pytest.fixture
def controls(tmp_path):
    task = write_harbor_task(
        HarborTask(
            name="example",
            org="tests",
            description="Example",
            instruction="Add one.",
            oracle_diff="",
            repo2env={},
            environment_dockerfile="FROM python:3.12-slim\n",
            test_script="#!/bin/bash\nexit 0\n",
        ),
        tmp_path / "dataset",
    )
    checksum = parse_task(task).checksum
    for agent, reward in [("oracle", 1), ("nop", 0)]:
        trial = tmp_path / agent / "trial"
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(
            json.dumps(
                {
                    "task_name": "tests/example",
                    "task_checksum": checksum,
                    "config": {"agent": {"name": agent}},
                    "finished_at": "2026-01-01T00:00:00Z",
                    "verifier_result": {"rewards": {"reward": reward}},
                }
            )
        )
    return task, tmp_path / "oracle", tmp_path / "nop"


def test_controls_cli(controls, capsys):
    task, oracle, nop = controls
    argv = ["quality", "controls", str(task.parent), "--oracle", str(oracle), "--nop", str(nop)]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["failed"] == 0
    (task / "instruction.md").write_text("New revision")
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["tasks"][0]["reason"] == "oracle_checksum_mismatch"


@pytest.mark.parametrize("agent", ["oracle", "nop"])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (None, "missing"),
        ({"finished_at": None}, "unfinished"),
        ({"exception_info": {"exception_type": "Timeout"}}, "execution_error"),
        ({"step_results": [{"exception_info": {"exception_type": "Timeout"}}]}, "execution_error"),
        ({"verifier_result": {"rewards": {"reward": 0.5}}}, "unexpected_reward"),
        ({"task_checksum": "old"}, "checksum_mismatch"),
        ({"config": {"agent": {"name": "solver"}}}, "wrong_agent"),
        ({"verifier_result": None}, "invalid_result"),
    ],
)
def test_failing_controls(controls, agent, change, reason):
    task, oracle, nop = controls
    path = (oracle if agent == "oracle" else nop) / "trial/result.json"
    if change is None:
        path.unlink()
    else:
        path.write_text(json.dumps(json.loads(path.read_text()) | change))
    report = control_report(task, oracle, nop)
    assert report["failed"] == 1
    assert report["tasks"][0]["reason"] == f"{agent}_{reason}"


def test_alternative_controls_report_both_mismatches(controls, capsys):
    task, oracle, nop = controls
    for job, agent in [(oracle, "probes:Wrap"), (nop, "probes:Optimize")]:
        path = job / "trial/result.json"
        trial = json.loads(path.read_text())
        trial["config"]["agent"] = {"name": None, "import_path": agent}
        directory = job.parent / agent.split(":")[1] / "trial"
        directory.mkdir(parents=True)
        (directory / "result.json").write_text(json.dumps(trial))
    argv = [
        "quality",
        "controls",
        str(task),
        "--oracle",
        str(oracle),
        "--nop",
        str(nop),
        "--control",
        "error-only",
        "probes:Wrap",
        "0",
        str(oracle.parent / "Wrap"),
        "--control",
        "optimization",
        "probes:Optimize",
        "1",
        str(oracle.parent / "Optimize"),
    ]
    assert main(argv) == 1
    row = json.loads(capsys.readouterr().out)["tasks"][0]
    assert row["failures"] == [
        {"reason": "error-only_unexpected_reward", "trial": "trial", "expected": 0, "actual": 1},
        {"reason": "optimization_unexpected_reward", "trial": "trial", "expected": 1, "actual": 0},
    ]
    argv[10], argv[15] = "1", "0"
    assert main(argv) == 0


@pytest.mark.parametrize(("label", "expected"), [("oracle", "1"), ("probe", "0.5")])
def test_invalid_extra_control(controls, label, expected):
    with pytest.raises(ValueError, match="unique control"):
        control_report(*controls, extra=[[label, "agent", expected, "job"]])
