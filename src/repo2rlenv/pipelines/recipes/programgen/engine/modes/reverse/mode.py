# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts import append_verifiable_task
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import (
    write_programbench_native_task,
    write_programbench_native_validation,
)
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.oracle_runtime import (
    inspect_native_reference,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.probes import smoke_probe
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import resolve_runtime
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    BuildabilityResult,
    PromotionResult,
    QualityDecision,
    ReferenceBuild,
    StaticResult,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import (
    EnvArtifacts,
    ReferenceArtifacts,
    SpecArtifacts,
    TaskMode,
    TestArtifacts,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.output import (
    _ensure_publishable_tests,
    publish_harbor_stage,
    run_docs_stage,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.reference import (
    run_build_stage,
    run_resolve_stage,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.test_artifacts import (
    write_quality_report,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.tests import run_test_stage


class ReverseMode(TaskMode):
    """Reverse mode (ProgramBench-style): gold executable + agent-generated black-box tests.

    Reuses the existing module-level stage implementations while exposing
    buildability, promotion, quality evaluation, and publishing through the
    shared ModeHandler contract.
    """

    name = "reverse"

    def static_check(
        self,
        *,
        candidate: dict | None = None,
    ) -> StaticResult:
        repo_path, profile, triviality = run_resolve_stage(
            self.config,
            self.state,
            self.ref,
        )
        runtime_manifest = resolve_runtime(repo_path, profile, self.config.runtime)
        self.state.finish(
            "static_check",
            {
                "instance_id": self.ref.instance_id,
                "language": profile.language,
                "runtime_fingerprint": runtime_manifest.get("fingerprint"),
            },
        )
        return StaticResult(
            ref=self.ref,
            repo_path=repo_path,
            profile=profile,
            runtime_manifest=runtime_manifest,
            work_dir=self.state.root,
            candidate=dict(candidate or {}),
            metadata={
                "triviality": {
                    "is_trivial": triviality.is_trivial,
                    "score": triviality.score,
                    "reasons": list(triviality.reasons),
                }
            },
        )

    def check_buildability(self, static: StaticResult) -> BuildabilityResult:
        profile = static.profile
        if (
            profile.build_system in {"python", "npm"}
            and not profile.candidate_binaries
            and self.config.executable is None
        ):
            return BuildabilityResult(
                static=static,
                mode="reverse",
                status="failed",
                reason="no-executable-entrypoint",
                failure_kind="profile",
            )
        if profile.build_system not in {
            "go",
            "cargo",
            "cmake",
            "make",
            "autotools",
            "python",
            "npm",
        }:
            return BuildabilityResult(
                static=static,
                mode="reverse",
                status="failed",
                reason=f"profile-build-system-{profile.build_system}",
                failure_kind="profile",
            )
        if (
            profile.build_system in {"python", "npm"}
            and self.config.executable is None
            and not self.config.dry_run
        ):
            return BuildabilityResult(
                static=static,
                mode="reverse",
                status="failed",
                reason="unsupported-reference: interpreted Reverse entrypoints cannot be promoted; use Forward for this repository",
                failure_kind="reference-policy",
            )
        timeout = int(static.metadata.get("smoke_timeout_seconds") or 10)
        injected_builder = static.metadata.get("_reference_builder")
        if callable(injected_builder):
            reference_build = injected_builder(
                repo_path=static.repo_path,
                ref=static.ref,
                profile=profile,
                binary=self.config.binary,
                work_dir=static.work_dir,
                runtime=self.config.runtime,
                runtime_manifest=static.runtime_manifest,
                smoke_timeout_seconds=timeout,
            )
        else:
            reference_build = run_build_stage(
                config=self.config,
                state=self.state,
                ref=static.ref,
                repo_path=static.repo_path,
                profile=profile,
                runtime_manifest=static.runtime_manifest,
                smoke_timeout_seconds=timeout,
            )
        reference = ReferenceArtifacts(
            repo_path=static.repo_path,
            profile=profile,
            build=reference_build,
            extra={"triviality": static.metadata.get("triviality", {})},
        )
        smoke = None
        if reference_build is not None:
            try:
                inspect_native_reference(
                    reference_build.executable, reference_build.runtime_dependencies
                )
            except ValueError as exc:
                return BuildabilityResult(
                    static=static,
                    mode="reverse",
                    status="failed",
                    reason=str(exc),
                    failure_kind="reference-policy",
                )
            recorded = reference_build.build_manifest.get("smoke")
            smoke = (
                recorded
                if isinstance(recorded, dict) and "accepted" in recorded
                else (static.metadata.get("_smoke_probe") or smoke_probe)(
                    reference_build.executable,
                    timeout=timeout,
                )
            )
            if not bool(smoke.get("accepted")):
                return BuildabilityResult(
                    static=static,
                    mode="reverse",
                    status="failed",
                    artifacts={"smoke": smoke},
                    reason=str(smoke.get("reason") or "smoke check failed"),
                    failure_kind="smoke",
                )
        artifacts = {
            "_reference": reference,
            "executable": (
                str(reference_build.executable) if reference_build is not None else None
            ),
            "executable_sha256": (reference_build.sha256 if reference_build is not None else None),
            "binary_name": (reference_build.binary_name if reference_build is not None else None),
            "build_script": (reference_build.build_script if reference_build is not None else None),
            "build_source": (reference_build.source if reference_build is not None else None),
            "runtime_dependencies": (
                list(reference_build.runtime_dependencies) if reference_build is not None else []
            ),
            "build_manifest": (
                dict(reference_build.build_manifest) if reference_build is not None else {}
            ),
            "smoke": smoke,
        }
        return BuildabilityResult(
            static=static,
            mode="reverse",
            status="passed",
            artifacts=artifacts,
        )

    def reference_from_buildability(
        self,
        buildability: BuildabilityResult,
    ) -> ReferenceArtifacts:
        existing = buildability.artifacts.get("_reference")
        if isinstance(existing, ReferenceArtifacts):
            return existing
        executable = buildability.artifacts.get("executable")
        reference_build = None
        if executable:
            reference_build = ReferenceBuild(
                executable=Path(str(executable)),
                sha256=str(buildability.artifacts.get("executable_sha256") or ""),
                build_script=str(buildability.artifacts.get("build_script") or ""),
                binary_name=str(
                    buildability.artifacts.get("binary_name") or buildability.static.ref.name
                ),
                source=str(buildability.artifacts.get("build_source") or "restored-buildability"),
                runtime_dependencies=[
                    str(item)
                    for item in buildability.artifacts.get(
                        "runtime_dependencies",
                        [],
                    )
                ],
                build_manifest=(
                    dict(buildability.artifacts.get("build_manifest"))
                    if isinstance(
                        buildability.artifacts.get("build_manifest"),
                        dict,
                    )
                    else {}
                ),
            )
        return ReferenceArtifacts(
            repo_path=buildability.static.repo_path,
            profile=buildability.static.profile,
            build=reference_build,
            extra={
                "triviality": buildability.static.metadata.get(
                    "triviality",
                    {},
                )
            },
        )

    def acquire_reference(self) -> ReferenceArtifacts:
        static = self.static_check()
        result = self.check_buildability(static)
        if not result.accepted:
            raise RuntimeError(result.reason or "reverse buildability failed")
        return self.reference_from_buildability(result)

    def acquire_tests(self, reference: ReferenceArtifacts) -> TestArtifacts:
        if not self.config.dry_run:
            if reference.build is None:
                raise ValueError("unsupported-reference: no native reference build")
            inspect_native_reference(
                reference.build.executable, reference.build.runtime_dependencies
            )
        branches_dir, tests_json_path, test_manifest = run_test_stage(
            config=self.config,
            state=self.state,
            ref=self.ref,
            repo_path=reference.repo_path,
            build=reference.build,
        )
        if not self.config.dry_run:
            _ensure_publishable_tests(
                config=self.config,
                branches_dir=branches_dir,
                tests_json_path=tests_json_path,
                test_manifest=test_manifest,
            )
        return TestArtifacts(
            branches_dir=branches_dir,
            tests_json_path=tests_json_path,
            test_manifest=test_manifest,
        )

    def build_spec(self, reference: ReferenceArtifacts, tests: TestArtifacts) -> SpecArtifacts:
        clean_docs, assets_dir, docs_manifest = run_docs_stage(
            config=self.config,
            state=self.state,
            ref=self.ref,
            repo_path=reference.repo_path,
            profile=reference.profile,
        )
        return SpecArtifacts(docs=clean_docs, assets_dir=assets_dir, docs_manifest=docs_manifest)

    def prepare_environment(self, reference, tests, spec) -> EnvArtifacts:
        return EnvArtifacts()

    def evaluate_quality(self, promotion: PromotionResult, *, attempt: int = 0) -> QualityDecision:
        decision = super().evaluate_quality(promotion, attempt=attempt)
        if (
            decision.report.get("documentation_repairable") is True
            and self.config.agent.run_agent
            and self.config.docs.clean_docs
            and not self.config.dry_run
        ):
            return replace(decision, status="repairable")
        return decision

    def repair_spec(self, reference, tests, previous, repair_report) -> SpecArtifacts:
        # Keep earlier manifests and traces intact. The coordinator retains the
        # reference and validated tests, and enforces max_repair_attempts.
        state = StageState(self.state.root / "docs-repairs" / uuid4().hex)
        state.write_json("feedback.json", repair_report)
        docs, assets, manifest = run_docs_stage(
            config=replace(self.config, resume=False),
            state=state,
            ref=self.ref,
            repo_path=reference.repo_path,
            profile=reference.profile,
            repair_feedback=str(repair_report.get("rejection_reason") or "invalid documentation"),
        )
        return SpecArtifacts(docs=docs, assets_dir=assets, docs_manifest=manifest)

    def reuse_environment_after_spec_repair(self, repair_report) -> bool:
        return True

    def quality_gate(self, reference, tests, spec, env) -> dict:
        config = self.config
        branches_dir = tests.branches_dir
        tests_json_path = tests.tests_json_path
        if branches_dir is None or tests_json_path is None:
            raise ValueError("reverse promotion is missing generated tests")
        _ensure_publishable_tests(
            config=config,
            branches_dir=branches_dir,
            tests_json_path=tests_json_path,
            test_manifest=tests.test_manifest,
        )
        common = {
            "build_success": reference.build is not None,
            "test_count": int(tests.test_manifest.get("test_count", 0)),
            "assertion_lint": tests.test_manifest.get("assertion_lint"),
            "docs_manifest": spec.docs_manifest.get(
                "docs",
                spec.docs_manifest,
            ),
            "dummy_validation": tests.test_manifest.get("dummy_validation"),
            "coverage": tests.test_manifest.get("coverage"),
            "min_tests": config.tests.min_tests,
            "generated_tests": tests.test_manifest,
            "min_coverage_categories": config.tests.min_coverage_categories,
        }
        native_quality = None
        if config.output_format in {"programbench-native", "both"}:
            native_quality = write_quality_report(
                path=self.state.root / "quality_report.native.json",
                **common,
            )
        harbor_quality = None
        if config.output_format in {"harbor", "both"}:
            harbor_quality = write_quality_report(
                path=self.state.root / "quality_report.json",
                layout_validation={
                    "passed": True,
                    "phase": "prepublish-writer-contract",
                },
                **common,
            )
        primary = harbor_quality or native_quality or {}
        return {
            **primary,
            "native": native_quality,
            "harbor": harbor_quality,
        }

    def write_output(self, reference, tests, spec, env, quality) -> Path:
        config = self.config
        state = self.state
        ref = self.ref
        profile = reference.profile
        reference_build = reference.build
        branches_dir = tests.branches_dir
        tests_json_path = tests.tests_json_path
        test_manifest = tests.test_manifest
        clean_docs = spec.docs
        assets_dir = spec.assets_dir
        docs_manifest = spec.docs_manifest

        native_task_dir = None
        if config.output_format in {"programbench-native", "both"}:
            native_quality = (
                quality.get("native") if isinstance(quality.get("native"), dict) else quality
            )
            native_task_dir = write_programbench_native_task(
                native_output=config.native_output,
                ref=ref,
                profile=profile,
                build=reference_build,
                docs=clean_docs,
                assets_dir=assets_dir,
                branches_dir=branches_dir,
                tests_json_path=tests_json_path,
                test_manifest=test_manifest,
                docs_manifest=docs_manifest,
                quality=native_quality,
                force=config.force,
                builder_image=config.runtime.builder_image,
            )
            write_programbench_native_validation(
                native_output=config.native_output,
                ref=ref,
                test_manifest=test_manifest,
                quality=native_quality,
            )
            append_verifiable_task(
                config.native_output,
                ref.instance_id,
                native_quality,
            )
        harbor_task_dir = None
        if config.output_format in {"harbor", "both"}:
            harbor_quality = (
                quality.get("harbor") if isinstance(quality.get("harbor"), dict) else quality
            )
            harbor_task_dir = publish_harbor_stage(
                config=config,
                state=state,
                ref=ref,
                profile=profile,
                build=reference_build,
                docs=clean_docs,
                assets_dir=assets_dir,
                branches_dir=branches_dir,
                tests_json_path=tests_json_path,
                test_manifest=test_manifest,
                docs_manifest=docs_manifest,
                quality=harbor_quality,
            )

        return native_task_dir or harbor_task_dir


from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.output import run_harbor_stage  # noqa: E402

__all__ = [
    "ReverseMode",
    "publish_harbor_stage",
    "run_build_stage",
    "run_docs_stage",
    "run_harbor_stage",
    "run_resolve_stage",
    "run_test_stage",
]
