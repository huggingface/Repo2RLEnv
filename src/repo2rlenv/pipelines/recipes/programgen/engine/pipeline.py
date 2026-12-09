# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Shared candidate construction and bounded quality repair."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.inventory.repository import (
    resolve_ref,
    run_static_check,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    BuildabilityResult,
    CreateConfig,
    PromotionResult,
    PublishedTask,
    QualityDecision,
    RepoRef,
    StaticResult,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import ModeHandler
from repo2rlenv.pipelines.recipes.programgen.engine.modes.registry import (
    create_mode_handler,
    normalize_mode,
)


@dataclass(frozen=True)
class RepairOutcome:
    promotion: PromotionResult
    quality: QualityDecision
    repair_count: int


class RepairCoordinator:
    """Repeat only semantic promotion work when a mode asks for repair."""

    def __init__(self, max_repairs: int):
        self.max_repairs = max(0, int(max_repairs))

    def run(
        self,
        handler: ModeHandler,
        buildability: BuildabilityResult,
    ) -> RepairOutcome:
        promotion = handler.promote(buildability)
        repair_count = 0
        while True:
            quality = handler.evaluate_quality(
                promotion,
                attempt=repair_count,
            )
            if quality.status != "repairable":
                return RepairOutcome(
                    promotion=promotion,
                    quality=quality,
                    repair_count=repair_count,
                )
            if repair_count >= self.max_repairs:
                report = {
                    **quality.report,
                    "failure_kind": "repair-exhausted",
                }
                return RepairOutcome(
                    promotion=promotion,
                    quality=QualityDecision(
                        status="terminal",
                        report=report,
                        feedback=quality.feedback,
                        attempt=quality.attempt,
                    ),
                    repair_count=repair_count,
                )
            repair_count += 1
            repair_input = replace(
                promotion,
                metadata={
                    **promotion.metadata,
                    "repair_report": quality.report,
                },
            )
            promotion = handler.promote(
                buildability,
                previous=repair_input,
                feedback=quality.feedback,
            )


@dataclass(frozen=True)
class CandidateContext:
    """Resolved per-candidate state shared by every generation mode."""

    config: CreateConfig
    ref: RepoRef
    state: StageState


class BuildabilityRejected(RuntimeError):
    def __init__(self, result: BuildabilityResult):
        self.result = result
        super().__init__(result.reason or f"{result.mode} buildability check did not pass")


class QualityRejected(RuntimeError):
    def __init__(self, decision: QualityDecision):
        self.decision = decision
        feedback = "; ".join(decision.feedback)
        super().__init__(feedback or "promotion quality policy rejected the candidate")


class CandidateFlow:
    """Shared staged flow used by both single-create and batch production."""

    def __init__(
        self,
        config: CreateConfig,
        *,
        resolved_ref: RepoRef | None = None,
        prepared_static: StaticResult | None = None,
        prepared_buildability: BuildabilityResult | None = None,
        state_root: Path | None = None,
    ):
        if prepared_buildability is not None:
            prepared_static = prepared_buildability.static
        ref = (
            prepared_static.ref
            if prepared_static is not None
            else resolved_ref
            if resolved_ref is not None
            else resolve_ref(config.repo, config.ref)
        )
        work_dir = (
            state_root.resolve()
            if state_root is not None
            else (config.state_dir / normalize_mode(config.mode) / ref.instance_id).resolve()
        )
        if (
            work_dir.exists()
            and not config.resume
            and prepared_static is None
            and prepared_buildability is None
        ):
            shutil.rmtree(work_dir)
        self.context = CandidateContext(
            config=config,
            ref=ref,
            state=StageState(work_dir),
        )
        self._prepared_static = prepared_static
        self._prepared_buildability = prepared_buildability
        self._handler: ModeHandler | None = None

    def static_check(
        self,
        candidate: dict[str, Any] | None = None,
        *,
        shared: bool = False,
        clone=None,
        profile=None,
        runtime_resolver=None,
        checkout_validator=None,
    ) -> StaticResult:
        if self._prepared_static is None:
            candidate_record = candidate or self._candidate_record()
            if shared:
                kwargs = {"candidate": candidate_record}
                if clone is not None:
                    kwargs["clone"] = clone
                if profile is not None:
                    kwargs["profile"] = profile
                if runtime_resolver is not None:
                    kwargs["runtime_resolver"] = runtime_resolver
                if checkout_validator is not None:
                    kwargs["checkout_validator"] = checkout_validator
                self._prepared_static = run_static_check(
                    self.context.config,
                    self.context.state,
                    self.context.ref,
                    **kwargs,
                )
            else:
                self._prepared_static = self._mode().static_check(candidate=candidate_record)
        return self._prepared_static

    def check_buildability(
        self,
        static: StaticResult | None = None,
    ) -> BuildabilityResult:
        if self._prepared_buildability is None:
            self._prepared_buildability = self._mode().check_buildability(
                static or self.static_check()
            )
        return self._prepared_buildability

    def promote(
        self,
        buildability: BuildabilityResult | None = None,
        *,
        previous: PromotionResult | None = None,
        feedback: tuple[str, ...] = (),
    ) -> PromotionResult:
        result = buildability or self.check_buildability()
        if not result.accepted:
            raise BuildabilityRejected(result)
        return self._mode().promote(
            result,
            previous=previous,
            feedback=feedback,
        )

    def evaluate_quality(
        self,
        promotion: PromotionResult,
        *,
        attempt: int = 0,
    ) -> QualityDecision:
        return self._mode().evaluate_quality(promotion, attempt=attempt)

    def publish(
        self,
        promotion: PromotionResult,
        quality: QualityDecision,
    ) -> PublishedTask:
        if not quality.accepted and not self.context.config.publish_rejected:
            raise QualityRejected(quality)
        published = self._mode().publish(promotion, quality)
        if normalize_mode(self.context.config.mode) not in {"reverse", "forward"}:
            return published
        from repo2rlenv.pipelines.recipes.programgen.engine.verification.generation import (
            write_generation_evidence,
        )

        tasks = {published.task_dir}
        if (
            self.context.config.output_format == "both"
            and normalize_mode(self.context.config.mode) == "reverse"
        ):
            tasks.update(
                {
                    self.context.config.native_output / "tasks" / published.task_dir.name,
                    self.context.config.output / "programgen" / published.task_dir.name,
                }
            )
        for task in tasks:
            write_generation_evidence(task, self.context.config, self.context.ref, promotion)
        return published

    def run_result(self) -> PublishedTask:
        static = self.static_check()
        buildability = self.check_buildability(static)
        if not buildability.accepted:
            raise BuildabilityRejected(buildability)
        outcome = RepairCoordinator(self.context.config.max_repair_attempts).run(
            self._mode(),
            buildability,
        )
        return self.publish(outcome.promotion, outcome.quality)

    def run(self) -> Path:
        return self.run_result().task_dir

    def _mode(self) -> ModeHandler:
        if self._handler is None:
            context = self.context
            self._handler = create_mode_handler(
                context.config.mode,
                context.config,
                context.state,
                context.ref,
            )
        return self._handler

    def _candidate_record(self) -> dict[str, Any]:
        ref = self.context.ref
        return {
            "candidate_key": f"{ref.owner}/{ref.name}@{ref.commit[:12]}",
            "full_name": f"{ref.owner}/{ref.name}",
            "owner": ref.owner,
            "name": ref.name,
            "clone_url": ref.url,
            "commit": ref.commit,
            "default_branch": ref.default_branch,
        }


def create_task(
    config: CreateConfig,
    *,
    resolved_ref: RepoRef | None = None,
    prepared_static: StaticResult | None = None,
    prepared_buildability: BuildabilityResult | None = None,
) -> Path:
    return CandidateFlow(
        config,
        resolved_ref=resolved_ref,
        prepared_static=prepared_static,
        prepared_buildability=prepared_buildability,
    ).run()


def create_task_result(
    config: CreateConfig,
    *,
    resolved_ref: RepoRef | None = None,
    prepared_static: StaticResult | None = None,
    prepared_buildability: BuildabilityResult | None = None,
) -> PublishedTask:
    return CandidateFlow(
        config,
        resolved_ref=resolved_ref,
        prepared_static=prepared_static,
        prepared_buildability=prepared_buildability,
    ).run_result()
