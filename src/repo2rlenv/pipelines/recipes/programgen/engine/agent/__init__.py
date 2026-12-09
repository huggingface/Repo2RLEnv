# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated agent."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import AgentRunResult
from repo2rlenv.pipelines.recipes.programgen.engine.models import AgentConfig


@dataclass(frozen=True)
class AgentRequest:
    prompt: str
    cwd: Path
    log_path: Path
    config: AgentConfig
    manifest_path: Path | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentResponse:
    success: bool
    output: str
    manifest_path: Path | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentHealthRequest:
    cwd: Path
    log_path: Path
    config: AgentConfig


@runtime_checkable
class AgentProvider(Protocol):
    """One provider owns generation and its matching health check."""

    def run(self, request: AgentRequest) -> AgentResponse: ...

    def check_health(self, request: AgentHealthRequest) -> dict[str, Any]: ...


def _legacy_response(result: AgentRunResult, metadata: dict[str, Any]) -> AgentResponse:
    return AgentResponse(
        success=result.success,
        output=result.output,
        manifest_path=result.manifest_path,
        error=result.error,
        metadata=dict(metadata),
    )


class _LegacyAgentProvider:
    def run(self, request: AgentRequest) -> AgentResponse:
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import (
            _run_legacy_claude_code_session,
        )

        result = _run_legacy_claude_code_session(
            prompt=request.prompt,
            cwd=request.cwd,
            log_path=request.log_path,
            config=request.config,
            manifest_path=request.manifest_path,
        )
        return _legacy_response(result, request.metadata)

    def check_health(self, request: AgentHealthRequest) -> dict[str, Any]:
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import (
            _check_legacy_claude_sdk_health,
        )

        return _check_legacy_claude_sdk_health(
            cwd=request.cwd, log_path=request.log_path, config=request.config
        )


_PROVIDERS: dict[str, AgentProvider] = {"claude": _LegacyAgentProvider()}


_PROVIDER_LOCK = threading.RLock()


def _provider_name(name: str) -> str:
    return str(name).strip().lower().replace("_", "-")


def registered_agent_providers() -> tuple[str, ...]:
    with _PROVIDER_LOCK:
        return tuple(sorted(_PROVIDERS))


def register_agent_provider(name: str, provider: AgentProvider) -> None:
    name = _provider_name(name)
    if not re.fullmatch(r"(?:plugin:)?[a-z][a-z0-9.-]*", name):
        raise ValueError(f"invalid agent provider name: {name!r}")
    if not isinstance(provider, AgentProvider):
        raise TypeError("agent provider must implement run and check_health")
    with _PROVIDER_LOCK:
        if name in _PROVIDERS:
            raise ValueError(f"agent provider is already registered: {name}")
        _PROVIDERS[name] = provider


def unregister_agent_provider(name: str) -> None:
    name = _provider_name(name)
    with _PROVIDER_LOCK:
        if name == "claude":
            raise ValueError("cannot unregister built-in agent provider: claude")
        if name not in _PROVIDERS:
            raise ValueError(f"agent provider is not registered: {name}")
        del _PROVIDERS[name]


def get_agent_provider(name: str) -> AgentProvider:
    """Strict plugin lookup, also used by the explicit ``plugin:`` namespace."""
    name = _provider_name(name)
    with _PROVIDER_LOCK:
        provider = _PROVIDERS.get(name)
    if provider is None:
        raise ValueError(
            f"agent provider is not registered: {name!r}; registered providers: {registered_agent_providers()}"
        )
    return provider


def resolve_agent_provider(name: str) -> AgentProvider:
    """Keep historical provider provenance labels on the legacy transport.

    Registered names select their provider. ``plugin:<name>`` requires one;
    unregistered labels such as ``openai`` or ``glm`` retain prior behavior.
    """
    name = _provider_name(name or "claude")
    with _PROVIDER_LOCK:
        provider = _PROVIDERS.get(name)
    if provider is not None:
        return provider
    return get_agent_provider(name) if name.startswith("plugin:") else get_agent_provider("claude")


LegacyExecutor = Callable[..., AgentRunResult]


class RetryableAgentInterruption(RuntimeError):
    """Stop the current task so a later ProgramGen process can resume it."""


def raise_for_retryable_agent_failure(error: str | None) -> None:
    reason = str(error or "").strip()
    if not reason:
        return
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.retry import (
        _is_llm_api_backoff_failure_reason,
    )

    if (
        _is_llm_api_backoff_failure_reason(reason)
        or "path-scoped agent tools require the sdk runner" in reason.lower()
    ):
        raise RetryableAgentInterruption(reason)


def raise_for_retryable_agent_response(response: AgentResponse) -> None:
    if not response.success:
        raise_for_retryable_agent_failure(response.error)


class AgentRunner:
    """Stateless adapter from a complete request to a complete response."""

    def __init__(self, executor: LegacyExecutor | None = None):
        self._executor = executor

    def run(self, request: AgentRequest) -> AgentResponse:
        if self._executor is not None:
            result = self._executor(
                prompt=request.prompt,
                cwd=request.cwd,
                log_path=request.log_path,
                config=request.config,
                manifest_path=request.manifest_path,
            )
            return _legacy_response(result, request.metadata)
        response = resolve_agent_provider(getattr(request.config, "provider", "claude")).run(
            request
        )
        if not isinstance(response, AgentResponse):
            raise TypeError("agent provider run must return AgentResponse")
        return AgentResponse(
            success=response.success,
            output=response.output,
            manifest_path=response.manifest_path,
            error=response.error,
            metadata={**request.metadata, **response.metadata},
        )


def run_agent_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: AgentConfig,
    manifest_path: Path | None = None,
) -> AgentResponse:
    return AgentRunner().run(
        AgentRequest(
            prompt=prompt,
            cwd=cwd,
            log_path=log_path,
            config=config,
            manifest_path=manifest_path,
        )
    )
