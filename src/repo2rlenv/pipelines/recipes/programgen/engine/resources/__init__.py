# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Versioned runtime data distributed with the wheel, independent of checkout."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path, PurePosixPath


def resource_path(name: str) -> Path:
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid package resource: {name}")
    path = Path(str(files(__package__).joinpath(*relative.parts)))
    if not path.is_file():
        raise FileNotFoundError(f"package resource not found: {name}")
    return path


def configured_resource_path(value: str | Path) -> Path:
    text = str(value)
    if text.startswith("resource:"):
        return resource_path(text.removeprefix("resource:"))
    path = Path(text).expanduser()
    # Compatibility for the original public presets, without rebasing state/output paths.
    legacy = PurePosixPath(text)
    if not path.exists():
        for prefix, target in (("configs/prompts/", "prompts/"),):
            if text.startswith(prefix):
                return resource_path(target + legacy.name)
    return path
