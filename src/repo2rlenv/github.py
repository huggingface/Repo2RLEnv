"""Thin GitHub client built on the `gh` CLI for auth simplicity.

We deliberately shell out to `gh` rather than depend on PyGithub:
  - `gh auth token` already gives us auth resolution for free
  - `gh api graphql` is easier than maintaining REST pagination logic
  - one less Python dep

If `gh` is not installed, we fall back to plain `curl`-style requests via
`urllib`. For v0.1 we only support the `gh`-installed path.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import date

logger = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    pass


@dataclass(slots=True)
class PullRequestSummary:
    number: int
    title: str
    body: str
    state: str
    merged_at: str | None
    base_ref: str
    base_sha: str
    head_sha: str
    is_draft: bool
    url: str
    changed_files: list[str]


# PRs per base-SHA request.
_BASE_SHA_BATCH = 100

_SERVER_ERROR_RE = re.compile(r"\bHTTP 5\d\d\b")


def _run_gh(args: list[str], token: str | None = None) -> str:
    if not shutil.which("gh"):
        raise GitHubError("gh CLI not found on PATH; install it or use a different auth path")
    env = None
    if token:
        import os

        env = {**os.environ, "GH_TOKEN": token}
    read_only = bool(args) and (
        (
            args[0] == "api"
            and not any(
                arg.startswith(("-X", "-f", "-F"))
                or arg.split("=", 1)[0] in {"--method", "--raw-field", "--field", "--input"}
                for arg in args[1:]
            )
        )
        or args[:2] in (["pr", "list"], ["pr", "view"], ["pr", "diff"])
    )
    attempts = 3 if read_only else 1
    for attempt in range(attempts):
        try:
            # Decode after capture so CRLF in PR and commit diffs survives intact.
            proc = subprocess.run(
                ["gh", *args],
                capture_output=True,
                timeout=60,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if attempt == attempts - 1:
                raise
        else:
            stderr = proc.stderr.decode("utf-8", "replace")
            # A read that hit a transient server error (`HTTP 502: Bad Gateway`) is retried too.
            if proc.returncode == 0 or attempt == attempts - 1:
                break
            if not _SERVER_ERROR_RE.search(stderr):
                break
        time.sleep(0.5 * 2**attempt)
    if proc.returncode != 0:
        raise GitHubError(f"gh {' '.join(args)!r} failed: {stderr.strip()}")
    return proc.stdout.decode("utf-8", "replace")


def _fetch_base_sha(owner: str, name: str, number: int, *, token: str | None = None) -> str | None:
    """
    Return a PR's base-branch commit SHA via the REST pulls endpoint, or None on failure.
    """
    try:
        raw = _run_gh(
            ["api", f"repos/{owner}/{name}/pulls/{number}", "--jq", ".base.sha"],
            token=token,
        )
    except GitHubError as exc:
        logger.warning("PR #%d: base_sha fetch failed, dropping: %s", number, exc)
        return None
    sha = raw.strip()
    if not sha:
        logger.warning("PR #%d: base_sha fetch returned empty, dropping", number)
        return None
    return sha


def _fetch_base_shas(
    owner: str, name: str, numbers: list[int], *, token: str | None = None
) -> dict[int, str]:
    """Return base-branch commit SHAs for several PRs, using a single GraphQL request.

    `gh pr list --json` only has `baseRefOid` in newer gh releases, but the API always does.
    Returns {} on failure, so the caller can ask for each PR on its own.
    """
    fields = " ".join(f"pr{n}: pullRequest(number: {n}) {{ baseRefOid }}" for n in numbers)
    query = (
        "query($owner: String!, $name: String!) "
        f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
    )
    try:
        raw = _run_gh(
            [
                "api",
                "graphql",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-f",
                f"query={query}",
            ],
            token=token,
        )
        prs = json.loads(raw)["data"]["repository"]
        return {n: prs[f"pr{n}"]["baseRefOid"] for n in numbers}
    except (GitHubError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        logger.info("batched base_sha fetch failed, fetching one by one: %s", exc)
        return {}


def _merged_window(since: date | None, until: date | None) -> str:
    """GitHub search qualifier for a merge-date window, or "" without one."""
    if since and until:
        return f"merged:{since.isoformat()}..{until.isoformat()}"
    if since:
        return f"merged:>={since.isoformat()}"
    if until:
        return f"merged:<={until.isoformat()}"
    return ""


def list_merged_prs(
    owner: str,
    name: str,
    *,
    limit: int = 50,
    since: date | None = None,
    until: date | None = None,
    skip_drafts: bool = True,
    token: str | None = None,
) -> list[PullRequestSummary]:
    """List merged PRs ordered newest-first.

    Uses `gh pr list`. A `since`/`until` window is sent to GitHub as a `merged:`
    search, so a window older than the newest PRs still finds its candidates.
    """
    args = [
        "pr",
        "list",
        "--repo",
        f"{owner}/{name}",
        "--state",
        "merged",
        "--limit",
        str(min(limit * 3, 1000)),  # over-fetch: drafts and unresolvable bases are dropped
        "--json",
        "number,title,body,state,mergedAt,baseRefName,headRefOid,isDraft,url,files",
    ]
    window = _merged_window(since, until)
    if window:
        args += ["--search", window]
    raw = _run_gh(args, token=token)
    # Search results come back in relevance order.
    rows = sorted(json.loads(raw), key=lambda r: r.get("mergedAt") or "", reverse=True)

    candidates = []
    for r in rows:
        if skip_drafts and r.get("isDraft"):
            continue
        merged_at = r.get("mergedAt")
        if since and merged_at and merged_at[:10] < since.isoformat():
            continue
        if until and merged_at and merged_at[:10] > until.isoformat():
            continue
        candidates.append(r)

    summaries: list[PullRequestSummary] = []
    base_shas: dict[int, str] = {}
    for i, r in enumerate(candidates):
        if i % _BASE_SHA_BATCH == 0:
            numbers = [c["number"] for c in candidates[i : i + _BASE_SHA_BATCH]]
            base_shas = _fetch_base_shas(owner, name, numbers, token=token)
        base_sha = base_shas.get(r["number"]) or _fetch_base_sha(
            owner, name, r["number"], token=token
        )
        if base_sha is None:
            continue
        files = [f["path"] for f in (r.get("files") or [])]
        summaries.append(
            PullRequestSummary(
                number=r["number"],
                title=r["title"] or "",
                body=r.get("body") or "",
                state=r["state"],
                merged_at=r.get("mergedAt"),
                base_ref=r.get("baseRefName") or "",
                base_sha=base_sha,
                head_sha=r.get("headRefOid") or "",
                is_draft=bool(r.get("isDraft")),
                url=r["url"],
                changed_files=files,
            )
        )
        if len(summaries) >= limit:
            break
    return summaries


def fetch_pr_diff(owner: str, name: str, number: int, *, token: str | None = None) -> str:
    """Return the unified diff for a PR via `gh pr diff`."""
    return _run_gh(
        ["pr", "diff", str(number), "--repo", f"{owner}/{name}"],
        token=token,
    )


def fetch_issue(
    owner: str, name: str, number: int, *, token: str | None = None
) -> tuple[str, str] | None:
    """Return (title, body) for an issue, or None if it can't be fetched.

    Used by `pr_runtime` to source the problem statement from the linked
    issue (the bug *report*) rather than the PR body (the *fix* description,
    which routinely leaks the solution — commit SHAs, the approach, even the
    grading test names). Mirrors SWE-bench, which builds problem statements
    from issue text.

    `gh issue view` also resolves numbers that are pull requests on the same
    repo; those return None, since a PR (`replaces the closed #123`) is not
    the bug report. Returns None on any error (issue deleted, cross-repo ref,
    etc.) so the caller can fall back to the PR body.
    """
    import json as _json

    try:
        raw = _run_gh(
            ["issue", "view", str(number), "--repo", f"{owner}/{name}", "--json", "title,body,url"],
            token=token,
        )
        data = _json.loads(raw)
    except (GitHubError, _json.JSONDecodeError):
        return None
    if re.search(r"/pull/\d+$", data.get("url") or ""):
        return None
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not title and not body:
        return None
    return title, body


def get_primary_language(owner: str, name: str, *, token: str | None = None) -> str | None:
    """Return GitHub's primary language string for a repo, or None on failure.

    Used by the pipeline-language compatibility pre-flight check so we can
    fail fast (before bootstrap) if a Python-only pipeline is pointed at a
    Go / Rust / etc. repo. The result is GitHub Linguist's classification
    (e.g. "Python", "Go", "TypeScript"); use
    `bootstrap.language.language_from_github_name` to map it to LanguageHint.
    """
    import json as _json

    try:
        raw = _run_gh(
            ["api", f"repos/{owner}/{name}", "--jq", ".language"],
            token=token,
        ).strip()
    except GitHubError:
        return None
    if not raw or raw == "null":
        return None
    # `gh api --jq` strips quotes, but unwrap if present
    try:
        return _json.loads(raw) if raw.startswith('"') else raw
    except _json.JSONDecodeError:
        return raw


def fetch_commit_diff(owner: str, name: str, sha: str, *, token: str | None = None) -> str:
    """Return the unified diff for a single commit via `gh api`.

    Hits `GET /repos/{owner}/{repo}/commits/{sha}` with the `diff` media
    type — same shape as `git show --format= <sha>` output.
    """
    return _run_gh(
        [
            "api",
            f"repos/{owner}/{name}/commits/{sha}",
            "-H",
            "Accept: application/vnd.github.v3.diff",
        ],
        token=token,
    )


def fetch_commit_parent(owner: str, name: str, sha: str, *, token: str | None = None) -> str:
    """Return the first parent SHA of `sha` via `gh api`.

    Returns "" if the commit has no parents (root commit) or on any error.
    """
    import json as _json

    try:
        raw = _run_gh(
            ["api", f"repos/{owner}/{name}/commits/{sha}"],
            token=token,
        )
        data = _json.loads(raw)
        parents = data.get("parents", []) or []
        if not parents:
            return ""
        return parents[0].get("sha", "") or ""
    except (GitHubError, _json.JSONDecodeError):
        return ""


def fetch_file_at_ref(
    owner: str, name: str, path: str, ref: str, *, token: str | None = None
) -> str | None:
    """Return a file's raw text content at a given ref, or None on failure.

    Hits `GET /repos/{owner}/{repo}/contents/{path}?ref={ref}` with the raw
    media type. Used to give an LLM the full pre-fix source when synthesizing
    a regression test (the diff alone lacks imports + surrounding code).
    """
    try:
        return _run_gh(
            [
                "api",
                f"repos/{owner}/{name}/contents/{path}?ref={ref}",
                "-H",
                "Accept: application/vnd.github.raw",
            ],
            token=token,
        )
    except GitHubError:
        return None
