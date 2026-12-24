"""User-facing failures preserve parseable output across command families."""

from __future__ import annotations

import json
import logging

import pytest

from repo2rlenv.cli import main


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    monkeypatch.setattr("repo2rlenv.cli._load_dotenv_if_present", lambda: None)


@pytest.mark.parametrize(
    "args",
    [
        ["generate", "--config", "missing.yaml"],
        ["tasksmith", "show", "missing.json"],
        ["quality", "show", "missing.json"],
        ["tasks", "show", "missing-task"],
        ["tasks", "list", "missing-dataset"],
        ["generate", "--pipeline-opt", "invalid"],
        ["generate", "--max-spend-usd", "invalid"],
        ["pipelines", "describe", "terminal_synth", "--recipe", "missing"],
        ["pipelines", "describe"],
    ],
)
def test_errors_are_json_records(args, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main([*args, "--json"]) == 2
    result = capsys.readouterr()
    assert set(json.loads(result.out)) == {"error", "message"}
    assert "Traceback" not in result.err


@pytest.mark.parametrize(
    "error", [ImportError("Install repo2rlenv[tasksmith]"), RuntimeError("Provider unavailable")]
)
@pytest.mark.parametrize("verbose", [False, True])
def test_dependency_and_provider_errors(monkeypatch, capsys, error, verbose):
    def fail(args):
        raise error

    monkeypatch.setattr("repo2rlenv.cli.cmd_generate", fail)
    assert main((["--verbose"] if verbose else []) + ["generate", "--json"]) == 2
    result = capsys.readouterr()
    assert json.loads(result.out) == {"error": type(error).__name__, "message": str(error)}
    assert ("Traceback" in result.err) == verbose


def test_human_error_does_not_pollute_stdout(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert main(["generate", "--config", "missing.yaml"]) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "FileNotFoundError" in result.err


def test_tasks_list_rejects_a_file(tmp_path, capsys):
    manifest = tmp_path / "task.toml"
    manifest.touch()
    assert main(["tasks", "list", str(manifest), "--json"]) == 2
    assert str(manifest) in json.loads(capsys.readouterr().out)["message"]


def test_tasks_list_accepts_an_empty_directory(tmp_path, capsys):
    assert main(["tasks", "list", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_logs_stay_out_of_json_stream(monkeypatch, capsys):
    def fail(args):
        logging.getLogger("repo2rlenv").warning("Diagnostic before failure")
        raise RuntimeError("Provider unavailable")

    monkeypatch.setattr("repo2rlenv.cli.cmd_generate", fail)
    assert main(["generate", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "RuntimeError"


def test_invalid_llm_config_preserves_json_error_contract(tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "repo": {"url": "example/project"},
                "pipeline": {"name": "pr_diff"},
                "output": {
                    "destination": str(tmp_path / "tasks"),
                    "org": "example",
                    "dataset_name": "test",
                },
            }
        )
    )
    assert (
        main(
            [
                "generate",
                "--config",
                str(config),
                "--llm-endpoint",
                "http://localhost:8000/v1",
                "--json",
            ]
        )
        == 2
    )
    output = capsys.readouterr()
    assert json.loads(output.out)["error"] == "ValidationError"
    assert "Traceback" not in output.err
