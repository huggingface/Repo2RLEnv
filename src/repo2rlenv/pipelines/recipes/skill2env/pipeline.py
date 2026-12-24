"""Skill2Env shares the remote terminal runner, campaign ledger and Harbor gates."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from repo2rlenv.pipelines.base import PipelineResult
from repo2rlenv.pipelines.recipes.skill2env import recipe
from repo2rlenv.pipelines.recipes.skill2env.source import load_skills
from repo2rlenv.pipelines.recipes.terminal.runner import run_synthesis
from repo2rlenv.spec.input import PipelineName, SkillSource
from repo2rlenv.usage.client import generation


class Skill2EnvPipeline:
    name = PipelineName.TERMINAL_SYNTH
    requires_bootstrap = False
    supported_languages = None
    experimental = True
    native_supported = False

    def __init__(self, input, options, bootstrap=None):
        if input.pipeline.recipe != "skill2env" or not isinstance(input.source, SkillSource):
            raise ValueError("Skill2Env requires a skills source")
        if input.execution is None or input.llm is None:
            raise ValueError("Skill2Env requires a remote worker and author model")
        self.input, self.options = input, options
        self.on_event = lambda event: None

    def set_event_callback(self, callback) -> None:
        self.on_event = callback

    @generation
    def run(self, out_dir: Path) -> PipelineResult:
        return run_synthesis(
            self.input,
            self.options,
            out_dir,
            self.on_event,
            inputs=load_skills(self.input.source, limit=self.options.max_candidates),
            designer=partial(recipe.design, sampling_seed=self.options.seed),
            builder_prompt=recipe.prompt("creator"),
            draft_type=recipe.SkillDraft,
            design_metadata=recipe.metadata,
            agent_user="user",
        )
