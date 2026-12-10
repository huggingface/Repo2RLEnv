"""Standalone trusted supervisor shipped in /tests; invoked with Python -I -S.

Only regular source files cross from the learner. The image interpreter, grader
and launcher stay private. Package setup and tests run through the repository's
existing UID/process-isolation launcher. In-process test forgery remains a
separate quality concern; do not promote a task from this control alone.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = 50_000
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
CONFIG_FILES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")


def restore_submission(archive: Path, destination: Path) -> None:
    """Bounded extraction into an empty trusted directory; no links or metadata."""
    destination.mkdir(parents=True, exist_ok=False)
    total = 0
    seen = set()
    with tarfile.open(archive, "r:gz") as stream:
        for count, item in enumerate(stream, 1):
            path = PurePosixPath(item.name)
            if count > MAX_FILES or item.size < 0:
                raise ValueError("submission entry limit exceeded")
            if not path.parts and item.isdir():
                continue  # tar's root directory entry
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or len(path.parts) > 64
                or len(str(path)) > 4096
                or not (item.isfile() or item.isdir())
                or str(path) in seen
            ):
                raise ValueError("unsafe submission entry")
            seen.add(str(path))
            total += item.size
            if total > MAX_BYTES:
                raise ValueError("submission byte limit exceeded")
            if any(part in {".git", ".venv", "__pycache__"} for part in path.parts):
                continue
            # The trusted patch restores the original repository's conftests.
            if path.name == "conftest.py":
                continue
            target = destination.joinpath(*path.parts)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with stream.extractfile(item) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if item.mode & 0o111 else 0o644)


def prepare(archive: Path, workspace: Path, tests: Path, staging: Path) -> None:
    restore_submission(archive, staging)
    # Preserve the image's test configuration, not learner-supplied plugins or
    # pytest options. Runtime build metadata still refers to the same package.
    for name in CONFIG_FILES:
        target = staging / name
        if target.is_dir():
            raise ValueError("configuration path is a directory")
        target.unlink(missing_ok=True)
        source = workspace / name
        if source.is_file() and not source.is_symlink():
            shutil.copyfile(source, target)
    shutil.rmtree(workspace)
    staging.rename(workspace)
    env = {
        "PATH": SAFE_PATH,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "HOME": "/nonexistent",
    }
    patch = tests / "test_patch.diff"
    inventory = subprocess.run(
        ["git", "apply", "--numstat", "-z", str(patch)],
        cwd=workspace,
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout
    # ProgramGen collected patches recreate hidden tests from empty files.
    # Remove submitted copies before applying those authoritative bytes.
    for record in inventory.split(b"\0"):
        if not record:
            continue
        path = PurePosixPath(os.fsdecode(record.split(b"\t", 2)[2]))
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("invalid hidden test path")
        target = workspace.joinpath(*path.parts)
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
    subprocess.run(
        ["git", "apply", str(patch)],
        cwd=workspace,
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )
    assets = tests / "test_assets"
    if assets.is_dir():
        shutil.copytree(assets, workspace, dirs_exist_ok=True)


def load_helper(name: str, tests: Path):
    spec = importlib.util.spec_from_file_location(name, tests / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    if os.geteuid() != 0:
        raise RuntimeError("private forward verifier must start as root")
    tests, workspace = Path("/tests"), Path("/workspace/repo")
    logs = Path("/logs/verifier")
    logs.mkdir(parents=True, exist_ok=True)
    logs.chmod(0o700)
    for name in ("reward.txt", "reward.json"):
        (logs / name).unlink(missing_ok=True)
    config = json.loads((tests / "private_config.json").read_text())
    catalog = json.loads((tests / "tests.json").read_text())
    expected = int(catalog["expected_test_count"])
    if expected <= 0:
        raise ValueError("missing measured denominator")
    grader, launcher = load_helper("grader", tests), load_helper("launcher", tests)
    output, rc, phase, reason = "", 1, "submission", "invalid-submission"
    try:
        prepare(
            Path("/logs/artifacts/submission.tar.gz"),
            workspace,
            tests,
            Path("/opt/r2e/programgen-submitted"),
        )
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        output = f"Submission preparation failed: {type(exc).__name__}: {exc}\n"
        (logs / "test-output.log").write_text(output)
    else:
        # Protect all trusted scripts before the test process starts. Harbor
        # uploads these into a writable container directory; certification does
        # the same rather than mounting the host's tests directory read-only.
        for path in [tests, *tests.rglob("*")]:
            os.chown(path, 0, 0)
            path.chmod(0o700 if path.is_dir() else 0o600)
        command = config["setup"] + "\nexec " + shlex.join(config["command"])
        try:
            rc, timed_out, seconds = launcher.run(
                command,
                log=str(logs / "test-output.log"),
                cwd=str(workspace),
                path=SAFE_PATH,
                writable=["/workspace"],
                timeout=3300,
            )
            phase, reason = "tests", "verifier-timeout" if timed_out else ""
            (logs / "isolation.json").write_text(
                json.dumps(
                    {
                        "runtime": "fresh-private",
                        "test_uid": launcher.UID,
                        "seconds": seconds,
                        "timed_out": timed_out,
                    }
                )
            )
        except launcher.CleanupFailed:
            rc, phase, reason = 1, "tests", "test-cleanup-failed"
        # Unsafe images and launcher infrastructure errors remain ungraded.
        output = (logs / "test-output.log").read_text(errors="replace")
    metrics = grader.score_test_run(
        output,
        return_code=rc,
        expected_count=expected,
        phase=phase,
        reason=reason,
    )
    if reason in {"invalid-submission", "test-cleanup-failed"}:
        metrics["reward"] = 0.0
        metrics["complete"] = False
    (logs / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    (logs / "reward.txt").write_text(str(metrics["reward"]) + "\n")
    for path in logs.iterdir():
        if path.is_file():
            path.chmod(0o644)
    logs.chmod(0o755)


if __name__ == "__main__":
    main()
