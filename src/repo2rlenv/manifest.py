"""Compare the file checksums in a dataset's ``manifest.json`` with its files.

An enriched manifest records oracle results next to a SHA-256 for each task file
they apply to (``tasks[].checksums``). Only the listed files are compared, so a match
doesn't cover a task's other files. Nor does it show that a task is sound or its
grader fair.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from repo2rlenv.emitter.bundle import relative_asset_path

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ManifestCheck:
    """Result of `check_manifest`, in a stable order."""

    matched: int = 0  # files whose bytes match their recorded checksum
    unchecked: tuple[str, ...] = ()  # tasks with no recorded checksums
    problems: tuple[str, ...] = ()

    @property
    def status(self) -> Literal["verified", "partial", "unavailable", "mismatch"]:
        if self.problems:
            return "mismatch"
        if not self.matched:
            return "unavailable"
        return "partial" if self.unchecked else "verified"

    def summary(self, limit: int = 5) -> str:
        shown = "; ".join(self.problems[:limit])
        more = len(self.problems) - limit
        return shown + (f"; and {more} more" if more > 0 else "")


def check_manifest(
    manifest: Any, tasks: Mapping[str, Path], *, complete: bool = True
) -> ManifestCheck:
    """Check `tasks` (task ID to directory) against a parsed manifest.

    Pass ``complete=False`` when `tasks` is a selection, so that manifest rows for
    the other tasks are not reported as missing.
    """
    rows = manifest.get("tasks") if isinstance(manifest, dict) else None
    if not isinstance(rows, list) or not any(
        isinstance(row, dict) and row.get("checksums") for row in rows
    ):
        # An older manifest, or another tool's. Its rows may not use our task IDs.
        return ManifestCheck(unchecked=tuple(sorted(tasks)))

    problems: list[str] = []
    recorded: dict[str, Any] = {}
    for index, row in enumerate(rows):
        task_id = row.get("task_id") if isinstance(row, dict) else None
        if not isinstance(task_id, str):
            problems.append(f"row {index} has no task_id")
        elif task_id in recorded:
            problems.append(f"{task_id!r} is listed more than once")
        else:
            recorded[task_id] = row.get("checksums")
    if complete:
        problems += [
            f"{name!r} has no task directory" for name in sorted(set(recorded) - set(tasks))
        ]
    problems += [f"{name!r} is not in the manifest" for name in sorted(set(tasks) - set(recorded))]

    matched = 0
    unchecked: list[str] = []
    for name in sorted(set(tasks) & set(recorded)):
        checksums = recorded[name]
        if not checksums:
            unchecked.append(name)
        elif not isinstance(checksums, dict):
            problems.append(f"{name!r} has malformed checksums")
        else:
            for relative, expected in sorted(checksums.items()):
                if problem := _check_file(tasks[name], relative, expected):
                    problems.append(f"{name}/{relative}: {problem}")
                else:
                    matched += 1
    return ManifestCheck(matched, tuple(unchecked), tuple(problems))


def _check_file(task_dir: Path, relative: str, expected: Any) -> str | None:
    if not isinstance(expected, str) or not _DIGEST.fullmatch(expected):
        return "malformed checksum"
    try:
        # Reuse canonical path validation; the prefix grants no file access.
        relative_asset_path("environment/" + relative)
        path = (task_dir / relative).resolve()
        # Also covers symlinks and, on Windows, drive-qualified names.
        if not path.is_relative_to(task_dir.resolve()):
            return "unsafe path"
        if not path.is_file():
            return "missing file"
        with path.open("rb") as stream:
            actual = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    except (ValueError, RuntimeError):  # RuntimeError: symlink loop before Python 3.13
        return "unsafe path"
    except OSError:
        return "unreadable file"
    return None if actual == expected else "checksum differs"
