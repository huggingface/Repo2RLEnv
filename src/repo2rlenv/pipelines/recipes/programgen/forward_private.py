"""Owned Python-forward runtime: fresh Harbor grading and unprivileged tests.

The original suite, command and graded denominator remain unchanged. This closes
learner-container tampering; it does not prove resistance to in-process test
forgery or establish instruction quality. Exports still require independent review.
"""

from __future__ import annotations

import json
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    PythonInstallContract,
    python_contract_runtime_shell,
)

RUNTIME_CONTRACT = "repo2rlenv.programgen.forward-private.v1"
COLLECT = {
    "command": (
        "mkdir -p /logs/artifacts && tar --exclude='./.git' --exclude='./.venv' "
        "--exclude='*/__pycache__' -czf /logs/artifacts/submission.tar.gz -C /workspace/repo ."
    ),
    "service": "main",
    "user": "root",
}
TEST_SH = """#!/bin/bash
set -eu
# Fixed image interpreter in a fresh verifier. Never import learner site hooks.
cd /
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
for python in /usr/local/bin/python3 /usr/bin/python3; do
  if [ -x "$python" ]; then
    exec "$python" -B -I -S /tests/private_forward.py
  fi
done
echo 'ProgramGen verifier needs an image Python interpreter' >&2
exit 1
"""


def runtime_files(catalog: dict) -> dict[str, str]:
    """Render trusted helpers without inspecting or executing submitted code."""
    contract = PythonInstallContract(**catalog["python_install_contract"])
    command = catalog["test_command"]
    if not isinstance(command, list) or not command or not all(isinstance(x, str) for x in command):
        raise ValueError("Python forward tasks require their measured test command")
    setup = python_contract_runtime_shell(contract)
    # Build backends are submitted code too. Their editable installation writes
    # only to a disposable, unprivileged venv, never the root grader's Python.
    setup = (
        "set -eu\n"
        "python3 -m venv --system-site-packages /workspace/.programgen-venv\n"
        "export PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1\n"
        "printf '%s\\n' 'source /workspace/.programgen-venv/bin/activate' "
        "> /workspace/.programgen-activate\n"
        "export BASH_ENV=/workspace/.programgen-activate\n"
        'source "$BASH_ENV"\n' + setup
    )
    from repo2rlenv.pipelines import _grader_launcher

    return {
        "test.sh": TEST_SH,
        "private_forward.py": Path(__file__).with_name("_forward_private_runtime.py").read_text(),
        "launcher.py": Path(_grader_launcher.__file__).read_text(),
        "private_config.json": json.dumps({"setup": setup, "command": command}, indent=2) + "\n",
    }


def install(task: Path, config: dict) -> None:
    """Apply before generation evidence and certification, never to an old certificate."""
    catalog = json.loads((task / "tests/tests.json").read_text())
    for name, content in runtime_files(catalog).items():
        (task / "tests" / name).write_text(content)
    (task / "tests/test.sh").chmod(0o755)
    # Harbor prefers tests/Dockerfile when it exists. The upstream file uses a
    # generation-host image tag; removing it selects the portable environment/
    # recipe for a fresh verifier, with tests uploaded afterward by Harbor.
    (task / "tests/Dockerfile").unlink(missing_ok=True)
    config["metadata"]["harbor_runtime_contract"] = RUNTIME_CONTRACT
    config["verifier"].update(environment_mode="separate", user="root", collect=[dict(COLLECT)])


def validate(task: Path, config: dict) -> list[str]:
    verifier = config.get("verifier", {})
    errors = []
    if any((task / "tests" / name).exists() for name in ("Dockerfile", "docker-compose.yaml")):
        errors.append("private forward verifier must reuse the portable environment recipe")
    if (
        verifier.get("environment_mode") != "separate"
        or verifier.get("user") != "root"
        or verifier.get("collect") != [COLLECT]
        or verifier.get("environment") is not None
        or config.get("artifacts")
    ):
        errors.append("Python forward requires fresh grading and source-only archive transfer")
    try:
        catalog = json.loads((task / "tests/tests.json").read_text())
        for name, expected in runtime_files(catalog).items():
            if (task / "tests" / name).read_text() != expected:
                errors.append("private forward runtime differs: " + name)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append("private forward runtime: " + str(exc))
    return errors
