"""Sequential emitted-task controls; Docker runs only on the opted-in test worker."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from repo2rlenv.emitter import HarborStep, HarborTask, write_harbor_task

pytestmark = pytest.mark.skipif(
    os.environ.get("R2E_HARBOR_TESTS") != "1",
    reason="set R2E_HARBOR_TESTS=1 to run real Harbor environments",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "gate", "expected_steps", "expected_reward"),
    [("oracle", None, 2, 1.0), ("nop", None, 2, 0.0), ("nop", 1.0, 1, 0.0)],
)
async def test_emitted_sequential_task_controls(
    tmp_path: Path, agent: str, gate: float | None, expected_steps: int, expected_reward: float
):
    pytest.importorskip("harbor")
    from harbor.models.trial.config import TrialConfig
    from harbor.trial.trial import Trial

    steps = []
    for number in (1, 2):
        steps.append(
            HarborStep(
                name=f"round-{number}",
                instruction=f"Set /workspace/value.txt to {number}.",
                oracle_diff=(
                    "diff --git a/value.txt b/value.txt\n"
                    "--- a/value.txt\n+++ b/value.txt\n@@ -1 +1 @@\n"
                    f"-{number - 1}\n+{number}\n"
                ),
                test_script=(
                    "#!/bin/bash\nset -eu\nmkdir -p /logs/verifier\n"
                    f'if [ "$(cat /workspace/value.txt)" = "{number}" ]; then\n'
                    "  echo 1 > /logs/verifier/reward.txt\n"
                    "else\n  echo 0 > /logs/verifier/reward.txt\nfi\n"
                ),
                min_reward=gate,
                agent_timeout_sec=30,
                verifier_timeout_sec=30,
            )
        )
    task = write_harbor_task(
        HarborTask(
            name="sequential-control",
            org="repo2rlenv",
            description="Two dependent patches in one workspace",
            instruction="",
            oracle_diff="",
            repo2env={},
            environment_dockerfile=(
                "FROM python:3.12-slim\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends git "
                "&& rm -rf /var/lib/apt/lists/*\n"
                "WORKDIR /workspace\nRUN printf '0\\n' > value.txt && git init -q\n"
            ),
            steps=steps,
            multi_step_reward_strategy="mean",
        ),
        tmp_path,
    )
    config = TrialConfig.model_validate(
        {
            "task": {"path": task},
            "trial_name": f"sequential-{agent}-{gate}",
            "trials_dir": tmp_path / "trials",
            "agent": {"name": agent},
            "environment": {"type": "docker", "delete": True},
        }
    )
    trial = await Trial.create(config)
    result = await asyncio.wait_for(trial.run(), timeout=600)
    assert result.exception_info is None, result.exception_info
    assert result.step_results is not None and len(result.step_results) == expected_steps
    for step in result.step_results:
        assert step.exception_info is None, step.exception_info
        assert step.verifier_result is not None
        assert step.verifier_result.rewards == {"reward": expected_reward}
    assert result.verifier_result is not None
    assert result.verifier_result.rewards == {"reward": expected_reward}
