"""In-container verifier for pr_diff tasks (6-component reward).

This module is the **standalone verifier** that runs inside the task's
Docker container, NOT a helper used at generation time. Generation emits
its source as ``tests/verifier.py``. Harbor delivers it at verify time,
and ``tests/test.sh`` invokes it with the oracle, predicted patch and instruction.

Reward = weighted sum of 6 components (5 deterministic + 1 required LLM):

  format_valid    (0 or 1)      — predicted parses as a unified diff (guard)
  size_sanity     ([0, 1])      — min(oracle_loc, pred_loc) / max(...)
                                  catches "rampage through the codebase"
  file_targeting  ([0, 1])      — F1 over changed-file sets (NOT Jaccard —
                                  symmetric penalty over-punishes extras)
  region_overlap  ([0, 1])      — predicted hunks overlap oracle hunks
                                  (strongest spatial-localization signal)
  similarity      ([0, 1])      — SequenceMatcher ratio over +/- lines only
                                  (no free credit for context lines)
  llm_judge       ([0, 1] or null) — an LLM rates "does this address the issue?"
                                     Anthropic Haiku by default; any OpenAI-
                                     compatible server via ``R2E_JUDGE_ENDPOINT``.
                                     null when the judge is unavailable
                                     (no key or model, network, unreadable
                                     reply) → ungraded, no reward file; a
                                     reply without a valid score (refusal,
                                     content filter, empty, no "score") → a
                                     graded 0

Default weights: 0.00 / 0.08 / 0.12 / 0.20 / 0.10 / 0.50 (retuned from
the original 0.05 / 0.05 / 0.10 / 0.20 / 0.20 / 0.40 after a 23-task
pilot — see the comment block above ``_DEFAULT_WEIGHTS`` below).
Override per-task via ``task.toml.metadata`` or per-run via env vars
``R2E_W_FORMAT`` / ``R2E_W_SIZE`` / ``R2E_W_FILE`` / ``R2E_W_REGION`` /
``R2E_W_SIM`` / ``R2E_W_JUDGE`` (pass via harbor ``--ve`` so they
reach the verifier container).

Judge routing, also via ``--ve``: ``R2E_JUDGE_MODEL`` picks the model
(default Haiku); ``R2E_JUDGE_ENDPOINT`` points at an OpenAI-compatible
server (vLLM, Ollama, a gateway) and switches the request to
``<endpoint>/chat/completions`` with a bearer token from
``R2E_JUDGE_API_KEY`` — or a placeholder when unset, since self-hosted
servers ignore it. ``ANTHROPIC_API_KEY`` is only read on the default
route and is never sent to a custom endpoint.

Final reward is clipped to [0, 1] and additionally clamped to ≤ 0.40
when ``size_sanity < 0.10`` (catastrophic-size hard cap — stops a
charitable judge from inflating scores on wildly wrong-sized patches).

Outputs (mirrors `_pr_runtime_verifier.py` after #75):
  /logs/verifier/reward.txt           — single float (Harbor reads this);
                                        graded runs only
  /logs/verifier/reward-details.json  — full component breakdown + status
      (structured diagnostics; Harbor's `reward.json` schema is flat-numeric-
      only, so the breakdown goes to the `reward-details.json` sidecar which
      Harbor renders under Verifier Logs → Rewards)

Pure stdlib — uses only ``difflib``, ``json``, ``os``, ``re``,
``urllib``, ``sys``. The same module is imported by the unit tests
under ``tests/test_pr_diff_verifier.py`` so the in-container behavior
stays in lockstep with what we test.
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Parsing helpers (shared by multiple components)
# ---------------------------------------------------------------------------

_DIFF_HEADER = "diff --git "
_HEADER_PATHS_RE = re.compile(r"a/(\S+) b/(\S+)")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_FILE_MARKER_RE = re.compile(r"^(?:---|\+\+\+) ")
_QUOTED_PATH_RE = re.compile(r'"(?:[^"\\]|\\(?:[abtnvfr"\\]|[0-3][0-7]{2}))+"')


def _git_path(raw: str) -> str | None:
    """Decode a path as Git prints it; ``None`` if its quoting is malformed.

    Git quotes a name with a special or non-ASCII character and writes its
    UTF-8 bytes as octal escapes: ``"caf\\303\\251.py"``.
    """
    if not raw.startswith('"'):
        return raw or None
    if not _QUOTED_PATH_RE.fullmatch(raw):
        return None
    name = raw[1:-1].encode("utf-8").decode("unicode_escape").encode("latin-1")
    # Bytes that aren't UTF-8 stay distinct instead of collapsing into one name.
    return name.decode("utf-8", "surrogateescape")


def _header_path(names: str) -> str | None:
    """The new path in ``a/<old> b/<new>``, or ``None`` if it is ambiguous.

    Names with spaces are not quoted, so the split is only certain when both
    sides are the same file. Git spells out renames and copies separately.
    """
    middle = len(names) // 2
    if names[middle : middle + 1] == " ":
        old, new = _git_path(names[:middle]), _git_path(names[middle + 1 :])
        if old and new:
            if old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]:
                return new[2:] or None
            if old == new:  # diff.noprefix
                return new
    m = _HEADER_PATHS_RE.fullmatch(names)
    return m.group(2) if m else None


def _read_diff(diff: str) -> tuple[dict[str, list[tuple[int, int]]], list[str], int]:
    """Return ``(hunks, lines, changes)`` of a unified diff.

    ``hunks`` maps each touched file to its pre-change line ranges. A file whose
    name can't be read is kept under its whole header line, so it still counts
    but can't pass for another file.

    ``lines`` holds the +/- lines and the ``---`` / ``+++`` file markers, and
    ``changes`` counts the former. Inside a hunk the header's line counts decide,
    because a deleted ``-- comment`` looks just like a file marker.
    """
    files: list[tuple[str, list[tuple[int, int]]]] = []
    lines: list[str] = []
    changes = old_left = new_left = 0
    # Not splitlines(): a form feed or U+2028 inside a line doesn't end it.
    for line in diff.split("\n"):
        sign = line[:1]
        if (old_left > 0 or new_left > 0) and sign in ("", " ", "+", "-", "\\"):
            old_left -= sign in ("", " ", "-")
            new_left -= sign in ("", " ", "+")
            if sign in ("+", "-"):
                lines.append(line)
                changes += 1
        elif line.startswith(_DIFF_HEADER):
            old_left = new_left = 0
            files.append((_header_path(line[len(_DIFF_HEADER) :]) or line, []))
        elif m := _HUNK_HEADER_RE.match(line):
            start, old_left, new_left = int(m[1]), int(m[2] or "1"), int(m[4] or "1")
            if files:
                files[-1][1].append((start, start + max(old_left - 1, 0)))
        elif _FILE_MARKER_RE.match(line):
            lines.append(line.split("\t")[0].strip())
        elif sign in ("+", "-"):
            lines.append(line)
            changes += 1
        elif files and line.startswith(("rename to ", "copy to ")):
            files[-1] = (_git_path(line.split(" to ", 1)[1]) or files[-1][0], files[-1][1])
    hunks: dict[str, list[tuple[int, int]]] = {}
    for path, ranges in files:
        hunks.setdefault(path, []).extend(ranges)
    return hunks, lines, changes


def file_paths(diff: str) -> set[str]:
    """Return the set of ``b/<path>`` paths touched by a unified diff."""
    return set(_read_diff(diff)[0])


def hunk_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """For each touched file, return list of (start_line, end_line) ranges
    on the **pre-change** side (the ``-`` numbers in ``@@ -X +Y @@``).

    Two patches to the same base share only these numbers. The ``+`` numbers
    also count the lines each patch added or removed further up the file.
    A pure insertion (``-N,0``) is the single point ``(N, N)``.
    """
    return _read_diff(diff)[0]


def _normalize_changes_only(diff: str) -> list[str]:
    """Return the +/- lines (the actual changes) for similarity scoring.

    Drops:
      - ``diff --git`` / ``index abc..def`` metadata
      - ``@@ ... @@`` hunk markers (volatile line numbers)
      - context lines (no +/- prefix) — these are unchanged code, scoring
        them inflates similarity for trivial patches
    Keeps file-marker lines (``--- a/foo`` / ``+++ b/foo``) so file identity
    stays in the comparison; normalizes off the tab+timestamp suffix git
    sometimes appends.
    """
    return _read_diff(diff)[1]


# ---------------------------------------------------------------------------
# Reward components
# ---------------------------------------------------------------------------


def format_valid(predicted: str) -> float:
    """1.0 if the predicted text looks like a unified diff; else 0.0.

    Requires both a ``diff --git`` header and at least one real +/- line
    (not the ``---`` / ``+++`` file-marker lines).
    """
    hunks, _, changes = _read_diff(predicted)
    return 1.0 if hunks and changes else 0.0


def file_targeting(oracle: str, predicted: str) -> float:
    """F1 over the changed-file sets.

    Why F1 instead of Jaccard:
      - Missing an oracle file (FN) is a *big* failure.
      - Touching one unrelated extra file (FP) is a small one.
      - Jaccard punishes both equally, which over-penalizes the agent
        for any extra exploration.
      - F1 weights TP twice, giving partial credit when the agent finds
        most-but-not-all of the oracle files even with some noise.

    Returns 1.0 if both sides touch zero files (degenerate).
    """
    o = file_paths(oracle)
    p = file_paths(predicted)
    if not o and not p:
        return 1.0
    tp = len(o & p)
    fn = len(o - p)
    fp = len(p - o)
    if tp == 0:
        return 0.0
    # F1 = 2·TP / (2·TP + FN + FP)
    return (2 * tp) / (2 * tp + fn + fp)


def _count_loc_changes(diff: str) -> int:
    """Number of real +/- lines (excluding file-marker lines)."""
    return _read_diff(diff)[2]


def size_sanity(oracle: str, predicted: str) -> float:
    """Penalize predicted patches that are wildly larger / smaller than the oracle.

    Returns ``min(oracle_loc, predicted_loc) / max(oracle_loc, predicted_loc)``.
    Both empty → 1.0 (degenerate but well-defined). One empty → 0.0.

    This is the "don't rampage through the codebase" guard — a 200-line
    diff for a 3-line oracle scores ~0.015 here even if every other
    component looks OK.
    """
    o_loc = _count_loc_changes(oracle)
    p_loc = _count_loc_changes(predicted)
    if o_loc == 0 and p_loc == 0:
        return 1.0
    if o_loc == 0 or p_loc == 0:
        return 0.0
    return min(o_loc, p_loc) / max(o_loc, p_loc)


def region_overlap(oracle: str, predicted: str, *, slack_lines: int = 5) -> float:
    """For each oracle hunk, did the predicted diff edit a line within
    ``slack_lines`` of that hunk in the same file?

    Returns the fraction of oracle hunks that have at least one matching
    predicted hunk, compared by line number before the change.
    ``slack_lines`` tolerates slight line-number drift
    when git diff renders the predicted hunk at a different offset.
    """
    o_ranges = hunk_ranges(oracle)
    p_ranges = hunk_ranges(predicted)
    total = sum(len(v) for v in o_ranges.values())
    if total == 0:
        return 1.0  # oracle has no hunks (degenerate)
    matched = 0
    for fname, ranges in o_ranges.items():
        p_in_file = p_ranges.get(fname, [])
        for o_start, o_end in ranges:
            for p_start, p_end in p_in_file:
                # Interval overlap with slack — max(starts) <= min(ends) + slack
                if max(o_start, p_start) <= min(o_end, p_end) + slack_lines:
                    matched += 1
                    break
    return matched / total


def similarity(oracle: str, predicted: str) -> float:
    """SequenceMatcher ratio over +/- lines only.

    No free credit for context lines — fixes the v0.8.1 inflation where a
    one-line fix scored ~0.7 just because the 3 context lines on either
    side were "matched".
    """
    if not predicted.strip():
        return 0.0
    o = _normalize_changes_only(oracle)
    p = _normalize_changes_only(predicted)
    if not o:
        return 0.0
    # Exact matching is quadratic-or-worse on repeated lines: 200 x 2,000
    # identical changed lines take ~2 s, 500 x 5,000 take ~35 s, which can
    # run the verifier past Harbor's timeout. Above this many line pairs,
    # fall back to difflib's popular-element heuristic, which stays fast.
    exact = len(o) * len(p) <= _SIMILARITY_EXACT_PAIRS
    return difflib.SequenceMatcher(a=o, b=p, autojunk=not exact).ratio()


_SIMILARITY_EXACT_PAIRS = 400_000

# A predicted patch over 10x the oracle's changed lines is already a
# catastrophic size mismatch (size_sanity < 0.10). Past this floor such a
# patch is a graded 0 instead of being scored, so one huge file can't slow
# the verifier past its timeout and turn a failing episode into a dropped,
# ungraded one. The byte cap stops it from being read at all.
_MAX_PREDICTED_FACTOR = 10
_MAX_PREDICTED_FLOOR_LOC = 1_000
_MAX_PREDICTED_BYTES = 16 * 1024 * 1024


def predicted_too_large(oracle: str, predicted: str) -> bool:
    """Whether the predicted patch is too large to score (a graded 0)."""
    limit = max(_MAX_PREDICTED_FACTOR * _count_loc_changes(oracle), _MAX_PREDICTED_FLOOR_LOC)
    return _count_loc_changes(predicted) > limit


# ---------------------------------------------------------------------------
# LLM-as-judge (Anthropic Messages API, stdlib urllib)
# ---------------------------------------------------------------------------


_JUDGE_PROMPT = (
    "You are scoring a code-fix patch on whether it logically addresses the "
    "described issue. Output a single JSON object: "
    '{{"score": <float in [0,1]>, "reasoning": "<<=30 words"}}.\n\n'
    "DO NOT use the oracle to grade. Score on:\n"
    "  - Does the predicted diff touch code regions that could plausibly fix the issue?\n"
    "  - Is the change direction consistent with what the issue describes?\n"
    "  - Is it a real attempt (not boilerplate, not no-op)?\n\n"
    "Issue:\n{instruction}\n\n"
    "Oracle (reference fix for comparison only — don't grade on similarity to it):\n"
    "{oracle}\n\n"
    "Predicted:\n{predicted}\n\n"
    "Return ONLY the JSON object."
)


_DEFAULT_JUDGE_MODEL = "claude-haiku-4-5-20251001"
_ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
# Bearer token for a self-hosted judge when R2E_JUDGE_API_KEY is unset. vLLM /
# Ollama ignore it; the OpenAI wire format still wants one. Same value llm.py uses.
_PLACEHOLDER_API_KEY = "EMPTY"


# Characters of the instruction and of each diff that the judge reads.
_JUDGE_MAX_CHARS = 4000
# Tests, docs, changelogs, CI config and lock files: they support a fix but are not the fix.
_SUPPORT_FILE_RE = re.compile(
    r"(?:^|/)(?:tests?|testing|testdata|e2e|__tests__|__snapshots__|docs?|examples?|\.github)/"
    r"|(?:^|/)(?:test_[^/]*|[^/]*_test|conftest)\.py$|_test\.go$|\.(?:test|spec)\.[cm]?[jt]sx?$"
    r"|\.(?:md|mdx|rst|txt|snap|lock)$|(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|go\.sum)$",
    re.IGNORECASE,
)


def _judge_excerpt(diff: str) -> str:
    """The part of a diff the judge reads, source files first when it is too long.

    Git lists files by path, so a changelog, docs or tests often come before the
    source. Cut in that order, the judge could be asked to score a fix it can't see.
    """
    if len(diff) <= _JUDGE_MAX_CHARS:
        return diff

    def is_support(block: str) -> bool:
        header = block.split("\n", 1)[0].removeprefix(_DIFF_HEADER)
        return bool(_SUPPORT_FILE_RE.search(_header_path(header) or ""))

    # A line of file content always starts with " ", "+" or "-", never "diff --git".
    blocks = re.split(rf"^(?={_DIFF_HEADER})", diff, flags=re.MULTILINE)
    return "".join(sorted(blocks, key=is_support))[:_JUDGE_MAX_CHARS]


def llm_judge(
    *,
    instruction: str,
    oracle: str,
    predicted: str,
    api_key: str,
    model: str = _DEFAULT_JUDGE_MODEL,
    timeout: int = 60,
    endpoint: str | None = None,
) -> tuple[float | None, str]:
    """Return ``(score, status)``.

    ``score`` is a float in [0, 1] on success, ``None`` on failure.
    ``status`` is a short string: ``"ok"`` / ``"no_api_key"`` /
    ``"no_judge_model"`` / ``"empty_predicted"`` / ``"network"`` /
    ``"parse"`` / ``"output_limit"`` / ``"missing_score"`` / ``"invalid_score"``.
    ``output_limit`` means the judge exhausted its configured token budget
    (ungraded, even if a partial answer contains a score). ``parse`` means
    the provider's body isn't JSON or has the wrong shape (ungraded); a reply
    with no usable text (refusal, content filter, empty) or no valid score is
    ``missing_score`` / ``invalid_score`` (a graded 0). A missing score never
    increases the other weights.

    ``endpoint`` — base URL of an OpenAI-compatible server. When set, the
    request goes to ``<endpoint>/chat/completions`` with ``api_key`` as a
    bearer token, at temperature 0, and ``model`` must be given explicitly;
    otherwise it goes to Anthropic's Messages API unchanged.
    """
    if not api_key:
        return None, "no_api_key"
    if endpoint and not model:
        return None, "no_judge_model"
    if not predicted.strip():
        return 0.0, "empty_predicted"

    # Truncate hard so we don't blow up the prompt for big diffs
    prompt = _JUDGE_PROMPT.format(
        instruction=instruction[:_JUDGE_MAX_CHARS],
        oracle=_judge_excerpt(oracle),
        predicted=_judge_excerpt(predicted),
    )
    payload: dict = {
        "model": model,
        "max_tokens": 200,
        "messages": [{"role": "user", "content": prompt}],
    }
    if endpoint:
        # Small self-hosted models are noisy judges at their default sampling
        # temperature (same input scoring 0.0 one call and 1.0 the next); pin
        # them to greedy. The Anthropic route keeps its defaults — the weights
        # were calibrated against them.
        payload["temperature"] = 0
        url = endpoint.rstrip("/") + "/chat/completions"
        headers = {
            "authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
    else:
        url = _ANTHROPIC_MESSAGES_URL
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return None, "network"

    try:
        response = json.loads(raw)
    except json.JSONDecodeError:
        return None, "parse"
    # Provider-reported truncation is a grader capacity failure, not evidence
    # that the submitted patch is wrong. Reasoning models can spend the entire
    # output budget before producing visible text. Never grade a partial score.
    if isinstance(response, dict):
        choices = response.get("choices")
        if endpoint:
            if (
                isinstance(choices, list)
                and choices
                and isinstance(choices[0], dict)
                and choices[0].get("finish_reason") == "length"
            ):
                return None, "output_limit"
        elif response.get("stop_reason") in {"max_tokens", "model_context_window_exceeded"}:
            return None, "output_limit"
    text = _judge_text(response, openai_compatible=bool(endpoint))
    if text is None:
        return None, "parse"

    # Pull the first JSON object out of the model's response
    m = re.search(r"\{[^{}]*\"score\"[^{}]*\}", text, re.DOTALL)
    if not m:
        return None, "missing_score"
    try:
        obj = json.loads(m.group(0))
        score = obj.get("score")
    except (json.JSONDecodeError, ValueError, TypeError):
        return None, "missing_score"
    if type(score) not in (int, float) or not 0 <= score <= 1 or not math.isfinite(score):
        return None, "invalid_score"
    return float(score), "ok"


def _judge_text(payload: object, *, openai_compatible: bool) -> str | None:
    """The judge's answer text, ``""`` when it gave none, ``None`` for a wrong shape.

    A refusal or a content filter is a well-formed reply with no usable text.
    The agent's patch is in the prompt, so it can provoke one: that is ``""``,
    which grades 0, not ``None``, which leaves the run ungraded.

    Anthropic: a refusal is HTTP 200 with ``stop_reason: "refusal"`` and
    ``content`` empty or holding partial text to discard. OpenAI-compatible:
    ``message.content`` is null with a ``refusal`` string or
    ``finish_reason: "content_filter"``.
    """
    if not isinstance(payload, dict):
        return None
    if openai_compatible:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return None
        if message.get("refusal") or choices[0].get("finish_reason") == "content_filter":
            return ""
        content = message.get("content")
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):  # content parts
            return "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text", ""), str)
            )
        return None
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    if payload.get("stop_reason") == "refusal":
        return ""
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type", "text") == "text"
        and isinstance(block.get("text"), str)
    )


# ---------------------------------------------------------------------------
# Combination
# ---------------------------------------------------------------------------


# Judge replies the agent can provoke: its patch text is part of the judge
# prompt, so it can steer the answer away from a valid score. These are a
# graded 0. An unreadable provider envelope (`parse`), missing configuration,
# a disabled judge, transport errors and an exhausted judge output budget leave
# the evaluation ungraded. Truncation alone cannot establish an incorrect patch.
_JUDGE_GRADED_ZERO = frozenset({"missing_score", "invalid_score"})


def evaluation_status(judge_score: float | None, judge_status: str) -> str:
    """`graded` when the judge scored or the agent can have caused its failure."""
    if judge_score is not None or judge_status in _JUDGE_GRADED_ZERO:
        return "graded"
    return "ungraded"


def combine(components: dict[str, float | None], weights: dict[str, float]) -> float:
    """Combine declared components, requiring a positively weighted judge.

    Without a judge score the result is 0. ``main`` records it as a graded 0
    when the agent can have caused the judge failure, and otherwise writes no
    reward file, so Harbor reports the trial as VERIFIER_FAILED.
    """
    if weights.get("llm_judge", 0) <= 0 or components.get("llm_judge") is None:
        return 0.0
    if any(w > 0 and components.get(k) is None for k, w in weights.items()):
        return 0.0
    return _weighted_mean(components, weights)


def _weighted_mean(components: dict[str, float | None], weights: dict[str, float]) -> float:
    available = [(k, w) for k, w in weights.items() if w > 0 and components.get(k) is not None]
    if not available:
        return 0.0
    # Relative weights need not sum to one. Scale first so large finite
    # overrides cannot overflow the numerator or denominator into NaN.
    scale = max(w for _, w in available)
    normalized = [(k, w / scale) for k, w in available]
    return sum(w * components[k] for k, w in normalized) / sum(w for _, w in normalized)


# ---------------------------------------------------------------------------
# Entry point (invoked by tests/test.sh inside the container)
# ---------------------------------------------------------------------------


# Weights retuned after a 23-task pilot. Rationale (LLM-as-reward-engineer
# analysis grounded in per-task component data):
#
#   - format_valid → 0.00: was 1.0 across ALL 21 evaluated tasks. Zero
#     discriminative signal — its 0.05 weight was pure dead weight.
#   - similarity → 0.10: Pearson ~0.85 correlation with region_overlap.
#     Carrying both at 0.20 double-counts positional accuracy and
#     additionally penalizes legitimate alternative implementations.
#   - llm_judge → 0.50: only component capturing semantic correctness
#     independent of textual form; diverges informatively from
#     similarity on cases like tokenizers (judge=0.72, sim=0.08).
#   - region_overlap stays 0.20: strongest spatial-localization signal.
#   - file_targeting → 0.12: leading indicator, less correlated with the
#     rest than region/similarity are with each other.
#   - size_sanity → 0.08: useful outlier detector for catastrophic
#     over/under-generation (prettier=0.01, serde=0.08).
#
# Total: 0.00 + 0.08 + 0.12 + 0.20 + 0.10 + 0.50 = 1.00.
_DEFAULT_WEIGHTS = {
    "format_valid": 0.00,
    "size_sanity": 0.08,
    "file_targeting": 0.12,
    "region_overlap": 0.20,
    "similarity": 0.10,
    "llm_judge": 0.50,
}

# Hard cap: when size_sanity < this threshold, clamp final reward to
# ≤ CATASTROPHIC_SIZE_CAP. Prevents a charitable judge from inflating
# the score on patches that are wildly the wrong size (catastrophic
# over- or under-generation).
_CATASTROPHIC_SIZE_THRESHOLD = 0.10
_CATASTROPHIC_SIZE_CAP = 0.40


def _read_weights_from_env() -> dict[str, float]:
    """Override defaults via R2E_W_* env vars (set in container by harbor)."""
    overrides = {
        "format_valid": os.environ.get("R2E_W_FORMAT"),
        "size_sanity": os.environ.get("R2E_W_SIZE"),
        "file_targeting": os.environ.get("R2E_W_FILE"),
        "region_overlap": os.environ.get("R2E_W_REGION"),
        "similarity": os.environ.get("R2E_W_SIM"),
        "llm_judge": os.environ.get("R2E_W_JUDGE"),
    }
    out = dict(_DEFAULT_WEIGHTS)
    for k, v in overrides.items():
        if v is None:
            continue
        try:
            value = float(v)
            if math.isfinite(value) and value >= 0:
                out[k] = value
        except (TypeError, ValueError):
            continue
    return out


def _judge_config_from_env() -> tuple[str, str, str | None]:
    """``(api_key, model, endpoint)`` for the judge, from the verifier env.

    With ``R2E_JUDGE_ENDPOINT`` set, the key comes from ``R2E_JUDGE_API_KEY``
    (placeholder when unset) and ``ANTHROPIC_API_KEY`` is never forwarded to
    the custom server. ``R2E_JUDGE_MODEL`` has no default on that route (a
    self-hosted server won't have Haiku): when unset, ``model`` comes back
    as ``""`` and ``llm_judge`` reports ``no_judge_model`` instead of
    calling out. Without an endpoint the default Anthropic route is
    unchanged.
    """
    endpoint = os.environ.get("R2E_JUDGE_ENDPOINT", "").strip() or None
    model = os.environ.get("R2E_JUDGE_MODEL", "").strip()
    if endpoint:
        api_key = os.environ.get("R2E_JUDGE_API_KEY", "").strip() or _PLACEHOLDER_API_KEY
        return api_key, model, endpoint
    return os.environ.get("ANTHROPIC_API_KEY", "").strip(), model or _DEFAULT_JUDGE_MODEL, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("oracle")
    parser.add_argument("predicted")
    parser.add_argument("instruction")
    parser.add_argument("--out-dir", default="/logs/verifier")
    args = parser.parse_args(argv)
    os.makedirs(args.out_dir, exist_ok=True)
    # This run is the only authority on the reward: an earlier or planted
    # reward file must not stand if this evaluation ends up ungraded.
    for name in ("reward.txt", "reward.json"):
        try:
            os.unlink(os.path.join(args.out_dir, name))
        except FileNotFoundError:
            pass
    oracle = _read_or_empty(args.oracle)
    try:
        oversized = os.path.getsize(args.predicted) > _MAX_PREDICTED_BYTES
    except OSError:
        oversized = False
    predicted = "" if oversized else _read_or_empty(args.predicted)
    if oversized or predicted_too_large(oracle, predicted):
        breakdown = {
            "final_reward": 0.0,
            "evaluation_status": "graded",
            "eval_trustworthy": False,
            "predicted_status": "predicted_too_large",
        }
        _write_outputs(args.out_dir, 0.0, breakdown)
        return 0
    instruction = _read_or_empty(args.instruction)
    api_key, judge_model, judge_endpoint = _judge_config_from_env()

    fv = format_valid(predicted)
    ss = size_sanity(oracle, predicted)
    ft = file_targeting(oracle, predicted)
    ro = region_overlap(oracle, predicted)
    sim = similarity(oracle, predicted)
    weights = _read_weights_from_env()
    if weights["llm_judge"] <= 0:
        judge_score, judge_status = None, "disabled"
    else:
        judge_score, judge_status = llm_judge(
            instruction=instruction,
            oracle=oracle,
            predicted=predicted,
            api_key=api_key,
            model=judge_model,
            endpoint=judge_endpoint,
        )

    components: dict[str, float | None] = {
        "format_valid": fv,
        "size_sanity": ss,
        "file_targeting": ft,
        "region_overlap": ro,
        "similarity": sim,
        "llm_judge": judge_score,
    }
    final = combine(components, weights)
    final = max(0.0, min(1.0, final))

    # Hard cap on catastrophic size mismatches. Without this, a charitable
    # judge can inflate the reward on patches that are dramatically the
    # wrong size (prettier scored 0.23 with size_sanity=0.011 — the judge
    # was lenient at 0.25 despite the patch being a near-no-op vs a
    # 500-line oracle). The cap kicks in only at the extremes.
    if ss < _CATASTROPHIC_SIZE_THRESHOLD:
        final = min(final, _CATASTROPHIC_SIZE_CAP)

    status = evaluation_status(judge_score, judge_status)
    breakdown = {
        # No reward exists for an ungraded evaluation: null, not a placeholder 0.
        "final_reward": round(final, 6) if status == "graded" else None,
        "evaluation_status": status,
        "eval_trustworthy": judge_score is not None,
        "diagnostic_similarity": round(
            _weighted_mean(components, {k: w for k, w in weights.items() if k != "llm_judge"}),
            6,
        ),
        "components": {k: (None if v is None else round(v, 6)) for k, v in components.items()},
        "weights": {k: round(v, 6) for k, v in weights.items()},
        "judge_model": judge_model if judge_status == "ok" else None,
        "judge_endpoint": judge_endpoint,
        "judge_status": judge_status,
    }

    _write_outputs(args.out_dir, final, breakdown)
    return 0


def _write_outputs(out_dir: str, final: float, breakdown: dict) -> None:
    # An ungraded evaluation writes no reward file. Harbor then raises
    # RewardFileNotFoundError: the trial is VERIFIER_FAILED, reward_valid is
    # false, and RL consumers (OpenEnv harbor_env -> TRL) drop the rollout
    # instead of training on a 0. Harbor's job mean and pass@k still count the
    # trial as 0, so evaluation stays fail-closed.
    if breakdown["evaluation_status"] == "graded":
        with open(os.path.join(out_dir, "reward.txt"), "w", encoding="utf-8") as f:
            f.write(f"{final:.6f}\n")
    # Harbor's `reward.json` must be a flat map of floats/ints (spec, see
    # <https://harborframework.com/docs/tasks>); our breakdown carries nested
    # dicts, judge strings, and status strings, so it goes to the sidecar the
    # Harbor UI renders under Verifier Logs → Rewards. Mirrors #75 (Neubig)
    # for `_pr_runtime_verifier.py`.
    with open(os.path.join(out_dir, "reward-details.json"), "w", encoding="utf-8") as f:
        json.dump(breakdown, f, indent=2)

    # Also print to stdout so harbor's log captures the breakdown
    print(json.dumps(breakdown, indent=2))


def _read_or_empty(path: str) -> str:
    # A patch may touch files in any encoding. The oracle was already decoded with
    # replacement characters when the task was generated; read both the same way.
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "combine",
    "file_paths",
    "file_targeting",
    "format_valid",
    "hunk_ranges",
    "llm_judge",
    "main",
    "predicted_too_large",
    "region_overlap",
    "similarity",
    "size_sanity",
]
