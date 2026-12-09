# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated execution state."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import stat
import tarfile
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime, timezone  # noqa: F401
from pathlib import Path
from typing import Any


def safe_extract_archive(archive: Path, dest: Path) -> None:
    with tarfile.open(archive, "r:gz") as tf:
        safe_extract_tar(tf, dest)


def safe_extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    members = tf.getmembers()
    for member in members:
        member_path = (dest / member.name).resolve()
        try:
            member_path.relative_to(dest_resolved)
        except ValueError as exc:
            raise RuntimeError(f"unsafe tar member: {member.name}") from exc
        if member.islnk():
            raise RuntimeError(f"unsupported hardlink tar member: {member.name}")
        if member.issym():
            link_target = Path(member.linkname)
            if link_target.is_absolute():
                raise RuntimeError(f"unsafe symlink tar member: {member.name}")
            try:
                (member_path.parent / link_target).resolve().relative_to(dest_resolved)
            except ValueError as exc:
                raise RuntimeError(f"unsafe symlink tar member: {member.name}") from exc
        if member.isdev():
            raise RuntimeError(f"unsupported device tar member: {member.name}")
    for member in members:
        member_path = dest / member.name
        if member.isdir():
            member_path.mkdir(parents=True, exist_ok=True)
            member_path.chmod(member.mode & 0o777)
            continue
        member_path.parent.mkdir(parents=True, exist_ok=True)
        if member_path.exists() or member_path.is_symlink():
            if member_path.is_dir() and not member_path.is_symlink():
                shutil.rmtree(member_path)
            else:
                member_path.unlink()
        if member.issym():
            member_path.symlink_to(member.linkname)
            continue
        if not member.isfile():
            continue
        source = tf.extractfile(member)
        if source is None:
            continue
        with source, member_path.open("wb") as out:
            shutil.copyfileobj(source, out)
        member_path.chmod(member.mode & 0o777)


def create_deterministic_archive(source_dir: Path, archive: Path) -> str:
    """Create a reproducible ``tar.gz`` containing ``source_dir`` as its root."""

    source_dir = source_dir.resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"archive source directory not found: {source_dir}")
    if source_dir.name in {"", ".", ".."}:
        raise ValueError(f"archive source has an invalid directory name: {source_dir}")

    archive.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive.with_name(f".{archive.name}.tmp")
    entries = [source_dir, *sorted(source_dir.rglob("*"), key=_archive_sort_key)]
    symlink_targets: dict[Path, str] = {}
    for path in entries:
        if path.is_symlink():
            link_target = path.readlink()
            target = (
                link_target if link_target.is_absolute() else path.parent / link_target
            ).resolve(strict=False)
            try:
                target.relative_to(source_dir)
            except ValueError as exc:
                if not link_target.is_absolute() or target.exists():
                    raise ValueError(f"archive symlink escapes source: {path}") from exc
                placeholder = hashlib.sha256(str(link_target).encode("utf-8")).hexdigest()
                target = source_dir / ".programgen-unresolved-symlinks" / placeholder
            symlink_targets[path] = (
                os.path.relpath(target, start=path.parent)
                if link_target.is_absolute()
                else link_target.as_posix()
            )
        elif not path.is_dir() and not path.is_file():
            raise ValueError(f"archive source contains unsupported entry: {path}")
    with temporary.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
                for path in entries:
                    relative = path.relative_to(source_dir)
                    name = (
                        source_dir.name
                        if relative == Path(".")
                        else f"{source_dir.name}/{relative.as_posix()}"
                    )
                    info = tf.gettarinfo(str(path), arcname=name)
                    info.mode &= 0o777
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.mtime = 0
                    if info.issym():
                        info.linkname = symlink_targets[path]
                    if info.isfile():
                        with path.open("rb") as handle:
                            tf.addfile(info, handle)
                    else:
                        tf.addfile(info)
    temporary.replace(archive)
    return sha256_file(archive)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_sort_key(path: Path) -> str:
    return path.as_posix()


def nofollow_opener(path: str, flags: int) -> int:
    """Never grant group access through a state-file symlink."""
    return os.open(path, flags | os.O_NOFOLLOW, 0o666)


def add_group_read(fd: int) -> None:
    """Set permissions on the opened inode before it is atomically published."""
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    os.fchmod(fd, mode | stat.S_IRGRP)


def shared_directory(path: Path) -> None:
    """Create shared parents as needed; repair only the requested existing dir."""
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        _share_directory(directory)
    _share_directory(path)


def _share_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        os.fchmod(fd, mode | stat.S_IRGRP | stat.S_IXGRP)
    finally:
        os.close(fd)


def publish_task_permissions(task_dir: Path) -> None:
    """Expose the task index and metadata without opening private task payloads."""
    output_root = task_dir.parent
    if output_root.name in {"programgen", "reverse", "forward"}:  # noqa: SIM102
        if output_root.parent.name == "harbor_tasks":
            shared_directory(output_root.parent)
    shared_directory(output_root)
    shared_directory(task_dir)
    for name in ("task.toml", "instruction.md", "quality_report.json"):
        path = task_dir / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if name == "quality_report.json":
                continue
            raise
        try:
            add_group_read(fd)
        finally:
            os.close(fd)


class JsonlWriter:
    def __init__(self, path: Path):
        self.path = path
        shared_directory(self.path.parent)
        self._lock = threading.Lock()

    def write(self, item: dict[str, Any]) -> None:
        with self._lock:
            shared_directory(self.path.parent)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o666)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                add_group_read(f.fileno())
                f.write(json.dumps(jsonable(item), sort_keys=True) + "\n")


def count_jsonl(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.open(encoding="utf-8") if line.strip())


def read_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Install complete JSON atomically; concurrent writers never share a scratch name."""
    shared_directory(path.parent)
    if path.with_name(f".{path.name}.tmp").is_symlink():
        raise OSError("legacy state scratch path is a symlink")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    scratch = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            add_group_read(stream.fileno())
            stream.write(json.dumps(jsonable(payload), indent=2, sort_keys=True))
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return jsonable(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        normalized = [jsonable(v) for v in value]
        try:
            return sorted(normalized)
        except TypeError:
            return sorted(
                normalized,
                key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
            )
    return value


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class StageState:
    def __init__(self, root: Path):
        self.root = root
        self.logs_dir = root / "logs"
        self.path = root / "stage_state.json"
        self.root.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._data: dict[str, Any] = self._load()

    def completed(self, stage: str) -> bool:
        return self._data.get("stages", {}).get(stage, {}).get("status") == "completed"

    def start(self, stage: str) -> None:
        self._stage(stage, {"status": "running", "started_at": _now()})

    def finish(self, stage: str, payload: dict[str, Any] | None = None) -> None:
        item = {"status": "completed", "finished_at": _now()}
        if payload:
            item["payload"] = payload
        self._stage(stage, item)

    def fail(self, stage: str, error: str) -> None:
        self._stage(stage, {"status": "failed", "finished_at": _now(), "error": error})

    def write_json(self, relative: str, data: Any) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(jsonable(data), indent=2, sort_keys=True))
        return path

    def log(self, relative: str, text: str) -> Path:
        path = self.logs_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def _stage(self, stage: str, patch: dict[str, Any]) -> None:
        stages = self._data.setdefault("stages", {})
        current = stages.setdefault(stage, {})
        current.update(patch)
        self._save()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"created_at": _now(), "stages": {}}
        return json.loads(self.path.read_text())

    def _save(self) -> None:
        atomic_write_json(self.path, self._data)


_jsonable = jsonable


_now = now_iso
