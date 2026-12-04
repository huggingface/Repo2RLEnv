"""Go test targeting in a repository whose modules sit below the root."""

from __future__ import annotations

import subprocess
from pathlib import Path

from repo2rlenv.pipelines.pr_runtime import targeted_test_cmds_for_pr

TEST_FILES = [
    "backend/internal/auth/token_test.go",
    "backend/main/main_test.go",
    "capture/hook_test.go",
]


def _packages_seen_by_go(
    tmp_path: Path, test_cmd: str, test_files: list[str] = TEST_FILES, git: str | None = None
) -> list[str]:
    """Run the targeted command with `go` replaced by a recorder of its directory and packages."""
    for directory in ("backend/internal/auth", "backend/main", "capture", "factory", "bin"):
        (tmp_path / directory).mkdir(parents=True)
    for module in ("backend", "backend/internal", "capture", "factory"):
        (tmp_path / module / "go.mod").touch()
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / "bin/go").write_text('#!/bin/sh\nshift\necho "$(basename "$PWD"): $*"\n')
    (tmp_path / "bin/go").chmod(0o755)
    if git is not None:
        (tmp_path / "bin/git").write_text(f"#!/bin/sh\n{git}\n")
        (tmp_path / "bin/git").chmod(0o755)
    [targeted] = targeted_test_cmds_for_pr([test_cmd], test_files)
    completed = subprocess.run(
        ["bash", "-c", f"PATH={tmp_path}/bin:$PATH; {targeted}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.splitlines()


def test_each_module_tests_only_its_own_packages(tmp_path: Path) -> None:
    seen = _packages_seen_by_go(
        tmp_path,
        'for d in backend backend/internal capture factory; do (cd "$d" && go test "./..."); done',
    )
    assert seen == [
        "backend: ./main/",
        "internal: ./auth/",
        "capture: ./",
        "factory: unsafe",
    ]


def test_the_root_module_tests_a_package_at_the_repository_root(tmp_path: Path) -> None:
    (tmp_path / "go.mod").touch()
    seen = _packages_seen_by_go(
        tmp_path,
        'for d in . capture; do (cd "$d" && go test ./...); done',
        ["root_test.go", "capture/hook_test.go"],
    )
    assert seen == [f"{tmp_path.name}: ./", "capture: ./"]


def test_outside_a_git_checkout_each_module_runs_its_whole_suite(tmp_path: Path) -> None:
    seen = _packages_seen_by_go(
        tmp_path, 'for d in backend capture; do (cd "$d" && go test ./...); done', git="exit 128"
    )
    assert seen == ["backend: ./...", "capture: ./..."]


def test_command_run_from_the_root_keeps_root_relative_packages() -> None:
    assert targeted_test_cmds_for_pr(["go test ./..."], TEST_FILES) == [
        "go test ./backend/internal/auth ./backend/main ./capture"
    ]
