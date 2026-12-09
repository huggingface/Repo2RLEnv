# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Private, deterministic target identities/fingerprints; never execute repo code."""

from __future__ import annotations

import ast
import base64
import configparser
import fnmatch
import hashlib
import json
import os
import re
import time
import tomllib
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import yaml

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import sha256_file
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    EXCLUDED_REPOSITORY_PARTS,
    GENERATED_REPOSITORY_ROOT_PARTS,
    SOURCE_SUFFIXES,
)

NON_IMPLEMENTATION = frozenset(
    {
        "test",
        "tests",
        "testing",
        "fixtures",
        "__fixtures__",
        "testdata",
        "example",
        "examples",
        "doc",
        "docs",
        "third_party",
        "third-party",
        "external",
    }
)
BUILD_FILES = frozenset({"setup.py", "conftest.py", "build.gradle.kts", "settings.gradle.kts"})


def _declared_projects(repo: Path) -> set[str]:
    """Nested manifests alone do not prove ownership (e.g. a bundled dependency)."""
    roots = {"."}
    patterns = []
    exclusions = []
    try:
        if (repo / "package.json").is_file():
            workspaces = json.loads((repo / "package.json").read_text()).get("workspaces", [])
            patterns.extend(
                workspaces.get("packages", []) if isinstance(workspaces, dict) else workspaces
            )
        if (repo / "Cargo.toml").is_file():
            workspace = tomllib.loads((repo / "Cargo.toml").read_text()).get("workspace", {})
            patterns.extend(workspace.get("members", []))
            exclusions.extend(workspace.get("exclude", []))
        if (repo / "pnpm-workspace.yaml").is_file():
            patterns.extend(
                (yaml.safe_load((repo / "pnpm-workspace.yaml").read_text()) or {}).get(
                    "packages", []
                )
            )
        if (repo / "go.work").is_file():
            text = (repo / "go.work").read_text()
            patterns.extend(re.findall(r"(?m)^\s*use\s+([^\s(]+)", text))
            for block in re.findall(r"(?s)use\s*\((.*?)\)", text):
                patterns.extend(
                    line.split("//")[0].strip().strip('"')
                    for line in block.splitlines()
                    if line.strip()
                )
        if (repo / "pom.xml").is_file():
            patterns.extend(
                n.text
                for n in ET.parse(repo / "pom.xml").findall(".//{*}modules/{*}module")
                if n.text
            )
    except (OSError, ValueError, TypeError, AttributeError, ET.ParseError, yaml.YAMLError):
        # Individual manifests still produce identities with uncertain ownership.
        return roots
    for pattern in patterns:
        if isinstance(pattern, str):
            pattern = pattern.strip().strip('"')
        if isinstance(pattern, str) and pattern.startswith("!"):
            exclusions.append(pattern[1:])
            continue
        if (
            not isinstance(pattern, str)
            or not pattern
            or pattern.startswith(("!", "/"))
            or ".." in Path(pattern).parts
        ):
            continue
        try:
            roots.update(p.relative_to(repo).as_posix() for p in repo.glob(pattern) if p.is_dir())
        except (OSError, ValueError):
            continue
    return {
        root
        for root in roots
        if not any(
            fnmatch.fnmatchcase(root, pattern) for pattern in exclusions if isinstance(pattern, str)
        )
    }


def manifest_identities(path: Path) -> list[tuple[str, str]]:
    """Read project declarations, not dependency lists or inferred repo names."""
    text = path.read_text(errors="replace")
    name = None
    ecosystem = "python"
    if path.name == "pyproject.toml":
        data = tomllib.loads(text)
        name = data.get("project", {}).get("name") or data.get("tool", {}).get("poetry", {}).get(
            "name"
        )
    elif path.name == "setup.cfg":
        data = configparser.ConfigParser(interpolation=None)
        data.read_string(text)
        name = data.get("metadata", "name", fallback=None)
    elif path.name == "setup.py":
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and (
                getattr(node.func, "id", None) == "setup"
                or getattr(node.func, "attr", None) == "setup"
            ):
                name = next(
                    (
                        item.value.value
                        for item in node.keywords
                        if item.arg == "name"
                        and isinstance(item.value, ast.Constant)
                        and isinstance(item.value.value, str)
                    ),
                    None,
                )
    elif path.name == "package.json":
        ecosystem, name = "npm", json.loads(text).get("name")
    elif path.name == "go.mod":
        match = re.search(r"(?m)^\s*module\s+([^\s]+)", text)
        ecosystem, name = "go", match[1].strip('"') if match else None
    elif path.name == "Cargo.toml":
        ecosystem, name = "cargo", tomllib.loads(text).get("package", {}).get("name")
    elif path.name == "pom.xml":
        root = ET.fromstring(text)

        def value(key):
            return root.findtext("{*}" + key) or root.findtext("{*}parent/{*}" + key)

        group, artifact = value("groupId"), root.findtext("{*}artifactId")
        ecosystem = "maven"
        if group and artifact and "${" not in group + artifact:
            name = group + ":" + artifact
    elif path.name in {"build.gradle", "build.gradle.kts"}:
        # Only literal coordinates. Dynamic Gradle scripts are never executed.
        group = re.search(r"""(?m)^\s*group\s*=?\s*["']([^"']+)["']""", text)
        settings = next(
            (
                p
                for p in (path.parent / "settings.gradle", path.parent / "settings.gradle.kts")
                if p.is_file()
            ),
            None,
        )
        artifact = (
            re.search(r"""rootProject\.name\s*=\s*["']([^"']+)["']""", settings.read_text())
            if settings
            else None
        )
        ecosystem, name = "maven", group[1] + ":" + artifact[1] if group and artifact else None
    return [(ecosystem, name)] if isinstance(name, str) and name.strip() else []


def target_source_inventory(
    repo: Path,
    *,
    public: Path | None = None,
    executable: Path | None = None,
    include_sources: bool = True,
) -> dict:
    """Keep hashes in existing private generation evidence, outside agent mounts.

    Public skeleton files, tests, examples and third-party trees are not target
    implementations. A truncated inventory cannot prove a complete collection.
    """
    result = {
        "schema_version": "programgen.target-sources.v1",
        "identities": [],
        "files": [],
        "artifacts": [],
        "public_sha256": [],
        "complete": include_sources,
        "warnings": [],
    }
    if not repo.is_dir():
        result["complete"] = False
        result["warnings"].append("original repository unavailable")
        return result
    if not include_sources:
        result["warnings"].append(
            "historical task: identities only; original source inventory unavailable"
        )
    excluded = EXCLUDED_REPOSITORY_PARTS | NON_IMPLEMENTATION
    result["scope"] = {"excluded_parts": sorted(excluded), "max_source_bytes": 4 * 1024 * 1024}
    declared = _declared_projects(repo)

    def incomplete(error):
        result["complete"] = False
        if len(result["warnings"]) < 50:
            result["warnings"].append(str(error))

    def files():
        deadline = time.monotonic() + 30
        for directory, dirs, names in os.walk(repo, onerror=incomplete, followlinks=False):
            parent = Path(directory)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in excluded
                and not (parent == repo and d in GENERATED_REPOSITORY_ROOT_PARTS)
            )
            for directory_name in dirs:
                if (parent / directory_name).is_symlink():
                    incomplete(
                        "source inventory does not follow directory symlinks: "
                        + str((parent / directory_name).relative_to(repo))
                    )
            for name in sorted(names):
                if time.monotonic() > deadline:
                    incomplete("source inventory time limit reached")
                    return
                if name not in excluded:
                    yield parent / name

    seen = set()
    for index, path in enumerate(files()):
        if index >= 50000:
            result["complete"] = False
            result["warnings"].append("repository inventory file limit reached")
            break
        relative = path.relative_to(repo)
        try:
            if path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
                result["complete"] = False
                continue
            if path.name in {
                "pyproject.toml",
                "setup.cfg",
                "setup.py",
                "package.json",
                "go.mod",
                "Cargo.toml",
                "pom.xml",
                "build.gradle",
                "build.gradle.kts",
            }:
                identities = manifest_identities(path)
                for ecosystem, name in identities:
                    if (ecosystem, name) not in seen:
                        ownership = (
                            "declared" if relative.parent.as_posix() in declared else "uncertain"
                        )
                        result["identities"].append(
                            {
                                "ecosystem": ecosystem,
                                "name": name,
                                "manifest": relative.as_posix(),
                                "ownership": ownership,
                            }
                        )
                        if ownership == "uncertain" and len(result["warnings"]) < 50:
                            result["warnings"].append(
                                f"uncertain nested project ownership: {relative}"
                            )
                        seen.add((ecosystem, name))
            if path.suffix.lower() not in SOURCE_SUFFIXES or path.name in BUILD_FILES:
                continue
            if path.name.startswith("test_") or path.name.endswith(
                ("_test.go", ".test.js", ".spec.ts")
            ):
                continue
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            public_file = public / relative if public else None
            if (
                public_file
                and public_file.is_file()
                and not public_file.is_symlink()
                and public_file.read_bytes() == raw
            ):
                result["public_sha256"].append(digest)
                continue
            if include_sources and raw.strip():
                result["files"].append(
                    {"path": relative.as_posix(), "size": len(raw), "sha256": digest}
                )
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            SyntaxError,
            configparser.Error,
            ET.ParseError,
        ) as exc:
            incomplete(f"{relative}: {type(exc).__name__}")
    if executable and executable.is_file():
        try:
            result["artifacts"].append(
                {"size": executable.stat().st_size, "sha256": sha256_file(executable)}
            )
        except OSError as exc:
            incomplete(f"reference artifact: {type(exc).__name__}")
    if not result["identities"] and not result["files"] and not result["artifacts"]:
        result["complete"] = False
        result["warnings"].append("no reliable target identity or implementation fingerprints")
    return result


def target_source_audit_command(
    inventory: dict, *, roots: list[str] | None = None, budget_seconds: float = 120
) -> list[str]:
    """Stdlib-only probe, also usable on Python 3.10 in non-Python images."""
    source = Path(__file__).with_name("_source_probe.py").read_text()
    payload = {
        "inventory": inventory or {"complete": False, "warnings": ["target inventory unavailable"]},
        "roots": roots or ["/"],
        "budget_seconds": budget_seconds,
    }
    packed = base64.b64encode(zlib.compress(json.dumps(payload, sort_keys=True).encode())).decode()
    if len(packed) > 512 * 1024:
        payload["inventory"] = {
            "complete": False,
            "artifacts": inventory.get("artifacts", []),
            "warnings": ["target inventory exceeds transfer limit; only known artifacts inspected"],
        }
        packed = base64.b64encode(
            zlib.compress(json.dumps(payload, sort_keys=True).encode())
        ).decode()
    # Linux limits each argv entry separately, even when total ARG_MAX is larger.
    return [
        "python3",
        "-B",
        "-c",
        source,
        *[packed[i : i + 32000] for i in range(0, len(packed), 32000)],
    ]
