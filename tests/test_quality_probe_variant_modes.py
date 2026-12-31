"""Probe audit helper files keep canonical bundle modes across process umasks."""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from repo2rlenv.emitter.bundle import TaskBundle, TaskFile, inspect_bundle, write_bundle
from repo2rlenv.quality.loop.artifacts import probe_variant, task_identity
from repo2rlenv.quality.loop.models import Citation, SemanticProbe


def _make_task(root, contract: dict):
    return write_bundle(
        TaskBundle(
            name="probe-mode-task",
            org="tests",
            instruction="Implement the requested public behavior.\n",
            metadata={"recipe": "test", "recipe_version": "1", "reward_kinds": ["test_execution"]},
            files={
                "environment/Dockerfile": TaskFile.text("FROM python:3.12-slim\n"),
                "solution/solve.sh": TaskFile.text("#!/bin/sh\nexit 0\n", executable=True),
                "tests/test.sh": TaskFile.text("#!/bin/sh\nexit 0\n", executable=True),
                "tests/contract.json": TaskFile.text(json.dumps(contract)),
            },
        ),
        root,
    )


def _make_probe() -> SemanticProbe:
    return SemanticProbe(
        name="wrong-output",
        kind="wrong_solution",
        focus="model_behavior",
        rationale="Mutate the submitted implementation.",
        evidence=[
            Citation(path="instruction.md", quote="Implement the requested public behavior.")
        ],
        script="# mutation\n",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes depend on process umask")
@pytest.mark.parametrize(
    "mask",
    [
        pytest.param(0o000, id="umask-0000"),
        pytest.param(0o002, id="umask-0002"),
        pytest.param(0o027, id="umask-0027"),
        pytest.param(0o077, id="umask-0077"),
    ],
)
@pytest.mark.parametrize(
    "contract",
    [
        pytest.param({"submitted_files": ["src/model.py"]}, id="submitted-files"),
        pytest.param({"submitted_roots": ["src"]}, id="submitted-roots"),
    ],
)
def test_probe_variant_sets_canonical_audit_file_modes_regardless_of_umask(
    tmp_path, mask, contract
):
    task = _make_task(tmp_path / "tasks", contract)
    probe = _make_probe()

    previous = os.umask(0o022)
    try:
        baseline = probe_variant(task, probe, tmp_path / "baseline" / task.name)
        os.umask(mask)
        variant = probe_variant(task, probe, tmp_path / f"umask-{mask:04o}" / task.name)
    finally:
        os.umask(previous)

    for relative in ("solution/quality-probe-audit.py", "solution/quality-probe-contract.json"):
        mode = stat.S_IMODE((variant / relative).stat().st_mode)
        assert mode == 0o644
    assert stat.S_IMODE((variant / "solution/solve.sh").stat().st_mode) == 0o755
    assert inspect_bundle(variant)["integrity_passed"]
    assert task_identity(variant) == task_identity(baseline)
