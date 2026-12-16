"""Local merge history with GitHub's original targets and retargeting events."""

from __future__ import annotations

import json
import subprocess

import pytest

from repo2rlenv import github
from repo2rlenv.pipelines.pr_chain import ChainRejected, replay_chain


@pytest.fixture
def stack(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    (tmp_path / "tests").mkdir()
    records = {}
    for number in range(1, 7):
        parent = git("rev-parse", "HEAD")
        (tmp_path / f"part{number}.py").write_text(f"value = {number}\n")
        (tmp_path / "tests" / f"test_part{number}.py").write_text(
            f"def test_part{number}():\n    assert True\n"
        )
        git("add", ".")
        git("commit", "-qm", f"part {number}")
        merge = git("rev-parse", "HEAD")
        records[f"pr{number}"] = {
            "title": f"Fix behavior {number}",
            "body": "A separate request for this round.",
            "url": f"https://github.com/example/project/pull/{number}",
            "mergedAt": "2026-01-01T00:00:00Z",
            "isCrossRepository": False,
            "headRefName": f"branch-{number}",
            "baseRefName": "main",
            "headRefOid": merge,
            "timelineItems": {
                "nodes": [{"previousRefName": f"branch-{number - 1}"}] if number > 1 else []
            },
            "mergeCommit": {"oid": merge, "parents": {"nodes": [{"oid": parent}]}},
        }
    monkeypatch.setattr(
        github, "_run_gh", lambda *args, **kwargs: json.dumps({"data": {"repository": records}})
    )
    return records


def test_replay_preserves_dirty_index_and_uses_sliced_base(tmp_path, stack):
    index = tmp_path / ".git/index"
    (tmp_path / "part1.py").write_text("unrelated edit\n")
    subprocess.run(["git", "add", "part1.py"], cwd=tmp_path, check=True)
    original = index.read_bytes()
    first, second, third = replay_chain(tmp_path, "example", "project", [2, 3, 4])
    assert first.pr.base_sha == stack["pr1"]["mergeCommit"]["oid"]
    assert first.omitted is None
    assert second.omitted == second.patch
    assert "part2.py" in third.omitted and "part3.py" not in third.omitted
    assert "part3.py" in third.solution and "part3.py" not in third.patch
    assert "test_part2.py" in third.cumulative_tests
    assert "test_part2.py" not in third.own_tests
    assert "test_part2.py" not in third.solution
    assert index.read_bytes() == original
    assert (tmp_path / "part1.py").read_text() == "unrelated edit\n"


@pytest.mark.parametrize("numbers", [[1, 3], [2, 1], [1, 1], [1], [1, 2, 3, 4, 5, 6, 7]])
def test_refuse_invalid_order_or_size(tmp_path, stack, numbers):
    with pytest.raises(ChainRejected):
        replay_chain(tmp_path, "example", "project", numbers)


def test_replay_ignores_git_whitespace_settings(tmp_path, stack, monkeypatch):
    expected = replay_chain(tmp_path, "example", "project", [1, 2])
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    for index, (key, value) in enumerate(
        [
            ("apply.whitespace", "error-all"),
            ("apply.ignoreWhitespace", "change"),
            ("diff.noprefix", "true"),
        ]
    ):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)
    assert replay_chain(tmp_path, "example", "project", [1, 2]) == expected


def test_missing_parent(tmp_path, stack):
    stack["pr2"]["mergeCommit"]["parents"]["nodes"] = []
    with pytest.raises(ChainRejected, match="missing merge parent"):
        replay_chain(tmp_path, "example", "project", [1, 2])


def test_adjacent_merges_are_insufficient(tmp_path, stack):
    stack["pr2"]["timelineItems"]["nodes"] = []
    with pytest.raises(ChainRejected, match="consecutive"):
        replay_chain(tmp_path, "example", "project", [1, 2])


def test_conflict_only_without_predecessor(tmp_path, stack):
    (tmp_path / "part6.py").write_text("value = 7\n")
    (tmp_path / "tests/test_part6.py").write_text("def test_next(): pass\n")
    subprocess.run(["git", "commit", "-qam", "edit existing"], cwd=tmp_path, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    stack["pr7"] = {
        **stack["pr6"],
        "timelineItems": {"nodes": [{"previousRefName": "branch-6"}]},
        "mergeCommit": {
            "oid": head,
            "parents": {"nodes": [{"oid": stack["pr6"]["mergeCommit"]["oid"]}]},
        },
    }
    with pytest.raises(ChainRejected, match="conflict"):
        replay_chain(tmp_path, "example", "project", [6, 7])
