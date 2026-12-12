from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from repo2rlenv.pipelines.recipes.programgen.tool_isolation import (
    cleanup,
    configured_image,
    docker_argv,
    launcher_environment,
)

IMAGE = "sha256:" + "a" * 64


def command(tmp_path, **kwargs):
    return docker_argv(
        ["python3", "-c", "pass"],
        image=IMAGE,
        cwd=tmp_path,
        readonly={Path("/usr")},
        writable={tmp_path},
        environment={"HOME": str(tmp_path), "LD_PRELOAD": "candidate-value"},
        **kwargs,
    )


def test_docker_launcher_does_not_inherit_candidate_environment(tmp_path):
    argv = command(tmp_path)
    host = launcher_environment(
        argv, {"LD_PRELOAD": "candidate-value", "ANTHROPIC_API_KEY": "secret"}
    )
    assert host == {"PATH": "/usr/bin:/bin"}
    assert "LD_PRELOAD=candidate-value" in argv
    assert all("secret" not in value for value in argv)
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--read-only" in argv and "--privileged" not in argv
    assert not any("docker.sock" in value for value in argv)


@pytest.mark.parametrize("image", ["ubuntu:latest", "", "sha256:abc"])
def test_tool_image_is_an_explicit_immutable_selection(monkeypatch, image):
    monkeypatch.setenv("REPO2RLENV_PROGRAMGEN_TOOL_IMAGE", image)
    with pytest.raises(ValueError, match="immutable"):
        configured_image()


def test_cleanup_removes_only_the_generated_tool_container(tmp_path, monkeypatch):
    argv = command(tmp_path)
    seen = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: seen.append((args, kw)) or subprocess.CompletedProcess(args, 0, "", ""),
    )
    cleanup(argv)
    assert seen[0][0] == ["/usr/bin/docker", "rm", "-f", argv[argv.index("--name") + 1]]
    assert seen[0][1]["env"] == {"PATH": "/usr/bin:/bin"}
    argv[argv.index("--name") + 1] = "someone-elses-container"
    with pytest.raises(ValueError, match="not owned"):
        cleanup(argv)
    assert len(seen) == 1


def test_cleanup_failure_is_visible(tmp_path, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "daemon unavailable"),
    )
    with pytest.raises(RuntimeError, match="cleanup failed"):
        cleanup(command(tmp_path))


def test_bubblewrap_environment_is_preserved():
    env = {"PATH": "/usr/bin", "CUSTOM_FIXTURE_VARIABLE": "expected"}
    assert launcher_environment(["bwrap", "--", "true"], env) == env
