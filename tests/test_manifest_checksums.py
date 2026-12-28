"""Validation results in manifest.json must describe the files they ship with (#354)."""

from __future__ import annotations

import hashlib
import json
import logging
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from repo2rlenv.cli import cmd_pull
from repo2rlenv.hub import pull_from_hub, push_to_hub
from repo2rlenv.manifest import check_manifest
from repo2rlenv.spec.input import AuthSpec

FILES = {
    "environment/Dockerfile": b"FROM python:3.12-slim\n",
    "tests/verifier.py": b"print('grade')\r\n",
    "tests/donn\u00e9es \u4fee.txt": "caf\u00e9\r\n".encode(),
    "solution/patch.diff": b"-a\n+b\n",
}


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _task(root: Path, name: str, files: dict[str, bytes] = FILES) -> Path:
    task = root / name
    for relative, data in files.items():
        (task / relative).parent.mkdir(parents=True, exist_ok=True)
        (task / relative).write_bytes(data)
    (task / "task.toml").write_text(
        'version = "1.0"\n[task]\nname = "t"\n[metadata.repo2env]\n'
        'pipeline = "pr_runtime"\nrepo = "o/r"\n',
        encoding="utf-8",
    )
    return task


def _manifest(*names: str) -> dict:
    checksums = {relative: _digest(data) for relative, data in FILES.items()}
    return {
        "task_count": len(names),
        "validation": {"tracked_resolved": len(names)},
        "tasks": [{"task_id": name, "checksums": dict(checksums)} for name in names],
    }


def _save(root: Path, manifest: dict) -> bytes:
    data = json.dumps(manifest, indent=1).encode()
    (root / "manifest.json").write_bytes(data)
    return data


# ----- check_manifest ------------------------------------------------------------


def test_matching_files_are_verified_by_their_raw_bytes(tmp_path: Path) -> None:
    task = _task(tmp_path, "a")
    check = check_manifest(_manifest("a"), {"a": task})
    assert (check.status, check.matched, check.problems) == ("verified", len(FILES), ())

    # Same text after newline normalization, different bytes.
    (task / "tests/verifier.py").write_bytes(b"print('grade')\n")
    assert check_manifest(_manifest("a"), {"a": task}).problems == (
        "a/tests/verifier.py: checksum differs",
    )


@pytest.mark.parametrize("relative", ["environment/Dockerfile", "tests/verifier.py"])
def test_changed_and_missing_files_are_reported(tmp_path: Path, relative: str) -> None:
    task = _task(tmp_path, "a")
    (task / relative).write_bytes(b"changed")
    check = check_manifest(_manifest("a"), {"a": task})
    assert check.status == "mismatch"
    assert check.problems == (f"a/{relative}: checksum differs",)
    (task / relative).unlink()
    assert check_manifest(_manifest("a"), {"a": task}).problems == (f"a/{relative}: missing file",)


@pytest.mark.parametrize(
    "digest", ["", "sha256:", "a" * 64, "sha256:" + "A" * 64, "sha256:" + "a" * 64 + "\n", 7, None]
)
def test_malformed_digest(tmp_path: Path, digest: object) -> None:
    manifest = _manifest("a")
    manifest["tasks"][0]["checksums"]["tests/verifier.py"] = digest
    check = check_manifest(manifest, {"a": _task(tmp_path, "a")})
    assert check.problems == ("a/tests/verifier.py: malformed checksum",)


@pytest.mark.parametrize("form", ["../secret", "tests/../../secret", "", "tests\\secret", "{abs}"])
def test_unsafe_path_is_refused_even_if_the_digest_matches(tmp_path: Path, form: str) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(b"outside")
    relative = form.format(abs=secret.as_posix())
    manifest = {"tasks": [{"task_id": "a", "checksums": {relative: _digest(b"outside")}}]}
    check = check_manifest(manifest, {"a": _task(tmp_path, "a")})
    assert check.problems == (f"a/{relative}: unsafe path",)


def test_symlink_out_of_the_task_is_refused(tmp_path: Path) -> None:
    (tmp_path / "secret").write_bytes(b"outside")
    task = _task(tmp_path, "a")
    try:
        (task / "tests/link").symlink_to(tmp_path / "secret")
    except OSError:
        pytest.skip("symlinks unavailable on this platform/user")
    manifest = {"tasks": [{"task_id": "a", "checksums": {"tests/link": _digest(b"outside")}}]}
    assert check_manifest(manifest, {"a": task}).problems == ("a/tests/link: unsafe path",)


def test_task_set_problems_are_reported_in_a_stable_order(tmp_path: Path) -> None:
    tasks = {name: _task(tmp_path, name) for name in ("c", "b", "a")}
    manifest = _manifest("z", "a", "a", "y")
    manifest["tasks"].append({"repo": "o/r"})
    first = check_manifest(manifest, tasks)
    assert first.problems == (
        "'a' is listed more than once",
        "row 4 has no task_id",
        "'y' has no task directory",
        "'z' has no task directory",
        "'b' is not in the manifest",
        "'c' is not in the manifest",
    )
    assert check_manifest(manifest, dict(reversed(tasks.items()))) == first


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        [],
        {},
        {"tasks": {"a": {}}},
        {"tasks": [{"task_id": "a"}]},
        {"tasks": [{"name": "a"}, "b"]},
        {"tasks": [{"task_id": "other"}]},
    ],
    ids=["absent", "list", "no-tasks", "other-schema", "no-checksums", "other-ids", "other-task"],
)
def test_missing_checksums_are_never_called_verified(tmp_path: Path, manifest: object) -> None:
    check = check_manifest(manifest, {"a": _task(tmp_path, "a")})
    assert (check.status, check.unchecked, check.problems) == ("unavailable", ("a",), ())


def test_some_tasks_without_checksums_is_partial(tmp_path: Path) -> None:
    manifest = _manifest("a", "b")
    del manifest["tasks"][1]["checksums"]
    tasks = {name: _task(tmp_path, name) for name in ("a", "b")}
    assert check_manifest(manifest, tasks).status == "partial"


# ----- push ----------------------------------------------------------------------


class _Api:
    """Records every remote call and what would have been uploaded."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.staged: dict[str, bytes] = {}

    def create_repo(self, *_a, **_k) -> None:
        self.calls.append("create_repo")

    def dataset_info(self, *_a, **_k) -> SimpleNamespace:
        self.calls.append("dataset_info")
        return SimpleNamespace(private=False)

    def upload_folder(self, *, folder_path: str, **_k) -> SimpleNamespace:
        self.calls.append("upload_folder")
        root = Path(folder_path)
        self.staged = {
            p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
        }
        return SimpleNamespace(oid="c0ffee")

    def upload_file(self, *_a, **_k) -> None:
        self.calls.append("upload_file")


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> _Api:
    fake = _Api()
    monkeypatch.setattr("repo2rlenv.hub.resolve_hf_token", lambda _auth: "fake-token")
    monkeypatch.setattr("huggingface_hub.HfApi", lambda token=None: fake)
    return fake


def test_push_publishes_a_matching_manifest(tmp_path: Path, api: _Api) -> None:
    _task(tmp_path, "a")
    saved = _save(tmp_path, _manifest("a"))
    push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert api.staged["manifest.json"] == saved
    # The staged bytes are the ones that were checked.
    assert {k: api.staged[f"tasks/a/{k}"] for k in FILES} == FILES


@pytest.mark.parametrize("change", ["modified", "missing", "extra-task", "lost-task", "duplicate"])
def test_push_refuses_a_stale_manifest_before_any_remote_call(
    tmp_path: Path, api: _Api, change: str
) -> None:
    task = _task(tmp_path, "a")
    manifest = _manifest("a")
    if change == "modified":
        (task / "tests/verifier.py").write_bytes(b"changed")
    elif change == "missing":
        (task / "tests/verifier.py").unlink()
    elif change == "extra-task":
        _task(tmp_path, "b")
    else:
        manifest = _manifest("a", "gone" if change == "lost-task" else "a")
    saved = _save(tmp_path, manifest)

    with pytest.raises(RuntimeError, match=r"manifest\.json has validation results"):
        push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert api.calls == []
    assert (tmp_path / "manifest.json").read_bytes() == saved


def test_push_refuses_files_changed_by_image_preparation(
    tmp_path: Path, api: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded results were for the Dockerfile before `push` rewrote it."""
    base = _task(tmp_path, "a")
    dockerfile = base / "environment/Dockerfile"
    dockerfile.write_bytes(b"FROM local/r2e-bootstrap/o__r:abc\nRUN true\n")
    manifest = _manifest("a")
    manifest["tasks"][0]["checksums"]["environment/Dockerfile"] = _digest(dockerfile.read_bytes())
    saved = _save(tmp_path, manifest)
    monkeypatch.setattr(
        "repo2rlenv.registry.integration._load_bootstrap_recipe",
        lambda _ref: ("FROM python:3.12-slim\nRUN echo deps\n", "user_dockerfile"),
    )

    with pytest.raises(RuntimeError, match=r"preparing the container images.*Dockerfile"):
        push_to_hub(tmp_path, "owner/ds", AuthSpec(), inline_dockerfile=True)
    assert "upload_folder" not in api.calls
    assert (tmp_path / "manifest.json").read_bytes() == saved
    assert not (tmp_path / ".r2e_staging").exists()

    # Revalidating the rewritten task and pushing again works.
    manifest["tasks"][0]["checksums"]["environment/Dockerfile"] = _digest(dockerfile.read_bytes())
    _save(tmp_path, manifest)
    push_to_hub(tmp_path, "owner/ds", AuthSpec(), inline_dockerfile=True)
    assert json.loads(api.staged["manifest.json"]) == manifest


def test_push_to_the_default_registry_works_once_the_pinned_task_is_validated(
    tmp_path: Path, api: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pinning the image digest changes the Dockerfile once; the next push leaves it alone."""
    dockerfile = _task(tmp_path, "a") / "environment/Dockerfile"
    dockerfile.write_bytes(b"FROM local/r2e-bootstrap/o__r:abc\nRUN true\n")
    manifest = _manifest("a")
    manifest["tasks"][0]["checksums"]["environment/Dockerfile"] = _digest(dockerfile.read_bytes())
    _save(tmp_path, manifest)
    pinned = "cr.hf.co/owner/ds@sha256:" + "a" * 64
    published: list[str] = []
    repo = "repo2rlenv.registry.integration.ContainerRepo"
    monkeypatch.setattr(f"{repo}.visibility", lambda *_a, **_k: "public")
    monkeypatch.setattr(f"{repo}.resolve", lambda *_a: pinned)
    monkeypatch.setattr(f"{repo}.publish", lambda _s, ref, _r: published.append(ref) or pinned)

    with pytest.raises(RuntimeError, match=r"preparing the container images.*Dockerfile"):
        push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert "upload_folder" not in api.calls

    validated = dockerfile.read_bytes()
    assert validated.startswith(f"FROM {pinned}".encode())
    manifest["tasks"][0]["checksums"]["environment/Dockerfile"] = _digest(validated)
    saved = _save(tmp_path, manifest)
    push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert api.staged["tasks/a/environment/Dockerfile"] == validated
    assert api.staged["manifest.json"] == saved
    assert len(published) == 1


def test_push_publishes_the_manifest_it_checked(
    tmp_path: Path, api: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(tmp_path, "a")
    checked = _save(tmp_path, _manifest("a"))

    def prepare(*_a, **_k) -> SimpleNamespace:
        edited = _manifest("a")
        edited["tasks"][0]["checksums"]["tests/verifier.py"] = _digest(b"not validated")
        _save(tmp_path, edited)
        return SimpleNamespace(mode="local_only", tasks_rewritten=0)

    monkeypatch.setattr("repo2rlenv.registry.integration.prepare_dataset_for_push", prepare)
    push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert api.staged["manifest.json"] == checked


def test_push_without_checksums_warns_and_a_plain_manifest_is_regenerated(
    tmp_path: Path, api: _Api, caplog: pytest.LogCaptureFixture
) -> None:
    _task(tmp_path, "a")
    legacy = _manifest("a")
    del legacy["tasks"][0]["checksums"]
    _save(tmp_path, legacy)
    with caplog.at_level(logging.WARNING, logger="repo2rlenv.hub"):
        push_to_hub(tmp_path, "owner/ds", AuthSpec())
    assert json.loads(api.staged["manifest.json"]) == legacy
    assert "no checksums for 1 task" in caplog.text

    _save(tmp_path, {"tasks": [{"task_id": "stale"}]})  # no `validation` block
    push_to_hub(tmp_path, "owner/ds", AuthSpec())
    rows = json.loads(api.staged["manifest.json"])["tasks"]
    assert [row["task_id"] for row in rows] == ["a"]


# ----- pull ----------------------------------------------------------------------


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Two revisions of one dataset. Only `new` changed the verifier, so its manifest is stale."""
    seen: dict = {}

    def snapshot_download(*, local_dir: str, allow_patterns, revision, **_k) -> str:
        seen.update(patterns=allow_patterns, revision=revision)
        root = Path(local_dir)
        names = [n for n in "ab" if not allow_patterns or f"tasks/{n}/**" in allow_patterns]
        for name in names:
            _task(root / "tasks", name)
        if revision == "new":
            (root / "tasks" / names[-1] / "tests/verifier.py").write_bytes(b"new verifier")
        if not allow_patterns or "manifest.json" in allow_patterns:
            _save(root, _manifest("a", "b"))
        return local_dir

    monkeypatch.setattr("repo2rlenv.hub.resolve_hf_token", lambda _auth: None)
    monkeypatch.setattr("huggingface_hub.snapshot_download", snapshot_download)
    return seen


def test_pull_checks_the_requested_revision(tmp_path: Path, hub: dict) -> None:
    old = pull_from_hub("o/d", tmp_path / "old", revision="old", verify=True).manifest_check
    assert old is not None and old.status == "verified" and old.matched == 2 * len(FILES)
    new = pull_from_hub("o/d", tmp_path / "new", revision="new")
    assert new.task_count == 2  # reported, not blocked, by default
    assert new.manifest_check is not None
    assert new.manifest_check.problems == ("b/tests/verifier.py: checksum differs",)


def test_single_task_pull_checks_only_that_task(tmp_path: Path, hub: dict) -> None:
    result = pull_from_hub("o/d", tmp_path / "out", task="a", revision="old", verify=True)
    assert "manifest.json" in hub["patterns"]
    assert result.manifest_check is not None and result.manifest_check.matched == len(FILES)


def test_verify_fails_before_any_task_is_written(tmp_path: Path, hub: dict) -> None:
    with pytest.raises(RuntimeError, match="checksum differs"):
        pull_from_hub("o/d", tmp_path, revision="new", verify=True)
    assert list(tmp_path.iterdir()) == []


def _existing_copy(root: Path) -> dict[str, bytes]:
    """A dataset pulled earlier: one task the Hub still has, one it doesn't, and a note."""
    _task(root, "a", {"tests/verifier.py": b"earlier copy"})
    _task(root, "gone")
    (root / "notes.txt").write_bytes(b"mine")
    return _files(root)


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("failure", ["mismatch", "download", "empty"])
def test_a_failed_pull_keeps_the_existing_copy(
    tmp_path: Path, hub: dict, monkeypatch: pytest.MonkeyPatch, failure: str, force: bool
) -> None:
    before = _existing_copy(tmp_path)

    def download(*, local_dir: str, **_k) -> str:
        if failure == "download":
            (Path(local_dir) / "tasks/a").mkdir(parents=True)
            raise ConnectionError("interrupted")
        (Path(local_dir) / "tasks").mkdir(parents=True)
        return local_dir

    if failure != "mismatch":
        monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    with pytest.raises((RuntimeError, ConnectionError)):
        pull_from_hub("o/d", tmp_path, revision="new", force=force, verify=True)
    assert _files(tmp_path) == before
    assert not (tmp_path / ".r2e_snapshot").exists()


@pytest.mark.parametrize("force", [False, True])
def test_force_replaces_the_existing_copy_after_a_verified_pull(
    tmp_path: Path, hub: dict, force: bool
) -> None:
    _existing_copy(tmp_path)
    pull_from_hub("o/d", tmp_path, revision="old", force=force, verify=True)
    names = {path.split("/")[0] for path in _files(tmp_path)}
    assert names == ({"a", "b"} if force else {"a", "b", "gone", "notes.txt"})
    assert (tmp_path / "a/tests/verifier.py").read_bytes() == FILES["tests/verifier.py"]


def test_verified_does_not_cover_unlisted_files(tmp_path: Path) -> None:
    """The documented limit: only recorded checksums are compared."""
    task = _task(tmp_path, "a")
    (task / "environment/docker-compose.yaml").write_bytes(b"added later")
    assert check_manifest(_manifest("a"), {"a": task}).status == "verified"


def test_verify_fails_when_nothing_is_recorded(
    tmp_path: Path, hub: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo2rlenv.hub._read_manifest", lambda _path: (b"", None))
    with pytest.raises(RuntimeError, match=r"none recorded for 2 task"):
        pull_from_hub("o/d", tmp_path, verify=True)


def _pull(target: Path, dataset: str, *, verify: bool) -> int:
    return cmd_pull(
        Namespace(
            dataset=dataset,
            local_dir=str(target),
            task=None,
            force=False,
            registry_url=None,
            verify=verify,
        )
    )


def test_cli_warns_by_default_and_fails_with_verify(
    tmp_path: Path, hub: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr("repo2rlenv.cli.console.warn", warnings.append)
    assert _pull(tmp_path / "a", "o/d@new", verify=False) == 0
    assert len(warnings) == 1 and "b/tests/verifier.py" in warnings[0]
    assert _pull(tmp_path / "b", "o/d@new", verify=True) == 1
    assert _pull(tmp_path / "c", "o/d@old", verify=True) == 0
    assert _pull(tmp_path / "d", "gh://o/d", verify=True) == 2
