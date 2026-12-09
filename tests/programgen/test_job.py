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
