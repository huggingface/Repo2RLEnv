"""The grader launcher's cleanup: what the test user leaves is found and removed.

These call the launcher's functions as the current user on a temporary tree
only (never `/`), so they run unprivileged on any POSIX host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from repo2rlenv.pipelines import _grader_launcher as launcher

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("find") is None, reason="needs POSIX find"
)
UID = os.getuid() if hasattr(os, "getuid") else 0


def _deep_tree(root, depth: int, name: str = "d" * 200) -> None:
    """A chain of directories longer than PATH_MAX, built with relative steps."""
    descriptor = os.open(root, os.O_RDONLY)
    try:
        for _ in range(depth):
            os.mkdir(name, dir_fd=descriptor)
            child = os.open(name, os.O_RDONLY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        with open(os.open("leaf", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=descriptor), "w") as f:
            f.write("x")
    finally:
        os.close(descriptor)


def test_owned_paths_stop_at_the_first_owned_entry(tmp_path):
    area = tmp_path / "tmp"
    (area / "a" / "b").mkdir(parents=True)
    (area / "a" / "b" / "c.txt").write_text("x")
    (area / "keep").mkdir()
    (area / "keep" / "k.txt").write_text("x")
    found = launcher._owned_paths(UID, [str(area / "keep")], roots=[str(area)])
    # `area` itself is ours and is the first owned entry under the root.
    assert found == [str(area)]


def test_purge_removes_a_tree_deeper_than_path_max(tmp_path):
    area = tmp_path / "shared"
    area.mkdir()
    victim = area / "deep"
    victim.mkdir()
    _deep_tree(victim, depth=30)  # ~6 KB of path
    launcher._purge(UID, [], roots=[str(area)])
    assert not area.exists()


def test_purge_keeps_the_writable_directories(tmp_path):
    area = tmp_path / "root"
    (area / "workspace").mkdir(parents=True)
    (area / "workspace" / "src.py").write_text("x")
    (area / "stray").write_text("x")
    # The root itself must not be ours for `keep` to matter: list its children.
    launcher._purge(UID, [str(area / "workspace")], roots=[str(p) for p in area.iterdir()])
    assert (area / "workspace" / "src.py").exists()
    assert not (area / "stray").exists()


def test_ipc_tables_are_read_by_owner_and_creator(tmp_path):
    (tmp_path / "shm").write_text(
        "       key      shmid perms       size  cpid  lpid nattch   uid   gid  cuid  cgid\n"
        "         0         11   600       4096   10    10      0  20001 20001     0     0\n"
        "         0         12   600       4096   10    10      0      0     0 20001     0\n"
        "         0         13   600       4096   10    10      0      0     0     0     0\n"
    )
    (tmp_path / "msg").write_text(
        "       key      msqid perms      cbytes       qnum lspid lrpid   uid   gid  cuid  cgid\n"
        "         0          7   600           0          0     0     0 20001 20001 20001 20001\n"
    )
    (tmp_path / "sem").write_text(
        "       key      semid perms      nsems   uid   gid  cuid  cgid      otime      ctime\n"
    )
    assert sorted(launcher._ipc_objects(20001, str(tmp_path))) == [
        ("msg", 7),
        ("shm", 11),
        ("shm", 12),
    ]


def test_open_log_refuses_a_directory_the_test_user_can_read(tmp_path):
    shared = tmp_path / "logs"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    with pytest.raises(ValueError):
        launcher._open_log(str(shared / "output.log"))


def test_cleanup_failure_after_the_tests_is_reported_not_raised(monkeypatch, capsys):
    def run(*args, **kwargs):
        raise launcher.CleanupFailed("a fork bomb outlived the deadline")

    monkeypatch.setattr(launcher, "run", run)
    assert launcher.main(["--log", "/x/output.log", "--path", "/bin", "true"]) == 0
    assert capsys.readouterr().out.strip() == "cleanup_failed"


def test_failure_before_the_tests_start_exits_one(monkeypatch, capsys):
    def run(*args, **kwargs):
        raise RuntimeError("the grader launcher must start as root")

    monkeypatch.setattr(launcher, "run", run)
    assert launcher.main(["--log", "/x/output.log", "--path", "/bin", "true"]) == 1
    assert capsys.readouterr().out == ""


def test_purge_past_its_deadline_is_a_cleanup_failure(tmp_path, monkeypatch):
    def slow_purge(uid, keep, roots=None):
        import time

        time.sleep(30)

    monkeypatch.setattr(launcher, "_purge", slow_purge)
    with pytest.raises(RuntimeError, match="took over"):
        launcher._purge_within(UID, [], deadline=0.5)


def test_files_are_only_deleted_when_asked(monkeypatch):
    calls = []
    monkeypatch.setattr(launcher, "_quiesce", lambda uid: calls.append("quiesce"))
    monkeypatch.setattr(launcher, "_remove_ipc", lambda uid: calls.append("ipc"))
    monkeypatch.setattr(launcher, "_purge_within", lambda *a: calls.append("purge"))
    launcher._cleanup(UID, [], None)  # the separate verifier: one run, discarded container
    assert calls == ["quiesce", "ipc"]
    calls.clear()
    launcher._cleanup(UID, [], 10.0)  # validation reruns in the same container
    assert calls == ["quiesce", "ipc", "purge"]


# --- the image check: nothing root runs later may be writable by the test user


def _image(tmp_path):
    stdlib = tmp_path / "usr" / "lib" / "python3"
    (stdlib / "json" / "__pycache__").mkdir(parents=True)
    (stdlib / "json" / "__init__.py").write_text("")
    (stdlib / "site-packages" / "big").mkdir(parents=True)
    bin_dir = tmp_path / "usr" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "git").write_text("#!/bin/sh\n")
    for path in (tmp_path / "usr", tmp_path / "usr" / "lib", stdlib, bin_dir):
        path.chmod(0o755)
    return stdlib, bin_dir


OTHER = UID + 1  # a uid that owns nothing here


def test_a_clean_image_has_nothing_unsafe(tmp_path):
    stdlib, bin_dir = _image(tmp_path)
    assert launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)]) == []


def test_a_world_writable_pycache_on_roots_import_path_is_unsafe(tmp_path):
    stdlib, bin_dir = _image(tmp_path)
    (stdlib / "json" / "__pycache__").chmod(0o777)
    found = launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)])
    assert found == [str(stdlib / "json" / "__pycache__")]


def test_paths_the_test_user_owns_or_can_write_are_unsafe(tmp_path):
    stdlib, bin_dir = _image(tmp_path)
    (bin_dir / "git").chmod(0o777)  # a binary root runs, writable by anyone
    found = launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)])
    assert found == [str(bin_dir / "git")]
    # Owned by the test user: unsafe whatever the mode.
    assert str(stdlib) in launcher.unsafe_image_paths(UID, [str(stdlib)], [str(bin_dir)])


def test_site_packages_is_not_on_roots_import_path(tmp_path):
    stdlib, bin_dir = _image(tmp_path)
    (stdlib / "site-packages" / "big").chmod(0o777)  # -S never imports from here
    assert launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)]) == []


def test_a_writable_ancestor_without_the_sticky_bit_is_unsafe(tmp_path):
    stdlib, bin_dir = _image(tmp_path)
    (tmp_path / "usr" / "lib").chmod(0o777)
    found = launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)])
    assert found == [str(tmp_path / "usr" / "lib")]
    (tmp_path / "usr" / "lib").chmod(0o1777)  # sticky: entries can't be swapped
    assert launcher.unsafe_image_paths(OTHER, [str(stdlib)], [str(bin_dir)]) == []


def test_copy_to_log_keeps_small_outputs_intact(tmp_path):
    log = tmp_path / "out.log"
    with (tmp_path / "in.log").open("w+b") as source, log.open("wb") as target:
        source.write(b"ok\n")
        source.seek(0)
        launcher._copy_to_log(source, target.fileno(), cap=1000)
    assert log.read_bytes() == b"ok\n"


def test_copy_to_log_caps_output_without_blocking(tmp_path):
    log = tmp_path / "capped.log"
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT, 0o600)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 100_000)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        launcher._copy_to_log(proc.stdout, descriptor, cap=1000)
        assert proc.wait(timeout=5.0) == 0
    finally:
        os.close(descriptor)
    data = log.read_bytes()
    assert (
        data.startswith(b"x" * 1000)
        and data[1000:] == b"\n[R2E: test output truncated at 1000 bytes]\n"
    )


@pytest.fixture
def unprivileged_launcher(tmp_path, monkeypatch):
    real_popen, real_open = subprocess.Popen, os.open
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *a: None)
    monkeypatch.setattr(launcher, "unsafe_image_paths", lambda *a: [])
    monkeypatch.setattr(launcher, "_ensure_account", lambda: None)
    monkeypatch.setattr(launcher, "_allow_traversal", lambda *a: None)
    monkeypatch.setattr(launcher.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    monkeypatch.setattr(launcher, "_cleanup", lambda *a: None)
    monkeypatch.setattr(launcher, "_prctl", lambda *a: None)
    monkeypatch.setattr(
        launcher,
        "_open_log",
        lambda p: real_open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *a, **kw: real_popen(
            *a,
            **{
                k: v
                for k, v in kw.items()
                if k not in ("user", "group", "extra_groups", "preexec_fn")
            },
        ),
    )
    return dict(
        log=str(tmp_path / "output.log"),
        cwd=str(tmp_path),
        path=os.environ.get("PATH", "/bin"),
        writable=[],
        timeout=10.0,
    )


def test_incomplete_log_cannot_be_graded(unprivileged_launcher, monkeypatch):
    def fail_copy(pipe, descriptor):
        pipe.close()
        raise OSError("disk full")

    monkeypatch.setattr(launcher, "_copy_to_log", fail_copy)
    with pytest.raises(launcher.CleanupFailed, match="disk full"):
        launcher.run("true", **unprivileged_launcher)


def test_child_cannot_truncate_earlier_log_output(tmp_path, unprivileged_launcher):
    log = tmp_path / "output.log"
    cmd = (
        f"{sys.executable} -c 'import os; "
        'print("t.py::test_a FAILED", flush=True); '
        'exec("try:\\n os.ftruncate(1, 0); os.lseek(1, 0, 0)\\nexcept OSError:\\n pass"); '
        'print("t.py::test_a PASSED")\''
    )
    code, timed_out, _ = launcher.run(cmd, **unprivileged_launcher)
    assert (code, timed_out) == (0, False)
    text = log.read_text(encoding="utf-8")
    assert "t.py::test_a FAILED\n" in text and "t.py::test_a PASSED\n" in text
