import json
import re
from datetime import date

import pytest

from repo2rlenv import github


def _row(number, merged_at):
    return {
        "number": number,
        "title": f"PR {number}",
        "body": "",
        "state": "MERGED",
        "mergedAt": merged_at,
        "baseRefName": "main",
        "headRefOid": "h",
        "isDraft": False,
        "url": f"https://github.com/o/n/pull/{number}",
        "files": [],
    }


@pytest.fixture
def gh(monkeypatch):
    calls = []
    rows = [_row(1, "2026-07-02T00:00:00Z"), _row(2, "2026-07-10T00:00:00Z")]

    def fake(args, token=None):
        calls.append(args)
        return json.dumps(rows)

    monkeypatch.setattr(github, "_run_gh", fake)
    monkeypatch.setattr(github, "_fetch_base_sha", lambda *a, **k: "b" * 40)
    return calls


@pytest.mark.parametrize(
    "since,until,search",
    [
        (date(2026, 7, 1), date(2026, 7, 15), "merged:2026-07-01..2026-07-15"),
        (date(2026, 7, 1), None, "merged:>=2026-07-01"),
        (None, date(2026, 7, 15), "merged:<=2026-07-15"),
    ],
)
def test_date_window_is_searched_server_side(gh, since, until, search):
    prs = github.list_merged_prs("o", "n", limit=5, since=since, until=until)
    assert gh[0][gh[0].index("--search") + 1] == search
    assert [pr.number for pr in prs] == [2, 1]  # newest first, whatever the search order


def test_no_window_lists_newest_without_search(gh):
    github.list_merged_prs("o", "n", limit=5)
    assert "--search" not in gh[0]


def _serve(monkeypatch, rows, graphql):
    """Fake gh that answers the PR list, the batched query and single-PR lookups."""
    calls = []

    def fake(args, token=None):
        calls.append(args)
        if args[:2] == ["pr", "list"]:
            return json.dumps(rows)
        if args[:2] == ["api", "graphql"]:
            return graphql(args)
        return f"rest-{args[1].rsplit('/', 1)[1]}\n"

    monkeypatch.setattr(github, "_run_gh", fake)
    return calls


def _batched_shas(args):
    numbers = re.findall(r"pullRequest\(number: (\d+)\)", args[-1])
    prs = {f"pr{n}": {"baseRefOid": f"batch-{n}"} for n in numbers}
    return json.dumps({"data": {"repository": prs}})


@pytest.mark.parametrize("count,queries", [(1, 1), (100, 1), (150, 2)])
def test_base_shas_are_fetched_in_batches(monkeypatch, count, queries):
    rows = [_row(n, f"2026-07-02T00:{n // 60:02}:{n % 60:02}Z") for n in range(1, count + 1)]
    calls = _serve(monkeypatch, rows, _batched_shas)

    prs = github.list_merged_prs("o", "n", limit=count)

    assert [pr.number for pr in prs] == list(range(count, 0, -1))
    assert [pr.base_sha for pr in prs] == [f"batch-{pr.number}" for pr in prs]
    assert [args[:2] for args in calls[1:]] == [["api", "graphql"]] * queries


@pytest.mark.parametrize("error", [None, github.GitHubError("HTTP 502: Bad Gateway")])
def test_base_shas_fall_back_to_single_lookups(monkeypatch, error):
    def graphql(args):
        if error:
            raise error
        return json.dumps({"data": {"repository": {"pr1": None}}})

    rows = [_row(1, "2026-07-01T00:00:00Z"), _row(2, "2026-07-02T00:00:00Z")]
    _serve(monkeypatch, rows, graphql)

    prs = github.list_merged_prs("o", "n", limit=5)

    assert [(pr.number, pr.base_sha) for pr in prs] == [(2, "rest-2"), (1, "rest-1")]
