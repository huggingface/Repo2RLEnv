"""Apply the shared advisory labels before ProgramGen certifies the payload."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path, PurePosixPath

import tomli_w

from repo2rlenv.emitter.evaluation import generated_evaluation


def annotate_task(task: Path, *, org: str, source_license: str = "NOASSERTION") -> None:
    path = task / "task.toml"
    configuration = tomllib.loads(path.read_text(encoding="utf-8"))
    metadata = configuration["metadata"]
    configuration["task"]["name"] = f"{org}/{task.name}"
    metadata["repo2env"] = {
        "spec_version": "0.2.0",
        "pipeline": "repo_reconstruct",
        "recipe": "programgen",
        "recipe_version": "1",
        "source_repo": metadata["repository"],
        "source_commit": metadata["commit"],
        "source_license": source_license,
        "programgen_mode": metadata["programgen_mode"],
        "reward_kinds": ["test_execution"],
        # Construction certification is separate from our evidence-bound quality
        # acceptance, which additionally requires controls, review and a rollout.
        "evaluation": generated_evaluation(provenance="unattended"),
    }
    path.write_text(tomli_w.dumps(configuration), encoding="utf-8")


def certified_export(evidence: Path, result: dict) -> Path:
    """Validate the downloaded bytes against the worker's construction evidence."""
    relative = PurePosixPath(result["export"])
    if (
        len(relative.parts) != 2
        or relative.parts[0] != "export"
        or relative.parts[1] in {".", ".."}
    ):
        raise ValueError("Invalid ProgramGen export path")
    task = evidence.joinpath(*relative.parts)
    certificates = list(result["generation"]["verification"].values())
    if len(certificates) != 1:
        raise ValueError("One Harbor construction certificate is required")
    expected = certificates[0]
    certificate = task / ".programgen-verification/certification"
    raw = (certificate / "result.json").read_bytes()
    report = json.loads(raw)
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
        TaskArtifacts,
        file_hashes,
        json_digest,
    )

    if (
        report.get("certified") is not True
        or expected.get("certified") is not True
        or report.get("level") != "full"
        or hashlib.sha256(raw).hexdigest() != expected["certificate_sha256"]
        or json_digest(file_hashes(certificate)) != expected["evidence_sha256"]
        or json_digest(TaskArtifacts.open(task).payload()) != expected["payload_sha256"]
        or report["payload_sha256"] != expected["payload_sha256"]
    ):
        raise ValueError("ProgramGen certificate does not match the downloaded task")
    return task


def task_payload_hash(task: Path) -> str:
    """Use the upstream identity for its additional workspace/evidence directories."""
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
        TaskArtifacts,
        json_digest,
    )

    return json_digest(TaskArtifacts.open(task).payload())
