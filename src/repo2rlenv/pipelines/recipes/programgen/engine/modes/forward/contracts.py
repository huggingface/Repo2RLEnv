# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward contracts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path

ARTIFACT_CONTRACT_VERSION = "programgen.forward-harbor.v7"
RUST_TEST_SIDECAR_SUFFIX = "__forward_tests.rs"


RENDERER_SCHEMA_VERSION = "programgen.forward-renderer.v5"


AGENT_WORKSPACE_PARTS = frozenset({".claude", ".codex", ".worktrees"})


GENERATED_REPOSITORY_ROOT_PARTS = frozenset({"build", "dist", "target"})


EXCLUDED_REPOSITORY_PARTS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".tox",
        ".nox",
        ".mypy_cache",
        ".pytest_cache",
        "vendor",
        ".idea",
        *AGENT_WORKSPACE_PARTS,
    }
)


CANONICAL_REPOSITORY_COPY_EXCLUDED_PARTS = frozenset(
    (EXCLUDED_REPOSITORY_PARTS - {"vendor"}) | {".github"}
)


def repository_path_is_excluded(
    path: Path,
    repo_path: Path | None = None,
    *,
    excluded_parts: Collection[str] = EXCLUDED_REPOSITORY_PARTS,
) -> bool:
    try:
        relative = path.relative_to(repo_path) if repo_path is not None else path
    except ValueError:
        return True
    parts = relative.parts
    return bool(parts and parts[0] in GENERATED_REPOSITORY_ROOT_PARTS) or any(
        part in excluded_parts for part in parts
    )


def canonical_repository_copy_ignore(repo_path: Path):
    """Return a copytree ignore callback with root-scoped build exclusions."""

    root = repo_path.resolve()
    excluded = frozenset(CANONICAL_REPOSITORY_COPY_EXCLUDED_PARTS)

    def ignore(directory: str, names: list[str]) -> set[str]:
        directory_path = Path(directory).resolve()
        ignored = {name for name in names if name in excluded}
        if directory_path == root:
            ignored.update(name for name in names if name in GENERATED_REPOSITORY_ROOT_PARTS)
        return ignored

    return ignore


def iter_repository_files(
    repo_path: Path,
    *,
    excluded_parts: Collection[str] = EXCLUDED_REPOSITORY_PARTS,
) -> Iterator[Path]:
    """Yield repository files deterministically, pruning exclusions before descent.

    Path.rglob can enter an excluded agent worktree before a caller gets a
    chance to filter the returned path. On shared/FUSE storage, even a single
    stale worktree entry can then block export indefinitely. This walker checks
    names before calling is_dir and never follows directory symlinks.
    """
    excluded = frozenset(excluded_parts)
    pending = [repo_path]
    files: list[Path] = []
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as stream:
                entries = sorted(stream, key=lambda entry: entry.name)
        except OSError:
            continue
        children: list[Path] = []
        for entry in entries:
            if entry.name in excluded or (
                directory == repo_path and entry.name in GENERATED_REPOSITORY_ROOT_PARTS
            ):
                continue
            path = Path(entry.path)
            try:
                if entry.is_dir(follow_symlinks=False):
                    children.append(path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
            except OSError:
                continue
        pending.extend(reversed(children))
    yield from sorted(
        files,
        key=lambda path: path.relative_to(repo_path).as_posix(),
    )


def copy_preserved_repository_paths(
    repo_path: Path,
    destination: Path,
    preserve_paths: Iterable[str],
) -> None:
    """Restore exact repository-local packaging inputs after canonical copy.

    Agent workspaces stay excluded by default. A build backend may nevertheless
    declare a file below one of them as a required package input (for example a
    Hatch ``force-include``). Only the persisted paths are restored into build
    contexts; the model-facing closed workspace remains stripped.
    """
    repo_root = repo_path.resolve()
    for raw in dict.fromkeys(str(value) for value in preserve_paths):
        relative = Path(raw)
        if not raw or relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"unsafe preserved repository path: {raw!r}")
        source = repo_path / relative
        if not source.exists() and not source.is_symlink():
            raise FileNotFoundError(f"preserved repository path does not exist: {raw}")
        try:
            source.resolve().relative_to(repo_root)
        except ValueError as exc:
            raise ValueError(f"preserved repository path escapes repository: {raw!r}") from exc
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
        else:
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(source, target, follow_symlinks=False)


def canonical_task_tree_manifest(task_dir: Path) -> list[dict[str, object]]:
    """Return the exact, stable file/mode manifest emitted by the renderer."""
    records: list[dict[str, object]] = []
    for path in sorted(task_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        records.append(
            {
                "path": path.relative_to(task_dir).as_posix(),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "executable": bool(path.stat().st_mode & 0o111),
            }
        )
    return records


def canonical_task_tree_digest(task_dir: Path) -> str:
    payload = json.dumps(
        canonical_task_tree_manifest(task_dir),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


SOURCE_SUFFIXES = frozenset(
    {
        ".c",
        ".c++",
        ".cc",
        ".cpp",
        ".cxx",
        ".cu",
        ".cuh",
        ".go",
        ".h",
        ".h++",
        ".hh",
        ".hpp",
        ".hxx",
        ".inl",
        ".ipp",
        ".java",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".kt",
        ".kts",
        ".py",
        ".pyi",
        ".pyx",
        ".pxd",
        ".pxi",
        ".rs",
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".tpp",
    }
)


DOC_SUFFIXES = frozenset({".md", ".rst"})
LICENSE_DOCUMENT_NAMES = tuple(
    stem + suffix
    for stem in ("license", "licence", "copying", "copyright", "notice")
    for suffix in (".md", ".rst")
)


def closed_book_document_sweep_sh() -> str:
    """Retain attribution files also used by PEP 639 package builds."""
    licenses = " ".join(f"-not -iname '{name}'" for name in LICENSE_DOCUMENT_NAMES)
    return f"find . -type f \\( -name '*.md' -o -name '*.rst' \\) {licenses} -delete 2>/dev/null || true\n"


def is_source_path(path: Path) -> bool:
    if path.name in {"build.gradle.kts", "settings.gradle.kts"}:
        return False
    return path.suffix.lower() in SOURCE_SUFFIXES


def shell_find_source_expression() -> str:
    return " -o ".join(f"-name '*{suffix}'" for suffix in sorted(SOURCE_SUFFIXES))


def closed_book_payload_paths(test_manifest: Mapping[str, object]) -> tuple[str, ...]:
    """Return safe repository-relative test payload paths that must be stripped."""
    values: list[object] = []
    for key in ("test_files", "test_binary_files"):
        raw = test_manifest.get(key)
        if isinstance(raw, list):
            values.extend(raw)
    contract = test_manifest.get("test_payload_contract")
    if isinstance(contract, Mapping):
        for key in ("test_files", "text_fixtures", "binary_fixtures"):
            raw = contract.get(key)
            if isinstance(raw, list):
                values.extend(raw)
    return normalize_repository_relative_paths(values)


def normalize_repository_relative_paths(paths: Iterable[object]) -> tuple[str, ...]:
    """Validate and deduplicate paths before using them in cleanup code."""
    normalized: set[str] = set()
    for value in paths:
        if not isinstance(value, str) or not value:
            continue
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe closed-book payload path: {value!r}")
        relative = path.as_posix()
        if relative in {"", "."}:
            raise ValueError(f"unsafe closed-book payload path: {value!r}")
        normalized.add(relative)
    return tuple(sorted(normalized))


CLOSED_BOOK_ARTIFACT_SWEEP_VERSION = "v2"


_SWEEP_BEGIN = f"# 2a. programgen closed-book artifact sweep {CLOSED_BOOK_ARTIFACT_SWEEP_VERSION}"


_CHECK_BEGIN = f"# 2z. programgen closed-book artifact check {CLOSED_BOOK_ARTIFACT_SWEEP_VERSION}"


_PRUNE = r"\( -path './vendor' -o -path './node_modules' \) -prune -o"


_ARTIFACT_DIRS = (
    "__pycache__",
    "*.egg-info",
    "*.dist-info",
    ".eggs",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".hypothesis",
    ".tox",
    ".nox",
    "htmlcov",
)


_ARTIFACT_FILES = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.cpython-*.so",
    "*.abi3.so",
    "*.cpython-*.dylib",
    "*.whl",
    "*.egg",
    "*.orig",
    "*.rej",
    ".coverage",
    ".coverage.*",
)


_LEAK_DIRS = ("__pycache__", "*.egg-info", "*.dist-info")


_LEAK_FILES = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.cpython-*.so",
    "*.abi3.so",
    "*.whl",
    "*.egg",
)


def _find_names(names: tuple[str, ...]) -> str:
    return " -o ".join(f"-name '{name}'" for name in names)


def closed_book_artifact_sweep_sh() -> str:
    """Shell block that removes provisioning leftovers anywhere under $ROOT."""
    return (
        f"{_SWEEP_BEGIN}: provisioning leftovers reproduce the stripped\n"
        "#     implementation (bytecode, in-place compiled extensions) or its layout\n"
        "#     (egg-info/dist-info); remove them everywhere except vendored deps.\n"
        f"find . {_PRUNE} -type d \\( {_find_names(_ARTIFACT_DIRS)} \\) -print0 2>/dev/null | xargs -0 -r rm -rf || true\n"
        f"find . {_PRUNE} -type d \\( -name .venv -o -name venv \\) -exec test -f '{{}}/pyvenv.cfg' \\; -print0 2>/dev/null | xargs -0 -r rm -rf || true\n"
        f"find . {_PRUNE} -type d \\( -path '*/build/lib.*' -o -path '*/build/temp.*' -o -path '*/build/bdist.*' -o -path '*/build/lib' \\) -print0 2>/dev/null | xargs -0 -r rm -rf || true\n"
        # -delete would imply -depth and silently disable -prune; pipe to rm instead.
        f"find . {_PRUNE} -type f \\( {_find_names(_ARTIFACT_FILES)} \\) -print0 2>/dev/null | xargs -0 -r rm -f || true\n"
    )


def closed_book_artifact_check_sh() -> str:
    """Fail-closed shell block: the image build must fail if leftovers remain."""
    return (
        f"{_CHECK_BEGIN}: fail closed before the baseline commit\n"
        f"PROGRAMGEN_LEFTOVERS=$(find . {_PRUNE} \\( -type d \\( {_find_names(_LEAK_DIRS)} \\) "
        f"-o -type f \\( {_find_names(_LEAK_FILES)} \\) \\) -print 2>/dev/null | head -20 || true)\n"
        'if [ -n "$PROGRAMGEN_LEFTOVERS" ]; then\n'
        '  echo "programgen closed-book leftovers remain under $ROOT:" >&2\n'
        '  echo "$PROGRAMGEN_LEFTOVERS" >&2\n'
        "  exit 1\n"
        "fi\n"
    )


def has_closed_book_artifact_sweep(text: str) -> bool:
    return _SWEEP_BEGIN in text and _CHECK_BEGIN in text


def upgrade_pre_cleanup_text(text: str) -> str | None:
    """Insert the artifact sweep + check into an existing pre_cleanup.sh.

    Returns the new text, or None when the script already carries this sweep
    version or does not have the expected structure to patch safely."""
    if has_closed_book_artifact_sweep(text):
        return None
    lines = text.splitlines(keepends=True)
    step2 = next(
        (i for i, line in enumerate(lines) if line.startswith("# 2. strip build caches")),
        None,
    )
    git_step = next(
        (i for i, line in enumerate(lines) if line.startswith("# 3. git history sanitization")),
        None,
    )
    if step2 is None or git_step is None or git_step <= step2:
        return None
    # The step-2 comment is followed by its single rm line; sweep goes after it.
    sweep_at = step2 + 2
    if sweep_at > git_step or not lines[step2 + 1].startswith("rm -rf "):
        return None
    lines[git_step:git_step] = [closed_book_artifact_check_sh()]
    lines[sweep_at:sweep_at] = [closed_book_artifact_sweep_sh()]
    return "".join(lines)
