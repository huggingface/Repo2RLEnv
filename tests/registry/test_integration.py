"""Integration tests for `registry.integration.prepare_dataset_for_push`.

We stub the probe + push primitives and verify:
  - The right mode is selected given (probe results, flags).
  - environment/Dockerfile and task.toml get rewritten in-place.
  - The reproducibility subtable is populated correctly.
  - 1-image-per-dataset enforcement.
  - pr_diff (text-only) datasets skip the image step.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from repo2rlenv.registry import integration as integ
from repo2rlenv.registry.auth import (
    RegistryKind,
)
from repo2rlenv.registry.integration import (
    _bootstrap_image_refs,
    _list_task_dirs,
    _parse_local_tag,
    _rewrite_dockerfile_from,
    prepare_dataset_for_push,
)
from repo2rlenv.registry.probe import ProbeResult


def _write_runtime_task(
    root: Path,
    name: str,
    *,
    bootstrap_ref: str,
    pipeline: str = "pr_runtime",
    repo: str = "pallets/click",
) -> Path:
    task_dir = root / name
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        f"""version = "1.0"

[task]
name = "{name}"
org = "test"
description = "test task"

[metadata.repo2env]
spec_version = "0.1.0"
pipeline = "{pipeline}"
repo = "{repo}"
ref = "abc123"

[metadata.repo2env.{pipeline}]
bootstrap_image = "{bootstrap_ref}"
""",
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("do it", encoding="utf-8")
    sol = task_dir / "solution"
    sol.mkdir()
    (sol / "patch.diff").write_text("", encoding="utf-8")
    env = task_dir / "environment"
    env.mkdir()
    (env / "Dockerfile").write_text(
        f"FROM {bootstrap_ref}\nWORKDIR /workspace\nRUN echo hi\n",
        encoding="utf-8",
    )
    tests = task_dir / "tests"
    tests.mkdir()
    (tests / "test.sh").write_text("#!/bin/bash\ntrue\n", encoding="utf-8")
    return task_dir


def _write_text_only_task(root: Path, name: str) -> Path:
    """pr_diff-shape task — no environment/ dir."""
    task_dir = root / name
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        f"""version = "1.0"

[task]
name = "{name}"
org = "test"
description = "test task"

[metadata.repo2env]
spec_version = "0.1.0"
pipeline = "pr_diff"
repo = "pallets/click"
""",
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("do it", encoding="utf-8")
    sol = task_dir / "solution"
    sol.mkdir()
    (sol / "patch.diff").write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
    return task_dir


def _make_pushable_probe(
    host: str = "ghcr.io", kind: RegistryKind = RegistryKind.GHCR
) -> ProbeResult:
    return ProbeResult(
        host=host,
        kind=kind,
        namespace="testorg",
        levels_checked=(1, 2, 3, 4),
        reachable=True,
        authenticated=True,
        can_read=True,
        can_write=True,
    )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class TestHelpers:
    def test_parse_local_tag(self) -> None:
        owner, name, sha = _parse_local_tag("local/r2e-bootstrap/pallets__click:a1b2c3d4e5f6")
        assert owner == "pallets"
        assert name == "click"
        assert sha == "a1b2c3d4e5f6"

    def test_parse_local_tag_with_opts(self) -> None:
        _owner, _name, sha = _parse_local_tag(
            "local/r2e-bootstrap/pallets__click:a1b2c3d4e5f6__01234567"
        )
        assert sha == "a1b2c3d4e5f6"

    def test_parse_local_tag_digest_form(self) -> None:
        """Real-world inputs use the @sha256:... digest form, not :tag."""
        owner, name, sha = _parse_local_tag(
            "local/r2e-bootstrap/pallets__click@sha256:"
            "be4ae3decdbef39ead00d4f5dde6f0dbb644666d82bfa0693ae066e1cc9b467a"
        )
        assert owner == "pallets"
        assert name == "click"
        assert sha == "be4ae3decdbe"
        assert len(sha) == 12  # truncated for OCI tag-length safety

    def test_rewrite_dockerfile_from(self, tmp_path: Path) -> None:
        df = tmp_path / "Dockerfile"
        df.write_text("FROM local/foo:tag\nWORKDIR /x\n", encoding="utf-8")
        changed = _rewrite_dockerfile_from(df, "ghcr.io/u/n@sha256:abc")
        assert changed
        assert df.read_text().startswith("FROM ghcr.io/u/n@sha256:abc")

    def test_list_task_dirs_skips_hidden(self, tmp_path: Path) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/x:1")
        (tmp_path / ".hidden").mkdir()
        (tmp_path / ".hidden" / "task.toml").write_text("ignored")
        out = _list_task_dirs(tmp_path)
        assert len(out) == 1
        assert out[0].name == "task-1"

    def test_list_task_dirs_accepts_nested_tasks_layout(self, tmp_path: Path) -> None:
        tasks = tmp_path / "tasks"
        _write_runtime_task(tasks, "task-2", bootstrap_ref="local/x:1")
        _write_runtime_task(tasks, "task-1", bootstrap_ref="local/x:1")
        (tasks / ".hidden").mkdir()
        (tasks / ".hidden" / "task.toml").write_text("ignored")

        out = _list_task_dirs(tmp_path)

        assert [path.name for path in out] == ["task-1", "task-2"]
        assert all(path.parent == tasks for path in out)

    def test_list_task_dirs_combines_flat_and_nested_layouts(self, tmp_path: Path) -> None:
        _write_runtime_task(tmp_path, "flat", bootstrap_ref="local/x:1")
        _write_runtime_task(tmp_path / "tasks", "nested", bootstrap_ref="local/x:1")

        assert [path.name for path in _list_task_dirs(tmp_path)] == ["flat", "nested"]

    def test_list_task_dirs_rejects_duplicate_task_ids(self, tmp_path: Path) -> None:
        _write_runtime_task(tmp_path, "duplicate", bootstrap_ref="local/x:1")
        _write_runtime_task(tmp_path / "tasks", "duplicate", bootstrap_ref="local/x:1")

        with pytest.raises(RuntimeError, match="duplicate Harbor task 'duplicate'"):
            _list_task_dirs(tmp_path)

    def test_bootstrap_image_refs(self, tmp_path: Path) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:1")
        _write_runtime_task(tmp_path, "task-2", bootstrap_ref="local/r2e:1")
        refs = _bootstrap_image_refs(_list_task_dirs(tmp_path))
        assert {r for r, _ in refs} == {"local/r2e:1"}


# --------------------------------------------------------------------------
# Mode selection
# --------------------------------------------------------------------------


class TestModeSelection:
    """The big one: given probe + flag combinations, the right mode wins."""

    def test_text_only_dataset_skipped(self, tmp_path: Path) -> None:
        _write_text_only_task(tmp_path, "task-1")
        _write_text_only_task(tmp_path, "task-2")
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "local_only"
        assert result.tasks_rewritten == 0

    def test_self_contained_public_base_takes_fast_path(self, tmp_path: Path) -> None:
        """pr_diff-shape Dockerfiles (FROM python:3.12-slim) skip image push
        AND get their reproducibility metadata rewritten to inline_dockerfile
        + public."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="python:3.12-slim")
        _write_runtime_task(tmp_path, "task-2", bootstrap_ref="python:3.12-slim")
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "inline_dockerfile"
        assert result.tasks_rewritten == 2
        assert result.image_visibility == "public"
        assert result.inline_recipe_source == "user_dockerfile"
        # Every task.toml's reproducibility must reflect the new mode.
        for td in (tmp_path / "task-1", tmp_path / "task-2"):
            data = tomllib.loads((td / "task.toml").read_text())
            repro = data["metadata"]["repo2env"]["reproducibility"]
            assert repro["mode"] == "inline_dockerfile"
            assert repro["image_visibility"] == "public"
            assert repro["image_ref"] == "python:3.12-slim"
            assert repro["inline_recipe_source"] == "user_dockerfile"
            assert repro["inline_recipe_sha256"].startswith("sha256:")
            assert repro["inline_recipe_lines"] > 0

    def test_custom_unqualified_image_not_self_contained(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unqualified image that isn't on the public-base allowlist must
        NOT take the fast path. It looks "not local" by the legacy check,
        but the user might have meant a private registry or a hand-built
        image — silently skipping the push would publish a broken dataset.
        Fall through to the normal registry/inline-Dockerfile path instead;
        when no probe + no cached Dockerfile exist we surface a clear error
        instead of silently returning ``mode=local_only``."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="my-bootstrap:latest")
        monkeypatch.setattr(
            integ,
            "_select_verified_registry",
            lambda *a, **kw: (None, None, []),
        )
        # No registry probe + inline path can't find the cached Dockerfile
        # for `my-bootstrap:latest` → raises, which is the desired surfaced
        # failure (vs the old fast path silently returning local_only).
        with pytest.raises(RuntimeError, match="inline mode requires"):
            prepare_dataset_for_push(tmp_path, hf_owner="testorg")

    def test_multi_image_registry_pushes_each_image(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multi-image datasets are supported in REGISTRY mode too: each
        distinct image is pushed and each task is rewritten to ITS digest."""
        _write_runtime_task(
            tmp_path, "task-1", bootstrap_ref="local/r2e-bootstrap/o__a:aaa111aaa111"
        )
        _write_runtime_task(
            tmp_path, "task-2", bootstrap_ref="local/r2e-bootstrap/o__b:bbb222bbb222"
        )
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        # Stub the push to echo a per-image digest derived from the remote ref.
        pushed: list[str] = []

        def fake_push(local_ref, remote_ref, looks_local):
            pushed.append(local_ref)
            return mock.MagicMock(digest=f"{remote_ref}@sha256:deadbeef", pushed=True)

        monkeypatch.setattr(integ, "_do_push", fake_push)
        # The unit test must not make an authenticated package-visibility API call.
        monkeypatch.setattr(
            integ, "ensure_ghcr_visibility", lambda *a, **kw: mock.MagicMock(success=True)
        )
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "registry"
        assert result.tasks_rewritten == 2
        assert len(pushed) == 2  # both distinct images pushed
        # Each task points at a DISTINCT image digest (its own), not a shared one.
        d1 = (tmp_path / "task-1" / "environment" / "Dockerfile").read_text()
        d2 = (tmp_path / "task-2" / "environment" / "Dockerfile").read_text()
        from1 = next(ln for ln in d1.splitlines() if ln.startswith("FROM"))
        from2 = next(ln for ln in d2.splitlines() if ln.startswith("FROM"))
        assert from1 != from2
        assert "@sha256:deadbeef" in from1 and "@sha256:deadbeef" in from2

    def test_multi_image_allowed_in_inline_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multi-repo datasets (one image per repo) publish in inline mode —
        each task bakes its OWN bootstrap recipe."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:imgA")
        _write_runtime_task(tmp_path, "task-2", bootstrap_ref="local/r2e:imgB")
        # Each ref resolves to its own reconstructed recipe.
        monkeypatch.setattr(
            integ,
            "_load_bootstrap_recipe",
            lambda ref: (f"FROM scratch\n# recipe for {ref}\n", "user_dockerfile"),
        )
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg", inline_dockerfile=True)
        assert result.mode == "inline_dockerfile"
        assert result.tasks_rewritten == 2
        # Each task's Dockerfile baked ITS OWN ref's recipe.
        d1 = (tmp_path / "task-1" / "environment" / "Dockerfile").read_text()
        d2 = (tmp_path / "task-2" / "environment" / "Dockerfile").read_text()
        assert "recipe for local/r2e:imgA" in d1
        assert "recipe for local/r2e:imgB" in d2

    def test_registry_mode_selected_when_probe_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")

        # Stub selection to return a pushable GHCR probe
        probe = _make_pushable_probe()

        def fake_select(hf_owner: str, **kwargs: Any) -> Any:
            return (probe, "testorg", [probe])

        monkeypatch.setattr(integ, "_select_verified_registry", fake_select)
        # Stub the push to succeed
        monkeypatch.setattr(
            integ,
            "_do_push",
            lambda local, remote, looks_local: mock.MagicMock(
                digest=f"{remote.rsplit(':', 1)[0]}@sha256:cafe",
                pushed=True,
            ),
        )
        # Stub visibility flip
        monkeypatch.setattr(
            integ,
            "ensure_ghcr_visibility",
            lambda ref, target="public": mock.MagicMock(success=True, error=None, manual_url=None),
        )

        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "registry"
        assert result.tasks_rewritten == 1
        assert result.image_digest and result.image_digest.endswith("@sha256:cafe")
        # Verify Dockerfile got rewritten
        df = tmp_path / "task-1" / "environment" / "Dockerfile"
        assert "@sha256:cafe" in df.read_text()
        # Verify task.toml carries the reproducibility subtable
        toml_data = tomllib.loads((tmp_path / "task-1" / "task.toml").read_text())
        repro = toml_data["metadata"]["repo2env"]["reproducibility"]
        assert repro["mode"] == "registry"
        assert "cafe" in repro["image_ref"]
        assert toml_data["metadata"]["repo2env"]["spec_version"] == "0.2.0"
        # Legacy field also updated
        assert (
            toml_data["metadata"]["repo2env"]["pr_runtime"]["bootstrap_image"] == repro["image_ref"]
        )

    def test_auto_fallback_to_inline_when_no_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(
            tmp_path, "task-1", bootstrap_ref="local/r2e-bootstrap/pallets__click:abc123def456"
        )

        # No registry available
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (None, "testorg", [])
        )

        # Provide a fake bootstrap recipe via the helper
        monkeypatch.setattr(
            integ,
            "_load_bootstrap_recipe",
            lambda local_ref: (
                "FROM python:3.11-slim\nRUN apt-get install -y git\n",
                "agent_replay",
            ),
        )

        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "inline_dockerfile"
        assert result.tasks_rewritten == 1
        assert result.fallback_reason is not None
        assert "registry credentials" in (result.fallback_reason or "")
        # The Dockerfile should now contain the recipe
        df = tmp_path / "task-1" / "environment" / "Dockerfile"
        content = df.read_text()
        assert "python:3.11-slim" in content
        assert "apt-get install -y git" in content
        # And the per-task overlay should still be there (WORKDIR / RUN echo hi)
        assert "WORKDIR /workspace" in content
        # task.toml reflects inline mode
        toml_data = tomllib.loads((tmp_path / "task-1" / "task.toml").read_text())
        repro = toml_data["metadata"]["repo2env"]["reproducibility"]
        assert repro["mode"] == "inline_dockerfile"
        assert repro["inline_recipe_source"] == "agent_replay"
        assert repro["fallback_reason"]

    def test_require_registry_hard_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (None, "testorg", [])
        )
        with pytest.raises(RuntimeError, match="no verified registry"):
            prepare_dataset_for_push(tmp_path, hf_owner="testorg", require_registry=True)

    def test_explicit_inline_flag(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")
        monkeypatch.setattr(
            integ,
            "_load_bootstrap_recipe",
            lambda local_ref: ("FROM python:3.11-slim\n", "user_dockerfile"),
        )
        # Even if a registry IS available, --inline-dockerfile wins
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg", inline_dockerfile=True)
        assert result.mode == "inline_dockerfile"
        assert result.inline_recipe_source == "user_dockerfile"
        # No fallback reason — this was explicit
        assert result.fallback_reason is None

    def test_inline_fails_without_cached_recipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")
        monkeypatch.setattr(integ, "_load_bootstrap_recipe", lambda lr: (None, None))
        with pytest.raises(RuntimeError, match="bootstrap reconstructed Dockerfile"):
            prepare_dataset_for_push(tmp_path, hf_owner="testorg", inline_dockerfile=True)

    def test_visibility_flip_failure_in_default_mode_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        monkeypatch.setattr(
            integ,
            "_do_push",
            lambda local, remote, looks_local: mock.MagicMock(
                digest=f"{remote.rsplit(':', 1)[0]}@sha256:cafe",
                pushed=True,
            ),
        )
        # Visibility flip fails
        monkeypatch.setattr(
            integ,
            "ensure_ghcr_visibility",
            lambda ref, target="public": mock.MagicMock(
                success=False,
                error="not enough perms",
                manual_url="https://github.com/users/testorg/packages/...",
            ),
        )

        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        # Dataset still publishes (registry mode), but with visibility=unknown + warning
        assert result.mode == "registry"
        assert result.image_visibility == "unknown"
        assert result.warnings
        assert "visibility" in result.warnings[0].lower()

    def test_visibility_flip_failure_with_require_registry_hard_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="local/r2e:abc123def456")
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        monkeypatch.setattr(
            integ,
            "_do_push",
            lambda local, remote, looks_local: mock.MagicMock(
                digest=f"{remote.rsplit(':', 1)[0]}@sha256:cafe",
                pushed=True,
            ),
        )
        monkeypatch.setattr(
            integ,
            "ensure_ghcr_visibility",
            lambda ref, target="public": mock.MagicMock(success=False, error="x", manual_url="y"),
        )
        with pytest.raises(RuntimeError, match="visibility"):
            prepare_dataset_for_push(tmp_path, hf_owner="testorg", require_registry=True)

    def test_mixed_public_base_and_registry_ref_skips_self_contained_fast_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A public base sorting before a custom registry ref must not pull the
        whole dataset into the self-contained fast path."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="alpine:3.19")
        _write_runtime_task(tmp_path, "task-2", bootstrap_ref="ghcr.io/otherorg/prebuilt:v1")
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "registry"
        d1 = (tmp_path / "task-1" / "environment" / "Dockerfile").read_text()
        assert d1.startswith("FROM alpine:3.19\n")
        t1 = tomllib.loads((tmp_path / "task-1" / "task.toml").read_text())
        assert t1["metadata"]["repo2env"]["reproducibility"]["mode"] == "inline_dockerfile"
        assert t1["metadata"]["repo2env"]["reproducibility"]["image_ref"] == "alpine:3.19"
        t2 = tomllib.loads((tmp_path / "task-2" / "task.toml").read_text())
        assert t2["metadata"]["repo2env"]["reproducibility"]["mode"] == "registry"
        assert (
            t2["metadata"]["repo2env"]["reproducibility"]["image_ref"]
            == "ghcr.io/otherorg/prebuilt:v1"
        )

    def test_mixed_public_base_and_bootstrap_registry_only_pushes_bootstrap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In registry mode, public base images stay self-contained and local
        bootstrap refs are still pushed even when a public base sorts first."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="alpine:3.19")
        _write_runtime_task(
            tmp_path, "task-2", bootstrap_ref="local/r2e-bootstrap/o__b:bbb222bbb222"
        )
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        pushed: list[tuple[str, str, bool]] = []

        def fake_push(local_ref: str, remote_ref: str, looks_local: bool):
            pushed.append((local_ref, remote_ref, looks_local))
            return mock.MagicMock(digest=f"{remote_ref}@sha256:deadbeef", pushed=True)

        monkeypatch.setattr(integ, "_do_push", fake_push)
        vis_calls: list[str] = []
        monkeypatch.setattr(
            integ,
            "ensure_ghcr_visibility",
            lambda ref, target="public": (
                vis_calls.append(ref) or mock.MagicMock(success=True, error=None, manual_url=None)
            ),
        )

        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "registry"
        assert result.tasks_rewritten == 2
        assert result.image_pushed is True
        assert len(pushed) == 1
        assert pushed[0][0] == "local/r2e-bootstrap/o__b:bbb222bbb222"
        assert pushed[0][2] is True  # looks_local evaluated per ref, not from alpine:3.19
        assert len(vis_calls) == 1
        d1 = (tmp_path / "task-1" / "environment" / "Dockerfile").read_text()
        d2 = (tmp_path / "task-2" / "environment" / "Dockerfile").read_text()
        assert d1.startswith("FROM alpine:3.19\n")
        assert "ghcr.io/testorg/r2e-bootstrap-o-b:bbb222bbb222@sha256:deadbeef" in d2

    def test_multi_image_ghcr_visibility_failure_still_flips_remaining_images(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A GHCR visibility failure on the first image must not skip flipping
        subsequent images in the same multi-image push."""
        _write_runtime_task(
            tmp_path, "task-1", bootstrap_ref="local/r2e-bootstrap/o__a:aaa111aaa111"
        )
        _write_runtime_task(
            tmp_path, "task-2", bootstrap_ref="local/r2e-bootstrap/o__b:bbb222bbb222"
        )
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        monkeypatch.setattr(
            integ,
            "_do_push",
            lambda local, remote, looks_local: mock.MagicMock(
                digest=f"{remote}@sha256:deadbeef", pushed=True
            ),
        )
        vis_calls: list[str] = []

        def fake_vis(ref: str, target: str = "public"):
            vis_calls.append(ref)
            if len(vis_calls) == 1:
                return mock.MagicMock(success=False, error="transient error", manual_url=None)
            return mock.MagicMock(success=True, error=None, manual_url=None)

        monkeypatch.setattr(integ, "ensure_ghcr_visibility", fake_vis)
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg", require_registry=False)
        assert result.mode == "registry"
        assert len(vis_calls) == 2
        assert result.image_visibility == "unknown"
        assert len(result.warnings) == 1

    def test_multi_image_registry_preserves_options_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two local images for the same repo+SHA with distinct options hashes
        must map to distinct remote tags rather than overwriting each other."""
        _write_runtime_task(
            tmp_path, "task-1", bootstrap_ref="local/r2e-bootstrap/o__a:aaa111aaa111__11111111"
        )
        _write_runtime_task(
            tmp_path, "task-2", bootstrap_ref="local/r2e-bootstrap/o__a:aaa111aaa111__22222222"
        )
        probe = _make_pushable_probe()
        monkeypatch.setattr(
            integ, "_select_verified_registry", lambda *a, **kw: (probe, "testorg", [probe])
        )
        remote_refs: list[str] = []

        def fake_push(local_ref: str, remote_ref: str, looks_local: bool):
            remote_refs.append(remote_ref)
            return mock.MagicMock(digest=f"{remote_ref}@sha256:deadbeef", pushed=True)

        monkeypatch.setattr(integ, "_do_push", fake_push)
        monkeypatch.setattr(
            integ, "ensure_ghcr_visibility", lambda *a, **kw: mock.MagicMock(success=True)
        )
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "registry"
        assert remote_refs == [
            "ghcr.io/testorg/r2e-bootstrap-o-a:aaa111aaa111-11111111",
            "ghcr.io/testorg/r2e-bootstrap-o-a:aaa111aaa111-22222222",
        ]

    def test_mixed_public_base_and_bootstrap_inline_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mixed datasets fall back cleanly to inline mode without demanding a
        cached bootstrap Dockerfile for known public base images."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="python:3.12-slim")
        _write_runtime_task(
            tmp_path, "task-2", bootstrap_ref="local/r2e-bootstrap/o__b:bbb222bbb222"
        )

        def fake_recipe(ref: str) -> tuple[str | None, str | None]:
            if ref.startswith("local/"):
                return ("FROM python:3.12-slim\nRUN echo rebuilt\n", "user_dockerfile")
            return (None, None)

        monkeypatch.setattr(integ, "_load_bootstrap_recipe", fake_recipe)
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg", inline_dockerfile=True)
        assert result.mode == "inline_dockerfile"
        assert result.tasks_rewritten == 2
        d1 = (tmp_path / "task-1" / "environment" / "Dockerfile").read_text()
        d2 = (tmp_path / "task-2" / "environment" / "Dockerfile").read_text()
        assert d1.startswith("FROM python:3.12-slim\n")
        assert "RUN echo rebuilt" in d2
        t1 = tomllib.loads((tmp_path / "task-1" / "task.toml").read_text())
        assert t1["metadata"]["repo2env"]["reproducibility"]["mode"] == "inline_dockerfile"
        assert t1["metadata"]["repo2env"]["reproducibility"]["image_ref"] == "python:3.12-slim"

    def test_multiple_public_bases_preserve_each_tasks_image_ref(self, tmp_path: Path) -> None:
        """Self-contained datasets with distinct public base images must record
        each task's own base image in task.toml rather than reusing sorted()[0]."""
        _write_runtime_task(tmp_path, "task-1", bootstrap_ref="alpine:3.19")
        _write_runtime_task(tmp_path, "task-2", bootstrap_ref="python:3.12-slim")
        result = prepare_dataset_for_push(tmp_path, hf_owner="testorg")
        assert result.mode == "inline_dockerfile"
        assert result.tasks_rewritten == 2
        t1 = tomllib.loads((tmp_path / "task-1" / "task.toml").read_text())
        t2 = tomllib.loads((tmp_path / "task-2" / "task.toml").read_text())
        assert t1["metadata"]["repo2env"]["reproducibility"]["image_ref"] == "alpine:3.19"
        assert t2["metadata"]["repo2env"]["reproducibility"]["image_ref"] == "python:3.12-slim"

    def test_local_options_hash_ignores_registry_port_colon(self) -> None:
        assert (
            integ._local_options_hash("localhost:5000/r2e-bootstrap/o__a:aaa111aaa111__11111111")
            == "11111111"
        )
        assert integ._local_options_hash("localhost:5000/r2e-bootstrap/o__a") == ""


class TestInlineRecipePinning:
    @pytest.mark.parametrize(
        "url, project",
        [
            ("https://gitlab.com/Acme/Tool.git", "Acme/Tool"),
            ("git@gitlab.com:Acme/Core/Tool.git", "Acme/Core/Tool"),
            ("https://gitlab.com/acme/team__tool", "acme/team__tool"),
        ],
    )
    def test_gitlab_inline_uses_original_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, project: str
    ) -> None:
        import json

        from repo2rlenv.bootstrap import cache, runner
        from repo2rlenv.spec.input import BootstrapSpec, RepoSpec

        monkeypatch.chdir(tmp_path)
        repo = RepoSpec(url=url)
        spec = BootstrapSpec()
        sha = "a" * 40
        tag = runner._bootstrap_tag(repo, spec, sha, None)
        slot = cache.cache_key(
            project, sha, Path("workspace/bootstrap"), options=runner._cache_options(spec, repo)
        )
        slot.mkdir(parents=True)
        saved = {
            "repo": project,
            "extra": {"source_kind": "gitlab"},
            "image_tag": tag,
            "ref": sha,
            "rebuild_cmds": ["make build"],
            "python_constraints": [],
        }
        (slot / "bootstrap.json").write_text(json.dumps(saved))
        recipe, source = integ._load_bootstrap_recipe(tag)
        assert source == "agent_replay"
        assert recipe is not None
        assert f"https://gitlab.com/{project}.git /workspace" in recipe
        assert "github.com" not in recipe

        # The same flattened slug and SHA must not cross providers.
        github = RepoSpec(url=project.lower().replace("/", "__", project.count("/") - 1))
        other = runner._bootstrap_tag(github, spec, sha, None)
        assert other == f"local/r2e-bootstrap/{project.lower().replace('/', '__')}:{sha[:12]}"
        assert integ._load_bootstrap_recipe(other) == (None, None)
        # Simulate an older cache with a GitHub mirror in the same directory.
        stale = slot.with_name(sha[:12])
        stale.mkdir()
        (stale / "bootstrap.json").write_text(
            json.dumps({"ref": sha, "image_tag": other, "rebuild_cmds": ["make stale"]})
        )
        assert integ._load_bootstrap_recipe(tag) == (recipe, source)

    @pytest.mark.parametrize("project", ["other/tool", "acme/../tool", "acme/tool?secret", ""])
    def test_mismatched_gitlab_cache_cannot_supply_a_clone_url(self, project: str) -> None:
        assert (
            integ._build_clean_recipe(
                "acme",
                "tool",
                {"repo": project, "extra": {"source_kind": "gitlab"}, "rebuild_cmds": ["make"]},
            )
            is None
        )

    def test_pin_python_installs_handles_compounds_and_ignores_quoted_strings(self) -> None:
        from repo2rlenv.bootstrap.python_pins import pin_python_installs

        cpath = "/tmp/r2e-constraints.txt"
        attrs_cmd = "cd /workspace && HATCH_VCS_PRETEND_VERSION=0.0.0 pip install -e .[tests]"
        assert pin_python_installs(attrs_cmd) == (
            f"cd /workspace && HATCH_VCS_PRETEND_VERSION=0.0.0 pip install -c {cpath} -e .[tests]"
        )
        httpx_cmd = "pip install -e '.[brotli,cli]' && uv pip install pytest-asyncio"
        expected_httpx = (
            f"pip install -c {cpath} -e '.[brotli,cli]' && uv pip install -c {cpath} pytest-asyncio"
        )
        assert pin_python_installs(httpx_cmd) == expected_httpx
        assert (
            pin_python_installs("python3 -u -m pip install pytest pytest-xdist")
            == f"python3 -u -m pip install -c {cpath} pytest pytest-xdist"
        )
        assert (
            pin_python_installs("/workspace/.venv/bin/pip3 install -e .")
            == f"/workspace/.venv/bin/pip3 install -c {cpath} -e ."
        )
        quoted_cmd = "python3 -c \"print('pip install pytest')\""
        assert pin_python_installs(quoted_cmd) == quoted_cmd

    @pytest.mark.parametrize(
        "cmd",
        [
            "printf '%s' ';' pip install requests",
            "cat > setup.sh <<'EOF'\npip install requests\nEOF",
            'bash -c "pip install requests"',
            "echo $(pip install requests)",
            "true # && pip install requests",
        ],
    )
    def test_ambiguous_installs_stay_verbatim_and_are_reported(
        self, cmd: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        from repo2rlenv.bootstrap.python_pins import pin_python_installs

        assert pin_python_installs(cmd) == cmd
        assert "left pip install text unpinned" in caplog.text

    def test_build_clean_recipe_without_snapshot_is_reported(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        data = {
            "language": "python",
            "rebuild_cmds": ["pip install -e ."],
            "test_cmds": ["make test"],
        }
        recipe = integ._build_clean_recipe("acme", "demo", data)
        assert recipe is not None
        assert "RUN pip install -e ." in recipe
        assert "r2e-constraints.txt" not in recipe
        assert "no reliable Python package snapshot" in caplog.text

    def test_build_clean_recipe_pins_python_and_defensive_installs(self) -> None:
        data = {
            "ref": "954f5684e4841aad84a8eec7ace7b81a0d3f6831",
            "language": "python",
            "dockerfile_reconstruction": "FROM python:3.12-slim\nRUN pip install -e /workspace\n",
            "rebuild_cmds": [
                "pip install -e /workspace",
                "pip install pytest pytest-xdist",
            ],
            "test_cmds": ["python -m pytest"],
            "python_constraints": [
                "click==8.1.8",
                "pytest==8.3.5",
                "pytest-xdist==3.6.1",
                "werkzeug==3.1.3",
            ],
        }
        recipe = integ._build_clean_recipe("pallets", "flask", data)
        assert recipe is not None
        expected_write = (
            "printf '%s\\n' click==8.1.8 pytest==8.3.5 pytest-xdist==3.6.1 werkzeug==3.1.3 "
            "> /tmp/r2e-constraints.txt"
        )
        assert expected_write in recipe
        assert "RUN pip install -c /tmp/r2e-constraints.txt -e /workspace" in recipe
        assert "RUN pip install -c /tmp/r2e-constraints.txt pytest pytest-xdist" in recipe
        assert "pip install -c /tmp/r2e-constraints.txt --group tests -q" in recipe
        assert "pip install -c /tmp/r2e-constraints.txt pytest -q" in recipe
        assert recipe.rstrip().endswith("RUN rm -f /tmp/r2e-constraints.txt")

    def test_build_clean_recipe_leaves_non_python_untouched(self) -> None:
        data = {
            "ref": "db9d1d0073d27a0a2d9a8c1bc52aa0af4374d265",
            "language": "go",
            "dockerfile_reconstruction": "FROM golang:1.23\n",
            "rebuild_cmds": ["go mod download"],
            "test_cmds": ["go test ./..."],
        }
        recipe = integ._build_clean_recipe("gorilla", "mux", data)
        assert recipe is not None
        assert "r2e-constraints.txt" not in recipe
        assert "RUN go mod download" in recipe

    def test_load_bootstrap_recipe_backfills_pins_for_existing_local_image(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        slot = tmp_path / "workspace" / "bootstrap" / "encode__httpx" / "b5addb64f016"
        slot.mkdir(parents=True)
        (slot / "bootstrap.json").write_text(
            json.dumps(
                {
                    "ref": "b5addb64f0161ff6bfe94c124ef76f6a1fba5254",
                    "language": "python",
                    "dockerfile_reconstruction": "FROM python:3.12-slim\n",
                    "rebuild_cmds": [
                        "pip install -e '.[brotli,cli]'",
                        "pip install pytest pytest-asyncio",
                    ],
                    "test_cmds": ["python -m pytest"],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            integ.subprocess,
            "run",
            lambda *a, **kw: mock.Mock(returncode=0, stdout="[]", stderr=""),
        )
        with mock.patch(
            "repo2rlenv.bootstrap.runner._capture_python_constraints",
            return_value=["pytest==8.3.5", "pytest-asyncio==0.24.0"],
        ):
            recipe, source = integ._load_bootstrap_recipe(
                "local/r2e-bootstrap/encode__httpx:b5addb64f016"
            )
        assert source == "agent_replay"
        assert recipe is not None
        assert "pytest-asyncio==0.24.0" in recipe
        assert "RUN pip install -c /tmp/r2e-constraints.txt pytest pytest-asyncio" in recipe
