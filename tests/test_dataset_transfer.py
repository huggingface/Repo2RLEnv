"""File boundaries shared by the Hub, GitHub and Harbor dataset transports."""

from pathlib import Path

import pytest

from repo2rlenv.hub import _flatten_to_task_layout, pull_from_hub, push_to_hub
from repo2rlenv.spec.input import AuthSpec


def _link(path: Path, target: Path) -> None:
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("Creating symlinks is unavailable")


def _task(root: Path, name: str = "task") -> Path:
    task = root / "tasks" / name
    task.mkdir(parents=True)
    (task / "task.toml").write_text('version = "1.0"\n')
    return task


@pytest.mark.parametrize("location", ["task", "asset", "tasks", "manifest"])
def test_push_rejects_links_before_auth(tmp_path, monkeypatch, location):
    root = tmp_path / "source"
    task = _task(root)
    link = {
        "task": task,
        "asset": task / "asset",
        "tasks": task.parent,
        "manifest": root / "manifest.json",
    }[location]
    outside = tmp_path / "outside"
    if link.is_dir():
        link.rename(outside)
    else:
        outside.write_text("{}")
    _link(link, outside)
    monkeypatch.setattr(
        "repo2rlenv.hub.resolve_hf_token", lambda *a: pytest.fail("unexpected auth")
    )
    with pytest.raises(RuntimeError, match="symlink"):
        push_to_hub(root, "owner/dataset", AuthSpec())


@pytest.mark.parametrize("location", ["source", "destination", "asset"])
def test_flatten_checks_all_inputs_before_copying(tmp_path, location):
    source, dest = tmp_path / "src", tmp_path / "dest"
    dest.mkdir()
    _task(source, "a")
    second = _task(source, "b")
    other = tmp_path / "other"
    other.write_text("original")
    if location == "destination":
        (source / "README.md").write_text("new")
        _link(dest / "README.md", other)
    else:
        _link(source / "README.md" if location == "source" else second / "file", other)
    with pytest.raises(RuntimeError, match="symlink"):
        _flatten_to_task_layout(source, dest)
    assert other.read_text() == "original"
    assert not (dest / "a").exists()


def test_forced_hub_pull_checks_unlisted_assets_before_replacing(tmp_path, monkeypatch):
    previous = tmp_path / "previous"
    previous.write_text("original")

    def download(*, local_dir, **kwargs):
        task = _task(Path(local_dir))
        _link(task / "asset", previous)
        return local_dir

    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    with pytest.raises(RuntimeError, match="symlink"):
        pull_from_hub("o/d", tmp_path, force=True)
    assert previous.read_text() == "original"


def test_flatten_copies_regular_files(tmp_path):
    root = tmp_path / "src"
    dest = tmp_path / "dest"
    dest.mkdir()
    _task(root)
    (root / "README.md").write_text("new")
    assert _flatten_to_task_layout(root, dest) == 1
    assert (dest / "task/task.toml").is_file()
    assert (dest / "README.md").read_text() == "new"


def test_force_refuses_working_tree_before_download(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("huggingface_hub.snapshot_download", lambda **kw: pytest.fail("download"))
    with pytest.raises(RuntimeError, match="dedicated dataset directory"):
        pull_from_hub("o/d", tmp_path, force=True)


def test_force_preserves_previous_copy_for_an_empty_download(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "previous").touch()
    assert _flatten_to_task_layout(source, dest, force=True) == 0
    assert (dest / "previous").exists()
