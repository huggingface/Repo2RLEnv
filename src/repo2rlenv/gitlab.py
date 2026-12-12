"""GitLab merge-request client — mirrors the `github.py` surface.

Exposes `list_merged_prs` / `fetch_pr_diff` / `fetch_issue` with the SAME
signatures and `PullRequestSummary` return type as `github.py`, so the
PR-mining pipelines (`pr_diff`, `pr_runtime`) can run against gitlab.com via
the source dispatch in `provider.py`. GitLab "merge requests" map onto our
PR abstraction (a merged MR == a merged PR; `iid` == PR number).

Pure stdlib (`urllib`) — no extra dependency, no CLI. Verified against
**public** gitlab.com projects (no token needed). Private projects read a
`PRIVATE-TOKEN` header (from `$GITLAB_TOKEN`) for the `/api/v4` calls, but
the diff is fetched from a non-API web route that the header does NOT
authenticate — so **private repos are not yet supported** (needs a
session-/query-authed diff path; tracked as a follow-up). Scoped to
gitlab.com; self-hosted instances are out of scope.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

from repo2rlenv.github import PullRequestSummary

GITLAB_HOST = "https://gitlab.com"
GITLAB_API = f"{GITLAB_HOST}/api/v4"


class GitLabError(RuntimeError):
    pass


def _project_id(owner: str, name: str) -> str:
    """URL-encoded `namespace/project` path GitLab accepts as a project id."""
    return urllib.parse.quote(f"{owner}/{name}", safe="")


def _request(url: str, token: str | None, *, accept_json: bool = True):
    req = urllib.request.Request(url)
    if token:
        req.add_header("PRIVATE-TOKEN", token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise GitLabError(f"GitLab API {url} → HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise GitLabError(f"GitLab API {url} unreachable: {reason}") from exc
    if not accept_json:
        return raw
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise GitLabError(f"GitLab API {url} returned invalid JSON") from exc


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
    """List recently merged MRs newest-first (mirrors github.list_merged_prs)."""
    if limit <= 0:
        return []
    pid = _project_id(owner, name)
    # Single page (GitLab caps per_page at 100). Over-fetch ×3 to absorb
    # client-side draft/date filtering; for limit > ~33 only the newest 100
    # merged MRs are seen — fine for typical mining, paginate later if needed.
    per_page = min(limit * 3, 100)
    query = f"state=merged&order_by=updated_at&sort=desc&per_page={per_page}"
    if since:
        # Every MR merged on or after `since` was updated on or after `since`.
        query += f"&updated_after={since.isoformat()}T00:00:00Z"
    if until:
        # Every MR merged on or before `until` was created on or before `until`.
        query += f"&created_before={until.isoformat()}T23:59:59Z"
    rows = _request(f"{GITLAB_API}/projects/{pid}/merge_requests?{query}", token)
    if not isinstance(rows, list):
        raise GitLabError("GitLab API returned a non-list merge_requests payload")
    sorted_rows = sorted(
        (r for r in rows if isinstance(r, dict)),
        key=lambda r: r.get("merged_at") if isinstance(r.get("merged_at"), str) else "",
        reverse=True,
    )

    summaries: list[PullRequestSummary] = []
    for r in sorted_rows:
        if skip_drafts and r.get("draft"):
            continue
        merged_at = r.get("merged_at")
        if since or until:
            if not isinstance(merged_at, str) or len(merged_at) < 10:
                continue
            if since and merged_at[:10] < since.isoformat():
                continue
            if until and merged_at[:10] > until.isoformat():
                continue
        iid = r.get("iid")
        if not isinstance(iid, int) or isinstance(iid, bool):
            continue
        # `/changes` gives diff_refs.base_sha (the merge-base the task checks
        # out at) plus the changed-file list in one call.
        try:
            changes = _request(f"{GITLAB_API}/projects/{pid}/merge_requests/{iid}/changes", token)
        except GitLabError:
            continue
        if not isinstance(changes, dict):
            continue
        refs = changes.get("diff_refs")
        base_sha = refs.get("base_sha") if isinstance(refs, dict) else ""
        if not isinstance(base_sha, str) or not base_sha:
            continue
        head_sha = (refs.get("head_sha") if isinstance(refs, dict) else None) or r.get("sha") or ""
        raw_changes = changes.get("changes")
        files_list: list[str] = []
        if isinstance(raw_changes, list):
            for c in raw_changes:
                if not isinstance(c, dict):
                    continue
                for key in ("new_path", "old_path"):
                    path = c.get(key)
                    if isinstance(path, str) and path:
                        files_list.append(path)
        files = list(dict.fromkeys(files_list))
        summaries.append(
            PullRequestSummary(
                number=iid,
                title=r.get("title") or "",
                body=r.get("description") or "",
                state="merged",
                merged_at=merged_at if isinstance(merged_at, str) else None,
                base_ref=r.get("target_branch") or "",
                base_sha=base_sha,
                head_sha=head_sha if isinstance(head_sha, str) else "",
                is_draft=bool(r.get("draft")),
                url=r.get("web_url") or "",
                changed_files=files,
            )
        )
        if len(summaries) >= limit:
            break
    return summaries


def fetch_pr_diff(owner: str, name: str, number: int, *, token: str | None = None) -> str:
    """Return the MR's unified diff via the `<mr>.diff` web route (git-format).

    NOTE: this is a non-API route; the `PRIVATE-TOKEN` header does not
    authenticate it, so it works for PUBLIC projects only. Private-repo diff
    fetch needs a session-/query-authed path (follow-up).
    """
    project_path = urllib.parse.quote(f"{owner}/{name}", safe="/")
    url = f"{GITLAB_HOST}/{project_path}/-/merge_requests/{number}.diff"
    return _request(url, token, accept_json=False)


def fetch_issue(
    owner: str, name: str, number: int, *, token: str | None = None
) -> tuple[str, str] | None:
    """Return (title, description) for a GitLab issue, or None if unavailable."""
    try:
        issue = _request(f"{GITLAB_API}/projects/{_project_id(owner, name)}/issues/{number}", token)
    except GitLabError:
        return None
    if not isinstance(issue, dict):
        return None
    raw_title = issue.get("title")
    raw_body = issue.get("description")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    body = raw_body.strip() if isinstance(raw_body, str) else ""
    if not title and not body:
        return None
    return title, body
