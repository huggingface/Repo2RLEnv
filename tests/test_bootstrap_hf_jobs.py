"""Exercise HF Jobs bootstrap with a real Git commit and no paid service calls."""

from __future__ import annotations

import json
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from huggingface_hub import HfApi
from pydantic import ValidationError

from repo2rlenv.bootstrap import ensure_bootstrap, hf_jobs
from repo2rlenv.bootstrap.runner import BootstrapError
from repo2rlenv.cli import _apply_bootstrap_opts, main
from repo2rlenv.registry.huggingface import ContainerRepo
from repo2rlenv.spec.input import BootstrapSpec, RepoSpec

TOKEN = "hf_fake_token_do_not_forward"
DESTINATION = "cr.hf.co/team/r2e-bootstrap-local-source"
DIGEST = DESTINATION + "@sha256:" + "1" * 64


def _git(root: Path, *args: str):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "value.txt").write_text("committed")
    (root / ".env").write_text(TOKEN)
    (root / "Dockerfile").write_text("FROM ignored")
    _git(root, "add", "-f", "value.txt", ".env", "Dockerfile")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "base",
    )
    (root / "value.txt").write_text("working tree change")
    (root / "scratch").write_text("not tracked")
    recipe = tmp_path / "chosen.Dockerfile"
    recipe.write_text("FROM python:3.12-slim\nCOPY value.txt /value.txt\n")
    return RepoSpec(url=str(root)), BootstrapSpec(
        provider="hf-jobs", user_dockerfile=recipe, cache_dir=tmp_path / "cache"
    )


@pytest.fixture
def api(monkeypatch):
    fake = Mock(spec=HfApi)
    fake.whoami.return_value = {"name": "Team"}
    fake.bucket_info.return_value.private = True
    fake.run_job.side_effect = [SimpleNamespace(id=f"job-{i}") for i in range(10)]
    fake.wait_for_job.return_value.status.stage = "COMPLETED"
    monkeypatch.setattr(hf_jobs, "HfApi", lambda **kwargs: fake)
    monkeypatch.setattr(hf_jobs, "resolve_hf_token", lambda auth: TOKEN)
    monkeypatch.setattr(ContainerRepo, "visibility", Mock(return_value="private"))
    monkeypatch.setattr(ContainerRepo, "check", Mock(return_value=SimpleNamespace(can_write=True)))
    monkeypatch.setattr(ContainerRepo, "resolve", Mock(return_value=DIGEST))
    monkeypatch.setattr(
        "repo2rlenv.bootstrap.runner.is_docker_available",
        Mock(side_effect=AssertionError("unexpected Docker access")),
    )
    monkeypatch.setattr(
        "repo2rlenv.llm.check_provider", Mock(side_effect=AssertionError("unexpected model call"))
    )
    return fake


def test_remote_build_stages_only_commit_and_checks_digest(source, api):
    repo, spec = source
    spec.smoke_command = "test -s /value.txt"
    spec.hf_flavor = "cpu-upgrade"

    def inspect(bucket, *, add):
        assert bucket.startswith("Team/r2e-source-")
        assert len(add) == 1
        path, key = add[0]
        assert key == "context.tar.gz"
        with tarfile.open(path, mode="r:gz") as archive:
            assert set(archive.getnames()) == {"Dockerfile", "value.txt"}
            assert archive.extractfile("value.txt").read() == b"committed"
            assert archive.extractfile("Dockerfile").read() == spec.user_dockerfile.read_bytes()

    api.batch_bucket_files.side_effect = inspect
    result = ensure_bootstrap(repo, spec)
    assert result.image_tag.startswith(DESTINATION + ":")
    assert result.verify_passed and result.smoke_passed and result.pushed_to_registry
    assert result.image_digest == DIGEST
    assert result.test_cmds == []  # Smoke commands must never become the task verifier.
    bucket = api.create_bucket.call_args.args[0]
    api.create_bucket.assert_called_once_with(bucket, visibility="private", exist_ok=False)
    api.delete_bucket.assert_called_once_with(bucket)
    build, smoke = [c.kwargs for c in api.run_job.call_args_list]
    assert build["image"] == hf_jobs.BUILDER and "@sha256:" in build["image"]
    assert f"--destination={result.image_tag}" in build["command"]
    assert "--context=tar:///r2e-source/context.tar.gz" in build["command"]
    assert [v.to_dict() for v in build["volumes"]] == [
        {"type": "bucket", "source": bucket, "mountPath": "/r2e-source", "readOnly": True},
        {
            "type": "container-creds",
            "source": DESTINATION.split("/", 1)[1],
            "mountPath": "/kaniko/.docker",
            "readOnly": False,
        },
    ]
    assert smoke["image"] == DIGEST
    assert smoke["command"] == ["/bin/sh", "-ec", spec.smoke_command]
    assert "volumes" not in smoke
    assert 0 < smoke["timeout"] <= build["timeout"] <= spec.max_seconds
    assert all(j["attempts"] == 1 and j["flavor"] == spec.hf_flavor for j in (build, smoke))
    assert TOKEN not in repr(api.mock_calls)
    receipt = next(spec.cache_dir.rglob("hf-*.json"))
    data = json.loads(receipt.read_text())
    assert data["state"] == "completed" and data["smoke_job"] == "job-1"
    assert all(
        TOKEN not in p.read_text() and spec.smoke_command not in p.read_text()
        for p in spec.cache_dir.rglob("*.json")
    )


def test_cache_is_scoped_and_revalidates_digest(source, api):
    repo, spec = source
    first = ensure_bootstrap(repo, spec)
    assert not first.verify_passed and not first.smoke_passed
    assert ensure_bootstrap(repo, spec) == first
    assert api.run_job.call_count == 1
    ContainerRepo.resolve.assert_called_with(DIGEST)
    spec.user_dockerfile.write_text("FROM python:3.13\n")
    second = ensure_bootstrap(repo, spec)
    assert first.image_tag != second.image_tag
    assert ensure_bootstrap(repo, spec, force=True).image_tag != second.image_tag
    assert api.run_job.call_count == 3


@pytest.mark.parametrize("failure", ["upload", "submit", "wait", "stage", "resolve", "smoke"])
def test_fails_closed_cleans_up_and_avoids_duplicate_jobs(source, api, failure):
    repo, spec = source
    if failure == "upload":
        api.batch_bucket_files.side_effect = ValueError(TOKEN)
    elif failure == "submit":
        api.run_job.side_effect = ConnectionError(TOKEN)
    elif failure == "wait":
        api.wait_for_job.side_effect = TimeoutError(TOKEN)
    elif failure == "stage":
        api.wait_for_job.return_value.status.stage = "ERROR"
    elif failure == "resolve":
        ContainerRepo.resolve.side_effect = ConnectionError(TOKEN)
    else:
        spec.smoke_command = "exit 1"
        api.wait_for_job.side_effect = [Mock(status=Mock(stage=s)) for s in ("COMPLETED", "ERROR")]
    with pytest.raises(BootstrapError) as error:
        ensure_bootstrap(repo, spec)
    assert TOKEN not in str(error.value)
    assert not list(spec.cache_dir.rglob("bootstrap.json"))
    api.delete_bucket.assert_called_once()
    if failure == "wait":
        api.cancel_job.assert_called_once_with(job_id="job-0", namespace="Team")
    if failure in {"submit", "wait", "resolve"}:
        with pytest.raises(BootstrapError, match="previous HF Job"):
            ensure_bootstrap(repo, spec)
        assert api.run_job.call_count == 1


def test_never_reuse_or_delete_a_bucket_we_did_not_create(source, api):
    api.create_bucket.side_effect = RuntimeError("conflict")
    with pytest.raises(BootstrapError):
        ensure_bootstrap(*source)
    api.batch_bucket_files.assert_not_called()
    api.run_job.assert_not_called()
    api.delete_bucket.assert_not_called()


def test_private_bucket_required_before_data_moves(source, api):
    api.bucket_info.return_value.private = False
    with pytest.raises(BootstrapError, match="private bucket"):
        ensure_bootstrap(*source)
    api.batch_bucket_files.assert_not_called()
    api.run_job.assert_not_called()
    api.delete_bucket.assert_called_once()


def test_public_requires_explicit_target_and_source(source, api):
    repo, spec = source
    ContainerRepo.visibility.return_value = "public"
    with pytest.raises(BootstrapError, match="private HF container"):
        ensure_bootstrap(repo, spec)
    api.create_bucket.assert_not_called()
    spec.image_registry = DESTINATION
    with pytest.raises(BootstrapError, match="private HF container"):
        ensure_bootstrap(repo, spec)
    repo.access = "public"
    assert ensure_bootstrap(repo, spec).pushed_to_registry
    ContainerRepo.visibility.assert_called_with(create_private=None)


def test_cli_no_llm_no_local_build(source, api, capsys):
    repo, spec = source
    assert (
        main(
            [
                "--no-ui",
                "bootstrap",
                "--repo",
                repo.url,
                "--provider",
                "hf-jobs",
                "--dockerfile",
                str(spec.user_dockerfile),
                "--cache-dir",
                str(spec.cache_dir),
                "--hf-namespace",
                "team",
                "--hf-flavor",
                "cpu-basic",
                "--smoke-command",
                "test -s /value.txt",
            ]
        )
        == 0
    )
    assert api.run_job.call_count == 2
    api.whoami.assert_not_called()
    output = capsys.readouterr()
    assert "job-0" in output.out + output.err
    assert TOKEN not in output.out + output.err


def test_option_order_is_independent(source):
    _, spec = source
    flags = ["provider=hf-jobs", f"user_dockerfile={spec.user_dockerfile}", "hf_namespace=team"]
    assert _apply_bootstrap_opts(BootstrapSpec(), flags) == _apply_bootstrap_opts(
        BootstrapSpec(), list(reversed(flags))
    )


@pytest.mark.parametrize(
    "args",
    [
        {"provider": "hf-jobs"},
        {"provider": "hf-jobs", "user_dockerfile": "file", "image_registry": "ghcr.io/x"},
        {"provider": "hf-jobs", "user_dockerfile": "file", "platform": "linux/arm64"},
        {"provider": "hf-jobs", "user_dockerfile": "file", "max_seconds": 0},
        {"provider": "docker", "hf_flavor": "cpu-basic"},
    ],
)
def test_incompatible_combinations(args):
    with pytest.raises(ValidationError):
        BootstrapSpec(**args)


def test_sdk_serializes_native_job_without_token_in_payload(monkeypatch, tmp_path):
    """Use the installed Hub SDK and intercept its last HTTP hop."""
    import httpx

    payloads = []

    def request(req):
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        assert req.url.path == "/api/jobs/Team"
        payloads.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "id": "id-0",
                "owner": {"id": "1", "name": "Team", "type": "org"},
                "status": {"stage": "COMPLETED"},
            },
        )

    client = HfApi(endpoint="https://huggingface.co", token=TOKEN)
    monkeypatch.setattr(
        client, "wait_for_job", Mock(return_value=Mock(status=Mock(stage="COMPLETED")))
    )
    with httpx.Client(transport=httpx.MockTransport(request)) as http:
        monkeypatch.setattr("huggingface_hub.hf_api.get_session", lambda: http)
        run = hf_jobs._Run(client, tmp_path / "hf-1234.json", "Team", "cpu-basic", None)
        run.execute(
            "build",
            hf_jobs.time.monotonic() + 180,
            **hf_jobs._build_args("Team/context", "team/image", "cr.hf.co/team/image:1"),
        )
    (payload,) = payloads
    assert payload["dockerImage"] == hf_jobs.BUILDER
    assert payload["volumes"][1]["type"] == "container-creds"
    assert payload["volumes"][0]["readOnly"] is True
    assert payload["attempts"] == 1 and 0 < payload["timeoutSeconds"] <= 180
    assert TOKEN not in json.dumps(payload)


def test_hf_job_preflight_before_paid_work(api, source, monkeypatch):
    repo, spec = source
    monkeypatch.setattr(hf_jobs, "resolve_hf_token", lambda auth: None)
    with pytest.raises(BootstrapError, match="HF_TOKEN"):
        ensure_bootstrap(repo, spec)
    assert not api.mock_calls


def test_no_job_or_source_upload_without_registry_write_access(source, api):
    ContainerRepo.check.return_value.can_write = False
    with pytest.raises(BootstrapError, match="write access"):
        ensure_bootstrap(*source)
    api.create_bucket.assert_not_called()
    api.run_job.assert_not_called()


def test_generate_reuses_pinned_image_and_preflights_validation(source, api, monkeypatch, tmp_path):
    from repo2rlenv.bootstrap.docker import DockerSandbox
    from repo2rlenv.pipelines.base import PipelineResult
    from repo2rlenv.pipelines.commit_runtime import CommitRuntimePipeline

    repo, spec = source
    args = [
        "--no-ui",
        "generate",
        "--repo",
        repo.url,
        "--pipeline",
        "commit_runtime",
        "--out",
        str(tmp_path / "tasks"),
        "--bootstrap-opt",
        "provider=hf-jobs",
        "--bootstrap-opt",
        f"user_dockerfile={spec.user_dockerfile}",
        "--bootstrap-opt",
        f"cache_dir={spec.cache_dir}",
        "--pipeline-opt",
        'test_cmds=["python -m pytest -q"]',
    ]
    docker = Mock(return_value=False)
    monkeypatch.setattr("repo2rlenv.bootstrap.docker.is_docker_available", docker)
    assert main(args) == 2
    api.run_job.assert_not_called()

    def validate(pipeline, out_dir):
        assert pipeline.input.bootstrap.provider == "hf-jobs"
        assert pipeline._test_cmds() == ["python -m pytest -q"]
        pipeline._start_validation_sandbox()
        return PipelineResult(1, 1, 0, out_dir, {})

    docker.return_value = True
    monkeypatch.setattr(CommitRuntimePipeline, "run", validate)
    start = Mock()
    monkeypatch.setattr(DockerSandbox, "start", start)
    ensure_bootstrap(repo, spec)
    assert main(args) == 0
    api.run_job.assert_called_once()
    assert start.call_args.kwargs["base_image"] == DIGEST
