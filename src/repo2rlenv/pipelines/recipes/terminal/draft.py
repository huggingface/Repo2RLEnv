"""Typed author output and standalone Harbor materialization."""

from __future__ import annotations

import ast
import json
import math
import re
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from repo2rlenv.emitter.bundle import TaskBundle, TaskFile, relative_asset_path, write_bundle
from repo2rlenv.pipelines.recipes.catalog import RecipeInfo


class EnvironmentFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    content: str
    executable: bool


class TestWeight(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    weight: float = Field(gt=0, le=1)


class EnvironmentDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment_setup: str = Field(max_length=16000)
    environment_files: list[EnvironmentFile] = Field(max_length=100)

    @model_validator(mode="after")
    def valid_environment(self):
        paths = []
        for item in self.environment_files:
            relative_asset_path("environment/" + item.path)
            if item.path == "Dockerfile":
                raise ValueError("Environment files cannot replace the owned Dockerfile")
            paths.append(item.path)
        if len(set(paths)) != len(paths):
            raise ValueError("Environment files contain duplicate paths")
        if any(
            line.lstrip().upper().startswith(("FROM ", "USER ", "ENTRYPOINT ", "CMD "))
            for line in self.environment_setup.splitlines()
        ):
            raise ValueError("Environment setup cannot replace the base image, user or entry point")
        return self


class TerminalDraft(EnvironmentDefinition):
    instruction: str = Field(min_length=40, max_length=16000)
    tests_python: str = Field(min_length=40, max_length=50000)
    solution_shell: str = Field(min_length=20, max_length=50000)
    weights: list[TestWeight] = Field(min_length=5, max_length=10)
    self_review: str = Field(min_length=20, max_length=8000)

    def verifier_assets(self) -> dict[str, str]:
        """Additional private UTF-8 files owned by the recipe, never model-chosen paths."""
        return {}

    def validate_controls(self, baseline: Path, oracle: Path) -> None:
        """Recipes may reject incomplete verifier evidence after the Harbor reward checks."""

    @model_validator(mode="after")
    def complete_contract(self):
        tree = ast.parse(self.tests_python)
        tests = {
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        }
        weights = {item.name: item.weight for item in self.weights}
        if len(weights) != len(self.weights) or tests != weights.keys():
            raise ValueError("Weights must name each top-level pytest test exactly once")
        if not math.isclose(sum(weights.values()), 1.0, abs_tol=0.001):
            raise ValueError("Test weights must sum to one")
        if not self.solution_shell.startswith("#!/bin/bash\n"):
            raise ValueError("Reference must start with a bash shebang")
        return self


def dockerfile_for_setup(setup: str, agent_user: str | None = None) -> str:
    if agent_user is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", agent_user) is None:
        raise ValueError("Agent user must be a simple Unix username")
    dockerfile = (
        "FROM python:3.12-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends bash tmux curl git jq sqlite3 "
        "&& rm -rf /var/lib/apt/lists/*\n"
        "RUN python -m pip install --no-cache-dir pytest==9.0.3 uv==0.10.9\n"
        "ENV PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1\n"
        "WORKDIR /workspace\nCOPY . /workspace\n" + setup.rstrip() + "\nWORKDIR /workspace\n"
    )
    if agent_user:
        # The verifier runs as root after ownership passes to the learner. Trust
        # only repositories created by the authored image, not arbitrary paths
        # the learner might introduce later or a global safe.directory wildcard.
        dockerfile += (
            f"RUN (id -u {agent_user} >/dev/null 2>&1 || useradd -m -s /bin/bash {agent_user}) "
            f"&& mkdir -p /home/{agent_user} && chown -R {agent_user}:{agent_user} /workspace /home/{agent_user}\n"
            f"RUN find /workspace /home/{agent_user} -type d -name .git -prune "
            "-exec sh -c 'git config --system --add safe.directory \"${1%/.git}\"' sh {} \\;\n"
            f"ENV HOME=/home/{agent_user}\n"
        )
    return dockerfile


def emit_draft(
    draft: TerminalDraft,
    destination: Path,
    *,
    name: str,
    org: str,
    recipe: RecipeInfo,
    lineage: dict,
    timeout_sec: int,
    resume: bool = False,
    agent_user: str | None = None,
) -> Path:
    dockerfile = dockerfile_for_setup(draft.environment_setup, agent_user)
    assets = {
        "environment/" + item.path: TaskFile.text(item.content, executable=item.executable)
        for item in draft.environment_files
    }
    assets.update(
        {
            "environment/Dockerfile": TaskFile.text(dockerfile),
            "solution/solve.sh": TaskFile.text(draft.solution_shell, executable=True),
            "tests/test_outputs.py": TaskFile.text(draft.tests_python),
            "tests/weights.json": TaskFile.text(
                json.dumps({item.name: item.weight for item in draft.weights})
            ),
            "tests/grade.py": TaskFile(files(__package__).joinpath("grade.py").read_bytes()),
            "tests/test_results.py": TaskFile(
                files("repo2rlenv.quality").joinpath("test_results.py").read_bytes()
            ),
            "tests/test.sh": TaskFile.text(
                "#!/bin/bash\nset -eu\nexec /usr/local/bin/python -I /tests/grade.py\n",
                executable=True,
            ),
            "tests/contract.json": TaskFile.text(
                json.dumps(
                    {
                        "test_names": [item.name for item in draft.weights],
                        "timeout_sec": timeout_sec,
                    }
                )
            ),
        }
    )
    for filename, text in draft.verifier_assets().items():
        key = f"tests/{filename}"
        relative_asset_path(key)
        if key in assets:
            raise ValueError(f"Cannot replace shared verifier asset {filename}")
        assets[key] = TaskFile.text(text)
    return write_bundle(
        TaskBundle(
            name=name,
            org=org,
            instruction=draft.instruction,
            files=assets,
            metadata={
                "recipe": recipe.id,
                "recipe_version": recipe.recipe_version,
                "pipeline": recipe.pipeline,
                "upstream_revision": recipe.upstream["commit"],
                "reward_kinds": ["test_execution"],
                "quality_status": "exported",
                **lineage,
            },
            agent={"network_mode": "no-network", **({"user": agent_user} if agent_user else {})},
            verifier={"network_mode": "no-network", "user": "root"},
            verifier_timeout_sec=timeout_sec + 30,
        ),
        destination,
        resume=resume,
    )
