"""The linked issue becomes the problem statement only when it is an issue."""

from __future__ import annotations

import json

import pytest

from repo2rlenv import github


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/o/n/issues/7", ("Parser crashes", "Steps to reproduce")),
        ("https://github.com/o/n/pull/7", None),
    ],
    ids=["issue", "pull request"],
)
def test_fetch_issue_returns_only_issues(monkeypatch, url, expected):
    def fake(args, token=None):
        return json.dumps({"title": "Parser crashes", "body": "Steps to reproduce", "url": url})

    monkeypatch.setattr(github, "_run_gh", fake)
    assert github.fetch_issue("o", "n", 7) == expected
