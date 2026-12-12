# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Retain the inputs actually evaluated by generation, before rendering ends."""

from __future__ import annotations

import subprocess
from dataclasses import asdict, is_dataclass
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.config import (
    normalize_mode,
    public_agent_metadata,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    atomic_write_json,
    jsonable,
    sha256_file,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    TaskArtifacts,
    file_hashes,
    read_object,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import production_policy
from repo2rlenv.pipelines.recipes.programgen.engine.verification.target_sources import (
    target_source_inventory,
)


def write_generation_evidence(task, config, ref, promotion) -> None:
    from repo2rlenv.pipelines.recipes.programgen.engine.production import (
        _config_fingerprint,
        _implementation_fingerprint,
    )
    from repo2rlenv.pipelines.recipes.programgen.export import annotate_task

    if (task / "task.toml").is_file():
        annotate_task(task, org=config.export_org, source_license=config.export_license)
    view = TaskArtifacts.open(task)
    reference, tests, spec, environment = (
        promotion.reference,
        promotion.tests,
        promotion.spec,
        promotion.environment,
    )
    payload = {
        "schema_version": "programgen.generation-evidence.v1",
        "mode": normalize_mode(config.mode),
        "source": {"repo": ref.url, "commit": ref.commit},
        "policy": production_policy(config),
        "catalog_sha256": sha256_file(view.catalog),
        "scoring_files": view.generation_contract(),
        "quality_inputs": {},
        "config_fingerprint": _config_fingerprint(config),
        "implementation_sha256": _implementation_fingerprint(),
    }
    payload["target_sources"] = target_source_inventory(
        reference.repo_path,
        public=view.task / "workspace" if view.mode == "forward" else None,
        executable=reference.build.executable if reference.build else None,
    )
    if view.mode == "reverse":
        payload["quality_inputs"] = {
            key: tests.test_manifest.get(key)
            for key in (
                "strategy",
                "test_generation_source",
                "dummy_validation",
                "assertion_lint",
                "coverage_categories",
                "semantic_review",
            )
        }
        payload["quality_inputs"].update(public_agent_metadata(tests.test_manifest))
        payload["archives"] = {
            path.name: sha256_file(path) for path in sorted(view.branches.glob("*.tar.gz"))
        }
    else:
        profile = reference.extra.get("repo_profile")
        payload["quality_inputs"] = {
            "selection": reference.extra.get("selection"),
            "repo_profile": asdict(profile) if is_dataclass(profile) else None,
            "docs_manifest": spec.docs_manifest,
            "final_image": (environment.manifest or {}).get("final_image"),
            "runtime_manifest": reference.repo_env.runtime_manifest if reference.repo_env else None,
            "test_import_contract": tests.test_manifest.get("test_import_contract", []),
            "environment_recipe": reference.repo_env.environment_recipe
            if reference.repo_env
            else {},
        }
        payload["instruction_sha256"] = sha256_file(view.task / "instruction.md")
    atomic_write_json(view.evidence / "generation.json", jsonable(payload))


def derive_historical_evidence(
    task: Path,
    *,
    state: Path,
    output: Path,
    build_state: Path | None = None,
    repo: Path | None = None,
    config=None,
    forward_state_dir: Path | None = None,
) -> dict:
    """Create external, labelled evidence from original state plus frozen source.

    Old tasks are never rewritten. Missing state is not replaced by favourable
    defaults. Python profiles can be reconstructed deterministically; other
    historical languages need their original complete component evidence.
    Pass forward_state_dir for a historical layout with a different stage
    directory. Relative paths are resolved under state, and the directory
    must be within the original state tree.
    """
    view = TaskArtifacts.open(task)
    output = output.resolve()
    if output.is_relative_to(view.task):
        raise ValueError("historical derived evidence must be outside the original task")
    if output.exists():
        raise FileExistsError(output)
    source = view.source()
    payload = {
        "schema_version": "programgen.generation-evidence.v1",
        "mode": view.mode,
        "source": source,
        "catalog_sha256": sha256_file(view.catalog),
        "scoring_files": view.generation_contract(),
        "origin": "historical-state-and-frozen-source-reconstruction",
        "derivation_inputs": {},
    }
    inputs = payload["derivation_inputs"]

    def input_name(path):
        for name, root in (("state", state), ("build", build_state)):
            if root is not None and path.is_relative_to(root):
                return name + "/" + path.relative_to(root).as_posix()
        raise ValueError("unexpected historical evidence input")

    def original(path):
        inputs[input_name(path)] = sha256_file(path)
        return read_object(path)

    if view.mode == "reverse":
        manifest = original(state / "tests/test_manifest.json")
        if sha256_file(state / "tests/tests.json") != payload["catalog_sha256"]:
            raise ValueError("historical state catalog differs from the published task")
        payload["archives"] = {
            path.name: sha256_file(path) for path in sorted(view.branches.glob("*.tar.gz"))
        }
        for name, digest in payload["archives"].items():
            if sha256_file(state / "tests/branches" / name) != digest:
                raise ValueError(
                    "historical state archive differs from the published task: " + name
                )
        payload["quality_inputs"] = {
            key: manifest.get(key)
            for key in (
                "strategy",
                "test_generation_source",
                "dummy_validation",
                "assertion_lint",
                "coverage_categories",
                "semantic_review",
            )
        }
        payload["quality_inputs"].update(public_agent_metadata(manifest))
    else:
        if build_state is None or repo is None or config is None:
            raise ValueError(
                "NL2Repo historical reconstruction needs --build-state, --repo and --config"
            )
        state = state.resolve()
        forward_state = (state / (forward_state_dir or "forward")).resolve()
        if not forward_state.is_relative_to(state):
            raise ValueError("forward_state_dir must be within state")
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        if commit != source.get("commit"):
            raise ValueError("historical profiling checkout does not match the task commit")
        precheck = original(build_state / "forward_precheck.json")
        if precheck.get("commit") != commit:
            raise ValueError("historical precheck commit does not match the task")
        raw_path = build_state / "logs/forward_precheck.log"
        trace_path = build_state / "forward_coverage_traces.json"
        traces = original(trace_path)
        inputs[input_name(raw_path)] = sha256_file(raw_path)
        selection = {
            **precheck["selection"],
            "raw_output": raw_path.read_text(),
            "coverage_traces": traces,
        }
        profile_record = original(forward_state / "repo_profile.json")
        if profile_record.get("language") != "python":
            raise ValueError(
                "this historical profile lacks full components; deterministic reconstruction supports Python"
            )
        from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
        from repo2rlenv.pipelines.recipes.programgen.engine.models import ProjectProfile
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.profiles import (
            profile_repository,
        )
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
            get_adapter,
        )

        project = ProjectProfile(language="python", build_system="python")
        profile = profile_repository(
            config,
            StageState(output.parent / (output.stem + "-profile")),
            repo,
            project,
            get_adapter(project, repo, max_measured_tests=config.env.max_measured_tests),
            coverage_traces={key: set(value) for key, value in traces.items()},
        )
        for key, actual in (
            ("direct", [row.import_path for row in profile.direct]),
            ("core_indirect", [row.import_path for row in profile.core_indirect]),
        ):
            if sorted(actual) != sorted(profile_record[key]):
                raise ValueError("reconstructed profile differs from original " + key)
        if sha256_file(forward_state / "document.md") != sha256_file(view.task / "instruction.md"):
            raise ValueError("published instruction differs from original complete document")
        if sha256_file(forward_state / "test_patch.diff") != sha256_file(
            view.task / "tests/test_patch.diff"
        ):
            raise ValueError("published hidden patch differs from original state")
        images = original(forward_state / "images.json")
        payload["instruction_sha256"] = sha256_file(view.task / "instruction.md")
        payload["quality_inputs"] = {
            "selection": selection,
            "repo_profile": asdict(profile),
            "docs_manifest": original(forward_state / "docs_manifest.json"),
            "final_image": images.get("final_image"),
            "runtime_manifest": precheck["runtime_manifest"],
        }
        payload["profiling_source"] = {
            "commit": commit,
            "files": file_hashes(repo, exclude=(".git", ".venv", "venv", "__pycache__")),
        }
        payload["target_sources"] = target_source_inventory(repo, public=view.task / "workspace")
    atomic_write_json(output, jsonable(payload))
    return payload
