"""Thin wrappers around the `docker` CLI for the bootstrap agent.

We use the CLI directly rather than `docker-py` to keep deps light and to
match how Harbor's own executors invoke docker. All commands run via
subprocess; output is captured and returned to the caller.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def truncated(self, max_chars: int = 4000) -> str:
        """Combined stdout+stderr, truncated for putting in an LLM prompt."""
        combined = self.stdout
        if self.stderr.strip():
            combined += "\n--- stderr ---\n" + self.stderr
        if len(combined) > max_chars:
            tail = combined[-max_chars:]
            return f"... [{len(combined) - max_chars} chars elided] ...\n{tail}"
        return combined


class DockerError(RuntimeError):
    pass


def _run(args: list[str], *, timeout: int = 600, input_text: str | None = None) -> ExecResult:
    """Run a subprocess and return ExecResult. Never raises on non-zero exit."""
    start = time.monotonic()
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            # Test output may hold any bytes; one invalid byte must not abort a run.
            errors="replace",
            timeout=timeout,
            input=input_text,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return ExecResult(
            exit_code=124,
            stdout=(exc.stdout or b"").decode(errors="replace")
            if isinstance(exc.stdout, (bytes, bytearray))
            else (exc.stdout or ""),
            stderr=f"[timeout after {timeout}s]",
            duration_sec=time.monotonic() - start,
        )
    return ExecResult(
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        duration_sec=time.monotonic() - start,
    )


def is_docker_available() -> bool:
    """Return True if `docker version` succeeds.

    Uses a generous timeout: `docker version` round-trips to the daemon and on
    macOS/Docker-Desktop a cold call can take 3-4s, which under concurrent load
    blows past a tight 5s budget and yields a spurious "daemon not running".
    """
    return _run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=15).ok


def pull_image(image: str, *, platform: str | None = None, timeout: int = 600) -> ExecResult:
    args = ["docker", "pull"]
    if platform:
        args.extend(["--platform", platform])
    args.append(image)
    return _run(args, timeout=timeout)


# Matches the last "<layer>: <Status> [...]  12.3MB/45.7MB" line in a chunk
_DOCKER_PROGRESS_RE = re.compile(
    r"(?P<status>Pulling|Downloading|Extracting|Verifying|Waiting|Pull complete|Already exists)"
    r"[^\r\n]*",
)


def pull_image_streaming(
    image: str,
    *,
    platform: str | None = None,
    timeout: int = 600,
    on_progress: Callable[[str], None] | None = None,
) -> ExecResult:
    """Pull an image, streaming the most recent progress line to a callback.

    Docker uses carriage returns to overwrite the same line in a TTY; we read
    chunks and split on '\\r' and '\\n' to grab the most-recent meaningful line.
    Falls back to plain pull_image() if no callback is supplied.
    """
    if on_progress is None:
        return pull_image(image, platform=platform, timeout=timeout)

    args = ["docker", "pull"]
    if platform:
        args.extend(["--platform", platform])
    args.append(image)

    start = time.monotonic()
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    out_buf: list[str] = []
    last_line = ""

    def _pump() -> None:
        nonlocal last_line
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(256)
            if not chunk:
                break
            out_buf.append(chunk)
            # Split on both \r (overwrites) and \n (new lines)
            parts = re.split(r"[\r\n]+", chunk)
            for part in parts:
                part = part.strip()
                if not part:
                    continue
                m = _DOCKER_PROGRESS_RE.search(part)
                if m or part != last_line:
                    last_line = part
                    try:
                        on_progress(part[:120])
                    except Exception:
                        pass

    pump_thread = threading.Thread(target=_pump, daemon=True)
    pump_thread.start()
    try:
        exit_code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        pump_thread.join(timeout=2)
        return ExecResult(
            exit_code=124,
            stdout="".join(out_buf),
            stderr=f"[timeout after {timeout}s]",
            duration_sec=time.monotonic() - start,
        )
    pump_thread.join(timeout=2)
    full = "".join(out_buf)
    return ExecResult(
        exit_code=exit_code,
        stdout=full if exit_code == 0 else "",
        stderr=full if exit_code != 0 else "",
        duration_sec=time.monotonic() - start,
    )


_RUNTIME_SETTINGS = (
    "Env",
    "Entrypoint",
    "Cmd",
    "User",
    "WorkingDir",
    "ExposedPorts",
    "StopSignal",
    "Healthcheck",
    "Shell",
    "OnBuild",
)


def _image_config(image: str) -> dict:
    r = _run(["docker", "image", "inspect", image, "--format", "{{json .Config}}"], timeout=30)
    if not r.ok:
        raise DockerError(f"cannot inspect {image}: {r.stderr.strip()[:400]}")
    return json.loads(r.stdout) or {}


def _config_changes(config: dict) -> list[str]:
    """Dockerfile instructions for `docker import --change` that restore `config`."""
    changes = []
    for item in config.get("Env") or []:
        name, _, value = item.partition("=")
        changes.append(f'ENV {name}="{re.sub(r"([\\\"$])", r"\\\1", value)}"')
    # ENTRYPOINT first: setting it clears CMD.
    for key, instruction in (("Entrypoint", "ENTRYPOINT"), ("Cmd", "CMD")):
        if config.get(key):
            changes.append(f"{instruction} {json.dumps(config[key])}")
    for key, instruction in (
        ("User", "USER"),
        ("WorkingDir", "WORKDIR"),
        ("StopSignal", "STOPSIGNAL"),
    ):
        if config.get(key):
            changes.append(f"{instruction} {config[key]}")
    changes.extend(f"EXPOSE {port}" for port in config.get("ExposedPorts") or {})
    return changes


class DockerSandbox:
    """A long-lived Docker container the bootstrap agent runs commands in.

    Lifecycle:
        sb = DockerSandbox.start(base_image, repo_dir, platform="linux/amd64")
        sb.exec("pip install -e .")
        sb.exec("pytest --collect-only")
        digest = sb.commit("r2e/bootstrap/django:abc123")
        sb.cleanup()

    Use as a context manager to guarantee cleanup:
        with DockerSandbox.start(...) as sb: ...
    """

    def __init__(
        self, container_id: str, repo_mount: str, platform: str, network: str | None = None
    ):
        self.container_id = container_id
        self.repo_mount = repo_mount
        self.platform = platform
        self.network = network
        self._alive = True

    @classmethod
    def start(
        cls,
        base_image: str,
        repo_dir: Path,
        *,
        platform: str = "linux/amd64",
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout: int = 600,
        on_phase=None,
        network: str | None = None,
    ) -> DockerSandbox:
        if not is_docker_available():
            raise DockerError("Docker daemon is not running (or `docker` is not on PATH).")
        name = f"r2e-bootstrap-{uuid.uuid4().hex[:8]}"
        # Pull first so the start-up isn't conflated with image-not-found errors.
        if on_phase is not None:
            try:
                on_phase("pull_start", {"detail": base_image})
            except Exception:
                pass

        # Wire progress lines through on_phase so the UI doesn't look frozen
        # during long base-image pulls (golang:1.23 etc. can take 30–60s).
        def _pull_progress(line: str) -> None:
            if on_phase is None:
                return
            try:
                on_phase("pull_progress", {"detail": line})
            except Exception:
                pass

        # If the image is already in the local Docker cache (e.g. a tag we
        # just committed in a previous bootstrap, or a local/r2e-bootstrap/...
        # tag that was never pushed), skip the pull — `docker pull` would
        # fail trying to contact a registry that doesn't have it.
        already_local = _run(
            ["docker", "image", "inspect", base_image, "--format", "{{.Id}}"],
            timeout=10,
        ).ok
        if not already_local:
            pull = pull_image_streaming(
                base_image,
                platform=platform,
                timeout=timeout,
                on_progress=_pull_progress if on_phase is not None else None,
            )
            if not pull.ok:
                raise DockerError(f"failed to pull {base_image!r}: {pull.stderr.strip()[:400]}")
        if on_phase is not None:
            try:
                on_phase("pull_done", {"detail": base_image})
                on_phase("sandbox_start", {"detail": name})
            except Exception:
                pass
        # IMPORTANT: we COPY the repo into the container instead of bind-mounting.
        # Bind mounts aren't captured by `docker commit`, so a bind-mounted /workspace
        # would leave the committed image with an empty repo dir. We want the repo
        # baked into the image's filesystem.
        args = [
            "docker",
            "run",
            "-d",
            "--platform",
            platform,
            "--name",
            name,
            "-w",
            workdir,
        ]
        if network is not None:
            args.extend(["--network", network])
        for k, v in (env or {}).items():
            args.extend(["-e", f"{k}={v}"])
        args.extend([base_image, "sleep", "infinity"])
        result = _run(args, timeout=60)
        if not result.ok:
            raise DockerError(f"docker run failed: {result.stderr.strip()[:400]}")
        cid = result.stdout.strip()
        if not cid:
            raise DockerError("docker run did not return a container id")
        # Create workdir + copy repo contents into it
        mk = _run(["docker", "exec", cid, "mkdir", "-p", workdir], timeout=15)
        if not mk.ok:
            _run(["docker", "rm", "-f", cid], timeout=10)
            raise DockerError(f"mkdir {workdir} failed: {mk.stderr.strip()[:400]}")
        # `docker cp <src>/. <cid>:<dest>` copies contents (not the dir itself)
        cp = _run(
            ["docker", "cp", f"{repo_dir.resolve()}/.", f"{cid}:{workdir}"],
            timeout=180,
        )
        if not cp.ok:
            _run(["docker", "rm", "-f", cid], timeout=10)
            raise DockerError(f"docker cp into container failed: {cp.stderr.strip()[:400]}")
        if on_phase is not None:
            try:
                on_phase("sandbox_done", {"detail": name})
            except Exception:
                pass
        return cls(
            container_id=cid,
            repo_mount=str(repo_dir.resolve()),
            platform=platform,
            network=network,
        )

    def exec(self, command: str, *, timeout: int = 300) -> ExecResult:
        """Run a shell command inside the container. State persists across calls."""
        if not self._alive:
            raise DockerError("sandbox has been cleaned up; cannot exec")
        # Wrap in bash -lc so users can write multi-line / piped commands.
        args = ["docker", "exec", self.container_id, "bash", "-lc", command]
        return _run(args, timeout=timeout)

    def read_file(self, path: str, *, max_bytes: int = 50_000) -> str:
        """Read a file path inside the container, capped at max_bytes."""
        r = self.exec(f"head -c {max_bytes} {shlex.quote(path)}", timeout=30)
        if not r.ok:
            raise DockerError(f"read_file({path!r}) failed: {r.stderr.strip()[:200]}")
        return r.stdout

    def list_dir(self, path: str = ".") -> list[str]:
        r = self.exec(f"ls -1A {shlex.quote(path)} | head -200", timeout=10)
        if not r.ok:
            return []
        return [line for line in r.stdout.splitlines() if line.strip()]

    def commit(self, tag: str, *, message: str = "repo2rlenv bootstrap", timeout: int = 600) -> str:
        """Commit the container to an image. Returns the image's content digest.

        Default 600s timeout because large full-stack-app images (Django + OCR +
        ML deps; multi-GB final layer) can take several minutes to write out.
        """
        if not self._alive:
            raise DockerError("sandbox has been cleaned up; cannot commit")
        r = _run(["docker", "commit", "-m", message, self.container_id, tag], timeout=timeout)
        if not r.ok:
            raise DockerError(f"docker commit failed: {r.stderr.strip()[:400]}")
        # Resolve the image's RepoDigests (only present after a push) OR the local Id
        inspect = _run(["docker", "image", "inspect", tag, "--format", "{{json .}}"], timeout=10)
        if inspect.ok:
            try:
                data = json.loads(inspect.stdout)
                if isinstance(data, list):
                    data = data[0] if data else {}
                digests = data.get("RepoDigests") or []
                if digests:
                    return digests[0]
                return data.get("Id", tag)
            except (json.JSONDecodeError, KeyError, IndexError):
                pass
        return tag

    def copy_in(self, source: Path, dest: str, *, timeout: int = 180) -> None:
        """Copy a host directory to `dest`, which must not exist yet."""
        r = _run(["docker", "cp", str(source), f"{self.container_id}:{dest}"], timeout=timeout)
        if not r.ok:
            raise DockerError(f"docker cp into container failed: {r.stderr.strip()[:400]}")

    def flatten(self, tag: str, *, config_from: str, timeout: int = 1800) -> None:
        """Save the container's filesystem as a one-layer image, with no parent layers.

        The runtime settings come from the image `config_from`. Settings that
        cannot be carried over raise instead of producing a different image.
        """
        config = _image_config(config_from)
        if config.get("Volumes"):
            # `docker export` leaves out volume contents.
            raise DockerError(f"cannot flatten {config_from}: it declares volumes")
        args = ["docker", "import", "--platform", self.platform]
        for change in _config_changes(config):
            args.extend(["--change", change])
        # A file, not a pipe: a failed export must not become a truncated image.
        with tempfile.TemporaryDirectory(prefix="r2e-flatten-") as directory:
            archive = str(Path(directory) / "rootfs.tar")
            for step in (
                ["docker", "export", "-o", archive, self.container_id],
                [*args, archive, tag],
            ):
                r = _run(step, timeout=timeout)
                if not r.ok:
                    raise DockerError(f"{step[0]} {step[1]} failed: {r.stderr.strip()[:400]}")
        flat = _image_config(tag)
        changed = [k for k in _RUNTIME_SETTINGS if (config.get(k) or None) != (flat.get(k) or None)]
        if changed:
            _run(["docker", "image", "rm", tag], timeout=60)
            raise DockerError(f"cannot flatten {config_from}: settings not preserved: {changed}")

    def push(self, tag: str, *, timeout: int = 900) -> bool:
        r = _run(["docker", "push", tag], timeout=timeout)
        if not r.ok:
            logger.warning("docker push failed for %s: %s", tag, r.stderr.strip()[:400])
            return False
        return True

    def cleanup(self, *, strict: bool = False) -> None:
        """Remove the container; strict callers require confirmed removal."""
        if not self._alive:
            return
        # `rm -f` stops + removes in one go
        result = _run(["docker", "rm", "-f", self.container_id], timeout=30)
        if strict and not result.ok:
            raise DockerError(
                f"could not remove {self.container_id}: {result.stderr.strip()[:400]}"
            )
        self._alive = False

    def __enter__(self) -> DockerSandbox:
        return self

    def __exit__(self, *exc) -> None:
        self.cleanup()
