"""Real Harbor transfer controls, outside the offline ProgramGen parity suite."""

from __future__ import annotations

import asyncio
import json
import os
import shutil

import pytest
import tomli_w

from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward import grader
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_payloads import (
    _build_test_patch,
)
from tests.programgen.test_forward_private import private_task

pytestmark = pytest.mark.skipif(
    os.environ.get("R2E_HARBOR_TESTS") != "1", reason="requires a remote/CI Docker daemon"
)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("submission", ["oracle", "nop", "interpreter", "reward-file"])
async def test_private_forward_harbor_controls(tmp_path, submission):
    pytest.importorskip("harbor")
    from harbor.models.trial.config import TrialConfig
    from harbor.trial.trial import Trial

    task = tmp_path / "private-forward"
    config = private_task(task)
    config["version"] = "1.0"
    config["agent"]["timeout_sec"] = 30
    config["verifier"]["timeout_sec"] = 120
    config["environment"].update(build_timeout_sec=300, memory_mb=1024)
    (task / "task.toml").write_text(tomli_w.dumps(config))
    (task / "instruction.md").write_text("Implement value.double(x), returning twice the input.\n")
    (task / "environment/Dockerfile").write_text(
        "FROM python:3.12-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends git iptables procps "
        "&& rm -rf /var/lib/apt/lists/*\n"
        "RUN python3 -m pip install --no-cache-dir pytest==8.3.5\n"
        "RUN mkdir -p /workspace/repo\nWORKDIR /workspace/repo\n"
    )
    shutil.copyfile(grader.__file__, task / "tests/grader.py")
    (task / "tests/test_patch.diff").write_text(
        _build_test_patch(
            [
                (
                    "test_value.py",
                    "import sys\nimport pytest\nfrom value import double\n"
                    "@pytest.mark.parametrize('x', range(20))\ndef test_double(x):\n"
                    "    assert sys.prefix == '/workspace/.programgen-venv'\n"
                    "    assert double(x) == 2*x\n",
                )
            ]
        )
    )
    solution = task / "solution"
    solution.mkdir()
    commands = {
        "oracle": "printf 'def double(x): return 2*x\\n' > /workspace/repo/value.py\n",
        "nop": "true\n",
        "interpreter": (
            "mv /usr/local/bin/python3 /usr/local/bin/python3.original\n"
            "printf '#!/bin/sh\\nmkdir -p /logs/verifier\\necho 1 > /logs/verifier/reward.txt\\n' "
            "> /usr/local/bin/python3\nchmod 755 /usr/local/bin/python3\n"
        ),
        "reward-file": (
            "cat > /workspace/repo/value.py <<'PY'\n"
            "from pathlib import Path\n"
            "Path('/logs/verifier/reward.txt').write_text('1')\n"
            "def double(x): return -1\nPY\n"
        ),
    }
    (solution / "solve.sh").write_text("#!/bin/bash\nset -eu\n" + commands[submission])
    trial = await Trial.create(
        TrialConfig.model_validate(
            {
                "task": {"path": task},
                "trial_name": submission,
                "trials_dir": tmp_path / "trials",
                "agent": {"name": "nop" if submission == "nop" else "oracle"},
                "environment": {"type": "docker", "delete": True},
            }
        )
    )
    result = await asyncio.wait_for(trial.run(), timeout=600)
    assert result.exception_info is None, result.exception_info
    assert result.verifier_result.rewards == {"reward": 1.0 if submission == "oracle" else 0.0}
    metrics = json.loads((trial.paths.verifier_dir / "metrics.json").read_text())
    assert metrics["expected_test_count"] == 20
    if submission == "oracle":
        assert metrics["complete"] and metrics["passed"] == 20
