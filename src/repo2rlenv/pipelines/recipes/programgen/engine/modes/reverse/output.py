# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes reverse output."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.agent import raise_for_retryable_agent_response
from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    run_agent_session as run_claude_code_session,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import clean_docs_prompt
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts import append_verifiable_task
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import (
    NATIVE_HARBOR_SCORING_SCHEMA,
    native_harbor_grader_sha256,
    public_docs_manifest,
    validate_harbor_task,
    write_harbor_task,
)
from repo2rlenv.pipelines.recipes.programgen.engine.config import (
    agent_provenance,
    public_agent_metadata,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    ProjectProfile,
    ReferenceBuild,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    _branch_names,
    _count_tests,
    _test_generation_rejection_reason,
    write_quality_report,
)

IMPLEMENTATION_HINTS = re.compile(
    r"\b(implementation|internal|architecture|algorithm|contributing|developer|build from source)\b",
    re.IGNORECASE,
)


GOLDEN_HINTS = re.compile(
    r"(^|[^a-z0-9])(expected|golden|snapshot|answer|baseline)([^a-z0-9]|$)",
    re.IGNORECASE,
)


def clean_usage_docs(raw_docs: list[Path], dest: Path, *, asset_policy: str = "auto") -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {
        "included": [],
        "excluded": [],
        "generated_from_help": False,
        "asset_policy": asset_policy,
        "leak_scan_pass": True,
    }
    if not raw_docs:
        (dest / "USAGE.md").write_text(
            "# Usage\n\nNo upstream usage documentation was detected. Use "
            "`/workspace/executable --help` and related subcommand help to infer behavior.\n"
        )
        manifest["generated_from_help"] = True
        return manifest

    for path in raw_docs:
        if _looks_like_source(path):
            manifest["excluded"].append({"path": path.name, "reason": "source-like extension"})
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            manifest["excluded"].append({"path": path.name, "reason": "unreadable"})
            continue
        cleaned = _strip_implementation_sections(text)
        if not cleaned.strip():
            manifest["excluded"].append(
                {"path": path.name, "reason": "no usage content after cleaning"}
            )
            continue
        out_name = _safe_name(path)
        (dest / out_name).write_text(cleaned)
        manifest["included"].append({"source": path.name, "output": out_name})
    if not manifest["included"]:
        (dest / "USAGE.md").write_text(
            "# Usage\n\nThe original documentation did not contain safe usage text. "
            "Probe `/workspace/executable` for supported commands and flags.\n"
        )
        manifest["generated_from_help"] = True
    (dest / "docs_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest


def copy_assets(repo_path: Path, dest: Path, *, policy: str) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    if policy == "none":
        return {
            "included": [],
            "excluded": [],
            "policy": policy,
            "leak_scan_pass": True,
        }
    suffixes = {
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".csv",
        ".txt",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".tif",
        ".tiff",
        ".bmp",
        ".bin",
    }
    included = []
    excluded = []
    for root_name in ("examples", "fixtures", "testdata", "samples"):
        root = repo_path / root_name
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_path)
            reason = _asset_exclusion_reason(path)
            if reason:
                excluded.append({"path": str(rel), "reason": reason})
                continue
            if path.suffix.lower() in suffixes and path.stat().st_size <= 2_000_000:
                out = dest / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, out)
                included.append(str(rel))
            else:
                excluded.append({"path": str(rel), "reason": "unsupported type or too large"})
    manifest = {
        "included": included,
        "excluded": excluded,
        "policy": policy,
        "leak_scan_pass": True,
    }
    (dest / "assets_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest


def _strip_implementation_sections(text: str) -> str:
    lines = text.splitlines()
    kept: list[str] = []
    skip_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            skip_fence = not skip_fence
            continue
        if skip_fence:
            continue
        if stripped.startswith("#") and IMPLEMENTATION_HINTS.search(stripped):
            continue
        if IMPLEMENTATION_HINTS.search(stripped) and len(stripped) < 120:
            continue
        kept.append(line)
    return "\n".join(kept).strip() + "\n"


def _looks_like_source(path: Path) -> bool:
    return path.suffix.lower() in {
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".go",
        ".rs",
        ".py",
        ".js",
        ".ts",
        ".java",
        ".hs",
        ".zig",
    }


def _asset_exclusion_reason(path: Path) -> str | None:
    if _looks_like_source(path):
        return "source-like extension"
    if path.suffix.lower() in {".zip", ".tar", ".gz", ".xz", ".bz2", ".7z"}:
        return "archive"
    if GOLDEN_HINTS.search(path.name):
        return "golden-or-expected fixture"
    if path.stat().st_size > 2_000_000:
        return "too large"
    if path.suffix.lower() in {
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".csv",
    }:
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            return "unreadable"
        if IMPLEMENTATION_HINTS.search(text[:20_000]):
            return "implementation detail"
    return None


def _safe_name(path: Path) -> str:
    return str(path.name).replace("/", "_")


def run_docs_stage(
    *,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    profile: ProjectProfile,
    repair_feedback: str | None = None,
) -> tuple[list[Path], Path, dict]:
    state.start("docs")
    docs_dir = state.root / "docs" / "clean"
    assets_dir = state.root / "docs" / "assets"
    manifest_path = state.root / "docs" / "docs_manifest.json"

    agent_docs = (
        _recover_existing_docs(manifest_path, docs_dir, assets_dir) if config.resume else None
    )
    if (
        agent_docs is None
        and config.agent.run_agent
        and config.docs.clean_docs
        and not config.dry_run
    ):
        prompt = clean_docs_prompt(ref, repo_path, manifest_path)
        if repair_feedback:
            prompt += (
                "\nThe previous documentation failed validation: "
                + repair_feedback
                + ". Repair only the usage documentation and its manifest. Read the pinned "
                "repository docs, preserve necessary behavior, and omit implementation details. "
                "Do not modify the executable, tests, or quality thresholds. Finish promptly; "
                "report any remaining limitation honestly.\n"
            )
        result = run_claude_code_session(
            prompt=prompt,
            cwd=repo_path,
            log_path=state.logs_dir / "docs_agent.jsonl",
            config=config.agent,
            manifest_path=manifest_path,
        )
        raise_for_retryable_agent_response(result)
        if not result.success:
            state.log(
                "docs_agent_fallback.log",
                result.error or "agent did not produce manifest; using deterministic cleaner",
            )
        else:
            agent_docs = _adopt_agent_docs(manifest_path, docs_dir, assets_dir)

    if agent_docs is None:
        docs_manifest = clean_usage_docs(
            profile.docs, docs_dir, asset_policy=config.docs.asset_policy
        )
        assets_manifest = copy_assets(repo_path, assets_dir, policy=config.docs.asset_policy)
        combined = {
            "docs": docs_manifest,
            "assets": assets_manifest,
            "leak_scan_pass": bool(docs_manifest.get("leak_scan_pass", True))
            and bool(assets_manifest.get("leak_scan_pass", True)),
            "included": docs_manifest.get("included", []),
            "generated_from_help": docs_manifest.get("generated_from_help", False),
        }
    else:
        combined = agent_docs
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(combined, indent=2, sort_keys=True))
    clean_docs = [p for p in docs_dir.iterdir() if p.is_file() and p.name != "docs_manifest.json"]
    state.finish(
        "docs",
        {
            "docs": len(clean_docs),
            "assets": len(combined.get("assets", {}).get("included", [])),
        },
    )
    return clean_docs, assets_dir, combined


def _recover_existing_docs(manifest_path: Path, docs_dir: Path, assets_dir: Path) -> dict | None:
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    if (
        isinstance(manifest.get("docs"), dict)
        and isinstance(manifest.get("assets"), dict)
        and docs_dir.is_dir()
        and assets_dir.is_dir()
    ):
        return manifest
    return _adopt_agent_docs(manifest_path, docs_dir, assets_dir)


def _adopt_agent_docs(manifest_path: Path, docs_dir: Path, assets_dir: Path) -> dict | None:
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or not manifest.get("docs_dir"):
        return None
    source_docs = Path(manifest["docs_dir"])
    source_assets = Path(manifest["assets_dir"]) if manifest.get("assets_dir") else None
    if not source_docs.is_dir():
        return None
    source_resolved, target_resolved = source_docs.resolve(), docs_dir.resolve()
    if source_resolved != target_resolved:
        # Reject overlapping trees before deleting anything. The agent may
        # also write directly to docs/clean; that case requires no copy.
        if source_resolved.is_relative_to(target_resolved):
            return None
        if docs_dir.exists():
            shutil.rmtree(docs_dir)
        shutil.copytree(
            source_docs,
            docs_dir,
            ignore=lambda directory, names: [
                name for name in names if (Path(directory) / name).resolve() == target_resolved
            ],
        )
    assets_manifest = manifest.get("assets", {"included": [], "excluded": []})
    declared_assets = (
        assets_manifest.get("included", []) if isinstance(assets_manifest, dict) else []
    )
    if declared_assets and (
        source_assets is None or not any(path.is_file() for path in source_assets.rglob("*"))
    ):
        return None
    if source_assets is not None and source_assets.resolve() == assets_dir.resolve():
        assets_dir.mkdir(parents=True, exist_ok=True)
    elif source_assets is not None and source_assets.is_dir():
        if assets_dir.exists():
            shutil.rmtree(assets_dir)
        shutil.copytree(source_assets, assets_dir)
    else:
        assets_dir.mkdir(parents=True, exist_ok=True)
    return {
        "docs": manifest,
        "assets": assets_manifest,
        "leak_scan_pass": bool(manifest.get("leak_scan_pass", False)),
        "included": manifest.get("included", []),
        "generated_from_help": False,
    }


def run_harbor_stage(
    *,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    docs: list[Path],
    assets_dir: Path,
    branches_dir: Path,
    tests_json_path: Path,
    test_manifest: dict,
    docs_manifest: dict,
) -> Path:
    state.start("harbor")
    task_dir = config.output / "programgen" / ref.instance_id
    _ensure_publishable_tests(
        config=config,
        branches_dir=branches_dir,
        tests_json_path=tests_json_path,
        test_manifest=test_manifest,
    )
    materialized_build = write_harbor_task(
        task_dir=task_dir,
        ref=ref,
        profile=profile,
        build=build,
        docs=docs,
        branches_dir=branches_dir,
        tests_json_path=tests_json_path,
        force=config.force,
        assets_dir=assets_dir,
        test_manifest=test_manifest,
        agent=config.agent,
        builder_image=config.runtime.builder_image,
    )
    quality = write_quality_report(
        path=state.root / "quality_report.json",
        build_success=build is not None,
        test_count=int(test_manifest.get("test_count", 0)),
        assertion_lint=test_manifest.get("assertion_lint"),
        docs_manifest=docs_manifest.get("docs", docs_manifest),
        dummy_validation=test_manifest.get("dummy_validation"),
        coverage=test_manifest.get("coverage"),
        min_tests=config.tests.min_tests,
        layout_validation=_validate_harbor_files(task_dir),
        generated_tests=test_manifest,
        min_coverage_categories=config.tests.min_coverage_categories,
    )
    state.finish(
        "harbor",
        {
            "task_dir": str(task_dir),
            "recommended_for_training": quality["recommended_for_training"],
            "fixture_count": int(test_manifest.get("fixture_count", 0)),
        },
    )
    _write_task_manifest(
        task_dir=task_dir,
        config=config,
        state=state,
        ref=ref,
        profile=profile,
        build=materialized_build,
        docs=docs,
        test_manifest=test_manifest,
        docs_manifest=docs_manifest,
        quality=quality,
    )
    append_verifiable_task(
        config.output,
        f"programgen/{ref.instance_id}",
        quality,
    )
    return task_dir


def publish_harbor_stage(
    *,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    docs: list[Path],
    assets_dir: Path,
    branches_dir: Path,
    tests_json_path: Path,
    test_manifest: dict,
    docs_manifest: dict,
    quality: dict,
) -> Path:
    """Serialize already-evaluated artifacts; do not make a quality decision."""

    state.start("harbor")
    task_dir = config.output / "programgen" / ref.instance_id
    materialized_build = write_harbor_task(
        task_dir=task_dir,
        ref=ref,
        profile=profile,
        build=build,
        docs=docs,
        branches_dir=branches_dir,
        tests_json_path=tests_json_path,
        force=config.force,
        assets_dir=assets_dir,
        test_manifest=test_manifest,
        agent=config.agent,
        builder_image=config.runtime.builder_image,
    )
    validation = _validate_harbor_files(task_dir)
    if not validation.get("passed"):
        problems = list(validation.get("missing") or []) + list(validation.get("invalid") or [])
        raise RuntimeError(
            "harbor output writer produced an incomplete task: " + ", ".join(problems)
        )
    state.finish(
        "harbor",
        {
            "task_dir": str(task_dir),
            "recommended_for_training": bool(quality.get("recommended_for_training")),
            "fixture_count": int(test_manifest.get("fixture_count", 0)),
        },
    )
    _write_task_manifest(
        task_dir=task_dir,
        config=config,
        state=state,
        ref=ref,
        profile=profile,
        build=materialized_build,
        docs=docs,
        test_manifest=test_manifest,
        docs_manifest=docs_manifest,
        quality=quality,
    )
    append_verifiable_task(config.output, f"programgen/{ref.instance_id}", quality)
    return task_dir


class UnpublishableTestsError(ValueError):
    """Expected rejection when generated tests cannot pass the publishability gate."""


def _ensure_publishable_tests(
    *,
    config: CreateConfig,
    branches_dir: Path,
    tests_json_path: Path,
    test_manifest: dict,
) -> None:
    actual_count = _count_tests(tests_json_path)
    manifest_count = int(test_manifest.get("test_count", 0))
    if actual_count <= 0:
        reason = str(test_manifest.get("rejection_reason") or "")
        generic_reason = "agent-test-generation-unavailable-or-low-quality"
        if reason.strip() and reason.strip() != generic_reason:
            raise UnpublishableTestsError(f"generated tests are not publishable: {reason}")
        raise UnpublishableTestsError("generated tests are not publishable: no-active-tests")
    if manifest_count != actual_count:
        raise UnpublishableTestsError(
            "generated tests are not publishable: tests-json-manifest-count-mismatch "
            f"(tests_json={actual_count}, manifest={manifest_count})"
        )
    if config.tests.min_tests is not None and actual_count < int(config.tests.min_tests):
        raise UnpublishableTestsError(
            "generated tests are not publishable: "
            f"test-count-below-threshold ({actual_count} < {int(config.tests.min_tests)})"
        )
    missing_archives = [
        name
        for name in _branch_names(tests_json_path)
        if not (branches_dir / f"{name}.tar.gz").is_file()
    ]
    if missing_archives:
        raise UnpublishableTestsError(
            "generated tests are not publishable: missing-branch-archives "
            + ", ".join(missing_archives[:5])
        )
    if config.tests.require_agent_tests and not bool(test_manifest.get("training_eligible", False)):
        reason = test_manifest.get("rejection_reason") or _test_generation_rejection_reason(
            config, test_manifest
        )
        raise UnpublishableTestsError(f"generated tests are not publishable: {reason}")
    if getattr(config.tests, "semantic_review", False):
        from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
            suite_inventory,
            verify_semantic_review,
        )

        report = verify_semantic_review(
            test_manifest.get("semantic_review") or {},
            suite_inventory(tests_json_path, branches_dir),
            test_manifest.get("dummy_validation") or {},
            minimum=max(config.tests.min_tests or 200, config.tests.min_agent_tests or 200),
            categories=config.tests.min_coverage_categories,
        )
        if not report["passed"]:
            raise UnpublishableTestsError(
                "generated tests are not publishable: " + "; ".join(report["errors"])
            )


def _validate_harbor_files(task_dir: Path) -> dict:
    return validate_harbor_task(task_dir)


def _write_task_manifest(
    *,
    task_dir: Path,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    docs: list[Path],
    test_manifest: dict,
    docs_manifest: dict,
    quality: dict,
) -> None:
    provenance = public_agent_metadata(test_manifest).get("agent_provenance") or agent_provenance(
        config.agent
    )
    manifest = {
        "schema_version": "programgen.task_manifest.v1",
        "task": {
            "id": f"programgen/{ref.instance_id}",
            "instance_id": ref.instance_id,
            "task_dir": ".",
            "programbench_docker_image": f"programbench/{ref.docker_name}",
        },
        "source": {
            "repo": ref.url,
            "owner": ref.owner,
            "name": ref.name,
            "requested_ref": ref.requested_ref,
            "commit": ref.commit,
        },
        "generation": {
            "generator": "programgen",
            "config": _public_config(config),
            "agent_provenance": provenance,
        },
        "profile": {
            "language": profile.language,
            "build_system": profile.build_system,
            "difficulty": profile.difficulty,
            "candidate_binaries": profile.candidate_binaries,
            "docs": [path.name for path in docs],
            "reasons": profile.reasons,
            "source_files": profile.source_files,
            "code_lines": profile.code_lines,
            "risk_flags": profile.risk_flags,
        },
        "reference": {
            "sha256": build.sha256 if build else None,
            "source": build.source if build else None,
            "binary_name": build.binary_name if build else None,
            "runtime_dependencies": build.runtime_dependencies if build else [],
        },
        "tests": {
            "scoring_schema_version": NATIVE_HARBOR_SCORING_SCHEMA,
            "grader_sha256": native_harbor_grader_sha256(),
            "strategy": test_manifest.get("strategy"),
            "test_count": int(test_manifest.get("test_count", 0)),
            "branches": test_manifest.get("branches", []),
            "coverage": test_manifest.get("coverage", {}),
            "coverage_categories": test_manifest.get("coverage_categories", []),
            "ignored_test_count": int(test_manifest.get("ignored_test_count", 0)),
            "fixture_count": int(test_manifest.get("fixture_count", 0)),
            "generated_test_count": int(test_manifest.get("generated_test_count", 0)),
            "harvested_test_count": int(test_manifest.get("harvested_test_count", 0)),
            "flagged_tests": test_manifest.get("flagged_tests", []),
            "discarded_tests": test_manifest.get("discarded_tests", []),
            "agent_provenance": provenance,
        },
        "docs": public_docs_manifest(docs_manifest),
        "quality": {**quality, **public_agent_metadata(quality)},
        "stages": _stage_summary(state),
    }
    (task_dir / "task_manifest.json").write_text(_json_dump(manifest))


def _public_config(config: CreateConfig) -> dict:
    return {
        "mode": config.mode,
        "output_format": config.output_format,
        "tests": {
            "min_tests": config.tests.min_tests,
            "validate_dummy": config.tests.validate_dummy,
            "strict_assertions": config.tests.strict_assertions,
        },
    }


def _stage_summary(state: StageState) -> dict:
    """Keep publication metadata stable; execution timing stays in work state."""
    try:
        data = json.loads(state.path.read_text())
    except OSError:
        return {}
    return {name: {"status": stage.get("status")} for name, stage in data.get("stages", {}).items()}


def _json_dump(data: object) -> str:
    import json

    return json.dumps(data, indent=2, sort_keys=True, default=str)
