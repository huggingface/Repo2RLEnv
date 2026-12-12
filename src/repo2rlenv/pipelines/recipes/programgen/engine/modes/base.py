# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

# ModeHandler is the strategy seam that lets one pipeline support multiple
# task-generation modes while sharing static check, buildability, promotion,
# quality evaluation, and publishing. CandidateFlow owns that fixed order;
# concrete handlers own only their mode-specific work. TaskMode below remains
# a compatibility adapter for the older artifact-oriented hook implementations.
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import run_static_check
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    BuildabilityResult,
    CreateConfig,
    ProjectProfile,
    PromotionResult,
    PublishedTask,
    QualityDecision,
    ReferenceBuild,
    RepoEnv,
    RepoRef,
    StaticResult,
)


@dataclass
class ReferenceArtifacts:
    """Whatever the recipe acquires as 'the thing tests run against'."""

    repo_path: Path
    profile: ProjectProfile
    build: ReferenceBuild | None = None  # reverse: gold executable
    repo_env: RepoEnv | None = None  # forward: docker env (pg_core)
    extra: dict = field(default_factory=dict)  # mode-specific scratch


@dataclass
class TestArtifacts:
    branches_dir: Path | None = None  # reverse
    tests_json_path: Path | None = None  # reverse
    test_manifest: dict = field(default_factory=dict)  # both (forward stores test_patch etc.)


@dataclass
class SpecArtifacts:
    """Docs / instruction for the inference image."""

    docs: list[Path] = field(default_factory=list)  # reverse clean usage docs
    assets_dir: Path | None = None
    docs_manifest: dict = field(default_factory=dict)  # reverse
    document: str | None = None  # merged Forward specification
    capability_docs: list = field(default_factory=list)


@dataclass
class EnvArtifacts:
    """Built inference/evaluation environment metadata; no-op for reverse."""

    inference_image: str | None = None
    evaluation_image: str | None = None
    manifest: dict = field(default_factory=dict)


class ModeHandler(ABC):
    """Stable extension contract for one task-generation mode."""

    name: str

    def __init__(self, config: CreateConfig, state: StageState, ref: RepoRef):
        self.config = config
        self.state = state
        self.ref = ref

    def static_check(
        self,
        *,
        candidate: dict[str, Any] | None = None,
    ) -> StaticResult:
        return run_static_check(
            self.config,
            self.state,
            self.ref,
            candidate=candidate,
        )

    @abstractmethod
    def check_buildability(self, static: StaticResult) -> BuildabilityResult:
        """Run only the buildability work owned by this mode."""

    @abstractmethod
    def promote(
        self,
        buildability: BuildabilityResult,
        *,
        previous: PromotionResult | None = None,
        feedback: tuple[str, ...] = (),
    ) -> PromotionResult:
        """Generate promotion artifacts without publishing them."""

    @abstractmethod
    def evaluate_quality(
        self,
        promotion: PromotionResult,
        *,
        attempt: int = 0,
    ) -> QualityDecision:
        """Classify generated artifacts as accepted, repairable, or terminal."""

    @abstractmethod
    def publish(
        self,
        promotion: PromotionResult,
        quality: QualityDecision,
    ) -> PublishedTask:
        """Serialize an already evaluated promotion result."""


class TaskMode(ModeHandler, ABC):
    """Compatibility adapter for existing artifact-oriented implementations."""

    def check_buildability(self, static: StaticResult) -> BuildabilityResult:
        reference = self.acquire_reference()
        return BuildabilityResult(
            static=static,
            mode=self.name.replace("-", "_"),
            status="passed",
            artifacts={"reference": reference},
        )

    def reference_from_buildability(
        self,
        buildability: BuildabilityResult,
    ) -> ReferenceArtifacts:
        reference = buildability.artifacts.get("reference")
        if not isinstance(reference, ReferenceArtifacts):
            raise ValueError(
                f"{buildability.mode} buildability artifacts cannot restore a reference"
            )
        return reference

    def promote(
        self,
        buildability: BuildabilityResult,
        *,
        previous: PromotionResult | None = None,
        feedback: tuple[str, ...] = (),
    ) -> PromotionResult:
        if not buildability.accepted:
            raise ValueError(
                buildability.reason or f"{buildability.mode} candidate is not buildable"
            )
        reference = (
            previous.reference
            if previous is not None
            else self.reference_from_buildability(buildability)
        )
        tests = previous.tests if previous is not None else self.acquire_tests(reference)
        previous_metadata = getattr(previous, "metadata", {})
        repair_report = (
            previous_metadata.get("repair_report") if isinstance(previous_metadata, dict) else None
        )
        if previous is not None and repair_report is not None:
            spec = self.repair_spec(
                reference,
                tests,
                previous.spec,
                repair_report,
            )
            environment = (
                previous.environment
                if self.reuse_environment_after_spec_repair(repair_report)
                else self.prepare_environment(reference, tests, spec)
            )
        else:
            spec = self.build_spec(reference, tests)
            environment = self.prepare_environment(reference, tests, spec)
        return PromotionResult(
            buildability=buildability,
            reference=reference,
            tests=tests,
            spec=spec,
            environment=environment,
            metadata={
                "repair_feedback": list(feedback),
                "repair_report_provided": repair_report is not None,
                "has_previous_artifacts": previous is not None,
            },
        )

    def evaluate_quality(
        self,
        promotion: PromotionResult,
        *,
        attempt: int = 0,
    ) -> QualityDecision:
        report = self.quality_gate(
            promotion.reference,
            promotion.tests,
            promotion.spec,
            promotion.environment,
        )
        recommended = report.get("recommended_for_training")
        return QualityDecision(
            status=("terminal" if recommended is False else "accepted"),
            report=report,
            feedback=(
                (
                    str(
                        report.get("rejection_reason")
                        or "mode quality policy rejected the candidate"
                    ),
                )
                if recommended is False
                else ()
            ),
            attempt=attempt,
        )

    def publish(
        self,
        promotion: PromotionResult,
        quality: QualityDecision,
    ) -> PublishedTask:
        task_dir = self.write_output(
            promotion.reference,
            promotion.tests,
            promotion.spec,
            promotion.environment,
            quality.report,
        )
        if task_dir is None:
            raise RuntimeError(f"{self.name} output writer did not return a task path")
        return PublishedTask(
            mode=self.name.replace("-", "_"),
            task_dir=Path(task_dir),
            quality=quality,
        )

    @abstractmethod
    def acquire_reference(self) -> ReferenceArtifacts:
        """A: clone + profile + triviality + build gold executable.
        B: clone + profile + build_repo_env + repo-selection gate + repo profiling."""

    @abstractmethod
    def acquire_tests(self, reference: ReferenceArtifacts) -> TestArtifacts:
        """A: agent generates black-box behavioral tests.
        B: COLLECT the repo's own tests -> test_patch + test_binary_files + unit_test list."""

    @abstractmethod
    def build_spec(self, reference: ReferenceArtifacts, tests: TestArtifacts) -> SpecArtifacts:
        """A: clean usage docs (no class/function leak).
        B: divide-and-conquer + draft-critic-repair document generation."""

    def repair_spec(
        self,
        reference: ReferenceArtifacts,
        tests: TestArtifacts,
        previous: SpecArtifacts,
        repair_report: dict[str, Any],
    ) -> SpecArtifacts:
        """Repair an existing spec; modes may override for targeted reuse."""
        del previous, repair_report
        return self.build_spec(reference, tests)

    def reuse_environment_after_spec_repair(
        self,
        repair_report: dict[str, Any],
    ) -> bool:
        """Whether a spec-only repair leaves the built environment unchanged."""
        del repair_report
        return False

    @abstractmethod
    def prepare_environment(
        self, reference: ReferenceArtifacts, tests: TestArtifacts, spec: SpecArtifacts
    ) -> EnvArtifacts:
        """A: no-op (output writers bake images).
        B: pre-cleanup + closed-book INFERENCE image + EVALUATION image (re-applies test_patch)."""

    @abstractmethod
    def quality_gate(
        self,
        reference: ReferenceArtifacts,
        tests: TestArtifacts,
        spec: SpecArtifacts,
        env: EnvArtifacts,
    ) -> dict:
        """Return evidence consumed by evaluate_quality before publishing."""

    @abstractmethod
    def write_output(
        self,
        reference: ReferenceArtifacts,
        tests: TestArtifacts,
        spec: SpecArtifacts,
        env: EnvArtifacts,
        quality: dict,
    ) -> Path:
        """A: programbench-native and/or harbor writers.
        B: HARBOR-format task dir + Forward instance record."""
