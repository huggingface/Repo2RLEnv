"""Bind the upstream bounded author loop to Repo2RLEnv's spending ledger."""

from __future__ import annotations

from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    AgentHealthRequest,
    AgentRequest,
    AgentResponse,
    client,
)
from repo2rlenv.pipelines.recipes.programgen.transport import MeteredMessages


class BudgetedAgentProvider:
    def __init__(self, meter: MeteredMessages):
        self.meter = meter

    def run(self, request: AgentRequest) -> AgentResponse:
        with self.meter.bind():
            result = client._run_direct_messages_session(
                prompt=request.prompt,
                cwd=request.cwd,
                log_path=request.log_path,
                config=request.config,
                manifest_path=request.manifest_path,
                initial_mtime=client._manifest_mtime(request.manifest_path),
                min_tests=client._prompt_min_tests(request.prompt),
            )
        return AgentResponse(
            success=result.success,
            output=result.output,
            manifest_path=result.manifest_path,
            error=result.error,
        )

    def check_health(self, request: AgentHealthRequest) -> dict[str, Any]:
        with self.meter.bind():
            return client._check_direct_messages_health(
                cwd=request.cwd,
                log_path=request.log_path,
                config=request.config,
            )
