"""ProgramGen must fail closed when its cloud isolation is unavailable."""

from __future__ import annotations

import json

import pytest

from repo2rlenv.execution.base import CommandResult
from repo2rlenv.pipelines.recipes.programgen.preflight import check_capabilities


class Worker:
    id = "remote-fixture"

    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []

    def exec(self, argv, *, timeout):
        self.calls.append((argv, timeout))
        name = (
            "landlock"
            if argv[:2] == ["docker", "run"]
            else "compose"
            if argv[:2] == ["docker", "compose"]
            else argv[0]
        )
        default = CommandResult(0, json.dumps({"abi": 3, "denies_unlisted_file": True}))
        return self.overrides.get(name, default)


def test_readiness_requires_all_isolation_checks():
    worker = Worker()
    report = check_capabilities(worker, image="python:3.12-slim")
    assert report.forward_ready and report.reverse_ready
    assert report.as_dict()["task_quality"] == "unverified"
    argv, timeout = worker.calls[-1]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert timeout == 180
    bubblewrap = next(argv for argv, _ in worker.calls if argv[0] == "bwrap")
    assert bubblewrap[bubblewrap.index("--proc") + 1] == "/proc"
    assert bubblewrap[bubblewrap.index("--cap-drop") + 1] == "ALL"


@pytest.mark.parametrize("name", ["docker", "bwrap", "python3"])
def test_common_failure_blocks_both_modes(name):
    report = check_capabilities(Worker({name: CommandResult(1, "unavailable")}), image="image")
    assert not report.forward_ready
    assert not report.reverse_ready


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{}",
        "null",
        '{"abi": 2, "denies_unlisted_file": true}',
        '{"abi": 3, "denies_unlisted_file": false}',
    ],
)
def test_landlock_success_exit_without_enforcement_is_insufficient(output):
    report = check_capabilities(Worker({"landlock": CommandResult(0, output)}), image="image")
    assert report.forward_ready
    assert not report.reverse_ready


def test_compose_failure_blocks_reverse_only():
    report = check_capabilities(Worker({"compose": CommandResult(1, "missing")}), image="image")
    assert report.forward_ready
    assert not report.reverse_ready
