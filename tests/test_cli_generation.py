"""Dispatch regressions: no credentials, model calls or sandbox work."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repo2rlenv.cli import main
from repo2rlenv.config import load_generation_input
from repo2rlenv.spec.options import parse_options
from repo2rlenv.tasksmith.models import Options, Panel

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    monkeypatch.setattr("repo2rlenv.cli._load_dotenv_if_present", lambda: None)


@pytest.mark.parametrize("pipeline_flags", [[], ["--pipeline", "terminal_synth"]])
@pytest.mark.parametrize("target", [1, 100])
def test_options_override_config_without_requiring_pipeline(monkeypatch, pipeline_flags, target):
    captured = []
    monkeypatch.setattr(
        "repo2rlenv.pipelines.recipes.cli.run_recipe",
        lambda config, **kwargs: captured.append(config) or 0,
    )
    assert (
        main(
            [
                "generate",
                "--config",
                str(EXAMPLES / "owned-seta.yaml"),
                *pipeline_flags,
                "--pipeline-opt",
                f"target={target}",
            ]
        )
        == 0
    )
    assert captured[0].pipeline.options["target"] == target
    assert captured[0].pipeline.options["max_candidates"] == 30


def test_native_json_flag_fails_before_execution(tmp_path, capsys):
    assert (
        main(
            [
                "generate",
                "--repo",
                "example/project",
                "--pipeline",
                "pr_diff",
                "--out",
                str(tmp_path),
                "--json",
            ]
        )
        == 2
    )
    assert "Native generation has no JSON" in json.loads(capsys.readouterr().out)["message"]


def test_owned_config_combines_endpoint_options_and_resume(monkeypatch):
    captured = []
    monkeypatch.setattr(
        "repo2rlenv.pipelines.recipes.cli.run_recipe",
        lambda config, **kwargs: captured.append(config) or 0,
    )
    assert (
        main(
            [
                "generate",
                "--config",
                str(EXAMPLES / "owned-seta.yaml"),
                "--llm",
                "hosted_vllm/example",
                "--llm-endpoint",
                "http://localhost:8000/v1",
                "--llm-key-env",
                "LOCAL_MODEL_KEY",
                "--pipeline-opt",
                "target=3",
                "--resume",
            ]
        )
        == 0
    )
    config = captured[0]
    assert config.llm.endpoint == "http://localhost:8000/v1"
    assert config.llm.api_key_env == "LOCAL_MODEL_KEY"
    assert config.pipeline.options["target"] == 3
    assert config.pipeline.options["max_candidates"] == 30
    assert config.execution.resume is True


@pytest.mark.parametrize("limit", ["0", "0.01", "999"])
def test_owned_spending_flag_rejected_before_dispatch(monkeypatch, capsys, limit):
    def no_dispatch(*args, **kwargs):
        pytest.fail("An unsupported spending flag must fail before execution")

    monkeypatch.setattr("repo2rlenv.pipelines.recipes.cli.run_recipe", no_dispatch)
    assert (
        main(
            [
                "generate",
                "--config",
                str(EXAMPLES / "owned-seta.yaml"),
                "--max-spend-usd",
                limit,
                "--json",
            ]
        )
        == 2
    )
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "ValueError"
    assert "campaign init" in error["message"]


def test_unknown_owned_option_rejected_before_constructor(monkeypatch, capsys):
    def no_constructor(*args, **kwargs):
        pytest.fail("Unknown options must fail before constructing a pipeline")

    monkeypatch.setattr(
        "repo2rlenv.pipelines.terminal_synth.TerminalSynthesisPipeline", no_constructor
    )
    assert (
        main(
            [
                "generate",
                "--config",
                str(EXAMPLES / "owned-seta.yaml"),
                "--pipeline-opt",
                "targte=1",
                "--json",
            ]
        )
        == 2
    )
    assert "targte" in json.loads(capsys.readouterr().out)["message"]


@pytest.mark.parametrize(
    "flags, expected",
    [([], 5.0), (["--max-spend-usd", "0"], None), (["--max-spend-usd", "2"], 2.0)],
)
def test_native_bootstrap_spending_defaults_are_preserved(monkeypatch, tmp_path, flags, expected):
    from repo2rlenv.bootstrap.runner import BootstrapError
    from repo2rlenv.pipelines import PIPELINES

    class BootstrapPipeline:
        requires_bootstrap = True
        experimental = False

    captured = []

    def stop_before_bootstrap(repo, spec, *args, **kwargs):
        captured.append(spec.max_llm_spend_usd)
        raise BootstrapError("Test boundary: no remote work")

    monkeypatch.setitem(PIPELINES, "pr_diff", BootstrapPipeline)
    monkeypatch.setattr("repo2rlenv.bootstrap.ensure_bootstrap", stop_before_bootstrap)
    assert (
        main(
            [
                "--no-ui",
                "generate",
                "--repo",
                "example/project",
                "--pipeline",
                "pr_diff",
                "--out",
                str(tmp_path),
                "--llm",
                "openai/test-model",
                *flags,
            ]
        )
        == 1
    )
    assert captured == [expected]


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("owned-*.yaml")), ids=lambda p: p.stem)
def test_owned_examples_validate_without_runtime_inputs(path):
    config = load_generation_input(path)
    parse_options(
        config.pipeline.name.value, config.pipeline.options, recipe=config.pipeline.recipe
    )


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("tasksmith-*.json")), ids=lambda p: p.stem)
def test_tasksmith_examples_validate(path):
    schema = Options if "options" in path.stem else Panel
    schema.model_validate_json(path.read_text())


def test_native_resume_reaches_a_runtime_pipeline_as_an_option(monkeypatch, tmp_path):
    from repo2rlenv.pipelines import PIPELINES
    from repo2rlenv.pipelines.base import PipelineResult

    captured = []

    class Pipeline:
        requires_bootstrap = False
        experimental = False

        def __init__(self, gen_input, options, bootstrap=None):
            captured.append((gen_input, options))

        def run(self, out_dir):
            return PipelineResult(1, 1, 0, out_dir, {})

    monkeypatch.setitem(PIPELINES, "commit_runtime", Pipeline)
    args = ["--no-ui", "generate", "--repo", str(tmp_path), "--pipeline", "commit_runtime"]
    assert main([*args, "--out", str(tmp_path / "out"), "--resume"]) == 0

    gen_input, options = captured[0]
    assert options.resume is True
    assert gen_input.execution is None


def test_native_resume_is_refused_by_a_pipeline_without_a_journal(tmp_path, capsys):
    args = ["generate", "--repo", "example/project", "--pipeline", "pr_diff"]
    assert main([*args, "--out", str(tmp_path), "--resume", "--json"]) == 2
    message = json.loads(capsys.readouterr().out)["message"]
    assert "not supported by the native pr_diff pipeline" in message
    assert "commit_runtime" in message and "pr_runtime" in message


@pytest.mark.parametrize("configured", [20.0, None])
def test_config_bootstrap_spend_cap_preserved_without_cli_flag(monkeypatch, tmp_path, configured):
    from repo2rlenv.bootstrap.runner import BootstrapError
    from repo2rlenv.pipelines import PIPELINES

    class BootstrapPipeline:
        requires_bootstrap = True
        experimental = False

    cfg = tmp_path / "gen.yaml"
    budget_yaml = "null" if configured is None else str(configured)
    cfg.write_text(
        "repo:\n  url: example/project\n"
        "pipeline:\n  name: pr_diff\n"
        f"bootstrap:\n  max_llm_spend_usd: {budget_yaml}\n"
        f"output:\n  destination: {tmp_path}\n  org: demo\n  dataset_name: ds\n",
        encoding="utf-8",
    )

    captured = []

    def stop_before_bootstrap(repo, spec, *args, **kwargs):
        captured.append(spec.max_llm_spend_usd)
        raise BootstrapError("Test boundary: no remote work")

    monkeypatch.setitem(PIPELINES, "pr_diff", BootstrapPipeline)
    monkeypatch.setattr("repo2rlenv.bootstrap.ensure_bootstrap", stop_before_bootstrap)
    assert (
        main(
            [
                "--no-ui",
                "generate",
                "--config",
                str(cfg),
                "--llm",
                "openai/test-model",
            ]
        )
        == 1
    )
    assert captured == [configured]


@pytest.mark.parametrize(
    ("extra_flags", "expected"),
    [
        (["--max-spend-usd", "0"], None),
        (["--max-spend-usd", "2"], 2.0),
        (["--bootstrap-opt", "max_llm_spend_usd=12"], 12.0),
    ],
)
def test_cli_spend_flags_still_override_config_bootstrap_budget(
    monkeypatch, tmp_path, extra_flags, expected
):
    from repo2rlenv.bootstrap.runner import BootstrapError
    from repo2rlenv.pipelines import PIPELINES

    class BootstrapPipeline:
        requires_bootstrap = True
        experimental = False

    cfg = tmp_path / "gen.yaml"
    cfg.write_text(
        "repo:\n  url: example/project\n"
        "pipeline:\n  name: pr_diff\n"
        "bootstrap:\n  max_llm_spend_usd: 20.0\n"
        f"output:\n  destination: {tmp_path}\n  org: demo\n  dataset_name: ds\n",
        encoding="utf-8",
    )

    captured = []

    def stop_before_bootstrap(repo, spec, *args, **kwargs):
        captured.append(spec.max_llm_spend_usd)
        raise BootstrapError("Test boundary: no remote work")

    monkeypatch.setitem(PIPELINES, "pr_diff", BootstrapPipeline)
    monkeypatch.setattr("repo2rlenv.bootstrap.ensure_bootstrap", stop_before_bootstrap)
    assert (
        main(
            [
                "--no-ui",
                "generate",
                "--config",
                str(cfg),
                "--llm",
                "openai/test-model",
                *extra_flags,
            ]
        )
        == 1
    )
    assert captured == [expected]
