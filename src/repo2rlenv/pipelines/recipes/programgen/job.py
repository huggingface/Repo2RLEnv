"""One pinned ProgramGen candidate, executed inside a provisioned cloud worker.

This is a worker entry point, not a public local-generation command. The parent
campaign reserves the full child allowance before uploading this request.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
from dataclasses import replace
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution.lifecycle import save_record
from repo2rlenv.pipelines.recipes.programgen.tool_isolation import IMAGE_ENV
from repo2rlenv.pipelines.recipes.programgen.transport import MessagesRates, MeteredMessages


class RateCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    context_tokens: int = Field(gt=0)
    input: Decimal = Field(ge=0)
    output: Decimal = Field(gt=0)
    cache_read: Decimal = Field(ge=0)
    cache_write_5m: Decimal = Field(ge=0)
    cache_write_1h: Decimal = Field(ge=0)
    source: str = Field(min_length=1)
    long_context_threshold: int | None = Field(default=None, gt=0)
    long_context_multiplier: Decimal = Field(default=Decimal(1), ge=1)


class CandidateJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,80}$")
    repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    mode: Literal["forward", "reverse"]
    binary: str | None = None
    model_budget_usd: Decimal = Field(gt=0)
    rates: RateCard
    agent_timeout_seconds: int = Field(default=3600, ge=60, le=5400)
    capability_workers: int = Field(default=2, ge=1, le=4)
    tool_image: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")

    @field_validator("repo")
    @classmethod
    def no_relative_components(cls, value: str) -> str:
        if any(part in {".", ".."} for part in value.split("/")):
            raise ValueError("Expected a GitHub owner/repository")
        return value

    @field_validator("binary")
    @classmethod
    def binary_name(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", value):
            raise ValueError("Binary must be a target name, not a path or shell command")
        return value


def effective_config(job: CandidateJob, work: Path):
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import (
        require_production_policy,
    )

    preset = Path(
        str(
            files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets", f"{job.mode}.toml")
        )
    )
    config = load_create_config(
        repo=job.repo,
        ref=job.commit,
        mode=job.mode,
        binary=job.binary,
        config_path=preset,
        output=work / "tasks",
        output_format="harbor",
    )
    config = replace(
        config,
        state_dir=work / "state",
        publish_rejected=False,
        agent=replace(
            config.agent,
            provider="plugin:repo2rlenv",
            model=job.rates.model,
            api_base_url="https://api.anthropic.com/v1",
            api_key=None,
            auth_token_env="ANTHROPIC_API_KEY",
            timeout_seconds=job.agent_timeout_seconds,
        ),
        forward_docs=replace(config.forward_docs, capability_workers=job.capability_workers),
    )
    require_production_policy(config)
    return config


def run_job(job: CandidateJob) -> dict:
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise RuntimeError("Run ProgramGen inside its Linux x86_64 cloud worker")
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import register_agent_provider
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _execute_tool
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import containment_status
    from repo2rlenv.pipelines.recipes.programgen.engine.production import create_certified_task
    from repo2rlenv.pipelines.recipes.programgen.provider import BudgetedAgentProvider

    work = Path("/work/programgen") / job.candidate_id
    evidence = Path("/evidence/programgen") / job.candidate_id
    # A stopped process needs explicit reconciliation, never a fresh allowance.
    evidence.mkdir(parents=True, exist_ok=False)
    work.mkdir(parents=True, exist_ok=False)
    ledger = BudgetLedger(evidence / "model-budget.sqlite3", limit_usd=job.model_budget_usd)
    meter = MeteredMessages(ledger, evidence / "requests", MessagesRates(**job.rates.model_dump()))
    save_record(evidence / "request.json", job.model_dump(mode="json"))
    register_agent_provider("plugin:repo2rlenv", BudgetedAgentProvider(meter))
    result = {"candidate_id": job.candidate_id, "status": "failed", "task_quality": "unverified"}
    try:
        if job.tool_image is None:
            os.environ.pop(IMAGE_ENV, None)
        else:
            os.environ[IMAGE_ENV] = job.tool_image
        containment_status.cache_clear()
        ready, reason = containment_status()
        if not ready:
            raise RuntimeError(reason)
        probe = work / "tool-probe"
        probe.mkdir()
        for name, payload in (
            ("Write", {"file_path": "probe.txt", "content": "programgen-tool-ready"}),
            ("Read", {"file_path": "probe.txt"}),
            ("Bash", {"command": "printf programgen-shell-ready"}),
        ):
            output, failed = _execute_tool(
                name,
                payload,
                root=probe,
                allowed_roots=(probe,),
                read_paths=None,
                timeout_seconds=30,
            )
            if failed:
                raise RuntimeError(f"Author tool preflight failed for {name}: {output[:1000]}")
        shutil.rmtree(probe)
        save_record(
            evidence / "tool-preflight.json",
            {
                "passed": True,
                "backend": "docker" if job.tool_image else "bubblewrap",
                "image": job.tool_image,
                "tools": ["Write", "Read", "Bash"],
            },
        )
        config = effective_config(job, work)
        result["generation"] = create_certified_task(config)
        result["status"] = result["generation"]["status"]
        result["task_quality"] = "certified" if result["status"] == "promoted" else "unverified"
    except Exception as exc:
        result.update(failure_type=type(exc).__name__, reason=str(exc)[:2000])
    finally:
        result["budget"] = ledger.status()
        save_record(evidence / "result.json", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    args = parser.parse_args()
    job = CandidateJob.model_validate_json(args.request.read_text())
    return 0 if run_job(job)["status"] == "promoted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
