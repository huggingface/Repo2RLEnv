from __future__ import annotations

import json

import pytest

from repo2rlenv.cli import main


@pytest.fixture
def steps(tmp_path):
    (tmp_path / "task.toml").write_text('steps = [{name="first"}, {name="second"}]')
    test = {
        "id": "csv_test",
        "requirement": "csv",
        "test_class": "fail_to_pass",
        "origin": "PR",
        "mandatory": True,
        "fails_before": True,
    }
    return [
        {"name": "first", "requirements": [{"id": "csv", "text": "CSV export"}], "tests": [test]},
        {
            "name": "second",
            "carry": ["csv_test"],
            "requirements": [{"id": "json", "text": "Default JSON"}],
            "tests": [dict(test, id="json_test", requirement="json")],
        },
    ]


def _run(tmp_path, capsys, steps, expected):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"steps": steps}))
    assert main(["quality", "step-coverage", str(tmp_path), str(mapping)]) == expected
    return json.loads(capsys.readouterr().out)


def test_carry_across_steps(tmp_path, capsys, steps):
    report = _run(tmp_path, capsys, steps, 0)
    assert report["steps"][1]["coverage"] == {"csv": ["csv_test"], "json": ["json_test"]}


def test_retire_with_reason(tmp_path, capsys, steps):
    second = steps[1]
    second["carry"] = []
    second["retired"] = [{"requirement": "csv", "reason": "JSON only"}]
    report = _run(tmp_path, capsys, steps, 0)
    assert report["steps"][1]["coverage"] == {"json": ["json_test"]}
    assert report["steps"][1]["retired"] == second["retired"]
    second["retired"][0]["reason"] = " "
    assert "reason" in _run(tmp_path, capsys, steps, 1)["problems"][0]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id": "csv_test"}, "duplicate test"),
        ({"requirement": "other"}, "unknown or inactive requirement"),
        ({"mandatory": False}, "no mandatory test for json"),
        ({"fails_before": False}, "must fail before"),
        ({"test_class": "compatibility"}, "must pass before"),
    ],
)
def test_test_declarations(tmp_path, capsys, steps, change, message):
    steps[1]["tests"][0].update(change)
    assert message in str(_run(tmp_path, capsys, steps, 1)["problems"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "first"}, "task order"),
        ({"carry": []}, "missing earlier gate"),
        ({"carry": ["other"]}, "unknown or inactive gate"),
        ({"requirements": [{"id": "csv", "text": "Again"}]}, "duplicate requirement"),
        ({"retired": [{"requirement": "json", "reason": "early"}]}, "cannot retire inactive"),
    ],
)
def test_step_declarations(tmp_path, capsys, steps, change, message):
    steps[1].update(change)
    assert message in str(_run(tmp_path, capsys, steps, 1)["problems"])


def _run_results(tmp_path, capsys, steps, results, expected=1):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"steps": steps}))
    outcomes = tmp_path / "results.json"
    outcomes.write_text(json.dumps({"steps": results}))
    assert (
        main(["quality", "step-coverage", str(tmp_path), str(mapping), "--results", str(outcomes)])
        == expected
    )
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def results():
    return [
        {"name": "first", "tests": {"csv_test": "PASSED"}},
        {"name": "second", "tests": {"csv_test": "PASSED", "json_test": "PASSED"}},
    ]


def test_first_failure_by_requirement(tmp_path, capsys, steps, results):
    results[1]["tests"] = {"csv_test": "FAILED", "json_test": "ERROR"}
    report = _run_results(tmp_path, capsys, steps, results)
    assert report["first_failures"] == {
        "csv": {"step": "second", "tests": {"csv_test": "FAILED"}, "regression": True},
        "json": {"step": "second", "tests": {"json_test": "ERROR"}, "regression": False},
    }
    results[0]["tests"]["csv_test"] = "SKIPPED"
    report = _run_results(tmp_path, capsys, steps, results)
    assert report["first_failures"]["csv"] == {
        "step": "first",
        "tests": {"csv_test": "SKIPPED"},
        "regression": False,
    }


def test_retired_gate_needs_no_result(tmp_path, capsys, steps, results):
    steps[1].update(carry=[], retired=[{"requirement": "csv", "reason": "removed"}])
    del results[1]["tests"]["csv_test"]
    assert _run_results(tmp_path, capsys, steps, results, 0)["first_failures"] == {}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "other"}, "task order"),
        ({"tests": {}}, "missing results ['csv_test']"),
        ({"tests": {"csv_test": "PASSED", "other": "FAILED"}}, "unexpected results ['other']"),
        ({"tests": {"csv_test": "UNKNOWN"}}, "csv_test"),
    ],
)
def test_invalid_results(tmp_path, capsys, steps, results, change, message):
    results[0].update(change)
    assert message in _run_results(tmp_path, capsys, steps, results)["problems"][0]
