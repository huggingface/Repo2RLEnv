# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution import isolated_process_env
from repo2rlenv.pipelines.recipes.programgen.tool_isolation import cleanup, launcher_environment

SMOKE_COMMANDS = (
    ("no_args", []),
    ("help_long", ["--help"]),
    ("help_short", ["-h"]),
    ("version_long", ["--version"]),
)
FATAL_SMOKE_OUTPUT_MARKERS = (
    "bwrap:",
    "Traceback (most recent call last):",
    "ModuleNotFoundError:",
    "ImportError:",
    "No module named",
    "error while loading shared libraries:",
    "cannot open shared object file",
    "symbol lookup error:",
    "wrong ELF class",
)


def reference_artifact_rejection_reason(executable: Path) -> str | None:
    """Reject CMake's small compiler-check ELFs, including cached references."""
    try:
        if executable.stat().st_size > 4 * 1024 * 1024:
            return None
        payload = executable.read_bytes()
    except OSError:
        return None  # The ordinary startup probe reports missing/unreadable files.
    if not payload.startswith(b"\x7fELF"):
        return None
    compiler_id = b"INFO:compiler[" in payload and any(
        name in payload
        for name in (
            b"CMakeCCompilerId.c\x00",
            b"CMakeCXXCompilerId.cpp\x00",
        )
    )
    compiler_abi = b"INFO:sizeof_dptr[" in payload and any(
        name in payload
        for name in (
            b"CMakeCCompilerABI.c\x00",
            b"CMakeCXXCompilerABI.cpp\x00",
        )
    )
    if compiler_id or compiler_abi:
        return "cmake-compiler-probe-artifact: compiler checks are not repository CLI targets"
    return None


def smoke_probe(executable: Path, *, timeout: int) -> dict[str, Any]:
    artifact_reason = reference_artifact_rejection_reason(executable)
    if artifact_reason is not None:
        return {
            "accepted": False,
            "reason": artifact_reason,
            "stable_commands": [],
            "observations": [],
        }
    observations: list[dict[str, Any]] = []
    stable: list[str] = []
    probe_root = executable.parent / "smoke-probes"
    for name, args in SMOKE_COMMANDS:
        first = _run_probe(executable, args, cwd=probe_root / name / "first", timeout=timeout)
        second = _run_probe(executable, args, cwd=probe_root / name / "second", timeout=timeout)
        observation = {"name": name, "args": args, "first": first, "second": second}
        observations.append(observation)
        if _stable_observable(first, second):
            stable.append(name)
    return {
        "accepted": bool(stable),
        "reason": None if stable else "no-stable-observable-smoke-command",
        "stable_commands": stable,
        "observations": observations,
    }


def probe_output_fields(
    stdout: bytes | str | None,
    stderr: bytes | str | None,
    *,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Keep byte identity separate from the human-readable probe preview."""
    fields: dict[str, Any] = {}
    for name, value in (("stdout", stdout), ("stderr", stderr)):
        payload = value.encode("utf-8") if isinstance(value, str) else value or b""
        text = payload.decode("utf-8", errors="backslashreplace")
        fields[name] = _truncate(text, max_chars) if max_chars is not None else text
        fields[f"{name}_bytes"] = len(payload)
        fields[f"{name}_sha256"] = hashlib.sha256(payload).hexdigest()
    return fields


def _run_probe(executable: Path, args: list[str], *, cwd: Path, timeout: int) -> dict[str, Any]:
    proc: subprocess.Popen[bytes] | None = None
    argv: list[str] = []
    try:
        cwd.mkdir(parents=True, exist_ok=True)
        from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import contained_argv

        env = isolated_process_env(cwd)
        argv, _contained = contained_argv(
            [str(executable), *args],
            cwd=cwd,
            read_roots=(executable.resolve().parent,),
            environment=env,
        )
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=launcher_environment(argv, env),
            text=False,
            encoding=None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout)
        return {
            "returncode": proc.returncode,
            **probe_output_fields(stdout, stderr, max_chars=8_000),
            "timeout": False,
        }
    except subprocess.TimeoutExpired:
        if proc is not None:
            _kill_probe_group(proc.pid)
            stdout, stderr = proc.communicate()
        else:
            stdout, stderr = b"", b""
        return {
            "returncode": None,
            **probe_output_fields(stdout, stderr, max_chars=8_000),
            "timeout": True,
        }
    except OSError as exc:
        return {"returncode": None, "stdout": "", "stderr": str(exc), "timeout": False}
    finally:
        if proc is not None:
            _kill_probe_group(proc.pid)
        cleanup(argv)


def _kill_probe_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _stable_observable(first: dict[str, Any], second: dict[str, Any]) -> bool:
    if first.get("timeout") or second.get("timeout"):
        return False
    if first.get("returncode") is None or second.get("returncode") is None:
        return False
    if first["returncode"] < 0 or second["returncode"] < 0:
        return False
    if first.get("returncode") != second.get("returncode"):
        return False
    for stream in ("stdout", "stderr"):
        for suffix in ("bytes", "sha256"):
            key = f"{stream}_{suffix}"
            if first.get(key) != second.get(key):
                return False
    if first.get("stdout") != second.get("stdout") or first.get("stderr") != second.get("stderr"):
        return False
    output = str(first.get("stdout") or "") + str(first.get("stderr") or "")
    if any(marker.lower() in output.lower() for marker in FATAL_SMOKE_OUTPUT_MARKERS):
        return False
    if re.search(r"version [`'\"](?:GLIBC|GLIBCXX|CXXABI)_[^`'\"]+[`'\"] not found", output):
        return False
    return bool(output.strip()) or first.get("returncode") not in {0, None}


def _truncate(value: str, limit: int = 8_000) -> str:
    return value if len(value) <= limit else value[:limit] + "\n...[truncated]"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe a ProgramGen reference executable")
    parser.add_argument("executable", type=Path)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = smoke_probe(args.executable, timeout=args.timeout)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
