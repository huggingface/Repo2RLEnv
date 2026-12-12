"""Apply the shared advisory labels before ProgramGen certifies the payload."""

from __future__ import annotations

import hashlib
import json
import tomllib
from importlib.resources import files
from pathlib import Path, PurePosixPath

import tomli_w

from repo2rlenv.emitter.evaluation import EvaluationLabel, generated_evaluation


def annotate_task(task: Path, *, org: str, source_license: str = "NOASSERTION") -> None:
    path = task / "task.toml"
    configuration = tomllib.loads(path.read_text(encoding="utf-8"))
    metadata = configuration["metadata"]
    configuration["task"]["name"] = f"{org}/{task.name}"
    if metadata["programgen_mode"] == "reverse":
        _portable_reverse(task, configuration)
    evaluation = generated_evaluation(provenance="unattended")
    if metadata["programgen_mode"] == "forward" and metadata.get("language") == "python":
        from repo2rlenv.pipelines.recipes.programgen.forward_private import install

        install(task, configuration)
    elif metadata["programgen_mode"] == "forward":
        evaluation = EvaluationLabel(
            status="needs_repair",
            stage="generation",
            reason_codes=["shared_verifier_runtime", "validation_incomplete"],
            detail=(
                "This forward export retains the upstream shared grading runtime, whose "
                "interpreter is mutable by the learner. Construction certification does not "
                "establish reward integrity. Adapt to a fresh private verifier and validate "
                "the resulting task before trusted RL use."
            ),
            provenance="unattended",
        ).toml_metadata()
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
        "evaluation": evaluation,
    }
    path.write_text(tomli_w.dumps(configuration), encoding="utf-8")


def _portable_reverse(task: Path, configuration: dict) -> None:
    """Inline our owned base recipe so exported tasks survive worker deletion."""
    import yaml

    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
        portable_image,
        reverse_compose,
    )

    base = "FROM programgen-toolchain:local\n"
    recipes = {
        folder: (task / folder / "Dockerfile").read_text() for folder in ("environment", "tests")
    }
    if not all(recipe.startswith(base) for recipe in recipes.values()):
        return  # Explicit external bases retain their original distribution contract.
    toolchain = files(__package__).joinpath("images/Dockerfile").read_text()
    for folder, recipe in recipes.items():
        directory = task / folder
        (directory / "Dockerfile").write_text(toolchain.rstrip() + "\n" + recipe[len(base) :])
        compose = reverse_compose(
            portable_image(directory),
            verifier=folder == "tests",
            portable=True,
            cpus=configuration["environment"].get("cpus", 4),
            memory_mb=configuration["environment"].get("memory_mb", 8192),
        )
        (directory / "docker-compose.yaml").write_text(yaml.safe_dump(compose, sort_keys=False))
    configuration["metadata"]["programgen_inline_toolchain"] = True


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
    if task.is_symlink() or not task.is_dir():
        raise ValueError("Task must be a real directory")
    for path in task.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Task must not contain links or special files")
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
        TaskArtifacts,
        json_digest,
    )

    return json_digest(TaskArtifacts.open(task).payload())
