from __future__ import annotations

import json

import pytest

from repo2rlenv.cli import main
from repo2rlenv.emitter import HarborTask, write_harbor_task
from repo2rlenv.quality.loop.artifacts import parse_task
from repo2rlenv.quality.screen import screen_report

pytest.importorskip("harbor")


def _task(root, name):
    task = write_harbor_task(
        HarborTask(
            name=name,
            org="tests",
            description="Example",
            instruction=f"Fix {name}.",
            oracle_diff="",
            repo2env={},
            environment_dockerfile="FROM python:3.12-slim\n",
            test_script="#!/bin/bash\nexit 0\n",
        ),
        root,
    )
    return parse_task(task).checksum


@pytest.fixture
def screen(tmp_path):
    dataset = tmp_path / "dataset"
    checksums = {name: _task(dataset, name) for name in ["alpha", "beta"]}
    count = 0

    def trial(job, task, *, reward=1.0, model="m", checksum=None, **change):
        nonlocal count
        count += 1
        record = {
            "id": f"id-{count}",
            "task_name": f"tests/{task}",
            "task_checksum": checksum or checksums.get(task, "other"),
            "config": {"agent": {"name": "claude-code", "model_name": model, "kwargs": {}}},
            "finished_at": "2026-01-01T00:00:00Z",
            "agent_result": {"cost_usd": 0.25},
            "verifier_result": {"rewards": {"reward": reward}},
        }
        record.update(change)
        path = tmp_path / job / f"{task}__{count}"
        path.mkdir(parents=True)
        (path / "result.json").write_text(json.dumps(record))
        return path

    return dataset, tmp_path, trial


def test_counts_each_outcome_and_keeps_errors_visible(screen):
    dataset, root, trial = screen
    trial("job", "alpha")
    unsolved = trial("job", "alpha", reward=0.0)
    timeout = trial("job", "alpha", exception_info={"exception_type": "AgentTimeoutError"})
    trial(
        "job", "alpha", step_results=[{"exception_info": {"exception_type": "ApiRateLimitError"}}]
    )
    trial("job", "alpha", finished_at=None, agent_result=None)
    trial("job", "alpha", verifier_result=None, agent_result={"cost_usd": None})
    trial("job", "alpha", reward=float("nan"))
    trial("job", "alpha", reward_valid=False)
    exited = trial("job", "alpha")
    (exited / "agent").mkdir()
    (exited / "agent/exit-code.txt").write_text("2")

    report = screen_report(dataset, [root / "job"])

    (group,) = report["groups"]
    assert (group["attempts"], group["solved"], group["unsolved"], group["ungraded"]) == (
        9,
        1,
        1,
        7,
    )
    assert group["ungraded_reasons"] == {
        "AgentTimeoutError": 1,
        "ApiRateLimitError": 1,
        "unfinished": 1,
        "invalid_result": 3,
        "agent_exit_code": 1,
    }
    assert group["unsolved_trials"] == [str(unsolved)]
    assert str(timeout) in group["ungraded_trials"]
    assert (group["cost_usd"], group["costed_attempts"]) == (1.75, 7)
    assert group["current"] is True
    assert report["unscreened"] == ["tests/beta"]
    assert (report["attempts"], report["cost_usd"]) == (9, 1.75)


def test_groups_by_solver_and_task_revision(screen):
    dataset, root, trial = screen
    trial("one", "alpha", model="a")
    trial("two", "alpha", model="b", reward=0.0)
    trial("two", "alpha", model="b")
    trial(
        "two",
        "alpha",
        config={"agent": {"name": "claude-code", "model_name": "b", "kwargs": {"max_turns": 3}}},
    )
    trial("two", "beta", checksum="stale", agent_result={})
    trial("two", "gamma")

    report = screen_report(dataset, [root / "one", root / "two"])

    rows = [
        (g["task"], g["solver"]["model"], g["current"], g["attempts"], g["solved"])
        for g in report["groups"]
    ]
    assert rows == [
        ("tests/alpha", "a", True, 1, 1),
        ("tests/alpha", "b", True, 2, 1),
        ("tests/alpha", "b", True, 1, 1),
        ("tests/beta", "m", False, 1, 1),
    ]
    assert report["groups"][3]["cost_usd"] is None
    assert report["unscreened"] == ["tests/beta"]
    assert report["unmatched_trials"] == 1


def test_success_reward_sets_the_solved_threshold(screen):
    dataset, root, trial = screen
    trial("job", "alpha", reward=0.5)
    trial("job", "alpha", reward=0.4)
    (group,) = screen_report(dataset, [root / "job"], success_reward=0.5)["groups"]
    assert (group["solved"], group["unsolved"]) == (1, 1)
    with pytest.raises(ValueError, match="finite"):
        screen_report(dataset, [root / "job"], success_reward=float("inf"))


def test_rejects_repeated_jobs_and_trials(screen):
    dataset, root, trial = screen
    path = trial("job", "alpha")
    with pytest.raises(ValueError, match="once"):
        screen_report(dataset, [root / "job", root / "job/../job"])
    copy = root / "copy" / path.name
    copy.mkdir(parents=True)
    (copy / "result.json").write_text((path / "result.json").read_text())
    with pytest.raises(ValueError, match="more than once"):
        screen_report(dataset, [root / "job", root / "copy"])


def test_screen_cli(screen, capsys):
    dataset, root, trial = screen
    trial("job", "alpha", reward=0.0)
    assert main(["quality", "screen", str(dataset), str(root / "job")]) == 0
    assert json.loads(capsys.readouterr().out)["unsolved"] == 1
    assert main(["quality", "screen", str(root / "job"), str(root / "job")]) == 1
    assert "error" in json.loads(capsys.readouterr().out)
    assert main(["quality", "screen", str(dataset), str(root / "missing")]) == 1
    assert "Expected a Harbor job directory" in json.loads(capsys.readouterr().out)["error"]
    args = ["quality", "screen", str(dataset), str(root / "job"), "--ignore-kwarg", "config"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["ignored_kwargs"] == ["config"]


def test_ignored_kwargs_merge_attempts_that_differ_only_in_them(screen):
    dataset, root, trial = screen
    for path, effort in (("/run/1", "max"), ("/run/2", "max"), ("/run/3", "low")):
        agent = {"name": "codex", "model_name": "m", "kwargs": {"config": path, "effort": effort}}
        trial("one", "alpha", config={"agent": agent})

    split = screen_report(dataset, [root / "one"])
    merged = screen_report(dataset, [root / "one"], ignore_kwargs=frozenset({"config"}))

    assert [g["attempts"] for g in split["groups"]] == [1, 1, 1]
    assert sorted(g["attempts"] for g in merged["groups"]) == [1, 2]
    assert (split["ignored_kwargs"], merged["ignored_kwargs"]) == ([], ["config"])


def test_multistep_costs_count_each_attempt_once(screen):
    dataset, root, trial = screen
    steps = [
        {"agent_result": {"cost_usd": 0.5}},
        {"agent_result": None},
        {"agent_result": {"cost_usd": 0.25}},
    ]
    trial("job", "alpha", agent_result=None, step_results=steps)
    trial("job", "alpha", agent_result={"cost_usd": 0.0}, step_results=steps)
    trial("job", "alpha", agent_result=None, step_results=[{"agent_result": {}}])
    report = screen_report(dataset, [root / "job"])
    (group,) = report["groups"]
    for row in (report, group):
        assert row["cost_usd"] == 0.75
        assert row["costed_attempts"] == 2


def test_invalid_cost_metadata_does_not_discard_a_reward(screen):
    dataset, root, trial = screen
    trial("job", "alpha", agent_result="malformed")
    report = screen_report(dataset, [root / "job"])
    assert report["solved"] == 1
    assert report["cost_usd"] is None
