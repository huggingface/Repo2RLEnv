# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Deterministic document assembly, environment contracts and source sanitization."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    iter_repository_files,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_review import (
    _render_component,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    _PYTHON_BUILD_VERSION_ENV,
    PythonInstallContract,
    python_contract_runtime_shell,
)

_LEAK_PHRASES = re.compile(r"(?im)^#{1,4}\s*(critic|repair)\s*notes?\b")


def _capability_key(import_path: str) -> str:
    """Module/file path without the trailing symbol. e.g.
    'src::compressor::start' -> 'src::compressor'; 'mypkg.core.add' -> 'mypkg.core'."""
    norm = import_path.replace("::", ".")
    parts = norm.split(".")
    # Drop a trailing symbol segment if it looks like a Symbol (Capitalized) or a
    # function (the agent emits module::Symbol; the heuristic emits module::name).
    if len(parts) > 1:
        return ".".join(parts[:-1])
    return parts[0] or "core"


SUBMISSION_CONSTRAINTS = """\
## Submission Constraints (read carefully — the evaluation depends on these)

This is a **closed-book** task. The graded test suite is **hidden** and will be
injected into the workspace at evaluation time. To be scored correctly you MUST
follow these rules:

1. **Do NOT create or modify any files under the test directories** (e.g.
   `tests/`, `test/`, `testing/`, or files named `test_*.py` / `conftest.py`).
   The grader injects its own test files at those paths; any file you place
   there will collide with the injected suite and cause the whole evaluation to
   score 0. Implement **only** the library/source code — never the tests.

2. **Follow the Install / Reconstruction Contract below.** Preserve the
   documented package/module names and entry points. Use its runtime setup
   and exact test command with the provisioned toolchain.

3. **Match the documented module paths and public API exactly** (names,
   signatures, and any literal error/exception strings). Internal helpers not
   listed in the API guide may be implemented however you like.

4. **Implement from the supplied specification.** Do not retrieve the target
   project's implementation or solutions from the network, installed packages,
   vendored code, caches or another environment. Ordinary dependencies supplied
   by the task may be used through their public interfaces.
"""


def _assemble_document(
    ref,
    profile,
    repo_path,
    repo_env,
    runtime_deps,
    overview,
    capabilities,
    unit_tests,
    repo_profile=None,
) -> str:
    parts: list[str] = [f"# {ref.owner}/{ref.name}", ""]

    parts.append("## Project Overview")
    parts.append("")
    parts.append(overview.strip())
    parts.append("")
    parts.append(
        "Re-implement this repository from scratch so that the original test suite "
        "passes. The sections below document the language/environment, the project "
        "structure, the public API the tests exercise, and per-capability "
        "implementation guidance."
    )
    parts.append("")
    parts.append(SUBMISSION_CONSTRAINTS.strip())
    parts.append("")

    parts.append(_reconstruction_contract(profile, repo_env, repo_profile))
    parts.append("")

    parts.append("## Environment & Project Structure")
    parts.append("")
    parts.append(f"- **Language**: {profile.language}")
    parts.append(f"- **Build system**: {profile.build_system}")
    test_cmd = getattr(repo_env, "test_command", None)
    if test_cmd:
        parts.append(f"- **Test command**: `{' '.join(test_cmd)}`")
    if runtime_deps:
        parts.append(f"- **Runtime dependencies**: {', '.join(runtime_deps)}")
    parts.append("")
    parts.append("### Project Directory Structure")
    parts.append("")
    parts.append("```")
    parts.append(_directory_tree(repo_path))
    parts.append("```")
    parts.append("")

    parts.append("## API Usage Guide")
    parts.append("")
    parts.append(
        "Each capability below lists the components the tests exercise with their "
        "exact signatures and behavior. Re-create these so the tests pass; internal "
        "helpers not listed here may be implemented freely."
    )
    parts.append("")
    for cap in capabilities:
        parts.append(f"### Capability: {cap.capability}")
        parts.append("")
        components = getattr(cap, "_components", [])
        reference = "\n\n".join(_render_component(c) for c in components).strip()
        body = (getattr(cap, "final", "") or "").strip()
        if not body:
            body = reference
        parts.append(body)
        if reference and body != reference:
            parts.append("")
            parts.append("#### Exact API Reference")
            parts.append("")
            parts.append(reference)
        parts.append("")

    parts.append("## Detailed Implementation Nodes")
    parts.append("")
    for cap in capabilities:
        parts.append(f"### Node: {cap.capability}")
        parts.append("")
        node = (getattr(cap, "draft", "") or "").strip()
        if not node:
            node = (
                "Implement the components in this capability to satisfy the API Usage Guide above."
            )
        parts.append(node)
        ifaces = _test_interfaces_for(cap, unit_tests)
        if ifaces:
            parts.append("")
            parts.append("**Test Interfaces**: " + ", ".join(f"`{t}`" for t in ifaces))
        parts.append("")

    return "\n".join(parts).strip() + "\n"


def _reconstruction_contract(profile, repo_env, repo_profile) -> str:
    """Render deterministic install/reconstruction facts into every task doc."""
    lines = [
        "## Install / Reconstruction Contract",
        "",
        "Follow this contract before implementing the documented APIs:",
        f"- **Project root**: `{getattr(repo_env, 'workdir', '/workspace/repo')}` at runtime; the submitted repository root is `.`.",
        "- **Dependencies**: build and test dependencies are already provisioned in the image. Use the runtime setup below for your implementation; image provisioning commands are not solve-time setup.",
    ]
    runtime = getattr(repo_env, "runtime_manifest", {}) or {}
    if runtime.get("runtime") and runtime.get("version"):
        lines.append(
            f"- **Provisioned runtime**: `{runtime['runtime']}` version `{runtime['version']}`."
        )
    contract = getattr(repo_profile, "python_install_contract", {}) or {}
    if profile.language == "python" and contract:
        contract_obj = _as_python_install_contract(contract)
        root = str(contract_obj.project_root or ".")
        roots = ", ".join(f"`{item}`" for item in contract_obj.package_roots or (".",))
        distribution = str(
            contract_obj.distribution_name
            or getattr(repo_env, "pypi_name", None)
            or "(unnamed project)"
        )
        lines.extend(
            [
                f"- **Package/distribution name**: `{distribution}`",
                f"- **Package roots**: {roots}",
                f"- **Install strategy**: `{contract_obj.strategy}`",
                "- **Import/entry**: use the package and public entry points listed in the API Usage Guide; do not invent a different top-level package.",
            ]
        )
        lines.extend(
            [
                "- **Runtime setup**:",
                "  ```bash",
                *[f"  {line}" for line in python_contract_runtime_shell(contract_obj).splitlines()],
                "  ```",
                f"- **Project root for installation**: `{root}`",
                "- **Build-version environment**: "
                + ", ".join(f"`{item}`" for item in _PYTHON_BUILD_VERSION_ENV),
            ]
        )
        test_dirs = _contract_test_directories(repo_profile)
        lines.append(f"- **Test directory**: {', '.join(f'`{item}`' for item in test_dirs)}")
    else:
        lines.extend(
            [
                f"- **Build/runtime profile**: `{profile.build_system}` on `{profile.language}`.",
                "- **Entry**: use the executable/module entry implied by the project build files and documented public interface.",
            ]
        )
    test_command = getattr(repo_env, "test_command", None) or []
    if test_command:
        lines.append(f"- **Test command**: `{shlex.join([str(item) for item in test_command])}`")
        lines.append(
            "- **Test startup**: run the exact test command above from the project root after installation; hidden tests are injected separately."
        )
    else:
        lines.append("- **Test command**: (test command unavailable for this task)")
        lines.append(
            "- **Test startup**: test command unavailable; validate the documented public interface with the evaluator's hidden tests."
        )
    return "\n".join(lines)


def _as_python_install_contract(value) -> PythonInstallContract:
    """Coerce persisted dictionaries to the execution-side contract type."""
    if isinstance(value, PythonInstallContract):
        return value
    if not isinstance(value, dict):
        raise TypeError("invalid Python install contract")
    fields = {
        "strategy": str(value.get("strategy") or "unresolved"),
        "project_root": str(value.get("project_root") or "."),
        "package_roots": tuple(str(item) for item in value.get("package_roots", ()) or ()),
        "build_backend": value.get("build_backend"),
        "build_system_requires": tuple(
            str(item) for item in value.get("build_system_requires", ()) or ()
        ),
        "editable": bool(value.get("editable", False)),
        "project_dependencies": tuple(
            str(item) for item in value.get("project_dependencies", ()) or ()
        ),
        "editable_requires": tuple(str(item) for item in value.get("editable_requires", ()) or ()),
        "runtime_strategy": str(
            value.get("runtime_strategy") or value.get("strategy") or "source-roots"
        ),
        "runtime_build_inputs": tuple(
            str(item) for item in value.get("runtime_build_inputs", ()) or ()
        ),
        "build_context_inputs": tuple(
            str(item) for item in value.get("build_context_inputs", ()) or ()
        ),
        "distribution_name": value.get("distribution_name"),
        "evidence": tuple(str(item) for item in value.get("evidence", ()) or ()),
        "errors": tuple(str(item) for item in value.get("errors", ()) or ()),
        "schema_version": str(value.get("schema_version") or ""),
    }
    return PythonInstallContract(**fields)


def _contract_test_directories(repo_profile) -> tuple[str, ...]:
    files = [
        str(path).replace("\\", "/") for path in (getattr(repo_profile, "test_files", ()) or ())
    ]
    directories = sorted(
        {str(Path(path).parent) for path in files if path and Path(path).parent != Path(".")}
    )
    return tuple(directories or ["(not available)"])


def _truncate_words(text: str, limit: int) -> str:
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    return " ".join(words[: max(1, limit)]).rstrip(".,;:") + " …"


def _assemble_compact_document(
    ref,
    profile,
    repo_path,
    repo_env,
    runtime_deps,
    overview,
    capabilities,
    unit_tests,
    repo_profile,
    *,
    max_words: int,
) -> str:
    """Build a bounded document while preserving every deterministic API fact."""
    parts = [
        f"# {ref.owner}/{ref.name}",
        "",
        "## Project Overview",
        "",
        _truncate_words(overview, 220),
        "",
    ]
    parts.extend(
        [
            _reconstruction_contract(profile, repo_env, repo_profile),
            "",
            SUBMISSION_CONSTRAINTS.strip(),
            "",
        ]
    )
    parts.extend(
        [
            "## Environment & Project Structure",
            "",
            f"- **Language**: {profile.language}",
            f"- **Build system**: {profile.build_system}",
        ]
    )
    if runtime_deps:
        parts.append(f"- **Runtime dependencies**: {', '.join(runtime_deps[:20])}")
    parts.extend(
        [
            "",
            "### Project Directory Structure",
            "",
            "```",
            _directory_tree(repo_path, max_entries=40),
            "```",
            "",
            "## API Usage Guide",
            "",
            "Implement the tested public behavior below.",
            "",
        ]
    )
    for cap in capabilities:
        parts.extend(
            [
                f"### Capability: {cap.capability}",
                "",
                _truncate_words(getattr(cap, "final", "") or "", 90),
            ]
        )
        reference = "\n\n".join(_render_component(c) for c in getattr(cap, "_components", []))
        if reference:
            parts.extend(["", "#### Exact API Reference", "", reference])
        parts.append("")
    parts.extend(["## Detailed Implementation Nodes", ""])
    for cap in capabilities:
        parts.extend(
            [
                f"### Node: {cap.capability}",
                "",
                _truncate_words(getattr(cap, "draft", "") or "", 55),
            ]
        )
        ifaces = _test_interfaces_for(cap, unit_tests)
        if ifaces:
            parts.extend(["", "**Test Interfaces**: " + ", ".join(f"`{t}`" for t in ifaces[:3])])
        parts.append("")
    return "\n".join(parts).strip() + "\n"


def _test_interfaces_for(cap, unit_tests) -> list[str]:
    """Surface the test files/ids whose path tokens overlap the capability key —
    names only, never test bodies."""
    leaf = _capability_key(cap.capability).split(".")[-1]
    hits = [t for t in unit_tests if leaf and leaf in t]
    return hits[:8]


def _directory_tree(repo_path: Path, max_entries: int = 80) -> str:
    skip = {
        ".git",
        "target",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
    }
    test_dirs = {"test", "tests", "spec", "specs", "__tests__"}
    lines: list[str] = []
    count = 0
    for p in iter_repository_files(repo_path):
        if count >= max_entries:
            lines.append("...")
            break
        rel = p.relative_to(repo_path)
        parts = rel.parts
        if any(part in skip for part in parts):
            continue
        if any(part.lower() in test_dirs for part in parts[:-1]):
            continue  # exclude tests/ (hidden from the agent)
        lines.append(str(rel))
        count += 1
    return "\n".join(lines) if lines else "(empty)"


def _sanitize_document(document: str) -> str:
    """Defensively strip any leaked 'Critic Notes' / 'Repair Notes' sections."""
    lines = document.splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        if _LEAK_PHRASES.match(line):
            skipping = True
            continue
        if skipping:
            if re.match(r"^#{1,4}\s+\S", line) and not _LEAK_PHRASES.match(line):
                skipping = False
            else:
                continue
        out.append(line)
    return "\n".join(out).strip() + "\n"
