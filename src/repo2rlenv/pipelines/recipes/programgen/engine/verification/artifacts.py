# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Task payload views, hashes and structure validation."""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import validate_harbor_task
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import validate_runtime
from repo2rlenv.pipelines.recipes.programgen.engine.config import normalize_mode
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import sha256_file

EVIDENCE_DIRECTORY = ".programgen-verification"


def read_object(path: Path) -> dict:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def json_digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def file_hashes(root: Path, *, exclude: tuple[str, ...] = ()) -> dict[str, str]:
    """Hash bytes, permission bits and link text without following payload links."""
    result = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        dirs[:] = sorted(
            name for name in dirs if (parent / name).relative_to(root).as_posix() not in exclude
        )
        for name in sorted([*files, *(name for name in dirs if (parent / name).is_symlink())]):
            path = parent / name
            if path.relative_to(root).as_posix() in exclude:
                continue
            key = path.relative_to(root).as_posix()
            result[key] = (
                "symlink:" + os.readlink(path)
                if path.is_symlink()
                else f"{path.stat().st_mode & 0o777:o}:" + sha256_file(path)
            )
    return result


@dataclass(frozen=True)
class TaskArtifacts:
    task: Path
    mode: str
    native: bool = False

    @classmethod
    def open(cls, task: Path) -> TaskArtifacts:
        task = Path(task).resolve()
        if (task / "task.toml").is_file():
            metadata = tomllib.loads((task / "task.toml").read_text()).get("metadata", {})
            quality = (
                read_object(task / "quality_report.json")
                if (task / "quality_report.json").is_file()
                else {}
            )
            mode = normalize_mode(
                metadata.get("programgen_mode") or quality.get("mode") or "reverse"
            )
            return cls(task, mode)
        if (task / "task.yaml").is_file():
            return cls(task, "reverse", True)
        raise ValueError(f"no task.toml or task.yaml in {task}")

    @property
    def catalog(self) -> Path:
        return self.task / ("tests.json" if self.native else "tests/tests.json")

    @property
    def branches(self) -> Path:
        return (
            self.task.parent.parent / "blobs" / self.task.name / "tests"
            if self.native
            else self.task / "tests/branches"
        )

    @property
    def validation(self) -> Path:
        return self.task.parent.parent / "validate" / self.task.name if self.native else self.task

    @property
    def evidence(self) -> Path:
        return self.task / EVIDENCE_DIRECTORY

    def quality(self) -> dict:
        path = self.validation / "quality_report.json"
        return (
            read_object(path)
            if path.is_file()
            else read_object(self.task / "task_manifest.json")["quality"]
        )

    def manifest(self) -> dict:
        path = self.task / "task_manifest.json"
        return read_object(path) if path.is_file() else {}

    def source(self) -> dict:
        if self.mode == "reverse":
            return self.manifest().get("source", {})
        metadata = tomllib.loads((self.task / "task.toml").read_text()).get("metadata", {})
        return {
            "repo": metadata.get("repository"),
            "commit": metadata.get("commit"),
            "language": metadata.get("language"),
        }

    def payload(self) -> dict[str, str]:
        result = {
            "task/" + name: value
            for name, value in file_hashes(self.task, exclude=(EVIDENCE_DIRECTORY,)).items()
        }
        if self.native:
            result.update(
                {"branches/" + name: value for name, value in file_hashes(self.branches).items()}
            )
            result.update(
                {
                    "validation/" + name: value
                    for name, value in file_hashes(self.validation).items()
                }
            )
        return result

    def generation_contract(self) -> dict[str, str]:
        """Bind executable/scoring inputs; publication-path metadata is rebased later."""
        return {
            name: digest
            for name, digest in self.payload().items()
            if name.startswith(
                (
                    "task/tests/",
                    "task/solution/",
                    "task/environment/",
                    "task/workspace/",
                    "task/cleanroom/",
                    "branches/",
                )
            )
            or name
            in {
                "task/tests.json",
                "task/instruction.md",
                "task/task.yaml",
                "task/task.toml",
                "task/Dockerfile.task",
                "task/Dockerfile.task_cleanroom",
            }
        }


def validate_task(task_dir: Path, *, mode: str | None = None) -> dict:
    missing, invalid = [], []
    try:
        task = tomllib.loads((task_dir / "task.toml").read_text())
        quality_path = task_dir / "quality_report.json"
        if quality_path.is_file():
            quality = json.loads(quality_path.read_text())
        else:
            # Legacy ProgramBench embeds its evaluated quality in the task
            # manifest; nl2repo additionally publishes a standalone report.
            quality = json.loads((task_dir / "task_manifest.json").read_text())["quality"]
        if not isinstance(quality, dict):
            raise ValueError("task quality must be an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"passed": False, "missing": [], "invalid": [str(exc)]}
    mode = normalize_mode(
        mode or quality.get("mode") or task.get("metadata", {}).get("programgen_mode") or "reverse"
    )
    if mode == "reverse":
        layout = validate_harbor_task(task_dir)
        missing.extend(layout["missing"])
        invalid.extend(layout["invalid"])
        try:
            validate_test_archives(task_dir / "tests/tests.json", task_dir / "tests/branches")
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, EOFError) as exc:
            invalid.append(str(exc))
    else:
        invalid.extend(validate_runtime(task_dir, task, mode))
        for name in (
            "instruction.md",
            "environment/Dockerfile",
            "tests/test.sh",
            "tests/grader.py",
            "tests/tests.json",
            "tests/test_patch.diff",
            "solution/solve.sh",
            "solution/golden.patch",
        ):
            if not (task_dir / name).is_file():
                missing.append(name)
    if quality.get("recommended_for_training") is not True:
        invalid.append(quality.get("rejection_reason") or "quality-policy-rejected")
    return {
        "passed": not missing and not invalid,
        "mode": mode,
        "missing": missing,
        "invalid": invalid,
        "quality": quality,
        "verification_level": "layout-and-recorded-quality",
        "consumer": "unverified",
        "certified": False,
    }


def validate_test_archives(catalog: Path, archives: Path) -> None:
    """Every active catalog branch must have an intact executable test payload."""
    data = json.loads(catalog.read_text())
    branches = data.get("branches")
    if not isinstance(branches, dict) or not branches:
        raise ValueError(f"empty branch catalog: {catalog}")
    for name, branch in branches.items():
        if branch.get("ignored"):
            continue
        if Path(name).name != name or name in {".", ".."}:
            raise ValueError(f"invalid branch name: {name!r}")
        path = archives / f"{name}.tar.gz"
        with tarfile.open(path, "r:gz") as archive:
            members = {member.name.removeprefix("./"): member for member in archive.getmembers()}
            if "eval/run.sh" not in members:
                raise ValueError(f"missing eval/run.sh in {path}")
            # Read all members to detect truncated gzip bodies before publication.
            for member in members.values():
                if member.isfile():
                    with archive.extractfile(member) as stream:
                        while stream.read(1024 * 1024):
                            pass


def validate_native_task(task: Path) -> None:
    native = task.parent.parent
    required = (
        "task.yaml",
        "tests.json",
        "task_manifest.json",
        "Dockerfile.task",
        "Dockerfile.task_cleanroom",
        "build_images.sh",
        "inference.md",
        "cleanroom/workspace/executable",
        "cleanroom/workspace/hashes.txt",
    )
    missing = [str(task / name) for name in required if not (task / name).is_file()]
    for name in (
        "validation_summary.json",
        "quality_report.json",
        "dummy_validation.json",
        "assertion_lint.json",
    ):
        path = native / "validate" / task.name / name
        if not path.is_file():
            missing.append(str(path))
    if missing:
        raise ValueError(f"incomplete native publication: {missing}")
    validate_test_archives(task / "tests.json", native / "blobs" / task.name / "tests")
