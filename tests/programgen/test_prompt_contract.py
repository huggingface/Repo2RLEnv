"""Author instructions carry the validator's configured thresholds on every path."""

from pathlib import Path

import pytest

from repo2rlenv.pipelines.recipes.programgen.engine.models import RepoRef
from repo2rlenv.pipelines.recipes.programgen.engine.resources.rendering import generate_tests_prompt


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"prompt_template": "Custom task for {repo}"},
        {"previous_attempt_feedback": "prompt is too long"},
    ],
)
def test_category_floor_reaches_default_custom_and_context_retry_prompts(options):
    prompt = generate_tests_prompt(
        RepoRef("fixture", "tool", "https://example.invalid/tool", None, "a" * 40),
        Path("/repo"),
        Path("/artifacts/manifest.json"),
        min_tests=200,
        min_coverage_categories=8,
        **options,
    )
    assert prompt.startswith("Configured acceptance requirement")
    assert "At least 8 distinct behavior categories" in prompt
    assert "after gold validation and dummy pruning" in prompt
    assert "explicit category or coverage_category matching its manifest label" in prompt
    assert "do not pad" in prompt
