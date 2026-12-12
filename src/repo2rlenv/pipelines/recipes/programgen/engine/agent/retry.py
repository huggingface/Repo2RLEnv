# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Classify model-service interruptions separately from task and session failures."""

from __future__ import annotations

from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _is_upstream_database_busy


def _is_llm_request_validation_failure_reason(reason: str) -> bool:
    """Recognize upstream schema errors hidden inside an HTTP 429 wrapper."""

    text = str(reason or "").strip().lower()
    if not text:
        return False
    return "request validation error" in text and any(
        marker in text
        for marker in (
            "input should be a valid string",
            "extra inputs are not permitted",
            "cache_control",
        )
    )


def _is_agent_context_limit_reason(reason: str) -> bool:
    text = str(reason or "").strip().lower()
    if not text:
        return False
    if "prompt is too long" in text:
        return True
    return bool(
        "context length" in text
        and any(marker in text for marker in ("agent", "anthropic", "claude", "prompt"))
    )


def _is_agent_budget_exhausted_reason(reason: str) -> bool:
    text = str(reason or "").strip().lower()
    if not text:
        return False
    if "error_max_turns" in text:
        return True
    if "claude cli" in text and ("timed out" in text or "timeout" in text):
        return True
    return bool(
        "agent-test-generation" in text
        and "claude" in text
        and ("timed out" in text or "timeout" in text)
    )


_LLM_GATEWAY_REFUSAL_MARKERS = (
    "model endpoint http 401",
    "model endpoint http 402",
    "model endpoint http 403",
    "model endpoint http 404",
    "insufficient_user_quota",
    "insufficient_quota",
    "invalid_api_key",
)


def _is_llm_api_backoff_failure_reason(reason: str) -> bool:
    text = str(reason or "").strip().lower()
    # The runner labels local tool failures explicitly. Their stdout can
    # mention API tests, HTTP codes, or timeouts without an LLM request failing.
    if not text or text.startswith("direct tool "):
        return False
    if (
        text.startswith("direct messages request failed: gateway messages stream error:")
        and "new_api_error" in text
        and any(
            marker in text
            for marker in (
                "the model service is temporarily unavailable. please try again later.",
                "the upstream stream ended before the response was complete.",
            )
        )
    ):
        return True
    if _is_llm_request_validation_failure_reason(text):
        return False
    if _is_agent_context_limit_reason(text):
        return False
    if _is_agent_budget_exhausted_reason(text):
        return False
    if text.startswith("direct messages request failed: http 524:"):
        return True
    if any(
        text.startswith(f"direct messages request failed: http {status}:")
        and _is_upstream_database_busy(status, reason)
        for status in (403, 500)
    ):
        return True
    if any(
        marker in text
        for marker in (
            "agent-authentication-failed",
            "authentication_failed",
            "authenticationerror",
            "authentication error",
            "not logged in",
            "please run /login",
            "apikeysource: none",
            "missing anthropic_api_key",
            "missing anthropic_auth_token",
            "missing llm_api_key",
        )
    ):
        return True
    if any(
        marker in text
        for marker in (
            "quota exhausted",
            "token quota is exhausted",
            "token quota is not enough",
            "token remain quota",
            "tokenstatusexhausted",
            *_LLM_GATEWAY_REFUSAL_MARKERS,
        )
    ):
        return True
    if any(marker in text for marker in ("no connected db", "no_db_connection")):
        return True
    if any(
        marker in text for marker in ("non-streaming requests are not allowed", "requirestream")
    ):
        return True
    if any(
        marker in text
        for marker in (
            "requires passthrough prompt placeholder cwd",
            "passthrough prompt placeholder cwd",
        )
    ):
        return True
    if any(marker in text for marker in ("too many requests", "rate limit", "rate_limit", "429")):
        return True
    if "k8s claude health check" in text and (
        "did not return expected token" in text or "returned empty output" in text
    ):
        return True
    if any(
        marker in text
        for marker in (
            "agent-api-unavailable",
            "http 401",
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "status=401",
            "status=500",
            "status=502",
            "status=503",
            "status=504",
            '"status_code": 401',
            '"status_code": 500',
            '"status_code": 502',
            '"status_code": 503',
            '"status_code": 504',
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "internal server error",
            "overloaded_error",
            "temporarily unavailable",
            "no available oauth accounts",
            "user has been banned",
        )
    ):
        return any(
            marker in text
            for marker in (
                "anthropic",
                "claude",
                "litellm",
                "sdk health",
                "127.0.0.1:4003",
                "direct messages request failed:",
                "model endpoint",
                "/v1/messages",
                "api",
                "oauth accounts",
            )
        )
    if (
        "timed out" in text
        or "timeout" in text
        or "readtimeout" in text
        or "connecttimeout" in text
    ):
        if "eval/run.sh" in text or "pytest" in text or "gold executable" in text:
            return False
        return any(
            marker in text
            for marker in (
                "anthropic",
                "litellm",
                "sdk health",
                "127.0.0.1:4003",
                "direct messages request failed:",
                "model endpoint",
                "/v1/messages",
                "api",
            )
        )
    if any(
        marker in text
        for marker in ("connection refused", "connection reset", "connection aborted")
    ):
        return any(
            marker in text
            for marker in (
                "anthropic",
                "claude",
                "litellm",
                "127.0.0.1:4003",
                "direct messages request failed:",
                "model endpoint",
                "/v1/messages",
                "api",
            )
        )
    return False
