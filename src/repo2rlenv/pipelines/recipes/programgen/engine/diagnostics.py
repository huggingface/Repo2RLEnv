# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Small, credential-free installation and effective-runner diagnostics."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata, resources
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import agent_credential
from repo2rlenv.pipelines.recipes.programgen.engine.config import agent_provenance, normalize_mode
from repo2rlenv.pipelines.recipes.programgen.engine.network import validate_service_url
from repo2rlenv.pipelines.recipes.programgen.engine.verification.checks import Checks
from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import production_policy


def doctor(config=None, *, agent_health=False) -> dict:
    checks = Checks()
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import containment_status

    isolated, reason = containment_status()
    checks.require("generation-isolation", isolated, diagnostic=reason)
    checks.require(
        "python",
        sys.version_info >= (3, 11),
        version=sys.version.split()[0],
        executable=sys.executable,
    )
    for name, command in (
        ("git", ["git", "--version"]),
        ("docker", ["docker", "version", "--format", "{{.Server.Version}}"]),
    ):
        try:
            proc = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", timeout=15
            )
            checks.require(
                name,
                proc.returncode == 0,
                version=proc.stdout.strip(),
                diagnostic=proc.stderr.strip(),
                command=command,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks.require(name, False, diagnostic=str(exc), command=command)
    resource_root = resources.files("repo2rlenv.pipelines.recipes.programgen.engine.resources")
    for name in ("prompts/programbench-agent-first-v1.txt",):
        checks.require("resource:" + name, resource_root.joinpath(name).is_file())
    versions = {}
    for name in (
        "programgen",
        "pytest",
        "coverage",
        "claude-agent-sdk",
    ):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    details = {
        "packages": versions,
        "disk_free_bytes": shutil.disk_usage(Path.cwd()).free,
        "agent_health": {"status": "unverified"},
        "task_quality": "unverified",
    }
    if config:
        provenance = agent_provenance(config.agent)
        credential = agent_credential(config.agent, dict(os.environ))
        endpoint = config.agent.api_base_url or os.environ.get("ANTHROPIC_BASE_URL")
        if endpoint:
            try:
                validate_service_url(endpoint)
            except ValueError as exc:
                checks.require("agent-endpoint-transport", False, diagnostic=str(exc))
        details.update(
            policy=production_policy(config),
            runtime={
                "backend": config.runtime.backend,
                "builder_image": config.runtime.builder_image,
            },
            agent={key: provenance.get(key) for key in ("provider", "model", "runner", "backend")},
        )
        details["agent"].update(
            endpoint_configured=bool(endpoint), credential_configured=bool(credential)
        )
        custom_model = (
            not str(config.agent.model).lower().startswith(("claude-", "sonnet", "opus", "haiku"))
        )
        if custom_model:
            checks.require(
                "agent-endpoint",
                bool(endpoint),
                diagnostic="Set [agent].api_base_url or ANTHROPIC_BASE_URL for your Messages-compatible service.",
            )
        if endpoint and str(config.agent.auth_scheme).lower() not in {
            "none",
            "no-auth",
            "unauthenticated",
        }:
            checks.require(
                "agent-credential",
                bool(credential),
                diagnostic="Set "
                + (config.agent.auth_token_env or "ANTHROPIC_API_KEY")
                + " in the environment.",
            )
        if normalize_mode(config.mode) == "reverse":
            try:
                compose = subprocess.run(
                    ["docker", "compose", "version", "--short"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                )
                checks.require(
                    "docker-compose",
                    compose.returncode == 0,
                    version=compose.stdout.strip(),
                    diagnostic="Install the Docker Compose plugin.",
                )
                image = subprocess.run(
                    ["docker", "image", "inspect", config.runtime.builder_image],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                )
                checks.require(
                    "task-toolchain-image",
                    image.returncode == 0,
                    diagnostic="Build the configured image first: docker build -t "
                    + config.runtime.builder_image
                    + " -f tools/images/Dockerfile .",
                )
                if image.returncode == 0:
                    from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import (
                        terminal_tools_command,
                    )

                    terminal = subprocess.run(
                        [
                            "docker",
                            "run",
                            "--rm",
                            "--network",
                            "none",
                            config.runtime.builder_image,
                            *terminal_tools_command(),
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=30,
                    )
                    checks.require(
                        "task-terminal-tools",
                        terminal.returncode == 0,
                        diagnostic="Rebuild the toolchain image to include tmux and asciinema.",
                    )
                    probe = subprocess.run(
                        [
                            "docker",
                            "run",
                            "--rm",
                            "--network",
                            "none",
                            "--cap-drop",
                            "ALL",
                            "--security-opt",
                            "no-new-privileges",
                            config.runtime.builder_image,
                            "python3",
                            "-c",
                            "import ctypes; a=ctypes.CDLL(None).syscall(444,0,0,1); print(a); raise SystemExit(0 if a>=3 else 1)",
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=30,
                    )
                    checks.require(
                        "reverse-oracle-isolation",
                        probe.returncode == 0,
                        diagnostic="Reverse requires Docker with Landlock ABI 3+ (Linux 6.2+ with Landlock enabled).",
                        abi=probe.stdout.strip(),
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                checks.require("task-toolchain-image", False, diagnostic=str(exc))
        if provenance.get("runner") == "sdk":
            checks.require("sdk-installed", versions["claude-agent-sdk"] is not None)
    if agent_health:
        if config is None:
            raise ValueError("agent health checks require a create configuration")
        from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import (
            check_claude_sdk_health,
        )

        with tempfile.TemporaryDirectory(prefix="programgen-health-") as directory:
            root = Path(directory)
            health = check_claude_sdk_health(
                cwd=root, log_path=root / "health.jsonl", config=config.agent
            )
        error = str(health.get("error") or "")
        for secret in (config.agent.api_key, os.environ.get("ANTHROPIC_API_KEY")):
            if secret:
                error = error.replace(secret, "[redacted]")
        details["agent_health"] = {
            "status": "passed" if health.get("passed") else "failed",
            "error": error or None,
        }
        checks.require("agent-health", health.get("passed") is True)
    return checks.report(**details)
