# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

# ---- agents/claude_sdk_runner.py ----
import asyncio
import json
import os
import tempfile
import time  # noqa: F401
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import (
    ROUTING_KEY_HEADER,
    agent_credential,
    agent_setting,
    routing_key_for,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import AgentConfig
from repo2rlenv.pipelines.recipes.programgen.engine.network import validate_service_url

CLAUDE_CODE_ANTHROPIC_BETA_HEADER = (
    "anthropic-beta: claude-code-20250219,interleaved-thinking-2025-05-14,context-1m-2025-08-07"
)


from repo2rlenv.pipelines.recipes.programgen.engine.agent.usage import (  # noqa: E402
    GenerationCostCollector,  # noqa: F401
    _record_direct_generation_result,
    _record_generation_attempt,
    _record_generation_result,
    generation_cost_scope,  # noqa: F401
)


@dataclass(frozen=True)
class AgentRunResult:
    success: bool
    output: str
    manifest_path: Path | None = None
    error: str | None = None


def resolve_sdk_model(
    requested_model: str | None,
    base_url: str | None = None,
) -> tuple[str, bool]:
    if not requested_model:
        return "claude-sonnet-4-6", False
    if base_url or os.getenv("ANTHROPIC_BASE_URL"):
        return requested_model, False
    normalized = requested_model.strip().lower()
    if normalized.startswith(("claude-", "sonnet", "opus", "haiku")):
        return requested_model, False
    return "claude-sonnet-4-6", True


def run_claude_code_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: AgentConfig,
    manifest_path: Path | None = None,
) -> AgentRunResult:
    """Common provider boundary; legacy transports retain their original runner."""
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import AgentRequest, AgentRunner

    response = AgentRunner().run(
        AgentRequest(
            prompt=prompt,
            cwd=cwd,
            log_path=log_path,
            config=config,
            manifest_path=manifest_path,
        )
    )
    return AgentRunResult(
        success=response.success,
        output=response.output,
        manifest_path=response.manifest_path,
        error=response.error,
    )


def _run_legacy_claude_code_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: AgentConfig,
    manifest_path: Path | None = None,
) -> AgentRunResult:
    initial_mtime = _manifest_mtime(manifest_path)
    min_tests = _prompt_min_tests(prompt)
    try:
        if str(config.backend).strip().lower() != "local":
            raise ValueError("agent backend must be local")
        # The bundled Claude Code CLI validates ``--model`` against its own
        # first-party catalogue before making a request.  Anthropic-compatible
        # gateways commonly expose additional models (GLM, DeepSeek, Qwen,
        # ...), so route those models through the small protocol-compatible
        # runner instead of silently remapping them to Claude.  Native Claude
        # models retain the existing SDK/CLI path.
        if _should_use_direct_messages(config):
            return _run_direct_messages_session(
                prompt=prompt,
                cwd=cwd,
                log_path=log_path,
                config=config,
                manifest_path=manifest_path,
                initial_mtime=initial_mtime,
                min_tests=min_tests,
            )
        return asyncio.run(
            _run_claude_code_session(
                prompt=prompt,
                cwd=cwd,
                log_path=log_path,
                config=config,
                manifest_path=manifest_path,
                initial_mtime=initial_mtime,
                min_tests=min_tests,
            )
        )
    except Exception as exc:
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import current_delivery

        logged_error = _logged_result_error(log_path)
        reason = _sdk_exception_reason(exc, config.timeout_seconds)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as log:
            log.write(
                json.dumps(
                    {
                        "type": "runner_error",
                        "error": reason,
                        "raw_error": str(exc),
                        "error_type": type(exc).__name__,
                        "logged_error": logged_error,
                    }
                )
                + "\n"
            )
        if current_delivery() is None and _agent_manifest_ready(
            manifest_path,
            cwd,
            initial_mtime,
            min_tests,
            use_raw_target=False,
        ):
            return AgentRunResult(
                success=True,
                output="",
                manifest_path=manifest_path,
                error=None,
            )
        if (
            current_delivery() is None
            and manifest_path is not None
            and manifest_path.exists()
            and "error result: success" in str(exc)
            and not logged_error
        ):
            return AgentRunResult(
                success=True,
                output="",
                manifest_path=manifest_path,
                error=None,
            )
        return AgentRunResult(
            success=False,
            output="",
            manifest_path=manifest_path,
            error=_sdk_failure_hint(logged_error or reason),
        )


def _sdk_failure_hint(text: str) -> str:
    if "API_TIMEOUT_MS" not in text and any(
        marker in text.lower() for marker in ("request timed out", "request timeout", "api timeout")
    ):
        return (
            text
            + "; check API_TIMEOUT_MS (SDK request milliseconds), gateway limits and [agent].timeout_seconds (whole session seconds)"
        )
    return text


def _sdk_exception_reason(exc: Exception, timeout_seconds: int) -> str:
    text = str(exc).strip()
    if text:
        return _sdk_failure_hint(text)
    if isinstance(exc, TimeoutError):
        return f"Claude CLI timed out after {timeout_seconds}s"
    return type(exc).__name__


def check_claude_sdk_health(*, cwd: Path, log_path: Path, config: AgentConfig) -> dict[str, Any]:
    """Probe the same registered provider used by generation."""
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
        AgentHealthRequest,
        resolve_agent_provider,
    )

    provider = resolve_agent_provider(getattr(config, "provider", "claude"))
    return provider.check_health(AgentHealthRequest(cwd=cwd, log_path=log_path, config=config))


def _check_legacy_claude_sdk_health(
    *, cwd: Path, log_path: Path, config: AgentConfig
) -> dict[str, Any]:
    if str(config.backend).strip().lower() != "local":
        return {"passed": False, "error": "agent backend must be local"}
    api_key = agent_credential(config, dict(os.environ))
    base_url = config.api_base_url or os.environ.get("ANTHROPIC_BASE_URL")
    model, _mapped = resolve_sdk_model(config.model, base_url)
    result: dict[str, Any] = {
        "passed": False,
        "model": model,
    }
    scheme = (
        str(agent_setting(config, "auth_scheme", "x-api-key")).strip().lower().replace("_", "-")
    )
    if scheme not in {"none", "no-auth", "unauthenticated"} and not api_key:
        result["error"] = "missing ANTHROPIC_API_KEY"
        return result
    if not base_url:
        result["error"] = "missing ANTHROPIC_BASE_URL"
        return result

    try:
        validate_service_url(base_url)
    except ValueError as exc:
        result["error"] = str(exc)
        return result

    # See the corresponding branch in run_claude_code_session.  A direct
    # Messages probe exercises the same endpoint/model pair that generation
    # will use and avoids a false-negative local CLI model-catalogue check.
    if _should_use_direct_messages(config):
        try:
            direct = _check_direct_messages_health(
                cwd=cwd,
                log_path=log_path,
                config=config,
            )
        except Exception as exc:
            result["error"] = f"direct Messages health check failed: {exc}"
            result["error_type"] = type(exc).__name__
            return result
        result.update(direct)
        result["model"] = model
        return result

    try:
        run = asyncio.run(_check_claude_sdk_health(cwd=cwd, log_path=log_path, config=config))
    except Exception as exc:
        logged_error = _logged_result_error(log_path)
        reason = _sdk_exception_reason(exc, min(config.timeout_seconds, 180))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as log:
            log.write(
                json.dumps(
                    {
                        "type": "health_error",
                        "error": reason,
                        "raw_error": str(exc),
                        "error_type": type(exc).__name__,
                        "logged_error": logged_error,
                    }
                )
                + "\n"
            )
        if _health_log_contains_expected_token(log_path):
            result.update(
                {
                    "passed": True,
                    "output": "programgen-sdk-ok",
                    "error": None,
                    "health_warning": logged_error or reason,
                    "error_type": type(exc).__name__,
                }
            )
            return result
        result["error"] = logged_error or reason
        result["error_type"] = type(exc).__name__
        return result
    result.update(run)
    return result


def _should_use_direct_messages(config: AgentConfig) -> bool:
    """Whether this local invocation needs the non-Claude Messages runner."""

    if str(config.backend).strip().lower() != "local":
        return False
    model = str(config.model or "").strip().lower()
    if not model or model.startswith(("claude-", "sonnet", "opus", "haiku")):
        return False
    base_url = config.api_base_url or os.getenv("ANTHROPIC_BASE_URL")
    return bool(base_url)


def _run_direct_messages_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: AgentConfig,
    manifest_path: Path | None,
    initial_mtime: int | None,
    min_tests: int | None,
) -> AgentRunResult:
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import run_direct_session

    _record_generation_attempt(config.model)
    result = run_direct_session(
        prompt=prompt,
        cwd=cwd,
        log_path=log_path,
        config=config,
        manifest_path=manifest_path,
        max_turns=config.max_turns,
        tools=config.tools,
        read_paths=config.tool_read_paths,
        completion_check=(
            lambda: _test_manifest_completion_feedback(manifest_path, cwd, initial_mtime, min_tests)
        )
        if manifest_path is not None and min_tests is not None
        else None,
    )
    usage = result.get("usage")
    if isinstance(usage, Mapping) and (usage or int(result.get("turns_completed") or 0) > 0):
        _record_direct_generation_result(
            usage=usage,
            model=str(result.get("model") or config.model),
            num_turns=int(result.get("turns_completed") or 0),
            total_cost_usd=result.get("total_cost_usd"),
            complete=bool(result.get("success")),
        )
    error = str(result.get("error") or "").strip() or None
    ready = _agent_manifest_ready(
        manifest_path,
        cwd,
        initial_mtime,
        min_tests,
        use_raw_target=False,
    )
    success = bool(result.get("success")) and not error
    if manifest_path is not None:
        success = success and ready
        if bool(result.get("success")) and not ready and not error:
            error = f"missing or incomplete manifest: {manifest_path}"
    if not success and not error:
        error = "direct Messages agent did not complete successfully"
    return AgentRunResult(
        success=success,
        output=str(result.get("output") or ""),
        manifest_path=manifest_path,
        error=error,
    )


def _check_direct_messages_health(
    *, cwd: Path, log_path: Path, config: AgentConfig
) -> dict[str, Any]:
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import check_direct_health

    return check_direct_health(cwd=cwd, log_path=log_path, config=config)


def _health_log_contains_expected_token(log_path: Path) -> bool:
    try:
        return "programgen-sdk-ok" in log_path.read_text()
    except OSError:
        return False


def _agent_idle_timeout_seconds(config: AgentConfig) -> int:
    total_timeout = max(1, int(config.timeout_seconds or 60))
    raw_timeout = os.getenv("PROGRAMGEN_AGENT_IDLE_TIMEOUT_SECONDS")
    if raw_timeout:
        try:
            return max(1, min(int(raw_timeout), total_timeout))
        except ValueError:
            pass
    return min(total_timeout, 600)


async def _next_agent_message(iterator: Any, idle_timeout_seconds: int) -> Any:
    try:
        # SDK/AnyIO scopes belong to the task that entered them. wait_for()
        # advances the iterator in a new task, unlike this timeout context.
        async with asyncio.timeout(idle_timeout_seconds):
            return await iterator.__anext__()
    except StopAsyncIteration:
        raise
    except TimeoutError as exc:
        raise TimeoutError(
            f"claude sdk stream produced no message for {idle_timeout_seconds}s"
        ) from exc


async def _check_claude_sdk_health(
    *, cwd: Path, log_path: Path, config: AgentConfig
) -> dict[str, Any]:
    try:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, TextBlock
    except ImportError as exc:
        return {"passed": False, "error": f"claude_agent_sdk is not installed: {exc}"}

    model, _mapped = resolve_sdk_model(config.model, config.api_base_url)
    _record_generation_attempt(model)
    with _private_sdk_env(cwd, config) as sdk_env:
        options = ClaudeAgentOptions(
            cwd=sdk_env["PROGRAMGEN_SDK_CWD"],
            model=model,
            permission_mode=_sdk_permission_mode(),
            tools=[],
            allowed_tools=[],
            max_turns=2,
            env=sdk_env,
            settings=_sdk_invocation_settings(sdk_env),
            setting_sources=[],
        )
        expected = "programgen-sdk-ok"
        output_parts: list[str] = []
        log_path.parent.mkdir(parents=True, exist_ok=True)
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
            preserve_previous,
        )

        preserve_previous(log_path)
        with log_path.open("w") as log:
            async with asyncio.timeout(min(config.timeout_seconds, 180)):
                async with ClaudeSDKClient(options=options) as session:
                    await session.query(f"Reply with exactly: {expected}")
                    async for message in session.receive_response():
                        _record_generation_result(message, model)
                        record = _message_to_record(message)
                        log.write(json.dumps(record, default=str) + "\n")
                        log.flush()
                        for block in getattr(message, "content", []) or []:
                            if isinstance(block, TextBlock):
                                output_parts.append(block.text)
        output = "\n".join(output_parts)
        return {
            "passed": expected in output,
            "model": model,
            "output": output,
            "error": None
            if expected in output
            else "SDK health check did not return expected token",
        }


async def _run_claude_code_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: AgentConfig,
    manifest_path: Path | None,
    initial_mtime: int | None,
    min_tests: int | None,
) -> AgentRunResult:
    try:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, TextBlock
    except ImportError as exc:
        return AgentRunResult(
            success=False,
            output="",
            manifest_path=manifest_path,
            error=f"claude_agent_sdk is not installed: {exc}",
        )

    model, _mapped = resolve_sdk_model(config.model, config.api_base_url)
    _record_generation_attempt(model)
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _session_workspace_roots

    with _private_sdk_env(cwd, config, _session_workspace_roots(cwd, manifest_path)) as sdk_env:
        # Native SDK tools run in the credential-bearing CLI process. Expose only
        # our task-scoped MCP tools; their implementations execute in bubblewrap.
        server, tools = _isolated_sdk_tools(config, cwd, manifest_path)
        options = ClaudeAgentOptions(
            cwd=sdk_env["PROGRAMGEN_SDK_CWD"],
            model=model,
            permission_mode=_sdk_permission_mode(),
            tools=[],
            allowed_tools=tools,
            mcp_servers={"programgen": server},
            max_turns=config.max_turns,
            env=sdk_env,
            settings=_sdk_invocation_settings(sdk_env),
            setting_sources=[],
        )
        output_parts: list[str] = []
        log_path.parent.mkdir(parents=True, exist_ok=True)
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
            current_delivery,
            preserve_previous,
        )

        delivery = current_delivery()
        prompt = (
            f"Task workspace: {cwd.resolve()}. All ProgramGen tool paths are relative to this directory.\n\n"
            + prompt
        )
        if delivery is not None:
            prompt += (
                "\n\n"
                + delivery.instruction
                + " Reserve turns to return the complete requested result."
            )
        preserve_previous(log_path)
        with log_path.open("w") as log:
            result_error = None
            idle_timeout_seconds = _agent_idle_timeout_seconds(config)
            async with asyncio.timeout(config.timeout_seconds):
                # The one-shot query() wrapper does not own its inner iterator on
                # early exit. An explicit client closes the CLI before this method
                # returns, including terminal errors, idle timeouts and cancellation.
                async with ClaudeSDKClient(options=options) as session:
                    await session.query(prompt)
                    iterator = session.receive_response().__aiter__()
                    try:
                        while True:
                            try:
                                message = await _next_agent_message(iterator, idle_timeout_seconds)
                            except StopAsyncIteration:
                                break
                            _record_generation_result(message, model)
                            record = _message_to_record(message)
                            log.write(json.dumps(record, default=str) + "\n")
                            log.flush()
                            if record.get("type") == "ResultMessage" and record.get("is_error"):
                                result_error = (
                                    _sdk_result_error(record) or "Claude Code result error"
                                )
                            for block in getattr(message, "content", []) or []:
                                if isinstance(block, TextBlock):
                                    output_parts.append(block.text)
                            if record.get("type") == "ResultMessage":
                                break
                    finally:
                        await iterator.aclose()
        if result_error and _agent_manifest_ready(
            manifest_path,
            cwd,
            initial_mtime,
            min_tests,
            use_raw_target=False,
        ):
            result_error = None
        if not result_error and delivery is not None:
            result_error = delivery.validate("\n".join(output_parts))
        success = (manifest_path is None or manifest_path.exists()) and not result_error
        return AgentRunResult(
            success=success,
            output="\n".join(output_parts),
            manifest_path=manifest_path,
            error=None
            if success
            else _sdk_failure_hint(result_error or f"missing manifest: {manifest_path}"),
        )


def _sdk_permission_mode() -> str:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "acceptEdits"
    return "bypassPermissions"


def _isolated_sdk_tools(config, cwd, manifest_path):
    import threading

    from claude_agent_sdk import create_sdk_mcp_server, tool

    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import (
        _execute_tool,
        _session_workspace_roots,
        _tool_specs,
    )

    root = cwd.resolve()
    roots = _session_workspace_roots(root, manifest_path)
    scratch = root / ".programgen-tools"
    registered = []
    for spec in _tool_specs(_sdk_session_tools(config)):
        name = spec["name"]

        async def execute(payload, name=name):
            cancellation = threading.Event()
            task = asyncio.create_task(
                asyncio.to_thread(
                    _execute_tool,
                    name,
                    payload,
                    root=root,
                    allowed_roots=roots,
                    read_paths=config.tool_read_paths,
                    timeout_seconds=min(600, config.timeout_seconds),
                    scratch_root=scratch,
                    cancellation=cancellation,
                )
            )
            try:
                result, failed = await asyncio.shield(task)
            except asyncio.CancelledError:
                cancellation.set()
                await task
                raise
            return {"content": [{"type": "text", "text": result}], "isError": failed}

        registered.append(tool(name, spec["description"], spec["input_schema"])(execute))
    return create_sdk_mcp_server(name="programgen", tools=registered), [
        "mcp__programgen__" + item.name for item in registered
    ]


def _sdk_allowed_tools() -> list[str]:
    return ["Read", "Write", "Edit", "MultiEdit", "Bash", "Glob", "Grep", "LS"]


def _sdk_session_tools(config: AgentConfig) -> list[str]:
    if config.tools is None:
        return _sdk_allowed_tools()
    return list(config.tools)


def _merge_anthropic_custom_headers(raw_headers: str | None, header: str) -> str:
    lines = [line.strip() for line in str(raw_headers or "").splitlines() if line.strip()]
    header_name, _, header_value = header.partition(":")
    normalized_header_name = header_name.strip().lower()
    header_tokens = [token.strip() for token in header_value.split(",") if token.strip()]
    for index, line in enumerate(lines):
        existing_name, separator, existing_value = line.partition(":")
        if not separator or existing_name.strip().lower() != normalized_header_name:
            continue
        existing_tokens = [token.strip() for token in existing_value.split(",") if token.strip()]
        seen = set(existing_tokens)
        for token in header_tokens:
            if token not in seen:
                existing_tokens.append(token)
                seen.add(token)
        lines[index] = f"{existing_name.strip()}: {','.join(existing_tokens)}"
        return "\n".join(lines)
    lines.append(header)
    return "\n".join(lines)


@contextmanager
def _private_sdk_env(cwd, config, tool_roots=()):
    with tempfile.TemporaryDirectory(prefix="programgen-sdk-") as directory:
        root = Path(directory).resolve()
        if any(root.is_relative_to(path.resolve()) for path in tool_roots):
            raise ValueError(
                "SDK controller state overlaps task mounts; use a dedicated task directory"
            )
        yield _sdk_agent_env(cwd, config, control_root=root)


def _sdk_agent_env(
    cwd: Path,
    config: AgentConfig | None = None,
    *,
    control_root: Path | None = None,
) -> dict[str, str]:
    root = cwd.parent if cwd.name == "repo" else cwd
    sandbox = control_root if control_root is not None else root / ".programgen-agent-env"
    tmp = sandbox / "tmp"
    cache = sandbox / "cache"
    data = sandbox / "data"
    npm_cache = cache / "npm"
    pip_cache = cache / "pip"
    cargo_home = data / "cargo"
    rustup_home = data / "rustup"
    go_cache = cache / "go-build"
    go_mod_cache = cache / "go-mod"
    for path in (
        tmp,
        cache,
        data,
        npm_cache,
        pip_cache,
        cargo_home,
        rustup_home,
        go_cache,
        go_mod_cache,
    ):
        path.mkdir(parents=True, exist_ok=True)
    # Controller state must not import the operator's plugins, hooks or secrets.
    # Real sessions supply a private control_root outside all task tool mounts.
    home = sandbox / "home"
    claude_config_dir = sandbox / "claude-config"
    session_dir = sandbox / "session"
    for path in (home, home / ".config", home / ".local" / "share"):
        path.mkdir(parents=True, exist_ok=True)
    claude_config_dir.mkdir(parents=True, exist_ok=True)
    session_dir.mkdir(parents=True, exist_ok=True)
    (home / ".claude.json").write_text(
        json.dumps({"firstRun": False, "hasCompletedOnboarding": True})
    )
    safe = {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "API_TIMEOUT_MS",
        "MAX_THINKING_TOKENS",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key in safe or key.startswith(("ANTHROPIC_", "LLM_", "CLAUDE_"))
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "CLAUDE_CONFIG_DIR": str(claude_config_dir),
            "PROGRAMGEN_SDK_CWD": str(session_dir),
            # Git discovery stops at the task directory: a candidate's git-aware
            # tool must never find ProgramGen's own repository above it.
            "GIT_CEILING_DIRECTORIES": str(sandbox.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "TMPDIR": str(tmp),
            "XDG_CACHE_HOME": str(cache),
            "NPM_CONFIG_CACHE": str(npm_cache),
            "PIP_CACHE_DIR": str(pip_cache),
            "CARGO_HOME": str(cargo_home),
            "RUSTUP_HOME": str(rustup_home),
            "GOCACHE": str(go_cache),
            "GOMODCACHE": str(go_mod_cache),
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_PROMPT_CACHING": "1",
            "ANTHROPIC_CUSTOM_HEADERS": _merge_anthropic_custom_headers(
                _merge_anthropic_custom_headers(
                    os.getenv("ANTHROPIC_CUSTOM_HEADERS"),
                    CLAUDE_CODE_ANTHROPIC_BETA_HEADER,
                ),
                # Same sticky routing key as the direct Messages path.
                f"{ROUTING_KEY_HEADER}: {routing_key_for(cwd)}",
            ),
        }
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import current_execution_workspace

    env["PROGRAMGEN_EXECUTION_ROOT"] = str(current_execution_workspace() or root.resolve())
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "LLM_API_KEY",
        "LLM_BASE_URL",
    ):
        if value := os.getenv(key):
            env[key] = value
    if config is not None and config.api_base_url:
        env["ANTHROPIC_BASE_URL"] = config.api_base_url
        env["LLM_BASE_URL"] = config.api_base_url
    for name in ("ANTHROPIC_BASE_URL", "LLM_BASE_URL"):
        if env.get(name):
            validate_service_url(env[name])
    if "API_TIMEOUT_MS" in env:
        try:
            if int(env["API_TIMEOUT_MS"]) <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("API_TIMEOUT_MS must be a positive integer in milliseconds") from None
    configured_api_key = agent_credential(config, dict(os.environ))
    if config is not None:
        scheme = (
            str(agent_setting(config, "auth_scheme", "x-api-key")).strip().lower().replace("_", "-")
        )
        if scheme in {"none", "no-auth", "unauthenticated"}:
            env.pop("ANTHROPIC_API_KEY", None)
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
        elif configured_api_key:
            if scheme in {"bearer", "authorization", "authorization-bearer"}:
                env["ANTHROPIC_AUTH_TOKEN"] = configured_api_key
                env.pop("ANTHROPIC_API_KEY", None)
            else:
                env["ANTHROPIC_API_KEY"] = configured_api_key
                env.pop("ANTHROPIC_AUTH_TOKEN", None)
    model = os.getenv("ANTHROPIC_MODEL")
    if model:
        env["ANTHROPIC_MODEL"] = model
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = model
    return env


def _sdk_invocation_settings(env: Mapping[str, str]) -> str:
    # Claude Code settings can override the process environment. Ignore host
    # settings and pin only non-secret endpoint values for this invocation.
    endpoint_env = {
        key: env[key]
        for key in ("ANTHROPIC_BASE_URL", "LLM_BASE_URL", "API_TIMEOUT_MS")
        if env.get(key)
    }
    return json.dumps({"env": endpoint_env})


def _manifest_mtime(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _agent_manifest_ready(
    path: Path | None,
    cwd: Path,
    initial_mtime: int | None,
    min_tests: int | None,
    *,
    use_raw_target: bool = True,
    local_root: Path | None = None,
    mount_root: Path | None = None,
) -> bool:
    if path is None:
        return False
    current_mtime = _manifest_mtime(path)
    if current_mtime is None:
        return False
    if initial_mtime is not None and current_mtime <= initial_mtime:
        return False
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if isinstance(data, list):
        if not data or not all(_agent_manifest_list_item_ready(item) for item in data):
            return False
        if min_tests is None:
            return True
        required_tests = _ready_raw_test_target(min_tests) if use_raw_target else min_tests
        return len(data) >= required_tests
    if not isinstance(data, dict):
        return False
    tests_json = data.get("tests_json")
    branches_dir = data.get("branches_dir")
    if tests_json or branches_dir:
        if not tests_json or not branches_dir:
            return False
        tests_path = _manifest_child_path(
            tests_json,
            cwd,
            local_root=local_root,
            mount_root=mount_root,
        )
        branches_path = _manifest_child_path(
            branches_dir,
            cwd,
            local_root=local_root,
            mount_root=mount_root,
        )
        try:
            if not (
                tests_path.is_file()
                and branches_path.is_dir()
                and any(branches_path.glob("*.tar.gz"))
            ):
                return False
        except OSError:
            return False
        if min_tests is None:
            return True
        required_tests = _ready_raw_test_target(min_tests) if use_raw_target else min_tests
        return _manifest_tests_count(tests_path) >= required_tests
    return True


def _agent_manifest_list_item_ready(item: object) -> bool:
    if not isinstance(item, dict) or not item:
        return False
    return any(
        str(item.get(key) or "").strip()
        for key in ("id", "name", "test", "branch", "command", "import_path")
    )


def _prompt_min_tests(prompt: str) -> int | None:
    prefix = "Minimum active test target before adoption:"
    for line in prompt.splitlines():
        if line.strip().startswith(prefix):
            raw = line.split(":", 1)[1].strip()
            try:
                return int(raw)
            except ValueError:
                return None
    return None


def _ready_raw_test_target(min_tests: int) -> int:
    return max(min_tests + 20, (min_tests * 14 + 9) // 10)


def _manifest_tests_count(path: Path) -> int:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return 0
    if isinstance(data, list):
        return len(data)
    if not isinstance(data, dict):
        return 0
    branches = data.get("branches")
    if isinstance(branches, dict):
        # This is also called while handling a failed/incomplete agent session.
        # A numeric summary (or other malformed branch) is not a list of IDs:
        # reject the catalog without crashing the bounded repair loop or letting
        # valid sibling branches conceal its invalid shape.
        if any(
            not isinstance(branch, dict) or not isinstance(branch.get("tests"), list)
            for branch in branches.values()
        ):
            return 0
        return sum(len(branch.get("tests", [])) for branch in branches.values())
    if isinstance(data.get("tests"), list):
        return len(data["tests"])
    return 0


def _test_manifest_completion_feedback(
    path: Path, cwd: Path, initial_mtime: int | None, min_tests: int
) -> str | None:
    """Describe unfinished PB artifacts without rewriting them or running validation."""
    ready = _agent_manifest_ready(path, cwd, initial_mtime, min_tests, use_raw_target=False)
    problems = []
    if not ready:
        problems.append(f"Missing, stale or incomplete manifest: {path}.")
    try:
        manifest = json.loads(path.read_text())
        if (
            isinstance(manifest, dict)
            and manifest.get("tests_json")
            and manifest.get("branches_dir")
        ):
            tests = _manifest_child_path(manifest["tests_json"], cwd)
            branches = _manifest_child_path(manifest["branches_dir"], cwd)
            count = _manifest_tests_count(tests)
            if count < min_tests:
                problems.append(
                    f"Catalog {tests} has {count} readable test entries; the existing "
                    f"minimum active target before adoption is {min_tests}. Each branch "
                    "must contain an actual tests list, not a count or file summary."
                )
            catalog = json.loads(tests.read_text())
            blocks = catalog.get("branches") if isinstance(catalog, dict) else None
            if isinstance(blocks, dict):
                missing = [
                    name + ".tar.gz"
                    for name in blocks
                    if not (branches / (name + ".tar.gz")).is_file()
                    and not (branches / name).is_dir()
                ]
                if missing:
                    problems.append(
                        f"Missing matching branch archives or source directories in {branches}: "
                        + json.dumps(missing[:20])
                        + ". Archive names must be exactly <catalog branch>.tar.gz. "
                        "Check whether catalog keys accidentally include an archive suffix."
                    )
    except (OSError, ValueError, TypeError) as exc:
        problems.append(f"Cannot read the required artifact JSON: {exc}")
    if not problems:
        return None
    return (
        "Program-Gen completion check rejected this end_turn:\n"
        + "\n".join(problems)
        + "\nRepair the actual artifacts using the remaining session turns and time. "
        "Reuse existing tests and inspect their real collected IDs; do not invent IDs, "
        "duplicate tests or replace missing behavior with counts. Write the corrected "
        "manifest and catalog before finishing. This check is only artifact readiness; "
        "gold/rerun/dummy, lint and independent semantic validation still follow."
    )


def _manifest_child_path(
    value: object,
    cwd: Path,
    *,
    local_root: Path | None = None,
    mount_root: Path | None = None,
) -> Path:
    path = Path(str(value))
    if not path.is_absolute():
        return cwd / path
    if local_root is not None and mount_root is not None:
        try:
            return local_root / path.relative_to(mount_root)
        except ValueError:
            pass
    return path


def _sdk_result_error(record: dict[str, Any]) -> str | None:
    """Retain the SDK termination type even when it has no result text."""
    if not record.get("is_error"):
        return None
    detail = record.get("error") or record.get("result")
    subtype = record.get("subtype")
    if subtype:
        return f"Claude Code result error: {subtype}" + (f": {detail}" if detail else "")
    return str(detail) if detail else None


def _logged_result_error(log_path: Path) -> str | None:
    try:
        lines = log_path.read_text().splitlines()
    except OSError:
        return None
    result_error: str | None = None
    assistant_error: str | None = None
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") == "ResultMessage" and record.get("is_error"):
            value = _sdk_result_error(record)
            if value:
                result_error = str(value)
        elif record.get("type") == "AssistantMessage" and record.get("error"):
            for block in record.get("content") or []:
                if isinstance(block, dict) and block.get("text"):
                    assistant_error = str(block["text"])
                    break
    return result_error or assistant_error


def _message_to_record(message: Any) -> dict[str, Any]:
    record = {
        "type": type(message).__name__,
        "result": getattr(message, "result", None),
        "is_error": getattr(message, "is_error", False),
        "error": getattr(message, "error", None),
        "content": [_block_to_record(block) for block in (getattr(message, "content", []) or [])],
    }
    for attr in ("subtype", "usage", "total_cost_usd", "num_turns", "session_id"):
        value = getattr(message, attr, None)
        if value is not None:
            record[attr] = value
    return record


def _block_to_record(block: Any) -> dict[str, Any]:
    record: dict[str, Any] = {"type": type(block).__name__}
    for attr in ("text", "name", "id", "input", "tool_use_id", "is_error", "content"):
        value = getattr(block, attr, None)
        if value is not None:
            record[attr] = value
    return record


# Compatibility imports for callers using the original public helper locations.
from repo2rlenv.pipelines.recipes.programgen.engine.resources.rendering import (  # noqa: E402
    build_gold_prompt,  # noqa: F401
    clean_docs_prompt,  # noqa: F401
    generate_tests_prompt,  # noqa: F401
)
