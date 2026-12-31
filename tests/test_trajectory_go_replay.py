"""Compare recorded Go test failures with the structured replay used for grading."""

import json

import pytest

from repo2rlenv.pipelines.trajectory.families import repair
from repo2rlenv.pipelines.trajectory.task import Reject
from repo2rlenv.pipelines.trajectory.trajectory import ShellRun


def go_result(name, status, package="example/calc"):
    fields = {"Test": name, "Package": package}
    message = f"--- {status.upper()}: {name} (0.01s)\n"
    return "\n".join(
        [
            json.dumps({**fields, "Action": "output", "Output": message}),
            json.dumps({**fields, "Action": status}),
            json.dumps({"Package": package, "Action": status}),
        ]
    )


@pytest.mark.parametrize(
    ("recording", "replay", "matches"),
    [
        ("--- FAIL: TestAdd2 (0.00s)", go_result("TestAdd2", "fail"), True),
        ("--- FAIL: TestAdd2 (0.00s)", go_result("TestAdd3", "fail"), False),
        (go_result("TestAdd2", "fail"), go_result("TestAdd2", "fail", "example/other"), False),
        (go_result("TestAdd2", "fail"), go_result("TestAdd3", "fail"), False),
    ],
)
def test_go_replay_preserves_failure_identity(tmp_path, monkeypatch, recording, replay, matches):
    command = "go test ./..."
    candidate = repair.RepairCandidate(
        trajectory=repair.Trajectory({"steps": []}),
        failing_run=ShellRun(1, command, "/work", 1, recording, {}, set()),
        passing_run=ShellRun(3, command, "/work", 0, "ok", {}, set()),
        project_root="/work",
        files_at_failure={"add.go": "package calc\n"},
        files_at_success={"add.go": "package calc\nconst Sum = 2\n"},
        changed_files=["add.go"],
        setup_commands=[],
    )
    outputs = iter([(1, replay), (0, go_result("TestAdd2", "pass"))])
    monkeypatch.setattr(repair, "run_in_container", lambda *args: next(outputs))
    monkeypatch.setattr(repair, "read_files_from_image", lambda *args: {})

    if not matches:
        with pytest.raises(Reject, match="check_fails_differently"):
            repair.Repair().check_in_image(candidate, "test-image", tmp_path)
        return
    repair.Repair().check_in_image(candidate, "test-image", tmp_path)
    assert "-json" in candidate.passing_run.command
    assert candidate.fail_to_pass == ["example/calc::TestAdd2"]


def test_go_output_without_a_failed_test_is_insufficient():
    line = "--- FAIL: TestAdd (0.00s)\n"
    output = json.dumps(
        {"Action": "output", "Package": "example/calc", "Test": "TestAdd", "Output": line}
    )
    with pytest.raises(Reject, match="check_fails_differently"):
        repair._check_failure("go test -json", line, output)


def test_go_without_named_failures_still_checks_diagnostics():
    message = "compiler error: unexpected token"
    assert repair._check_failure("go test -json", message, message) == {}
    with pytest.raises(Reject, match="check_fails_differently"):
        repair._check_failure("go test -json", message, "compiler error: missing dependency")
