"""Resolve workspace selections against the base tree once, before validation."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable
from functools import cache
from pathlib import PurePosixPath

_COMMAND = re.compile(
    r"(?:cd +(?P<cwd>[\w./-]+) +&& +)?cargo +(?:test|nextest +run)(?P<args>(?: +[\w.,/=:+-]+)*)"
)


def _matches(path: PurePosixPath, patterns: list[str]) -> bool:
    # Anchor patterns at the workspace. A relative Path.match would match a suffix.
    return any((PurePosixPath("/") / path).match("/" + pattern) for pattern in patterns)


def freeze_cargo_commands(
    commands: list[str], files: list[str], read_base: Callable[[str], str | None]
) -> list[str]:
    """Narrow plain Cargo commands only if every changed test has an unambiguous owner."""
    if not files or not all(path.endswith(".rs") for path in files):
        return commands

    @cache
    def manifest(directory: PurePosixPath) -> dict | None:
        text = read_base(str(directory / "Cargo.toml"))
        return tomllib.loads(text) if text is not None else None

    def target(command: str) -> str:
        driver, separator, tail = command.partition(" -- ")
        match = _COMMAND.fullmatch(driver)
        if not match:
            return command
        args = match["args"].split()
        if any(arg.startswith(("-p", "--package", "--exclude", "--manifest-path")) for arg in args):
            return command
        root = PurePosixPath(match["cwd"] or ".")
        if root.is_absolute() or ".." in root.parts:
            return command
        config = manifest(root)
        if not config or "workspace" not in config:
            return command
        workspace = config["workspace"]
        broad = {"--all", "--workspace"}.intersection(args)
        if not broad and ("package" in config or "default-members" in workspace):
            return command

        packages = {}
        for path in map(PurePosixPath, files):
            if ".." in path.parts or not path.is_relative_to(root):
                return command
            directory = path.parent
            while directory != root and manifest(directory) is None:
                directory = directory.parent
            crate = manifest(directory)
            if not crate or "package" not in crate:
                return command
            relative = directory.relative_to(root)
            if directory != root and (
                "workspace" in crate
                or "workspace" in crate["package"]
                or not _matches(relative, workspace.get("members", []))
                or _matches(relative, workspace.get("exclude", []))
            ):
                return command
            name = crate["package"]["name"]
            if not re.fullmatch(r"[\w-]+", name) or (
                name in packages and packages[name] != directory
            ):
                return command

            packages[name] = directory

        flags = " ".join(f"-p {name}" for name in packages)
        if broad:
            driver = re.sub(r"(?<= )--(?:workspace|all)(?= |$)", flags, driver, count=1)
        else:
            driver += " " + flags
        return driver + separator + tail

    try:
        return [target(command) for command in commands]
    except (KeyError, TypeError, ValueError, AttributeError):
        # Leave malformed or unsupported manifests for Cargo to diagnose.
        return commands
