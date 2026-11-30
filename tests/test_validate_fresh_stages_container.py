"""Fresh-stage lifecycle controls, run in the Linux Docker CI job."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from repo2rlenv.bootstrap.docker import DockerSandbox
from repo2rlenv.pipelines import pr_runtime_validate as validate

pytestmark = pytest.mark.skipif(
    os.environ.get("R2E_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
    reason="set R2E_DOCKER_TESTS=1 to run fresh-stage container controls",
)


def _run(*args: str, cwd: Path | None = None, check: bool = True):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=180, check=check)


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    context = tmp_path_factory.mktemp("fresh-stage-image")
    (context / "Dockerfile").write_text(
        "FROM python:3.12-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends git "
        "&& rm -rf /var/lib/apt/lists/*\n"
        "RUN pip install --no-cache-dir pytest==8.3.5\n"
        "WORKDIR /workspace\n"
    )
    tag = f"r2e-fresh-stage-test:{uuid.uuid4().hex[:12]}"
    try:
        _run("docker", "build", "-t", tag, str(context))
        yield tag
    finally:
        _run("docker", "image", "rm", "-f", tag, check=False)


@pytest.fixture
def candidate(tmp_path):
    _run("git", "init", str(tmp_path))
    _run("git", "config", "user.email", "test@example.com", cwd=tmp_path)
    _run("git", "config", "user.name", "Test", cwd=tmp_path)
    (tmp_path / "value.py").write_text("def value():\n    return 1\n")
    (tmp_path / "test_value.py").write_text(
        "from value import value\n\ndef test_integer():\n    assert isinstance(value(), int)\n"
    )
    _run("git", "add", ".", cwd=tmp_path)
    _run("git", "commit", "-m", "base", cwd=tmp_path)
    base = _run("git", "rev-parse", "HEAD", cwd=tmp_path).stdout.strip()
    (tmp_path / "value.py").write_text("def value():\n    return 2\n")
    patch = _run("git", "diff", "--", "value.py", cwd=tmp_path).stdout
    with (tmp_path / "test_value.py").open("a") as f:
        f.write("\ndef test_fixed():\n    assert value() == 2\n")
    test_patch = _run("git", "diff", "--", "test_value.py", cwd=tmp_path).stdout
    _run("git", "reset", "--hard", base, cwd=tmp_path)
    return tmp_path, base, patch, test_patch


def _assert_removed(containers, snapshots):
    assert all(_run("docker", "inspect", cid, check=False).returncode for cid in containers)
    assert all(_run("docker", "image", "inspect", tag, check=False).returncode for tag in snapshots)


def test_fresh_stages_isolate_files_and_processes(image, candidate):
    directory, *_ = candidate
    with DockerSandbox.start(image, directory) as anchor:
        assert anchor.exec("echo prepared > /var/tmp/r2e-prepared").ok
        host = validate._StageHost(anchor, fresh=True)
        containers, snapshots = [], []
        try:
            first = host.stage()
            containers.append(first.container_id)
            snapshots.append(host.image)
            assert first.exec(
                "echo dirty > /var/tmp/r2e-dirty; nohup sleep 9876 >/dev/null 2>&1 &"
            ).ok
            process_check = (
                'python -c "from pathlib import Path; '
                "print(any(p.read_bytes() == b'sleep\\x009876\\x00' "
                "for p in Path('/proc').glob('[0-9]*/cmdline') if p.exists()))\""
            )
            process = first.exec(process_check)
            assert process.ok and process.stdout.strip() == "True"
            second = host.stage()
            containers.append(second.container_id)
            assert second.exec("test -f /var/tmp/r2e-prepared && test ! -e /var/tmp/r2e-dirty").ok
            process = second.exec(process_check)
            assert process.ok and process.stdout.strip() == "False"
            assert anchor.exec("test ! -e /var/tmp/r2e-dirty").ok
        finally:
            host.close()
        _assert_removed(containers, snapshots)


def test_fresh_and_shared_validation_have_the_same_evidence(image, candidate, monkeypatch):
    directory, base, patch, test_patch = candidate
    containers, snapshots = [], []
    start, commit = DockerSandbox.start, DockerSandbox.commit

    def track_start(*args, **kwargs):
        sandbox = start(*args, **kwargs)
        containers.append(sandbox.container_id)
        return sandbox

    def track_commit(self, tag, **kwargs):
        snapshots.append(tag)
        return commit(self, tag, **kwargs)

    monkeypatch.setattr(DockerSandbox, "start", track_start)
    monkeypatch.setattr(DockerSandbox, "commit", track_commit)
    outcomes = []
    for fresh in (False, True):
        with DockerSandbox.start(image, directory) as anchor:
            outcomes.append(
                validate.validate_pr(
                    sandbox=anchor,
                    base_commit=base,
                    patch=patch,
                    test_patch=test_patch,
                    test_cmds=["python -m pytest -v test_value.py"],
                    language="python",
                    timeout=60,
                    fresh_stages=fresh,
                )
            )
    for outcome in outcomes:
        assert outcome.status == "verified", outcome
        assert outcome.fail_to_pass == ["test_value.py::test_fixed"]
        assert outcome.pass_to_pass == ["test_value.py::test_integer"]
        assert outcome.flaky == []
        assert outcome.mutants is not None
    assert len(snapshots) == 1
    assert len(containers) == 2 + 1 + validate.POST_FIX_RUNS + 1
    _assert_removed(containers, snapshots)


@pytest.mark.parametrize("fail", [False, True])
def test_rejection_and_exception_remove_snapshot_and_stages(image, candidate, monkeypatch, fail):
    directory, base, patch, test_patch = candidate
    hosts = []
    stage = validate._StageHost.stage

    def record(self):
        sandbox = stage(self)
        hosts.append((sandbox.container_id, self.image))
        return sandbox

    monkeypatch.setattr(validate._StageHost, "stage", record)
    if fail:

        def broken_upload(*args, **kwargs):
            raise ValueError("upload failed")

        monkeypatch.setattr(validate, "_stage", broken_upload)
    with DockerSandbox.start(image, directory) as anchor:
        kwargs = dict(
            sandbox=anchor,
            base_commit=base,
            patch=patch,
            test_patch=test_patch,
            test_cmds=["false"],
            language="python",
            timeout=60,
            fresh_stages=True,
        )
        if fail:
            with pytest.raises(ValueError, match="upload failed"):
                validate.validate_pr(**kwargs)
        else:
            assert validate.validate_pr(**kwargs).status == "failed"
        assert anchor.exec("true").ok
    assert hosts
    _assert_removed([cid for cid, _ in hosts], {tag for _, tag in hosts})
