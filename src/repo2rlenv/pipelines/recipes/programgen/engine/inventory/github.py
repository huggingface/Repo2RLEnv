# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.models import SearchConfig
from repo2rlenv.pipelines.recipes.programgen.engine.network import validate_service_url


def search_github(config: SearchConfig) -> list[dict[str, Any]]:
    query = config.query
    if config.language:
        query += f" language:{config.language}"
    params = urllib.parse.urlencode(
        {"q": query, "per_page": config.limit, "sort": "stars", "order": "desc"}
    )
    base = validate_service_url(config.api_base).rstrip("/")
    token = _token(config.token_file)
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ProgramGen/0.2"}

    def api_request(url: str) -> urllib.request.Request:
        request = urllib.request.Request(url, headers=headers)
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        return request

    request = api_request(f"{base}/search/repositories?{params}")
    with urllib.request.urlopen(request, timeout=60) as response:
        data = json.loads(response.read().decode("utf-8"))
    items = data.get("items", []) if isinstance(data, dict) else []
    records = []
    for item in items[: config.limit]:
        if not isinstance(item, dict) or not item.get("full_name"):
            continue
        branch = str(item.get("default_branch") or "HEAD")
        commit_url = (
            f"{base}/repos/{item['full_name']}/commits/{urllib.parse.quote(branch, safe='')}"
        )
        with urllib.request.urlopen(api_request(commit_url), timeout=60) as response:
            commit = str(json.loads(response.read())["sha"])
        records.append(
            {
                "candidate_key": str(item["full_name"]).lower() + "@" + commit[:12],
                "commit_sha": commit,
                "repo": str(item["full_name"]),
                "full_name": str(item["full_name"]),
                "clone_url": str(
                    item.get("clone_url") or "https://github.com/" + str(item["full_name"]) + ".git"
                ),
                "default_branch": item.get("default_branch"),
                "description": item.get("description"),
                "language": item.get("language"),
                "stars": item.get("stargazers_count", 0),
            }
        )
    config.output.parent.mkdir(parents=True, exist_ok=True)
    with config.output.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    return records


def _token(path: Path | None) -> str | None:
    if path is None:
        return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not path.is_file():
        raise FileNotFoundError(f"GitHub token file does not exist: {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if "=" in value:
            key, value = value.split("=", 1)
            if key.strip().lower() not in {"token", "github_token", "gh_token"}:
                continue
        return value.strip().strip("\"'")
    return None
