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


@pytest.mark.parametrize(
    ("label", "expected"), [("oracle", "1"), ("oracle", "unresolved"), ("probe", "0.5")]
)
def test_invalid_extra_control(controls, label, expected):
    with pytest.raises(ValueError, match="unique control"):
        control_report(*controls, extra=[[label, "agent", expected, "job"]])


def _second_task(controls, tmp_path):
    task, oracle, nop = controls
    other = write_harbor_task(
        HarborTask(
            name="other",
            org="tests",
            description="Other",
            instruction="Add two.",
            oracle_diff="",
            repo2env={},
            environment_dockerfile="FROM python:3.12-slim\n",
            test_script="#!/bin/bash\nexit 0\n",
        ),
        task.parent,
    )
    checksum = parse_task(other).checksum
    for job, reward in [(oracle, 1), (nop, 0)]:
        trial = json.loads((job / "trial/result.json").read_text())
        trial.update(task_name="tests/other", task_checksum=checksum)
        trial["verifier_result"]["rewards"]["reward"] = reward
        (job / "other").mkdir()
        (job / "other/result.json").write_text(json.dumps(trial))
    return task, other, oracle, nop


def _probe(tmp_path, name, task, reward, *, details=None, trial_name="trial"):
    trial = tmp_path / name / trial_name
    trial.mkdir(parents=True)
    if details is not None:
        (trial / "verifier").mkdir()
        (trial / "verifier/reward-details.json").write_text(json.dumps(details))
    (trial / "result.json").write_text(
        json.dumps(
            {
                "task_name": task.name,
                "task_checksum": task.checksum,
                "config": {"agent": {"import_path": f"probes:{name}"}},
                "finished_at": "2026-01-01T00:00:00Z",
                "verifier_result": {"rewards": {"reward": reward}},
            }
        )
    )
    return str(tmp_path / name)


def test_targeted_controls_apply_only_to_their_task(controls, tmp_path):
    first, second, oracle, nop = _second_task(controls, tmp_path)
    one, two = parse_task(first), parse_task(second)
    extra = [
        ["error-only", "probes:Wrap", "0", _probe(tmp_path, "Wrap", one, 0)],
        ["alias", "probes:Alias", "1", _probe(tmp_path, "Alias", two, 0)],
    ]
    report = control_report(
        first.parent,
        oracle,
        nop,
        extra=extra,
        targets=[["error-only", one.name, one.checksum], ["alias", two.name, two.checksum]],
    )
    rows = {row["task"]: row for row in report["tasks"]}
    assert report["failed"] == 1
    assert rows["tests/example"]["controls"] == ["oracle", "nop", "error-only"]
    assert rows["tests/example"]["failures"] == []
    assert rows["tests/other"]["controls"] == ["oracle", "nop", "alias"]
    assert rows["tests/other"]["failures"] == [
        {"reason": "alias_unexpected_reward", "trial": "trial", "expected": 1, "actual": 0}
    ]


def test_targets_keep_oracle_and_nop_required(controls, tmp_path):
    first, _, oracle, nop = _second_task(controls, tmp_path)
    one = parse_task(first)
    (nop / "other/result.json").unlink()
    report = control_report(
        first.parent,
        oracle,
        nop,
        extra=[["error-only", "probes:Wrap", "0", _probe(tmp_path, "Wrap", one, 0)]],
        targets=[["error-only", one.name, one.checksum]],
    )
    assert {row["task"]: row["reason"] for row in report["tasks"]} == {
        "tests/example": None,
        "tests/other": "nop_missing",
    }


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (["oracle", "tests/example", None], "not an additional --control"),
        (["missing", "tests/example", None], "not an additional --control"),
        (["error-only", "tests/unknown", None], "unknown task: tests/unknown"),
        (["error-only", "tests/example", "old"], "checksum old, but the dataset has"),
    ],
)
def test_invalid_targets(controls, tmp_path, target, message):
    task, oracle, nop = controls
    parsed = parse_task(task)
    target = [*target[:2], target[2] or parsed.checksum]
    with pytest.raises(ValueError, match=message):
        control_report(
            task,
            oracle,
            nop,
            extra=[["error-only", "probes:Wrap", "0", _probe(tmp_path, "Wrap", parsed, 0)]],
            targets=[target],
        )


def test_duplicate_target(controls, tmp_path, capsys):
    task, oracle, nop = controls
    parsed = parse_task(task)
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
        _probe(tmp_path, "Wrap", parsed, 0),
        *["--target", "error-only", parsed.name, parsed.checksum] * 2,
    ]
    assert main(argv) == 1
    assert (
        "Duplicate target for control 'error-only'" in json.loads(capsys.readouterr().out)["error"]
    )


def _unresolved(controls, tmp_path, trials):
    task, oracle, nop = controls
    parsed = parse_task(task)
    for index, (reward, details) in enumerate(trials):
        job = _probe(tmp_path, "Partial", parsed, reward, details=details, trial_name=f"t{index}")
    return control_report(
        task, oracle, nop, extra=[["partial", "probes:Partial", "unresolved", job]]
    )


def test_unresolved_control_uses_verifier_flag_and_keeps_rewards(controls, tmp_path):
    report = _unresolved(
        controls,
        tmp_path,
        [
            (0.2, {"reward": 0.2, "resolved": False}),
            (0.8, {"reward": 0.8, "resolved": False}),
            (1.0, {"reward": 1.0, "resolved": True}),
        ],
    )
    row = report["tasks"][0]
    assert report["failed"] == 1
    assert row["failures"] == [
        {
            "reason": "partial_unexpected_resolved",
            "trial": "t2",
            "expected": "unresolved",
            "actual": 1.0,
        }
    ]
    assert row["unresolved_rewards"] == [
        {"control": "partial", "trial": "t0", "reward": 0.2},
        {"control": "partial", "trial": "t1", "reward": 0.8},
        {"control": "partial", "trial": "t2", "reward": 1.0},
    ]


@pytest.mark.parametrize(
    ("reward", "details", "reason"),
    [
        (0, None, None),
        (0.8, {"reward": 0.8}, "partial_unknown_resolution"),
        (0.5, None, "partial_unknown_resolution"),
        (1, None, "partial_unexpected_resolved"),
        (0.2, {"resolved": "false"}, "partial_invalid_result"),
        (float("nan"), {"resolved": False}, "partial_invalid_result"),
    ],
)
def test_unresolved_control_without_a_usable_flag(controls, tmp_path, reward, details, reason):
    report = _unresolved(controls, tmp_path, [(reward, details)])
    assert report["tasks"][0]["reason"] == reason


def test_unresolved_control_still_checks_the_trial(controls, tmp_path):
    task, oracle, nop = controls
    parsed = parse_task(task)
    job = _probe(tmp_path, "Partial", parsed, 0.2, details={"resolved": False})
    path = tmp_path / "Partial/trial/result.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"task_checksum": "old"}))
    report = control_report(
        task, oracle, nop, extra=[["partial", "probes:Partial", "unresolved", job]]
    )
    assert report["tasks"][0]["reason"] == "partial_checksum_mismatch"
    assert "unresolved_rewards" not in report["tasks"][0]
