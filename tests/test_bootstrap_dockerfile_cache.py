from __future__ import annotations

from pathlib import Path

from repo2rlenv.bootstrap import runner
from repo2rlenv.bootstrap.docker import ExecResult
from repo2rlenv.spec.input import BootstrapSpec, RepoSpec


def test_editing_dockerfile_in_place_invalidates_cached_image(tmp_path: Path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    repo = RepoSpec(url="owner/name", access="public")
    spec = BootstrapSpec(user_dockerfile=dockerfile, cache_dir=tmp_path / "cache")
    builds = []

    def run(args, **kwargs):
        if args[:2] == ["docker", "build"]:
            builds.append((Path(args[-1]) / "Dockerfile").read_bytes())
        return ExecResult(0, f"image-{len(builds)}", "", 0.0)

    monkeypatch.setattr(runner, "is_docker_available", lambda: True)
    monkeypatch.setattr(runner, "resolve_repo_token", lambda *args: None)
    monkeypatch.setattr(runner, "_shallow_clone_at_ref", lambda url, ref, token, path: path.mkdir())
    monkeypatch.setattr(runner, "_resolve_head_sha", lambda path: "a" * 40)
    monkeypatch.setattr(runner, "_run", run)

    original = b"FROM python:3.12\n"
    edited = b"FROM python:3.13\n"
    dockerfile.write_bytes(original)
    first = runner.ensure_bootstrap(repo, spec)
    dockerfile.write_bytes(edited)
    second = runner.ensure_bootstrap(repo, spec)
    dockerfile.write_bytes(original)
    restored = runner.ensure_bootstrap(repo, spec)

    assert builds == [original, edited]
    assert second.image_tag != first.image_tag
    assert restored.image_digest == first.image_digest
