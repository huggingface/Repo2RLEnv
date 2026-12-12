from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import production_policy
from repo2rlenv.pipelines.recipes.programgen.job import CandidateJob, effective_config


def candidate(**overrides):
    return CandidateJob.model_validate(
        {
            "candidate_id": "example-forward",
            "repo": "example/library",
            "commit": "a" * 40,
            "mode": "forward",
            "model_budget_usd": "1",
            "rates": {
                "model": "test-model",
                "context_tokens": 1000,
                "input": "1",
                "output": "2",
                "cache_read": ".1",
                "cache_write_5m": "1.25",
                "cache_write_1h": "2",
                "source": "synthetic test rate card",
            },
            **overrides,
        }
    )


@pytest.mark.parametrize("mode", ["forward", "reverse"])
def test_effective_configuration_retains_upstream_quality_floors(mode):
    job = candidate(mode=mode)
    config = effective_config(job, Path("/work/fixture"))
    report = production_policy(config)
    assert report["passed"], report["errors"]
    assert config.output_format == "harbor"
    assert config.publish_rejected is False
    assert config.agent.provider == "plugin:repo2rlenv"
    assert report["agent"]["runner"] == "direct-messages"
    assert config.agent.api_key is None
    assert config.ref == job.commit
    assert config.max_repair_attempts == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"commit": "main"},
        {"repo": "../repository"},
        {"candidate_id": "../escape"},
        {"model_budget_usd": 0},
        {"binary": "target; curl example.com"},
        {"mode": "approximate"},
        {"capability_workers": 50},
    ],
)
def test_job_rejects_unpinned_or_unbounded_requests(bad):
    with pytest.raises(ValidationError):
        candidate(**bad)


@pytest.mark.parametrize("target", [".", "./cmd/anycable-go", "jq", "typeshare"])
def test_upstream_native_build_target_forms_are_supported(target):
    assert candidate(mode="reverse", binary=target).binary == target


@pytest.mark.parametrize("target", ["../other", "a/../../b", "/bin/sh", "-flag", "a;id"])
def test_build_targets_cannot_escape_the_repository(target):
    with pytest.raises(ValidationError):
        candidate(mode="reverse", binary=target)


def test_worker_entrypoint_cannot_dispatch_from_the_controller(monkeypatch):
    from repo2rlenv.pipelines.recipes.programgen.job import run_job

    monkeypatch.delenv("REPO2RLENV_REMOTE_WORKER", raising=False)
    with pytest.raises(RuntimeError, match="cloud recipe controller"):
        run_job(candidate())


@pytest.mark.parametrize("prompt_cache", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_adaptive_effort_uses_current_messages_contract(
    tmp_path, monkeypatch, prompt_cache, stream
):
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import direct

    job = candidate(
        effort="low", output_token_ceiling=65536, prompt_cache=prompt_cache, stream=stream
    )
    config = effective_config(job, tmp_path).agent
    calls = []

    def reply(url, headers, payload, timeout):
        calls.append(payload)
        return {
            "content": [{"type": "text", "text": "complete"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        }

    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test-only")
    monkeypatch.setattr(direct, "_post_messages", reply)
    result = direct.run_direct_session(
        prompt="Return complete",
        cwd=tmp_path,
        log_path=tmp_path / "session.jsonl",
        config=config,
        tools=[],
        max_turns=1,
    )
    assert result["success"]
    assert calls[0].get("stream", True) is stream
    assert calls[0]["output_config"] == {"effort": "low"}
    assert calls[0].get("cache_control") == ({"type": "ephemeral"} if prompt_cache else None)
    assert "thinking" not in calls[0]  # New models reject legacy budget_tokens mode.
