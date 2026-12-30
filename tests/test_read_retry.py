import subprocess
import sys
from unittest.mock import Mock

import pytest

from repo2rlenv.execution.read_retry import retry_read
from repo2rlenv.github import GitHubError, _run_gh, fetch_commit_diff, fetch_pr_diff


def test_observation_retries_timeout_but_not_validation(monkeypatch):
    monkeypatch.setattr("repo2rlenv.execution.read_retry.time.sleep", lambda _: None)
    operation = Mock(side_effect=[TimeoutError(), "completed"])
    assert retry_read(operation) == "completed"
    assert operation.call_count == 2
    invalid = Mock(side_effect=ValueError("invalid response"))
    with pytest.raises(ValueError):
        retry_read(invalid)
    assert invalid.call_count == 1


def test_daytona_connection_timeout_retries_observation(monkeypatch):
    monkeypatch.setattr("repo2rlenv.execution.read_retry.time.sleep", lambda _: None)
    error = type("DaytonaConnectionTimeoutError", (Exception,), {})()
    operation = Mock(side_effect=[error, "completed"])
    assert retry_read(operation) == "completed"
    assert operation.call_count == 2


@pytest.mark.parametrize("status,attempts", [(503, 3), (429, 3), (401, 1), (404, 1)])
def test_read_retries_transient_http_status_only(monkeypatch, status, attempts):
    monkeypatch.setattr("repo2rlenv.execution.read_retry.time.sleep", lambda _: None)
    error = RuntimeError("Provider response")
    error.status_code = status
    operation = Mock(side_effect=error)
    with pytest.raises(RuntimeError):
        retry_read(operation)
    assert operation.call_count == attempts


@pytest.mark.parametrize(
    "args,retries",
    [
        (["api", "repos/a/b"], 3),
        (["api", "repos/a/b", "--method", "POST"], 1),
        (["api", "repos/a/b", "-XPOST"], 1),
        (["api", "repos/a/b", "--method=POST"], 1),
        (["api", "repos/a/b", "-fstate=closed"], 1),
        (["api", "repos/a/b", "--field=state=closed"], 1),
        (["api", "repos/a/b", "--input=payload.json"], 1),
        (["pr", "list", "--repo", "a/b"], 3),
    ],
)
def test_github_only_retries_read_timeouts(monkeypatch, args, retries):
    monkeypatch.setattr("repo2rlenv.github.shutil.which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr("repo2rlenv.github.time.sleep", lambda _: None)
    run = Mock(side_effect=subprocess.TimeoutExpired("gh", 60))
    monkeypatch.setattr("repo2rlenv.github.subprocess.run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        _run_gh(args)
    assert run.call_count == retries


@pytest.mark.parametrize(
    "args,stderr,calls",
    [
        (
            ["pr", "list", "--repo", "a/b"],
            "HTTP 502: 502 Bad Gateway (https://api.github.com/graphql)",
            3,
        ),
        (["pr", "list", "--repo", "a/b"], "HTTP 404: Not Found", 1),
        (["api", "repos/a/b", "--method", "POST"], "HTTP 502: 502 Bad Gateway", 1),
    ],
)
def test_github_retries_server_errors_on_reads_only(monkeypatch, args, stderr, calls):
    monkeypatch.setattr("repo2rlenv.github.shutil.which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr("repo2rlenv.github.time.sleep", lambda _: None)
    run = Mock(return_value=subprocess.CompletedProcess(args, 1, b"", stderr.encode()))
    monkeypatch.setattr("repo2rlenv.github.subprocess.run", run)
    with pytest.raises(GitHubError, match="HTTP"):
        _run_gh(args)
    assert run.call_count == calls


def test_github_read_recovers_after_server_error(monkeypatch):
    monkeypatch.setattr("repo2rlenv.github.shutil.which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr("repo2rlenv.github.time.sleep", lambda _: None)
    failed = subprocess.CompletedProcess([], 1, b"", b"HTTP 503: Service Unavailable")
    run = Mock(side_effect=[failed, subprocess.CompletedProcess([], 0, b"[]", b"")])
    monkeypatch.setattr("repo2rlenv.github.subprocess.run", run)
    assert _run_gh(["pr", "list", "--repo", "a/b"]) == "[]"
    assert run.call_count == 2


def _stub_gh_output(monkeypatch, output: bytes):
    monkeypatch.setattr("repo2rlenv.github.shutil.which", lambda _: "/usr/bin/gh")
    real_run = subprocess.run
    script = f"import sys; sys.stdout.buffer.write({output!r}); sys.stderr.buffer.write(b'\\xff')"

    def run_python(cmd, **kwargs):
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr("repo2rlenv.github.subprocess.run", run_python)


def test_github_run_gh_replaces_invalid_utf8_bytes(monkeypatch):
    _stub_gh_output(monkeypatch, b"+caf\xe9\n")
    assert _run_gh(["pr", "diff", "1", "--repo", "a/b"]) == "+caf\ufffd\n"


def test_github_diffs_preserve_hunk_line_endings(monkeypatch):
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\r\n+new\r\n"
    _stub_gh_output(monkeypatch, diff.encode("utf-8"))
    assert fetch_pr_diff("a", "b", 1) == diff
    assert fetch_commit_diff("a", "b", "abc") == diff
