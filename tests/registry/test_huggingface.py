"""Hub publishing from a native task through the HF metadata and OCI protocols."""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from repo2rlenv.bootstrap import runner
from repo2rlenv.bootstrap.docker import ExecResult
from repo2rlenv.cli import _run_check_auth
from repo2rlenv.hub import push_to_hub
from repo2rlenv.registry import RegistryKind, classify_host, probe, push
from repo2rlenv.registry.huggingface import ContainerRepo, container_id, image_tag
from repo2rlenv.registry.integration import hub_image_target, prepare_dataset_for_push
from repo2rlenv.registry.push import PushError
from repo2rlenv.spec.input import AuthSpec, BootstrapSpec, LLMSpec, RepoSpec
from tests.registry.test_integration import _write_runtime_task

NAME = "my-org/dataset"
REGISTRY = f"cr.hf.co/{NAME}"
METADATA = f"https://huggingface.co/api/containers/{NAME}"
OCI = f"https://cr.hf.co/v2/{NAME}"
TOKEN = "https://huggingface.co/api/registry/token"
DIGEST = "sha256:" + "a" * 64
PIN = f"{REGISTRY}@{DIGEST}"
LOCAL = "local/r2e-bootstrap/acme__x:1234567890ab"
SECRET = "mock-hf-token"


@pytest.fixture
def http(monkeypatch):
    request = Mock()
    monkeypatch.setattr(probe, "_http_request", request)
    monkeypatch.setattr(push, "_run", Mock(side_effect=AssertionError("unexpected Docker command")))
    monkeypatch.setattr(
        "repo2rlenv.registry.integration.discover_logged_in_registries",
        Mock(side_effect=AssertionError("unexpected Docker discovery")),
    )
    return request


def metadata(private=False):
    return 200, {}, json.dumps({"id": NAME, "private": private}).encode()


GRANT = (200, {}, b'{"token":"registry-bearer"}')
HEAD = (200, {"docker-content-digest": DIGEST}, b"")
MISSING = (404, {}, b"")


@pytest.mark.parametrize(
    "target",
    [
        "cr.hf.co",
        "cr.hf.co/org",
        "cr.hf.co/A/b",
        "cr.hf.co/a/b:latest",
        "cr.hf.co/a/b/c",
        "cr.hf.co/../b",
        "cr.hf.co/a/b?other",
    ],
)
def test_reject_invalid_container_targets(target):
    with pytest.raises(PushError):
        container_id(target)


def test_target_selection(tmp_path):
    assert container_id(REGISTRY) == NAME
    assert classify_host("cr.hf.co") == RegistryKind.HUGGING_FACE
    assert classify_host("cr.hf.co.example.org") == RegistryKind.OTHER
    assert container_id("cr.hf.co.example.org/a/b") is None
    assert hub_image_target(tmp_path, NAME, None) is None
    _write_runtime_task(tmp_path, "a", bootstrap_ref=LOCAL)
    assert hub_image_target(tmp_path, NAME.upper(), None) == REGISTRY
    assert hub_image_target(tmp_path, NAME, "ghcr.io/org") == "ghcr.io/org"
    assert image_tag(NAME, LOCAL) != image_tag(NAME, LOCAL + "__other")
    assert SECRET not in repr(ContainerRepo(NAME, SECRET))


def test_default_push_creates_matching_private_container_and_pins_once(tmp_path, monkeypatch, http):
    tasks = [_write_runtime_task(tmp_path, name, bootstrap_ref=LOCAL) for name in ("a", "b")]
    api = Mock()
    api.dataset_info.return_value.private = True  # Existing private dataset, no --private.
    api.upload_folder.return_value.oid = "commit"
    monkeypatch.setattr("huggingface_hub.HfApi", lambda **kw: api)
    monkeypatch.setattr("repo2rlenv.hub.resolve_hf_token", lambda auth: SECRET)
    http.side_effect = [MISSING, (201, {}, b""), metadata(True), GRANT, HEAD]
    configs = []
    tag = image_tag(NAME, LOCAL)

    def docker(args, **kw):
        assert SECRET not in " ".join(args)
        if args[1] == "tag":
            assert args == ["docker", "tag", LOCAL, tag]
        else:
            assert args[1] == "--config" and args[3:] == ["push", tag]
            path = Path(args[2]) / "config.json"
            configs.append(path)
            creds = json.loads(path.read_text())["auths"]["cr.hf.co"]
            assert base64.b64decode(creds["auth"]) == f"oauth2:{SECRET}".encode()
            if os.name != "nt":
                assert path.stat().st_mode & 0o077 == 0
        return subprocess.CompletedProcess(args, 0, f"digest: {DIGEST}", "")

    monkeypatch.setattr(push, "_run", docker)
    push_to_hub(tmp_path, "My-Org/Dataset", AuthSpec())
    assert len(configs) == 1 and not configs[0].exists()
    assert http.call_args_list[1].args == ("POST", METADATA)
    assert json.loads(http.call_args_list[1].kwargs["body"]) == {"private": True}
    assert http.call_args_list[-1].args == ("HEAD", f"{OCI}/manifests/{tag.split(':')[1]}")
    for task in tasks:
        assert f"FROM {PIN}" in (task / "environment/Dockerfile").read_text()
        info = tomllib.loads((task / "task.toml").read_text())["metadata"]["repo2env"]
        assert info["pr_runtime"]["bootstrap_image"] == PIN
        assert info["reproducibility"]["image_tag"] == tag
        assert info["reproducibility"]["image_visibility"] == "private"
    # A re-push checks the pinned digest without re-tagging, creating or pushing.
    http.reset_mock()
    http.side_effect = [metadata(True), GRANT, HEAD]
    push_to_hub(tmp_path, "My-Org/Dataset", AuthSpec())
    assert len(configs) == 1
    assert http.call_args.args == ("HEAD", f"{OCI}/manifests/{DIGEST}")
    info = tomllib.loads((tasks[0] / "task.toml").read_text())["metadata"]["repo2env"]
    assert info["reproducibility"]["image_tag"] == tag


@pytest.mark.parametrize(
    "response",
    [
        [metadata(True)],
        [MISSING],
        [(403, {}, b"")],
        [metadata(), GRANT, MISSING],
        [metadata(), GRANT, (200, {}, b"")],
    ],
)
def test_skip_validates_visibility_existence_and_digest_without_writes(tmp_path, http, response):
    task = _write_runtime_task(tmp_path, "a", bootstrap_ref=LOCAL)
    http.side_effect = response
    with pytest.raises(PushError):
        prepare_dataset_for_push(
            tmp_path,
            hf_owner="owner",
            hf_token=SECRET,
            image_registry=REGISTRY,
            create_container=True,
            skip_image_push=True,
        )
    assert all(c.args[0] in ("GET", "HEAD") for c in http.call_args_list)
    assert LOCAL in (task / "environment/Dockerfile").read_text()


def test_concurrent_creation_does_not_expose_private_image(tmp_path, http):
    _write_runtime_task(tmp_path, "a", bootstrap_ref=LOCAL)
    http.side_effect = [MISSING, (409, {}, b""), metadata(False)]
    with pytest.raises(PushError, match="expected private"):
        prepare_dataset_for_push(
            tmp_path,
            hf_owner="owner",
            hf_token=SECRET,
            image_registry=REGISTRY,
            create_container=True,
            dataset_is_private=True,
        )


def test_check_auth_probes_the_real_repo_and_cancels(http, monkeypatch, capsys):
    monkeypatch.setattr("repo2rlenv.auth.resolve_hf_token", lambda auth: SECRET)
    http.side_effect = [
        metadata(),
        GRANT,
        MISSING,
        (202, {"location": "/session"}, b""),
        (204, {}, b""),
    ]
    args = argparse.Namespace(dataset="hf://My-Org/Dataset", json=True, fast=False)
    assert _run_check_auth(args) == 0
    output = capsys.readouterr().out
    assert SECRET not in output
    assert json.loads(output)["registries"][0]["is_pushable"]
    assert http.call_args_list[1].args == (
        "GET",
        f"{TOKEN}?service=https://cr.hf.co&scope=repository:{NAME}:pull,push",
    )
    assert http.call_args_list[-2].args == ("POST", f"{OCI}/blobs/uploads/")
    assert http.call_args.args == ("DELETE", "https://cr.hf.co/session")


def test_bootstrap_user_dockerfile_uses_one_repository(tmp_path, monkeypatch, http):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12")
    monkeypatch.setattr(runner, "is_docker_available", lambda: True)
    monkeypatch.setattr(runner, "resolve_repo_token", lambda *a: None)
    monkeypatch.setattr(runner, "resolve_hf_token", lambda auth: SECRET)
    monkeypatch.setattr(runner, "_shallow_clone_at_ref", lambda url, ref, token, path: path.mkdir())
    monkeypatch.setattr(runner, "_resolve_head_sha", lambda path: "b" * 40)
    monkeypatch.setattr(runner, "_run", Mock(return_value=ExecResult(0, "id", "", 0.0)))
    publish = Mock(return_value=PIN)
    monkeypatch.setattr(ContainerRepo, "publish", publish)
    http.side_effect = [metadata()]
    result = runner.ensure_bootstrap(
        RepoSpec(url="owner/name", access="public"),
        BootstrapSpec(
            user_dockerfile=dockerfile, cache_dir=tmp_path / "cache", image_registry=REGISTRY
        ),
        LLMSpec(provider="anthropic", model="test"),
    )
    assert result.image_digest == PIN and result.pushed_to_registry
    assert result.image_tag.startswith(REGISTRY + ":owner-name-")
    publish.assert_called_once_with(result.image_tag, result.image_tag)


def test_explicit_missing_container_is_not_created_or_replaced(tmp_path, http):
    _write_runtime_task(tmp_path, "a", bootstrap_ref=LOCAL)
    http.side_effect = [MISSING]
    with pytest.raises(PushError, match="Cannot access"):
        prepare_dataset_for_push(
            tmp_path, hf_owner="owner", hf_token=SECRET, image_registry=REGISTRY
        )
    assert http.call_count == 1


def test_skip_push_checks_every_image_before_writing(tmp_path, http):
    first = _write_runtime_task(tmp_path, "a", bootstrap_ref=LOCAL)
    _write_runtime_task(tmp_path, "b", bootstrap_ref=LOCAL + "__other")
    http.side_effect = [metadata(), GRANT, HEAD, GRANT, MISSING]
    with pytest.raises(PushError, match="Cannot pin"):
        prepare_dataset_for_push(
            tmp_path, hf_owner="owner", image_registry=REGISTRY, skip_image_push=True
        )
    assert LOCAL in (first / "environment/Dockerfile").read_text()


def test_mixed_public_and_pinned_bases_only_resolve_hf(tmp_path, http):
    public = _write_runtime_task(tmp_path, "a", bootstrap_ref="python:3.12-slim")
    _write_runtime_task(tmp_path, "b", bootstrap_ref=PIN)
    http.side_effect = [metadata(), GRANT, HEAD]
    target = hub_image_target(tmp_path, "elsewhere/example", None)
    assert target == REGISTRY
    result = prepare_dataset_for_push(tmp_path, hf_owner="elsewhere", image_registry=target)
    assert result.image_digest == PIN and not result.image_pushed
    assert "FROM python:3.12-slim" in (public / "environment/Dockerfile").read_text()
    assert 'mode = "inline_dockerfile"' in (public / "task.toml").read_text()


def test_reject_wrong_digest_or_other_repository(http):
    repo = ContainerRepo(NAME, None)
    with pytest.raises(PushError, match="Expected a tag"):
        repo.resolve("cr.hf.co/other/image:tag")
    http.assert_not_called()
    http.side_effect = [GRANT, HEAD]
    with pytest.raises(PushError, match="does not match"):
        repo.resolve(REGISTRY + "@sha256:" + "e" * 64)


def test_push_failure_cleans_isolated_credentials(monkeypatch, tmp_path, http):
    from repo2rlenv.registry.huggingface import _configure_docker

    ctx = tmp_path / "docker"
    ctx.mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(ctx))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    existing = ctx / "config.json"
    existing.write_text('{"auths":{"example.org":{"auth":"private"}}}')
    tmp = tmp_path / "temporary"
    tmp.mkdir()
    _configure_docker(tmp, SECRET)
    assert "example.org" not in (tmp / "config.json").read_text()
    docker = Mock(return_value=subprocess.CompletedProcess(["docker"], 1, "", SECRET))
    monkeypatch.setattr(push, "_run", docker)
    repo = ContainerRepo(NAME, SECRET)
    tag = image_tag(NAME, LOCAL)
    with pytest.raises(PushError) as err:
        repo.publish(tag, tag)
    assert SECRET not in str(err.value)
    assert not Path(docker.call_args.args[0][2]).exists()
    assert json.loads(existing.read_text()) == {"auths": {"example.org": {"auth": "private"}}}


@pytest.mark.skipif(
    os.name == "nt", reason="symlinking Docker contexts can require Windows privileges"
)
def test_push_preserves_active_context(monkeypatch, tmp_path):
    from repo2rlenv.registry.huggingface import _configure_docker

    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    (tmp_path / "config.json").write_text('{"currentContext":"remote"}')
    (tmp_path / "contexts").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    _configure_docker(out, SECRET)
    assert (out / "contexts").samefile(tmp_path / "contexts")
    assert json.loads((out / "config.json").read_text())["currentContext"] == "remote"


def test_private_source_stops_before_bootstrap_on_public_container(monkeypatch, http):
    monkeypatch.setattr(runner, "is_docker_available", lambda: True)
    monkeypatch.setattr(runner, "resolve_repo_token", lambda *a: "fake")
    monkeypatch.setattr(runner, "resolve_hf_token", lambda auth: SECRET)
    http.side_effect = [metadata()]
    with pytest.raises(runner.BootstrapError, match="private source"):
        runner.ensure_bootstrap(
            RepoSpec(url="owner/name", access="private"),
            BootstrapSpec(image_registry=REGISTRY),
            LLMSpec(provider="anthropic", model="test"),
        )
