"""Report instruction text that repeats the reference patch or names a hidden test."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from repo2rlenv.pipelines.pr_runtime import _diff_blocks, _paths_in_diff_block
from repo2rlenv.quality.loop.artifacts import parse_task

INSTRUCTION, PATCH, TESTS = "instruction.md", "solution/patch.diff", "tests/f2p.json"

# Shorter lines recur in unrelated tasks, such as `return value` or `cmd := &Command{`.
_MIN_COPIED, _MIN_COPIED_FAIL = 16, 20
_DOCS = re.compile(
    r"^(docs?|documentation|examples?|news|changelog\.d)/|(^|/)(changes|changelog)$"
    r"|\.(mdx?|rst|lock)$",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"(^|\s)(#|//).*")
_FENCE = re.compile(r"\s*(```|~~~)")
_HEADING = re.compile(r"\s{0,3}#{1,6}\s")
_FIX_HEADING = re.compile(
    r"\s{0,3}#{1,6}\s+(proposed |suggested |possible )?(changes?|solutions?|fix(es)?)\b",
    re.IGNORECASE,
)
# A legitimate request can contain a declaration, import, comment or message.
_INTERFACE_OR_TEXT = re.compile(
    r"(async def|def|class|func|function|fn|type|interface|struct|enum|trait|import|from|use"
    r"|package|require|export|public|private|protected|pub|static)\b|#|//|/?\*|[\"'`]"
)


def _squash(line: str) -> str:
    return " ".join(line.split())


def _unmarked(line: str) -> str:
    """Drop the diff, quote or list marker in front of a line."""
    return _squash(line).lstrip(">+-* ")


def _words(*lines: str) -> set[str]:
    return {word for line in lines for word in re.findall(r"\w+", line) if len(word) >= 4}


def _is_identifier(name: str) -> bool:
    """Accept snake_case and camelCase only: a plain word may be ordinary prose."""
    return name.isidentifier() and ("_" in name.strip("_") or bool(re.search("[a-z][A-Z]", name)))


def _patch_lines(patch: str) -> tuple[list[str], list[str], list[str]]:
    """Return added, removed and unchanged lines, leaving out documentation and examples."""
    lines = {"+": [], "-": [], " ": []}
    for block in _diff_blocks(patch):
        if _DOCS.search(_paths_in_diff_block(block)[1]):
            continue
        in_hunk = False
        for line in block.split("\n"):
            if line.startswith("@@"):
                in_hunk = True
                lines[" "].append(line.split("@@", 2)[-1])
            elif in_hunk and line[:1] in lines:
                lines[line[0]].append(line[1:])
    return lines["+"], lines["-"], lines[" "]


def _test_name(test: str) -> str:
    """Drop the path, class, parameters and subtest from a test ID."""
    head = test.split("[", 1)[0]
    if " > " in head:  # Jest: `file > suite > title`
        return test.rsplit(" > ", 1)[-1]
    return head.rsplit("::", 1)[-1].split("/", 1)[0].rsplit(".", 1)[-1]


def find_leaks(instruction: str, patch: str, tests: list[str]) -> list[dict]:
    """Match each instruction line against the reference patch and fail-to-pass test IDs.

    Only a hidden test's name, or a line consisting of code the patch adds, is a
    `fail`. Matches that a legitimate request could contain are `review`.
    """
    added, removed, unchanged = _patch_lines(patch)
    moved = set(map(_squash, removed + unchanged))
    copied = {line for line in map(_squash, added) if len(line) >= _MIN_COPIED} - moved
    code = {
        _unmarked(line)
        for line in copied
        if len(line) >= _MIN_COPIED_FAIL
        and re.search(r"[=(\[{]", line)
        and any(map(_is_identifier, re.findall(r"\w+", line)))  # not just `if x is y(z):`
        and not _INTERFACE_OR_TEXT.match(line)
    }
    new_words = _words(*(_COMMENT.sub("", line) for line in added))
    changed_words = new_words | _words(*(_COMMENT.sub("", line) for line in removed))
    new_names = set(filter(_is_identifier, new_words - _words(*removed, *unchanged)))
    test_names = {name for name in map(_test_name, tests) if _is_identifier(name) or len(name) >= 8}

    matches: dict[tuple[int, str, str], set[str]] = defaultdict(set)
    sections: dict[int, set[str]] = {}
    section, fenced = None, False
    for number, raw in enumerate(instruction.split("\n"), 1):
        line, words = _squash(raw), _words(raw)
        if _FENCE.match(raw):
            fenced = not fenced
        for name in test_names:
            # `test_main.py` names a file, not the test `test_main`.
            if name in line and re.search(rf"(?<!\w){re.escape(name)}(?!\.?\w)", line):
                level = "fail" if _is_identifier(name) else "review"
                matches[number, "hidden_test_name", level].add(name)
        for text in copied:
            if text in line:
                level = "fail" if _unmarked(line) in code else "review"
                matches[number, "copied_line", level].add(text)
        if not fenced and words & new_names:
            matches[number, "new_identifier", "review"] |= words & new_names
        if not fenced and _HEADING.match(raw):
            section = sections.setdefault(number, set()) if _FIX_HEADING.match(raw) else None
        elif section is not None:
            section |= words & changed_words
    for number, shared in sections.items():
        if len(shared) >= 2:
            matches[number, "fix_section", "review"] = shared
    return [
        {
            "rule": rule,
            "level": level,
            "file": INSTRUCTION,
            "line": number,
            "excerpts": sorted(text),
        }
        for (number, rule, level), text in sorted(matches.items())
    ]


def _read(task: Path, name: str, problems: list[str]) -> str:
    try:
        text = (task / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"{name} is missing")
        return ""
    except (OSError, UnicodeDecodeError):
        problems.append(f"{name} cannot be read")
        return ""
    if not text.strip():
        problems.append(f"{name} is empty")
    return text


def _check(path: Path, show_excerpts: bool) -> dict:
    name, checksum, problems = path.name, None, []
    try:
        task = parse_task(path)
        name, checksum = task.name, task.checksum
    except (OSError, ValueError) as exc:
        problems.append(f"Harbor cannot load the task: {exc}")
    instruction = _read(path, INSTRUCTION, problems)
    patch = _read(path, PATCH, problems)
    if patch.strip() and not any(_patch_lines(patch)[:2]):
        problems.append(f"{PATCH} has no code changes to compare")
    listed = _read(path, TESTS, problems)
    tests = []
    if listed.strip():
        try:
            tests = json.loads(listed)
        except ValueError:
            tests = None
        if not (
            isinstance(tests, list)
            and tests
            and all(isinstance(t, str) and t.strip() for t in tests)
        ):
            problems.append(f"{TESTS} does not list any test names")
            tests = []

    findings = find_leaks(instruction, patch, tests)
    levels = {finding["level"] for finding in findings}
    if "fail" in levels:
        status = "fail"
    elif problems:
        status = "incomplete"
    else:
        status = "review" if levels else "no_match"
    if not show_excerpts:
        for finding in findings:
            del finding["excerpts"]
    return {
        "task": name,
        "checksum": checksum,
        "status": status,
        "not_checked": problems,
        "findings": findings,
    }


def leak_report(dataset: Path, *, show_excerpts: bool = False) -> dict:
    """Check every task under a directory; `no_match` does not prove there is no leak."""
    tasks = [_check(config.parent, show_excerpts) for config in sorted(dataset.rglob("task.toml"))]
    if not tasks:
        raise ValueError(f"No task.toml files under {dataset}")
    counts = Counter(task["status"] for task in tasks)
    return {
        "total": len(tasks),
        "failed": counts["fail"],
        "incomplete": counts["incomplete"],
        "review": counts["review"],
        "no_match": counts["no_match"],
        "tasks": tasks,
    }
