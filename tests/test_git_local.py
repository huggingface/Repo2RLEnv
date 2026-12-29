"""`git_local` helpers — tested against a tmp in-tree git repo.

We create a tiny repo with 3 commits + a merge in a temp directory and
exercise list_commits / show_diff / changed_files against it. No network,
no subprocess mocking — uses the real `git` CLI which our caller does too.
"""

from __future__ import annotations

import shutil
import subprocess
import unicodedata
from datetime import date
from pathlib import Path

import pytest

from repo2rlenv.git_local import (
    CommitInfo,
    GitError,
    changed_files,
    list_commits,
    show_diff,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not available")


def _git(*args: str, cwd: Path, committed_at: str | None = None) -> None:
    """Helper to run git with sensible defaults for tests."""
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(cwd),  # avoid user's ~/.gitconfig
        "PATH": "/usr/bin:/usr/local/bin:/bin",
    }
    if committed_at:
        env |= {"GIT_AUTHOR_DATE": committed_at, "GIT_COMMITTER_DATE": committed_at}
    r = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {r.stderr}")


@pytest.fixture
def tiny_repo(tmp_path: Path) -> Path:
    """Build a tiny repo with: init → 1st commit → 2nd commit → 3rd commit."""
    repo = tmp_path / "tiny"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)

    (repo / "foo.txt").write_text("hello\n")
    _git("add", "foo.txt", cwd=repo)
    _git("commit", "-q", "-m", "initial commit", cwd=repo)

    (repo / "bar.txt").write_text("hello bar\n")
    _git("add", "bar.txt", cwd=repo)
    _git("commit", "-q", "-m", "add bar with content", cwd=repo)

    (repo / "foo.txt").write_text("hello world\n")
    _git("add", "foo.txt", cwd=repo)
    _git(
        "commit",
        "-q",
        "-m",
        "fix: greet the world properly\n\nUpdates foo.txt to say world.",
        cwd=repo,
    )
    return repo


# -------------------------- list_commits --------------------------------------


def test_list_commits_returns_newest_first(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    assert len(commits) == 3
    # Most recent first (the "fix: greet" commit)
    assert commits[0].subject.startswith("fix: greet the world")
    # Oldest last
    assert commits[-1].subject == "initial commit"


def test_list_commits_respects_limit(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=2)
    assert len(commits) == 2


def test_list_commits_parses_parent_sha(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    # 3rd commit's parent is the 2nd commit's SHA
    assert commits[0].parent_sha == commits[1].sha
    # First commit (root) has no parent
    assert commits[-1].parent_sha == ""
    assert commits[-1].parents == []


def test_list_commits_parses_subject_and_body(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    top = commits[0]
    assert top.subject == "fix: greet the world properly"
    assert top.body == "Updates foo.txt to say world."


def test_list_commits_parses_author(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    assert commits[0].author_name == "Test"
    assert commits[0].author_email == "test@example.com"


def test_list_commits_authored_at_is_iso8601(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    # ISO8601 strict: starts with year + "-" + month
    assert commits[0].authored_at[:4].isdigit()
    assert commits[0].authored_at[4] == "-"


def test_list_commits_is_merge_detection(tmp_path: Path):
    """Construct a merge commit + verify CommitInfo.is_merge."""
    repo = tmp_path / "merger"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "a.txt").write_text("a\n")
    _git("add", "a.txt", cwd=repo)
    _git("commit", "-q", "-m", "main: initial", cwd=repo)
    _git("checkout", "-q", "-b", "feature", cwd=repo)
    (repo / "b.txt").write_text("b\n")
    _git("add", "b.txt", cwd=repo)
    _git("commit", "-q", "-m", "feature: add b", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)
    # Avoid fast-forward — force a merge commit
    _git("merge", "--no-ff", "-q", "-m", "Merge feature into main", "feature", cwd=repo)
    commits = list_commits(repo, limit=10)
    # The merge commit is newest
    merge = commits[0]
    assert merge.is_merge
    assert len(merge.parents) == 2


def test_list_commits_empty_when_outside_range(tiny_repo: Path):
    commits = list_commits(tiny_repo, since=date(2030, 1, 1), limit=10)
    assert commits == []


def test_list_commits_includes_the_whole_since_and_until_days(tmp_path: Path):
    repo = tmp_path / "dated"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    for committed_at in (
        "2026-02-28T23:59:59Z",
        "2026-03-01T00:00:00Z",
        "2026-03-01T23:59:59Z",
        "2026-03-02T00:00:00Z",
    ):
        _git(
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            committed_at,
            cwd=repo,
            committed_at=committed_at,
        )

    day = date(2026, 3, 1)

    def subjects(**window: date) -> list[str]:
        return [c.subject for c in list_commits(repo, **window)]

    assert subjects(since=day, until=day) == ["2026-03-01T23:59:59Z", "2026-03-01T00:00:00Z"]
    assert subjects(since=day)[-1] == "2026-03-01T00:00:00Z"
    assert subjects(until=day)[0] == "2026-03-01T23:59:59Z"


# -------------------------- show_diff -----------------------------------------


def test_show_diff_returns_unified_diff(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    top_sha = commits[0].sha
    diff = show_diff(tiny_repo, top_sha)
    # `git show --format= --patch` should produce the diff hunk for foo.txt
    assert "diff --git" in diff
    assert "foo.txt" in diff
    assert "+hello world" in diff
    assert "-hello\n" in diff or "-hello" in diff
    # No commit-info header (we asked for --format=)
    assert not diff.startswith("commit ")


def test_show_diff_handles_initial_commit(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    root_sha = commits[-1].sha
    # The initial commit has all-additions
    diff = show_diff(tiny_repo, root_sha)
    assert "+hello" in diff


@pytest.mark.parametrize("before", [None, b"old\r\nkeep\r\n"], ids=["add", "modify"])
def test_show_diff_round_trips_line_endings(tiny_repo: Path, tmp_path: Path, before: bytes | None):
    _git("config", "core.autocrlf", "false", cwd=tiny_repo)
    path = tiny_repo / "data.txt"
    if before is not None:
        path.write_bytes(before)
        _git("add", path.name, cwd=tiny_repo)
        _git("commit", "-qm", "add original", cwd=tiny_repo)

    after = b"new\r\nkeep\r\nlast\n"
    path.write_bytes(after)
    _git("add", path.name, cwd=tiny_repo)
    _git("commit", "-qm", "update data", cwd=tiny_repo)
    patch = tmp_path / "change.diff"
    patch.write_bytes(show_diff(tiny_repo, "HEAD").encode("utf-8"))

    _git("checkout", "-q", "HEAD^", cwd=tiny_repo)
    _git("apply", str(patch), cwd=tiny_repo)
    assert path.read_bytes() == after


# -------------------------- changed_files -------------------------------------


def test_changed_files_one_per_line(tiny_repo: Path):
    commits = list_commits(tiny_repo, limit=10)
    files = changed_files(tiny_repo, commits[0].sha)
    assert files == ["foo.txt"]


def test_changed_files_multi_file(tmp_path: Path):
    """A commit that touches 2 files should list both."""
    repo = tmp_path / "multi"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "a.txt").write_text("a\n")
    (repo / "b.txt").write_text("b\n")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "add a and b", cwd=repo)
    commits = list_commits(repo, limit=10)
    files = changed_files(repo, commits[0].sha)
    assert sorted(files) == ["a.txt", "b.txt"]


# -------------------------- errors --------------------------------------------


def test_show_diff_unknown_sha_raises(tiny_repo: Path):
    with pytest.raises(GitError):
        show_diff(tiny_repo, "0" * 40)


def test_commit_info_message_property():
    """`.message` joins subject + body the way `git show -s` would."""
    ci = CommitInfo(
        sha="x",
        parent_sha="y",
        parents=["y"],
        author_name="A",
        author_email="a@b",
        authored_at="2026-01-01T00:00:00Z",
        subject="fix: thing",
        body="More detail.",
    )
    assert ci.message == "fix: thing\n\nMore detail."


def test_commit_info_message_no_body():
    ci = CommitInfo(
        sha="x",
        parent_sha="",
        parents=[],
        author_name="A",
        author_email="a@b",
        authored_at="2026-01-01T00:00:00Z",
        subject="subject only",
        body="",
    )
    assert ci.message == "subject only"


def test_show_diff_replaces_invalid_utf8_bytes(tmp_path: Path):
    """A commit touching a non-UTF-8 fixture must not raise UnicodeDecodeError."""
    repo = tmp_path / "latin1"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "fixture.txt").write_bytes(b"caf\xe9\n")
    _git("add", "fixture.txt", cwd=repo)
    _git("commit", "-q", "-m", "add latin1 fixture", cwd=repo)

    sha = list_commits(repo, limit=1)[0].sha
    diff = show_diff(repo, sha)
    assert "fixture.txt" in diff
    assert "+caf\ufffd" in diff


def test_changed_files_preserves_unquoted_non_ascii_paths(tmp_path: Path):
    """changed_files must return raw UTF-8 paths rather than git's C-escaped quotes."""
    repo = tmp_path / "unicode_paths"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "caf\u00e9.txt").write_text("v1\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "add unicode file", cwd=repo)

    (repo / "caf\u00e9.txt").write_text("v2\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "update unicode file", cwd=repo)

    commits = list_commits(repo, limit=2)
    for commit in commits:
        files = changed_files(repo, commit.sha)
        assert len(files) == 1
        assert not files[0].startswith('"')
        assert unicodedata.normalize("NFC", files[0]) == "caf\u00e9.txt"
