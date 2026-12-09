# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROGRAMGEN_ORACLE_SOCKET = "/run/programgen-reference-oracle/oracle.sock"
PROGRAMGEN_ORACLE_EXECUTABLE = "/opt/programgen-oracle/executable"


def reference_oracle_config() -> dict[str, object]:
    """Return the Harbor-native ProgramGen reference-oracle contract."""

    return {
        "enabled": True,
        "kind": "programgen",
        "socket": PROGRAMGEN_ORACLE_SOCKET,
        "executable": PROGRAMGEN_ORACLE_EXECUTABLE,
        "timeout_sec": 60.0,
    }


def programgen_reference_client() -> str:
    """Return the executable-only client exposed to the task agent."""

    return f"""#!/usr/bin/env python3
import base64
import ctypes
import fcntl
import json
import os
import select
import socket
import struct
import sys
from pathlib import Path

SOCKET_PATH = os.environ.get("PROGRAMGEN_REFERENCE_ORACLE_SOCKET", {PROGRAMGEN_ORACLE_SOCKET!r})
_ENV_ALLOWLIST = {{"LANG", "LC_ALL"}}
_POLICY_DENIED = "programgen policy denied: debugging or wrapping /reference/executable is not allowed\\n"
_PR_SET_DUMPABLE = 4
_PR_SET_NO_NEW_PRIVS = 38


def _read_exact(sock, size):
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise RuntimeError("oracle connection closed early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _encode_arg(value):
    return base64.b64encode(os.fsencode(value)).decode("ascii")


def _prctl(option, arg2):
    try:
        libc = ctypes.CDLL(None)
        libc.prctl(option, arg2, 0, 0, 0)
    except Exception:
        pass


def _has_blocked_loader_environment():
    return any(
        key.startswith("LD_") or key.startswith("DYLD_")
        for key in os.environ
    )


def _tracer_pid():
    try:
        for line in Path("/proc/self/status").read_text(errors="replace").splitlines():
            if line.startswith("TracerPid:"):
                return int(line.split(":", 1)[1].strip())
    except Exception:
        return 0
    return 0


def _harden_process():
    _prctl(_PR_SET_NO_NEW_PRIVS, 1)
    _prctl(_PR_SET_DUMPABLE, 0)
    if _has_blocked_loader_environment() or _tracer_pid() > 0:
        sys.stderr.write(_POLICY_DENIED)
        return False
    return True


def _read_available_stdin():
    try:
        fd = sys.stdin.buffer.fileno()
    except (AttributeError, OSError, ValueError):
        return b""

    if os.isatty(fd):
        return b""
    data = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("reference stdin exceeds 8 MiB")
    return data


def main():
    if not _harden_process():
        return 126

    env = {{
        key: value
        for key, value in os.environ.items()
        if key in _ENV_ALLOWLIST
    }}
    request = {{
        "argv_b64": [_encode_arg(arg) for arg in sys.argv],
        "cwd": os.getcwd(),
        "env": env,
        "stdin_b64": base64.b64encode(_read_available_stdin()).decode("ascii"),
    }}
    payload = json.dumps(request, separators=(",", ":")).encode("utf-8")

    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(70)
        sock.connect(SOCKET_PATH)
        sock.sendall(struct.pack(">Q", len(payload)) + payload)
        size = struct.unpack(">Q", _read_exact(sock, 8))[0]
        if size > 48 * 1024 * 1024:
            raise ValueError("oracle response exceeds frame limit")
        response = json.loads(_read_exact(sock, size).decode("utf-8"))
    except Exception as exc:
        sys.stderr.write(f"programgen reference oracle unavailable: {{exc}}\\n")
        return 127
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    sys.stdout.buffer.write(base64.b64decode(response.get("stdout_b64", "")))
    sys.stderr.buffer.write(base64.b64decode(response.get("stderr_b64", "")))
    return int(response.get("return_code", 1))


if __name__ == "__main__":
    raise SystemExit(main())
"""


def programgen_reference_oracle() -> str:
    """Return the standalone, versioned native reference service."""
    return Path(__file__).with_name("oracle_runtime.py").read_text(encoding="utf-8")


# Read-only inspection/staging compatibility for pre-migration native tasks.

EXPECTED_SCHEMA = "programgen.programbench_native.v1"
TARGET_LANGUAGE = "python"


class ExportError(RuntimeError):
    """Raised when an input or generated task does not satisfy the contract."""


@dataclass(frozen=True)
class SourceTask:
    instance_id: str
    task_dir: Path
    ledger_record: dict[str, Any]
    task_config: dict[str, Any]
    manifest: dict[str, Any]
    reference_sha256: str
    declared_reference_sha256: str
    active_test_count: int
    branch_count: int


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ExportError(f"expected a JSON object: {path}")
    return value


def _read_toml(path: Path) -> dict[str, Any]:
    value = tomllib.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ExportError(f"expected a TOML table: {path}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _nonempty_files(path: Path) -> list[Path]:
    if not path.is_dir():
        return []
    return sorted(item for item in path.rglob("*") if item.is_file())


def _active_tests(tests_meta: dict[str, Any], path: Path) -> list[str]:
    branches = tests_meta.get("branches")
    if not isinstance(branches, dict):
        raise ExportError(f"tests.json has no branches object: {path}")
    active: list[str] = []
    for branch_name, branch in branches.items():
        if not isinstance(branch, dict):
            raise ExportError(f"invalid branch {branch_name!r}: {path}")
        if branch.get("ignored", False):
            continue
        tests = branch.get("tests")
        if not isinstance(tests, list) or not all(isinstance(x, str) for x in tests):
            raise ExportError(f"invalid tests for branch {branch_name!r}: {path}")
        active.extend(tests)
    return active


def inspect_source_task(task_dir: Path, ledger_record: dict[str, Any]) -> SourceTask | None:
    """Validate a completed source task; return None for non-Python tasks."""
    required = [
        task_dir / "task.toml",
        task_dir / "task_manifest.json",
        task_dir / "instruction.md",
        task_dir / "environment" / "Dockerfile",
        task_dir / "environment" / "reference" / "executable",
        task_dir / "environment" / "reference" / "hashes.txt",
        task_dir / "tests" / "tests.json",
        task_dir / "tests" / "Dockerfile",
        task_dir / "tests" / "test.sh",
        task_dir / "tests" / "grader.py",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise ExportError(f"incomplete source task {task_dir.name}: missing {missing}")

    task_config = _read_toml(task_dir / "task.toml")
    manifest = _read_json(task_dir / "task_manifest.json")
    metadata = task_config.get("metadata") or {}
    quality = manifest.get("quality") or {}

    instance_id = str(metadata.get("programgen_instance_id") or "")
    if instance_id != task_dir.name:
        raise ExportError(
            f"instance id mismatch for {task_dir}: {instance_id!r} != {task_dir.name!r}"
        )
    language = str(metadata.get("language") or "").lower()
    if language != TARGET_LANGUAGE:
        return None
    if metadata.get("programgen_schema_version") != EXPECTED_SCHEMA:
        raise ExportError(f"unexpected schema for {instance_id}")
    if metadata.get("recommended_for_training") is not True:
        raise ExportError(f"source task is not recommended for training: {instance_id}")
    if quality.get("recommended_for_training") is not True:
        raise ExportError(f"manifest quality rejected task: {instance_id}")
    if quality.get("training_eligible") is not True:
        raise ExportError(f"manifest is not training eligible: {instance_id}")
    layout_validation = quality.get("layout_validation")
    if not isinstance(layout_validation, dict):
        # Read-only compatibility with pre-fix source artifacts.
        layout_validation = quality.get("harbor_validation")
    if not isinstance(layout_validation, dict) or layout_validation.get("passed") is not True:
        raise ExportError(f"source task layout validation did not pass: {instance_id}")

    ledger_commit = str(ledger_record.get("commit") or "")
    metadata_commit = str(metadata.get("commit") or "")
    if ledger_commit != metadata_commit:
        raise ExportError(
            f"ledger/task commit mismatch for {instance_id}: "
            f"{ledger_commit!r} != {metadata_commit!r}"
        )

    reference = task_dir / "environment" / "reference"
    runtime_files = _nonempty_files(reference / "runtime")
    if not runtime_files:
        raise ExportError(f"Python reference runtime is missing or empty: {instance_id}")
    executable_sha = _sha256(reference / "executable")
    declared_hashes = {
        line.strip().split()[0]
        for line in (reference / "hashes.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    expected_hash = str(metadata.get("reference_sha256") or "")
    manifest_hash = str((manifest.get("reference") or {}).get("sha256") or "")
    if not expected_hash or manifest_hash != expected_hash:
        raise ExportError(f"inconsistent declared reference hash for {instance_id}")
    if expected_hash not in declared_hashes:
        raise ExportError(f"declared reference hash is absent from hashes.txt: {instance_id}")
    workspace_executable = task_dir / "workspace" / "reference" / "executable"
    if not workspace_executable.is_file() or _sha256(workspace_executable) != executable_sha:
        raise ExportError(f"source reference copies differ for {instance_id}")

    tests_meta = _read_json(task_dir / "tests" / "tests.json")
    active_tests = _active_tests(tests_meta, task_dir / "tests" / "tests.json")
    branch_archives = sorted((task_dir / "tests" / "branches").glob("*.tar.gz"))
    if not active_tests or not branch_archives:
        raise ExportError(f"source tests are empty: {instance_id}")
    if metadata.get("test_count") != len(active_tests):
        raise ExportError(f"source active test count mismatch: {instance_id}")
    if metadata.get("branch_count") != len(branch_archives):
        raise ExportError(f"source branch count mismatch: {instance_id}")

    return SourceTask(
        instance_id=instance_id,
        task_dir=task_dir,
        ledger_record=ledger_record,
        task_config=task_config,
        manifest=manifest,
        reference_sha256=executable_sha,
        declared_reference_sha256=expected_hash,
        active_test_count=len(active_tests),
        branch_count=len(branch_archives),
    )


def _normalized_manifest(task: SourceTask) -> dict[str, Any]:
    manifest = json.loads(json.dumps(task.manifest))
    metadata = task.task_config["metadata"]
    source = dict(manifest.get("source") or {})
    source.update(
        {
            "url": metadata.get("repository"),
            "owner": metadata.get("repository_owner"),
            "name": metadata.get("repository_name"),
            "commit": metadata.get("commit"),
            "requested_ref": metadata.get("requested_ref"),
        }
    )
    profile = dict(manifest.get("profile") or {})
    profile.update(
        {
            "language": metadata.get("language"),
            "programbench_language": metadata.get("programbench_language"),
            "build_system": metadata.get("build_system"),
            "difficulty": metadata.get("difficulty"),
        }
    )
    reference = dict(manifest.get("reference") or {})
    reference.update(
        {
            "binary_name": metadata.get("reference_binary_name"),
            # Two production tasks have a stale declared hash after their build
            # path was refreshed. Identify the bytes actually copied to oracle.
            "sha256": task.reference_sha256,
            "source": metadata.get("reference_source"),
        }
    )
    manifest.update(
        {
            "schema_version": metadata.get("programgen_schema_version"),
            "source": source,
            "profile": profile,
            "reference": reference,
        }
    )
    return manifest


def _symlink_tree_contents(
    source: Path, destination: Path, *, exclude: set[str] | None = None
) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    if not source.is_dir():
        return
    excluded = exclude or set()
    for item in source.iterdir():
        if item.name in excluded:
            continue
        os.symlink(item.resolve(), destination / item.name, target_is_directory=item.is_dir())


def stage_native_task(stage_root: Path, task: SourceTask) -> None:
    native_task = stage_root / "tasks" / task.instance_id
    cleanroom = native_task / "cleanroom" / "workspace"
    blobs = stage_root / "blobs" / task.instance_id / "tests"
    cleanroom.mkdir(parents=True, exist_ok=True)
    blobs.mkdir(parents=True, exist_ok=True)

    (native_task / "task_manifest.json").write_text(
        json.dumps(_normalized_manifest(task), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.symlink(
        (task.task_dir / "tests" / "tests.json").resolve(),
        native_task / "tests.json",
    )
    _symlink_tree_contents(
        task.task_dir / "environment" / "reference",
        cleanroom,
        exclude={"hashes.txt"},
    )
    (cleanroom / "hashes.txt").write_text(task.reference_sha256 + "\n", encoding="utf-8")
    for doc in (task.task_dir / "environment" / "docs").iterdir():
        if doc.name in {"executable", "hashes.txt", "runtime", "assets"}:
            raise ExportError(f"reserved cleanroom doc name in {task.instance_id}: {doc.name}")
        os.symlink(doc.resolve(), cleanroom / doc.name, target_is_directory=doc.is_dir())
    assets = task.task_dir / "environment" / "assets"
    if assets.is_dir():
        os.symlink(assets.resolve(), cleanroom / "assets", target_is_directory=True)
    for archive in sorted((task.task_dir / "tests" / "branches").glob("*.tar.gz")):
        os.symlink(archive.resolve(), blobs / archive.name)
