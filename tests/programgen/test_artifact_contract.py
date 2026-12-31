# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import ProjectProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    iter_repository_files,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import (
    PythonAdapter,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_payloads import (
    _build_test_patch,
    collect_repo_tests,
)


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _collect(repo: Path, state: Path):
    return collect_repo_tests(
        load_create_config(
            repo="owner/pkg",
            no_agent=True,
            dry_run=True,
        ),
        StageState(state),
        repo,
        ProjectProfile(language="python", build_system="python"),
        PythonAdapter(),
    ).test_manifest


def _base_repo(root: Path) -> Path:
    _write(
        root / "pyproject.toml",
        "[project]\n"
        "name='pkg'\n"
        "version='0.1'\n"
        "[tool.pytest.ini_options]\n"
        "addopts='--doctest-modules -ra --strict-markers "
        "--doctest-glob=*.rst'\n",
    )
    _write(root / "src/pkg/__init__.py")
    _write(root / "src/pkg/core.py", "VALUE = 1\n")
    _write(
        root / "tests/test_payload.py",
        "from pkg.core import VALUE\n\ndef test_payload():\n    assert VALUE == 1\n",
    )
    return root


def test_repository_walk_prunes_agent_workspace_before_descent(tmp_path: Path, monkeypatch) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(repo / ".claude/worktrees/agent/tests/test_shadow.py", "assert False\n")
    _write(repo / "tests/resources/.nox/bin/generated.py", "assert False\n")
    real_scandir = os.scandir

    def guarded_scandir(path):
        candidate = Path(path)
        if ".claude" in candidate.parts:
            raise AssertionError("walker descended into excluded agent workspace")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)

    files = [path.relative_to(repo).as_posix() for path in iter_repository_files(repo)]

    assert "src/pkg/core.py" in files
    assert not any(path.startswith(".claude/") for path in files)
    assert not any("/.nox/" in f"/{path}" for path in files)


def test_repository_walk_keeps_nested_build_source_but_prunes_root_build(
    tmp_path: Path,
) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(repo / "src/pkg/build/__init__.py", "VALUE = 2\n")
    _write(repo / "build/generated.py", "VALUE = 3\n")

    files = [path.relative_to(repo).as_posix() for path in iter_repository_files(repo)]

    assert "src/pkg/build/__init__.py" in files
    assert "build/generated.py" not in files


def test_final_payload_collects_uncommon_and_suffixless_fixtures(
    tmp_path: Path,
) -> None:
    repo = _base_repo(tmp_path / "repo")
    fixtures = {
        "template.j2": "{{ value }}\n",
        "expected.diff": "--- before\n+++ after\n",
        "map.geojson": '{"type": "FeatureCollection", "features": []}\n',
        "hostfile": "127.0.0.1 localhost\n",
    }
    for name, payload in fixtures.items():
        _write(repo / "tests" / name, payload)
    (repo / "tests/pixel.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00binary")
    _write(
        repo / ".claude/worktrees/agent/tests/test_shadow.py",
        "raise AssertionError('agent workspace leaked')\n",
    )
    _write(
        repo / "tests/test_unsafe_literals.py",
        "LONG = " + repr("python3 -c " + "x" * 500) + "\n"
        "NUL = 'bad\\x00path'\n"
        "SURROGATE = '\\ud800'\n",
    )

    manifest = _collect(repo, tmp_path / "state")
    payload = manifest["test_payload_contract"]

    assert manifest["test_files"] == [
        "tests/test_payload.py",
        "tests/test_unsafe_literals.py",
    ]
    assert payload["text_fixtures"] == [
        "tests/expected.diff",
        "tests/hostfile",
        "tests/map.geojson",
        "tests/template.j2",
    ]
    assert payload["binary_fixtures"] == ["tests/pixel.png"]
    assert manifest["test_binary_files"] == ["tests/pixel.png"]
    for relative in payload["text_fixtures"]:
        assert f"diff --git a/{relative} b/{relative}" in manifest["test_patch"]
    assert "pixel.png" not in manifest["test_patch"]
    assert ".claude" not in manifest["test_patch"]

    command = manifest["test_command"]
    assert command[-2:] == [
        "tests/test_payload.py",
        "tests/test_unsafe_literals.py",
    ]
    assert command[command.index("-o") + 1] == "addopts=-ra --strict-markers"
    assert "--doctest-modules" not in command
    assert not any("--doctest-glob" in value for value in command)


def test_payload_contract_rejects_host_paths_and_unknown_external_commands(
    tmp_path: Path,
) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(
        repo / "tests/test_payload.py",
        "import subprocess as sp\n"
        "class Runner:\n    def run(self, args): return args\n"
        "runner = Runner()\n"
        "def test_server():\n"
        "    runner.run(['not-an-external-command'])\n"
        "    if False:\n"
        "        open('/mnt/shared/team/project/run/case', 'rb')\n"
        "    sp.run(['ssh', '-V'], check=False)\n"
        "    sp.run(['ps'], check=False)\n"
        "    sp.run(['nats-server', '--version'], check=False)\n",
    )

    payload = _collect(repo, tmp_path / "state-unknown")["test_payload_contract"]
    assert payload["nonportable_absolute_paths"]
    assert payload["required_external_commands"] == ["nats-server", "ps", "ssh"]
    assert payload["unresolved_external_commands"] == ["nats-server"]

    pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
    _write(
        repo / "pyproject.toml",
        pyproject + "[project.scripts]\nnats-server='pkg.core:main'\n",
    )
    declared = _collect(repo, tmp_path / "state-declared")["test_payload_contract"]
    assert declared["declared_console_scripts"] == ["nats-server"]
    assert declared["unresolved_external_commands"] == []


def test_sample_paths_and_object_run_are_not_environment_dependencies(
    tmp_path: Path,
) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(
        repo / "tests/test_payload.py",
        "class Runner:\n    def run(self, args): return args\n"
        "runner = Runner()\n"
        "from pathlib import Path\n"
        "SAMPLES = [Path('/home/example/data'), Path('/public/example/output')]\n"
        "def test_sample():\n"
        "    assert runner.run(['fake-subcommand'])\n",
    )
    payload = _collect(repo, tmp_path / "state")["test_payload_contract"]
    assert payload["nonportable_absolute_paths"] == []
    assert payload["required_external_commands"] == []
    assert payload["unresolved_external_commands"] == []


def test_cwd_is_a_host_path_only_for_real_process_calls(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(
        repo / "tests/test_payload.py",
        "import subprocess as sp\n"
        "def api_call(*, cwd): return cwd\n"
        "def test_paths():\n"
        "    assert api_call(cwd='/home/example/value')\n"
        "    if False:\n"
        "        sp.run(['ps'], cwd='/mnt/shared/host/repo')\n",
    )
    payload = _collect(repo, tmp_path / "state")["test_payload_contract"]
    assert payload["nonportable_absolute_paths"] == ["/mnt/shared/host/repo"]


def test_test_command_executes_only_persisted_final_test_files(tmp_path: Path) -> None:
    repo = _base_repo(tmp_path / "repo")
    _write(repo / "src/pkg/internal.py", "raise AssertionError('not payload')\n")
    manifest = _collect(repo, tmp_path / "state")
    command = manifest["test_command"]
    assert command[-1:] == ["tests/test_payload.py"]
    assert "src/pkg/internal.py" not in command
    assert manifest["test_payload_contract"]["test_command"] == command


def test_build_test_patch_preserves_exact_file_bytes(tmp_path: Path) -> None:
    payloads = [
        ("tests/empty.txt", ""),
        ("tests/single_nl.txt", "\n"),
        ("tests/no_newline.json", '{"a": 1}'),
        ("tests/multi_no_newline.txt", "line1\nline2"),
        ("tests/unicode_ls.csv", "col1,col2\nhello\u2028world,2\n"),
        ("tests/form_feed.txt", "page1\x0cpage2\n"),
        ("tests/crlf.txt", "a\r\nb\r\n"),
    ]
    diff = _build_test_patch(payloads)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", "-"],
        input=diff.encode("utf-8"),
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    for rel, expected in payloads:
        actual = (tmp_path / rel).read_bytes()
        assert actual == expected.encode("utf-8"), (
            f"{rel}: {actual!r} != {expected.encode('utf-8')!r}"
        )
