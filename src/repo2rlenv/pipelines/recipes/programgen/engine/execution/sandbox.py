# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Fail-closed filesystem and process isolation for generated commands.

The controller owns Docker and model credentials. Candidate commands see only
system runtimes and explicitly mounted task paths, with no network or host PID
namespace. Linux bubblewrap and unprivileged user namespaces are required.
"""

from __future__ import annotations

import functools
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.tool_isolation import (
    cleanup,
    configured_image,
    docker_argv,
    launcher_environment,
)


def repository_root(path: Path) -> Path | None:
    for candidate in (path.resolve(), *path.resolve().parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "src/models.py").is_file():
            return candidate
    return None


@functools.lru_cache(maxsize=1)
def containment_status() -> tuple[bool, str]:
    image = configured_image()
    if image is not None:
        parent_pid_namespace = os.readlink("/proc/self/ns/pid")
        code = (
            "import os; from pathlib import Path; "
            f"assert os.readlink('/proc/self/ns/pid') != {parent_pid_namespace!r}; "
            "assert set(os.listdir('/sys/class/net')) == {'lo'}; "
            "assert not Path('/var/run/docker.sock').exists(); "
            "assert not Path('/evidence').exists(); "
            "s=Path('/proc/self/status').read_text(); "
            "assert 'CapEff:\\t0000000000000000' in s; "
            "assert 'NoNewPrivs:\\t1' in s"
        )
        argv = docker_argv(
            ["/usr/bin/python3", "-c", code],
            image=image,
            cwd=Path("/tmp"),
            readonly={Path("/usr")},
            writable=set(),
            environment={},
        )
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                env=launcher_environment(argv, {}),
            )
            return (
                result.returncode == 0,
                "Docker tool isolation available"
                if result.returncode == 0
                else "Docker tool isolation probe failed: " + result.stderr[-500:],
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Docker tool isolation unavailable: {type(exc).__name__}"
        finally:
            cleanup(argv)
    binary = shutil.which("bwrap")
    if not binary:
        return False, "bubblewrap is required; install the bubblewrap system package"
    try:
        result = subprocess.run(
            [
                binary,
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--cap-drop",
                "ALL",
                "--ro-bind",
                "/",
                "/",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--",
                "/bin/true",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"bubblewrap probe failed: {type(exc).__name__}"
    return (
        (True, "bubblewrap user/mount/PID/network isolation available")
        if result.returncode == 0
        else (
            False,
            "bubblewrap requires enabled unprivileged user namespaces: "
            + result.stderr.strip()[:200],
        )
    )


def contained_argv(
    argv: list[str],
    *,
    cwd: Path,
    read_roots=(),
    write_roots=(),
    repo_root: Path | None = None,
    state_root: Path | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[list[str], bool]:
    available, reason = containment_status()
    if not available:
        raise RuntimeError(reason)
    cwd = cwd.resolve()
    writable = {cwd, *(Path(path).resolve() for path in write_roots)}
    if state_root is not None:
        writable.add(state_root.resolve())
    # Only system/runtime installations are ambient. Never bind /, /home,
    # /data, the Docker socket, credentials, or the controller's /proc.
    readonly = {
        Path(path)
        for path in (
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/etc/ld.so.cache",
            "/etc/ssl/certs",
            "/etc/passwd",
            "/etc/group",
        )
        if Path(path).exists()
    }
    readonly.update(Path(path).resolve() for path in read_roots)
    readonly.update((Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()))
    image = configured_image()
    if image is not None:
        return docker_argv(
            argv,
            image=image,
            cwd=cwd,
            readonly=readonly,
            writable=writable,
            environment=environment or {},
        ), True
    command = [
        shutil.which("bwrap") or "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/run",
    ]
    for path in sorted(readonly, key=lambda item: (len(item.parts), str(item))):
        command += ["--ro-bind", str(path), str(path)]
    for path in sorted(writable, key=lambda item: (len(item.parts), str(item))):
        command += ["--bind", str(path), str(path)]
    return [*command, "--chdir", str(cwd), "--", *argv], True


def containment_note(contained: bool) -> str:
    return (
        "candidate command isolated with " + ("Docker" if configured_image() else "bubblewrap")
        if contained
        else "candidate execution refused: isolation unavailable"
    )


def run_isolated(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int | float,
) -> subprocess.CompletedProcess[str]:
    # HOME was assigned by isolated_process_env at the execution boundary.
    # Nested working directories may still need their task-local Git root.
    boundary = Path(env["HOME"]).parent
    if not Path(cwd).resolve().is_relative_to(boundary.resolve()):
        raise ValueError("validation cwd escapes its execution workspace")
    argv, _contained = contained_argv(
        list(command), cwd=Path(cwd), write_roots=(boundary,), environment=env
    )
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=launcher_environment(argv, env),
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(
            proc.args,
            timeout,
            output=stdout,
            stderr=stderr,
        ) from None
    finally:
        _kill_process_group(proc)
        cleanup(argv)
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
