"""Portable input contracts; importing these never loads the generator engine."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class CandidateSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    mode: Literal["forward", "reverse"]
    binary: str | None = None
    license: str = Field(default="NOASSERTION", min_length=1, max_length=100)

    @field_validator("repo")
    @classmethod
    def no_relative_components(cls, value: str) -> str:
        if any(part in {".", ".."} for part in value.split("/")):
            raise ValueError("Expected a GitHub owner/repository")
        return value

    @field_validator("binary")
    @classmethod
    def binary_name(cls, value: str | None) -> str | None:
        # Upstream Go candidates use '.' or './cmd/tool' as a build target.
        if value in {None, "."}:
            return value
        if (
            not re.fullmatch(r"(?:\./)?[A-Za-z0-9][A-Za-z0-9_./+-]*", value)
            or ".." in PurePosixPath(value).parts
        ):
            raise ValueError("Binary must be a name or safe repository-relative build target")
        return value


class CandidateJob(CandidateSource):
    candidate_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,80}$")
    org: str = Field(default="programgen", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    model_budget_usd: Decimal = Field(gt=0)
    rates: RateCard
    agent_timeout_seconds: int = Field(default=3600, ge=60, le=5400)
    capability_workers: int = Field(default=2, ge=1, le=4)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    output_token_ceiling: int = Field(default=32768, ge=8192, le=131072)
    prompt_cache: bool = True
    stream: bool = True
    tool_image: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")


class ProgramGenOptions(BaseModel):
    """Explicit rate card and bounded work; quality thresholds stay in the presets."""

    model_config = ConfigDict(extra="forbid")
    rates: RateCard
    target: int = Field(default=20, ge=1, le=1000)
    max_candidates: int = Field(default=100, ge=1, le=1000)
    model_budget_usd: Decimal = Field(default=Decimal("5"), gt=0)
    agent_timeout_seconds: int = Field(default=3600, ge=60, le=5400)
    capability_workers: int = Field(default=2, ge=1, le=4)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    output_token_ceiling: int = Field(default=32768, ge=8192, le=131072)
    prompt_cache: bool = True
    stream: bool = True
    tool_backend: Literal["docker", "bubblewrap"] = "docker"
    artifact_bucket: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$"
    )
