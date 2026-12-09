"""Explicit Docker author-tool isolation for cloud kernels without nested proc mounts.

This is an alternative to upstream bubblewrap, never an automatic fallback.
Only the controller owns Docker. Tool containers receive selected workspace
mounts and a scrubbed environment, without its socket, credentials or network.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

IMAGE_ENV = "REPO2RLENV_PROGRAMGEN_TOOL_IMAGE"


def configured_image() -> str | None:
    image = os.environ.get(IMAGE_ENV)
    if image is not None and not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Tool isolation requires a locally resolved immutable Docker image ID")
    return image


def docker_argv(
    command: list[str],
    *,
    image: str,
    cwd: Path,
    readonly: set[Path],
    writable: set[Path],
    environment: dict[str, str],
) -> list[str]:
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Tool image must be an immutable Docker image ID")
    args = [
        "/usr/bin/docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--name",
        "programgen-tool-" + uuid4().hex,
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "128",
        "--memory",
        "1g",
        "--cpus",
        "1",
        "--tmpfs",
        "/tmp:rw,nosuid,size=256m",
    ]
    # Bind canonical paths once; the Ubuntu tool image has the same merged-/usr
    # symlinks as the cloud worker. Never mount a whole controller home or /work.
    mounts = {p.resolve(): False for p in readonly}
    mounts.update({p.resolve(): True for p in writable})
    for path, write in sorted(mounts.items(), key=lambda item: (len(item[0].parts), str(item[0]))):
        if path == Path("/") or any(c in str(path) for c in (",", "\n", "\r")):
            raise ValueError("Unsafe tool mount path")
        args += ["--mount", f"type=bind,src={path},dst={path}" + ("" if write else ",readonly")]
    for key, value in sorted(environment.items()):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or "\0" in value:
            raise ValueError("Invalid isolated environment entry")
        args += ["--env", f"{key}={value}"]
    return [*args, "--workdir", str(cwd), image, *command]


def is_tool_container(argv: list[str]) -> bool:
    return len(argv) > 2 and argv[:2] == ["/usr/bin/docker", "run"] and "--name" in argv


def launcher_environment(argv: list[str], environment: dict[str, str]) -> dict[str, str]:
    # Candidate environment overrides belong inside the container. In particular,
    # LD_PRELOAD/PYTHONPATH must not influence the credential-bearing host's client.
    return {"PATH": "/usr/bin:/bin"} if is_tool_container(argv) else environment


def cleanup(argv: list[str]) -> None:
    if not is_tool_container(argv):
        return
    name = argv[argv.index("--name") + 1]
    if not re.fullmatch(r"programgen-tool-[a-f0-9]{32}", name):
        raise ValueError("Refusing to clean up a container not owned by the tool runner")
    result = subprocess.run(
        ["/usr/bin/docker", "rm", "-f", name],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if result.returncode and "No such container" not in result.stderr:
        raise RuntimeError("Tool container cleanup failed; stop the worker before further use")
