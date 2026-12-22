"""GitLab MR client — mocked HTTP unit tests + an opt-in live gitlab.com test."""

from __future__ import annotations

import http.client
import os
import tomllib
import urllib.request
from datetime import date

import pytest

from repo2rlenv import gitlab
from repo2rlenv.github import PullRequestSummary
from repo2rlenv.pipelines.pr_diff import PRDiffPipeline
from repo2rlenv.spec.input import GenerationInput, OutputSpec, PipelineSpec, RepoSpec
from repo2rlenv.spec.options import PRDiffOptions


@pytest.fixture
def mock_api(monkeypatch):
    """Stub `gitlab._request` with canned list/changes/diff responses."""
    list_rows = [
        {
            "iid": 107,
            "title": "Fix the thing. Closes #10",
            "description": "body text",
            "merged_at": "2020-10-19T20:38:47.843Z",
            "target_branch": "master",
            "draft": False,
            "sha": "78d5a90",
            "web_url": "https://gitlab.com/o/n/-/merge_requests/107",
        },
        {"iid": 8, "title": "WIP: skip me", "draft": True, "merged_at": "2020-01-01T00:00:00Z"},
    ]
    changes = {
        "diff_refs": {"base_sha": "e8a8572", "head_sha": "78d5a90", "start_sha": "e8a8572"},
        "changes": [{"new_path": "src/foo.py"}, {"new_path": "tests/test_foo.py"}],
    }

    def fake_request(url, token, *, accept_json=True):
        if url.endswith(".diff"):
            return "diff --git a/src/foo.py b/src/foo.py\n@@ -1 +1 @@\n-x\n+y\n"
        if "/changes" in url:
            return changes
        if "/issues/" in url:
            return {"title": "Issue title", "description": "issue body"}
        if "/merge_requests?" in url:
            return list_rows
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(gitlab, "_request", fake_request)


def test_list_merged_prs_shape_and_draft_skip(mock_api):
    prs = gitlab.list_merged_prs("o", "n", limit=10)
    assert len(prs) == 1  # the draft MR is skipped
    pr = prs[0]
    assert isinstance(pr, PullRequestSummary)
    assert pr.number == 107
    assert pr.base_sha == "e8a8572"  # from diff_refs
    assert pr.base_ref == "master"
    assert pr.changed_files == ["src/foo.py", "tests/test_foo.py"]
    assert pr.url.endswith("/merge_requests/107")


def test_fetch_pr_diff_is_git_format(mock_api):
    diff = gitlab.fetch_pr_diff("o", "n", 107)
    assert diff.startswith("diff --git a/src/foo.py b/src/foo.py")


def test_fetch_issue(mock_api):
    assert gitlab.fetch_issue("o", "n", 10) == ("Issue title", "issue body")


def test_project_id_url_encodes():
    assert (
        gitlab._project_id("python-devs", "importlib_resources")
        == "python-devs%2Fimportlib_resources"
    )


def test_request_wraps_invalid_json_and_transport_errors(monkeypatch):
    class FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=60: FakeResp(b"<html>"))
    with pytest.raises(gitlab.GitLabError, match="invalid JSON"):
        gitlab._request("https://gitlab.com/api/v4/projects/o%2Fn/merge_requests", None)

    for exc in (TimeoutError("timed out"), http.client.IncompleteRead(b"partial")):

        def fail_open(req, timeout=60, _exc=exc):
            raise _exc

        monkeypatch.setattr(urllib.request, "urlopen", fail_open)
        with pytest.raises(gitlab.GitLabError, match="unreachable"):
            gitlab._request("https://gitlab.com/api/v4/projects/o%2Fn/merge_requests", None)


@pytest.mark.parametrize("limit", [0, -3])
def test_list_merged_prs_nonpositive_limit_short_circuits(monkeypatch, limit):
    def fail(*args, **kwargs):
        raise AssertionError("should not hit GitLab API for non-positive limit")

    monkeypatch.setattr(gitlab, "_request", fail)
    assert gitlab.list_merged_prs("o", "n", limit=limit) == []


def test_list_merged_prs_sorts_newest_filters_dates_and_skips_missing_base_sha(monkeypatch):
    seen_urls: list[str] = []
    rows = [
        {"iid": 1, "merged_at": None, "draft": False},
        {"iid": 2, "merged_at": "2026-07-02T00:00:00Z", "draft": False, "title": "Older"},
        {"iid": 3, "merged_at": "2026-07-10T00:00:00Z", "draft": False, "title": "Newer"},
        {"iid": 4, "merged_at": "2026-07-12T00:00:00Z", "draft": False, "title": "No base"},
        {"iid": 5, "merged_at": "2026-08-01T00:00:00Z", "draft": False, "title": "After until"},
    ]
    changes_by_iid = {
        2: {"diff_refs": {"base_sha": "b2", "head_sha": "h2"}, "changes": None},
        3: {
            "diff_refs": {"base_sha": "b3", "head_sha": "h3"},
            "changes": [
                {"old_path": "src/a.py", "new_path": "src/b.py"},
                {"old_path": "src/deleted.py", "new_path": None},
                {"old_path": "src/b.py", "new_path": "src/b.py"},
            ],
        },
        4: {"diff_refs": {}, "changes": [{"new_path": "src/x.py"}]},
    }

    def fake_request(url, token, *, accept_json=True):
        seen_urls.append(url)
        if "/merge_requests?" in url:
            return rows
        for iid, payload in changes_by_iid.items():
            if f"/merge_requests/{iid}/changes" in url:
                return payload
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(gitlab, "_request", fake_request)
    prs = gitlab.list_merged_prs("o", "n", limit=5, since=date(2026, 7, 1), until=date(2026, 7, 15))
    assert "updated_after=2026-07-01T00:00:00Z" in seen_urls[0]
    assert "created_before=2026-07-15T23:59:59Z" in seen_urls[0]
    assert [pr.number for pr in prs] == [3, 2]
    assert prs[0].changed_files == ["src/b.py", "src/a.py", "src/deleted.py"]
    assert prs[1].changed_files == []


def test_list_merged_prs_rejects_non_list_payload(monkeypatch):
    monkeypatch.setattr(gitlab, "_request", lambda *a, **k: {"message": "404 Project Not Found"})
    with pytest.raises(gitlab.GitLabError, match="non-list"):
        gitlab.list_merged_prs("o", "n")


def test_fetch_pr_diff_quotes_segments_and_preserves_subgroups(monkeypatch):
    seen: list[str] = []

    def fake_request(url, token, *, accept_json=True):
        seen.append(url)
        return "diff --git a/x b/x\n"

    monkeypatch.setattr(gitlab, "_request", fake_request)
    gitlab.fetch_pr_diff("org/sub group", "proj#1", 42)
    assert seen == ["https://gitlab.com/org/sub%20group/proj%231/-/merge_requests/42.diff"]


@pytest.mark.parametrize(
    "payload",
    [
        {"title": "   ", "description": None},
        {"title": "", "description": "\n\t"},
        ["unexpected-list"],
        None,
    ],
)
def test_fetch_issue_returns_none_for_blank_or_non_dict_payload(monkeypatch, payload):
    monkeypatch.setattr(gitlab, "_request", lambda *a, **k: payload)
    assert gitlab.fetch_issue("o", "n", 10) is None


def test_fetch_issue_strips_whitespace(monkeypatch):
    monkeypatch.setattr(
        gitlab, "_request", lambda *a, **k: {"title": "  Title  ", "description": "  Body\n"}
    )
    assert gitlab.fetch_issue("o", "n", 10) == ("Title", "Body")


@pytest.mark.parametrize("group", ["acme", "contoso"])
def test_pr_diff_queries_and_names_nested_group_project(mock_api, monkeypatch, tmp_path, group):
    """Projects that share the last two path components stay separate (#361)."""
    urls: list[str] = []
    stub = gitlab._request

    def record(url, token, **kwargs):
        urls.append(url)
        return stub(url, token, **kwargs)

    monkeypatch.setattr(gitlab, "_request", record)
    spec = GenerationInput(
        repo=RepoSpec(url=f"https://gitlab.com/{group}/team/repo", access="public"),
        pipeline=PipelineSpec(name="pr_diff"),
        output=OutputSpec(destination=str(tmp_path), org="demo", dataset_name="test"),
    )
    options = PRDiffOptions(min_loc_changed=0)
    result = PRDiffPipeline(spec, options).run(tmp_path)

    assert result.emitted == 1
    api = f"https://gitlab.com/api/v4/projects/{group}%2Fteam%2Frepo/merge_requests"
    assert urls[0].startswith(f"{api}?")
    assert f"{api}/107/changes" in urls
    assert urls[-1] == f"https://gitlab.com/{group}/team/repo/-/merge_requests/107.diff"

    task_dir = tmp_path / f"{group}__team__repo-107"
    config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    assert config["task"]["name"] == f"demo/{group}__team__repo-107"
    assert config["metadata"]["repo2env"]["repo"] == f"{group}/team/repo"


@pytest.mark.skipif(
    not os.environ.get("R2E_LIVE_GITLAB"),
    reason="set R2E_LIVE_GITLAB=1 to hit the real gitlab.com API",
)
def test_live_gitlab_mr_mining():
    prs = gitlab.list_merged_prs("python-devs", "importlib_resources", limit=2)
    assert prs and prs[0].base_sha and prs[0].changed_files
    diff = gitlab.fetch_pr_diff("python-devs", "importlib_resources", prs[0].number)
    assert diff.startswith("diff --git")
