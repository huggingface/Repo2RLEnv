# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""One explicit verification boundary for create, produce and standalone replay."""

from __future__ import annotations

import shutil
import time
import uuid
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine import __version__
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    atomic_write_json,
    sha256_file,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    TaskArtifacts,
    file_hashes,
    json_digest,
    read_object,
    validate_native_task,
    validate_task,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import replay_consumer
from repo2rlenv.pipelines.recipes.programgen.engine.verification.forward import inspect_forward
from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import POLICY_VERSION
from repo2rlenv.pipelines.recipes.programgen.engine.verification.reverse import inspect_reverse


def verify_task(
    task: Path,
    *,
    level: str = "full",
    evidence: Path | None = None,
    generation: Path | None = None,
    review_config=None,
    owner: str | None = None,
    oracle_override: Path | None = None,
) -> dict:
    if level not in {"layout", "quality", "full"}:
        raise ValueError(f"unknown verification level: {level}")
    view = TaskArtifacts.open(task)
    evidence = (evidence or view.evidence / "runs" / uuid.uuid4().hex).resolve()
    if evidence.is_relative_to(view.task) and not evidence.is_relative_to(view.evidence):
        raise ValueError("verification output inside a task must be under .programgen-verification")
    evidence.mkdir(parents=True, exist_ok=False)
    payload = view.payload()
    result = {
        "schema_version": "programgen.verification.v1",
        "policy": POLICY_VERSION,
        "programgen_version": __version__,
        "mode": view.mode,
        "level": level,
        "task": str(view.task),
        "started_at": time.time(),
        "passed": False,
        "certified": False,
        "payload_sha256": json_digest(payload),
        "payload_files": payload,
        "layout": {"status": "unverified"},
        "quality": {"status": "unverified"},
        "consumer": {"status": "unverified"},
        "evidence_directory": str(evidence),
    }
    try:
        if view.native:
            validate_native_task(view.task)
            layout = {"passed": True, "layout": "programbench-native"}
        else:
            layout = validate_task(view.task, mode=view.mode)
            layout.pop("quality", None)
        result["layout"] = {**layout, "status": "passed" if layout["passed"] else "failed"}
        if not layout["passed"]:
            raise ValueError("layout or recorded quality decision failed")
        if level in {"quality", "full"}:
            source = generation or view.evidence / "generation.json"
            inputs = read_object(source) if source.is_file() else {}
            result["generation_source"] = {
                "path": str(source),
                "sha256": sha256_file(source) if source.is_file() else None,
                "origin": inputs.get("origin", "generation-time"),
            }
            if review_config is not None:
                if view.mode != "reverse":
                    raise ValueError("--review-config is for ProgramBench semantic review")
                from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
                    review_test_suite,
                )

                quality_inputs = inputs.get("quality_inputs") or {}
                if not quality_inputs.get("dummy_validation"):
                    raise ValueError("semantic review requires original per-ID execution evidence")
                quality_inputs["semantic_review"] = review_test_suite(
                    catalog=view.catalog,
                    branches=view.branches,
                    validation=quality_inputs["dummy_validation"],
                    config=review_config,
                    workspace=evidence / "semantic-review",
                )
                quality_inputs["semantic_review_required"] = True
                inputs["quality_inputs"] = quality_inputs
            atomic_write_json(evidence / "generation.json", inputs)
            quality = (inspect_reverse if view.mode == "reverse" else inspect_forward)(view, inputs)
            result["quality"] = {**quality, "status": "passed" if quality["passed"] else "failed"}
            if not quality["passed"]:
                raise ValueError("quality evidence failed: " + "; ".join(quality["errors"]))
        if level == "full":
            consumer = replay_consumer(
                view.task,
                evidence / "consumer",
                owner=owner,
                oracle_override=oracle_override,
                target_sources=inputs.get("target_sources"),
            )
            result["consumer"] = {
                **consumer,
                "status": "passed" if consumer["passed"] else "failed",
            }
            if not consumer["passed"]:
                raise ValueError(
                    "original consumer replay failed: "
                    + str(consumer.get("error") or consumer.get("cleanup_errors"))
                )
        if payload != view.payload():
            raise ValueError("verification changed task payload bytes, links or permissions")
        result["passed"] = True
        # Override experiments are visible diagnostic results, never production
        # certificates for the original task/oracle pair.
        result["certified"] = level == "full" and oracle_override is None
    except Exception as exc:
        result["error"] = str(exc)
    result["task_payload_unchanged"] = payload == view.payload()
    result["finished_at"] = time.time()
    result["evidence_files"] = file_hashes(
        evidence,
        exclude=(
            "consumer/shared-workspace",
            "consumer/shared-tmp",
            "consumer/socket",
            "consumer/native-harbor-adapter",
            "consumer/.programgen-home",
            "consumer/.programgen-tmp",
        ),
    )
    atomic_write_json(evidence / "result.json", result)
    return result


def certify_task(task: Path, *, config, work: Path, owner: str | None = None) -> dict:
    """Execute the full gate before atomic production publication; retain failures."""
    from repo2rlenv.pipelines.recipes.programgen.engine.production import (
        _config_fingerprint,
        _implementation_fingerprint,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import (
        require_production_policy,
    )

    view = TaskArtifacts.open(task)
    policy = require_production_policy(config)
    generation = read_object(view.evidence / "generation.json")
    if (
        generation.get("policy") != policy
        or generation.get("config_fingerprint") != _config_fingerprint(config)
        or generation.get("implementation_sha256") != _implementation_fingerprint()
    ):
        raise ValueError("generation evidence does not match the effective production policy")
    report = verify_task(task, evidence=work / ("verify-" + uuid.uuid4().hex), owner=owner)
    if not report["certified"]:
        message = f"strict verification failed; {report['error']}; evidence: {report['evidence_directory']}"
        consumer = report.get("consumer") or {}
        isolation = consumer.get("source-isolation", {}).get("result", {})
        if (
            consumer.get("failure_kind") == "quality-rejected"
            or report.get("quality", {}).get("status") == "failed"
            or isolation.get("passed") is False
            or consumer.get("error") in {"empty implementation accepted", "dummy was accepted"}
        ):
            from repo2rlenv.pipelines.recipes.programgen.engine.models import QualityDecision
            from repo2rlenv.pipelines.recipes.programgen.engine.pipeline import QualityRejected

            raise QualityRejected(QualityDecision("terminal", feedback=(message,)))
        raise ValueError(message)
    source = Path(report["evidence_directory"])
    target = view.evidence / "certification"
    target.mkdir(parents=True, exist_ok=True)
    # Copy the portable diagnostic evidence, not temporary oracle workspaces.
    for name in report["evidence_files"]:
        original = source / name
        if original.is_file() and not original.is_symlink():
            copied = target / name
            copied.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, copied)
    report.update(
        config_fingerprint=_config_fingerprint(config),
        implementation_sha256=_implementation_fingerprint(),
    )
    atomic_write_json(target / "result.json", report)
    if view.mode == "forward":
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env_agent import (
            cache_certified_recipe,
        )

        try:
            cache_certified_recipe(config, generation, sha256_file(target / "result.json"))
        except OSError as error:
            # A read-only/ unavailable advisory cache must not invalidate an
            # independently certified task. Retain the diagnostic externally.
            atomic_write_json(work / "environment-cache-warning.json", {"error": str(error)})
    return {
        "certified": True,
        "policy": POLICY_VERSION,
        "payload_sha256": report["payload_sha256"],
        "certificate_sha256": sha256_file(target / "result.json"),
        "evidence_sha256": json_digest(file_hashes(target)),
    }
