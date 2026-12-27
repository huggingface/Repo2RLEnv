from __future__ import annotations

import subprocess

import pytest

from repo2rlenv.pipelines import pr_runtime_validate as validate

_STARTED = []


class _Sandbox:
    def __init__(self, name, platform="linux/amd64", network=None):
        self.name, self.platform, self.network = name, platform, network
        self.container_id = name
        self.committed, self.cleaned = [], False

    def commit(self, tag, *, message=""):
        self.committed.append(tag)
        return tag

    def cleanup(self, *, strict=False):
        self.cleaned = True


def _fake_start(image, repo_dir, *, platform, network):
    sandbox = _Sandbox(f"stage{len(_STARTED)}", platform, network)
    sandbox.image = image
    _STARTED.append(sandbox)
    return sandbox


def test_shared_mode_runs_every_stage_in_the_sandbox():
    anchor = _Sandbox("anchor")
    host = validate._StageHost(anchor, fresh=False)
    assert host.stage() is anchor and host.stage() is anchor
    assert host.reader() is anchor
    host.close()
    assert anchor.committed == [] and not anchor.cleaned


def test_fresh_mode_snapshots_once_and_gives_each_stage_its_own_container(monkeypatch):
    _STARTED.clear()
    monkeypatch.setattr(validate.DockerSandbox, "start", staticmethod(_fake_start))
    docker = []
    monkeypatch.setattr(
        validate.subprocess,
        "run",
        lambda args, **kwargs: docker.append(args[1:]) or subprocess.CompletedProcess(args, 0),
    )
    anchor = _Sandbox("anchor", platform="linux/arm64", network="none")
    host = validate._StageHost(anchor, fresh=True)
    first, second = host.stage(), host.stage()
    assert first is not second and first is not anchor
    assert len(anchor.committed) == 1  # one snapshot per candidate
    assert {s.image for s in (first, second)} == set(anchor.committed)
    assert first.platform == "linux/arm64"
    assert first.network == second.network == "none"  # a stage can't regain the network
    assert first.cleaned and not second.cleaned  # the previous stage is discarded
    assert host.reader() is second  # mutants read the latest stage's tree
    host.close()
    assert second.cleaned and not anchor.cleaned
    # Container cleanup force-removes each stage; the snapshot image is removed.
    assert docker == [
        ["image", "rm", "-f", anchor.committed[0]],
    ]


def test_cleanup_attempts_image_removal_even_if_container_cleanup_fails(monkeypatch, caplog):
    anchor = _Sandbox("anchor")
    host = validate._StageHost(anchor, fresh=True)
    image = host.image = "r2e-validate/test:stage"
    host.current = _Sandbox("stage")
    calls = []

    def broken_cleanup(*, strict):
        assert strict
        raise OSError("daemon unavailable")

    monkeypatch.setattr(host.current, "cleanup", broken_cleanup)
    monkeypatch.setattr(
        validate.subprocess,
        "run",
        lambda args, **kwargs: calls.append(args) or validate.subprocess.CompletedProcess(args, 0),
    )
    # The original validation error must survive cleanup; image removal is still attempted.
    with pytest.raises(ValueError, match="invalid candidate"):
        try:
            raise ValueError("invalid candidate")
        finally:
            host.close()
    assert ["docker", "image", "rm", "-f", image] in calls
    assert "daemon unavailable" in caplog.text


@pytest.mark.parametrize(
    "failure", [OSError("missing docker"), subprocess.TimeoutExpired("docker", 60)]
)
def test_image_cleanup_failure_does_not_hide_validation_result(monkeypatch, caplog, failure):
    host = validate._StageHost(_Sandbox("anchor"), fresh=True)
    host.image = "r2e-validate/test:stage"

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(validate.subprocess, "run", fail)
    host.close()
    assert host.image is not None  # failed cleanup remains available for retry
    assert "Could not remove validation snapshot" in caplog.text


def test_start_failure_removes_temporary_directory_and_snapshot(monkeypatch):
    host = validate._StageHost(_Sandbox("anchor"), fresh=True)
    directories = []
    removals = []

    def fail(image, directory, **kwargs):
        directories.append(directory)
        raise validate.DockerError("start failed")

    monkeypatch.setattr(validate.DockerSandbox, "start", fail)
    monkeypatch.setattr(
        validate.subprocess,
        "run",
        lambda args, **kwargs: removals.append(args) or subprocess.CompletedProcess(args, 0),
    )
    with pytest.raises(validate.DockerError, match="start failed"):
        try:
            host.stage()
        finally:
            host.close()
    assert directories and not directories[0].exists()
    assert len(removals) == 1 and removals[0][:4] == ["docker", "image", "rm", "-f"]
    host.close()
    assert len(removals) == 1


@pytest.mark.parametrize("exit_code", [1, 124])
def test_failed_container_removal_blocks_next_stage_and_can_be_retried(
    monkeypatch, caplog, exit_code
):
    from repo2rlenv.bootstrap import docker

    current = docker.DockerSandbox("stage", "/workspace", "linux/amd64")
    host = validate._StageHost(_Sandbox("anchor"), fresh=True)
    host.current = current
    host.image = "r2e-validate/test:stage"
    monkeypatch.setattr(
        docker,
        "_run",
        lambda *a, **k: docker.ExecResult(exit_code, "", "removal failed", 0),
    )
    monkeypatch.setattr(
        validate.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0),
    )
    with pytest.raises(docker.DockerError, match="removal failed"):
        host.stage()
    assert host.current is current and current._alive
    host.close()
    assert "Could not remove validation stage container" in caplog.text
    assert host.current is current
    monkeypatch.setattr(docker, "_run", lambda *a, **k: docker.ExecResult(0, "", "", 0))
    host.close()
    assert host.current is None and not current._alive
