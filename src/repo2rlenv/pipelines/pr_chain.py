"""Replay a supplied stack of merged GitHub PRs before starting validation."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from repo2rlenv import github
from repo2rlenv.github import PullRequestSummary
from repo2rlenv.pipelines.pr_runtime import _files_in_patch, split_patch_and_test_patch

# GitHub can retarget the next PR to main when its predecessor merges.
_STACK_FIELDS = """
      title body url mergedAt isCrossRepository headRefName headRefOid baseRefName
      timelineItems(first:1, itemTypes:[BASE_REF_CHANGED_EVENT]) {
        nodes { ... on BaseRefChangedEvent { previousRefName } }
      }
      mergeCommit { oid parents(first:1) { nodes { oid } } }
"""


class ChainRejected(ValueError):
    """A candidate cannot supply reliable evidence for the next turn."""


@dataclass(frozen=True)
class ChainRound:
    pr: PullRequestSummary
    merge: str
    patch: str
    own_tests: str
    cumulative_tests: str
    solution: str
    omitted: str | None


def _lookup(owner: str, repo: str, numbers: list[int], token: str | None) -> list[dict]:
    if (
        not 2 <= len(numbers) <= 6
        or len(set(numbers)) != len(numbers)
        or any(type(number) is not int or number <= 0 for number in numbers)
    ):
        raise ChainRejected("expected 2–6 distinct positive PR numbers")
    fields = " ".join(
        f"pr{number}: pullRequest(number:{number}) {{ {_STACK_FIELDS} }}" for number in numbers
    )
    query = (
        "query($owner:String!, $repo:String!) { repository(owner:$owner, name:$repo) {"
        + fields
        + "} }"
    )
    result = github._run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"repo={repo}",
        ],
        token=token,
    )
    data = json.loads(result)["data"]["repository"]
    return [data[f"pr{number}"] for number in numbers]


def replay_chain(
    checkout: Path, owner: str, repo: str, numbers: list[int], *, token: str | None = None
) -> list[ChainRound]:
    return list(iter_chain(checkout, owner, repo, numbers, token=token))


def iter_chain(
    checkout: Path, owner: str, repo: str, numbers: list[int], *, token: str | None = None
) -> Iterator[ChainRound]:
    """Read the merge objects locally. Never check out or modify the user's files."""
    with tempfile.TemporaryDirectory() as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}

        def git(*args: str, patch: str | None = None) -> str:
            result = subprocess.run(
                ["git", "--no-replace-objects", *args],
                cwd=checkout,
                env=env,
                input=patch.encode() if patch is not None else None,
                capture_output=True,
                timeout=120,
            )
            if result.returncode:
                if patch is not None:
                    raise ChainRejected("patch conflict during replay")
                raise ChainRejected(
                    f"cannot {args[0]} in checkout: {result.stderr.decode(errors='replace').strip()}"
                )
            try:
                return result.stdout.decode()
            except UnicodeDecodeError as exc:
                raise ChainRejected("non-UTF-8 diff") from exc

        # Keep new trees and blobs for omission probes out of the source repository.
        objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = objects
        store = Path(directory) / "objects"
        store.mkdir()
        env["GIT_OBJECT_DIRECTORY"] = str(store)

        def diff(*refs: str) -> str:
            return git(
                "diff",
                "--no-renames",
                "--full-index",
                "--diff-algorithm=myers",
                "--unified=3",
                "--inter-hunk-context=0",
                "--binary",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-relative",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                *refs,
                "--",
            )

        def apply(previous: str, patch: str) -> str:
            git("read-tree", base)
            for part in (previous, patch):
                if part:
                    git(
                        "-c",
                        "apply.ignoreWhitespace=no",
                        "apply",
                        "--whitespace=nowarn",
                        "--cached",
                        "-",
                        patch=part,
                    )
            return diff("--cached", base)

        rounds: list[ChainRound] = []
        previous_head = None
        for number, data in zip(numbers, _lookup(owner, repo, numbers, token), strict=True):
            if (
                not data
                or not data["mergedAt"]
                or data["isCrossRepository"]
                or not data["mergeCommit"]
            ):
                raise ChainRejected("expected a merged same-repository PR")
            changes = data["timelineItems"]["nodes"]
            target = changes[0]["previousRefName"] if changes else data["baseRefName"]
            merge = data["mergeCommit"]["oid"]
            parents = data["mergeCommit"]["parents"]["nodes"]
            if not parents:
                raise ChainRejected("missing merge parent")
            parent = parents[0]["oid"]
            if not all(re.fullmatch("[0-9a-f]{40}", oid) for oid in (merge, parent)):
                raise ChainRejected("invalid merge history")
            if rounds and (parent != rounds[-1].merge or target != previous_head):
                raise ChainRejected("PRs do not form a consecutive stack")
            if git("rev-parse", f"{merge}^1").strip() != parent:
                raise ChainRejected("checkout disagrees with the merge parent")
            previous_head = data["headRefName"]
            if not rounds:
                base = parent
            patch, tests = split_patch_and_test_patch(diff(parent, merge))
            if not patch or not tests:
                raise ChainRejected("each PR needs source and test changes")
            solution, cumulative_tests = split_patch_and_test_patch(diff(base, merge))
            if apply(rounds[-1].solution if rounds else "", patch) != solution:
                raise ChainRejected("source replay differs from merge")
            omitted = None
            if rounds:
                omitted = apply(rounds[-2].solution if len(rounds) > 1 else "", patch)
            pr = PullRequestSummary(
                number=number,
                title=data["title"],
                body=data["body"],
                state="MERGED",
                merged_at=data["mergedAt"],
                base_ref=target,
                base_sha=parent,
                head_sha=data["headRefOid"],
                is_draft=False,
                url=data["url"],
                changed_files=sorted(_files_in_patch(patch) + _files_in_patch(tests)),
            )
            rounds.append(ChainRound(pr, merge, patch, tests, cumulative_tests, solution, omitted))
            yield rounds[-1]
