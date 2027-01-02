"""Unit tests for `pipelines._pr_diff_verifier` — the in-container reward.

This is the same module that's base64-baked into pr_diff tasks. Testing
it as ordinary Python (rather than as a string blob) catches regressions
without spinning up Docker.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest

from repo2rlenv.pipelines._pr_diff_capture import capture
from repo2rlenv.pipelines._pr_diff_verifier import (
    _count_loc_changes,
    _judge_config_from_env,
    _normalize_changes_only,
    combine,
    file_paths,
    file_targeting,
    format_valid,
    hunk_ranges,
    llm_judge,
    region_overlap,
    similarity,
    size_sanity,
)

# ---------------------------------------------------------------------------
# Parsing primitives
# ---------------------------------------------------------------------------


def test_file_paths_extracts_b_paths() -> None:
    diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "index 1..2 100644\n"
        "diff --git a/tests/x.py b/tests/x.py\n"
    )
    assert file_paths(diff) == {"src/foo.py", "tests/x.py"}


def test_file_paths_empty() -> None:
    assert file_paths("") == set()


def test_hunk_ranges_single_file() -> None:
    diff = "diff --git a/foo.py b/foo.py\n@@ -10,3 +10,5 @@\n@@ -100,1 +102,1 @@\n"
    out = hunk_ranges(diff)
    assert out == {"foo.py": [(10, 12), (100, 100)]}


def test_hunk_ranges_no_count_default_one() -> None:
    """`@@ -10 +10 @@` (no comma-count) means 1 line."""
    diff = "diff --git a/x b/x\n@@ -10 +10 @@\n"
    assert hunk_ranges(diff) == {"x": [(10, 10)]}


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("@@ -10 +20,3 @@", (10, 10)),  # no count on the old side: one line
        ("@@ -40,0 +41,3 @@", (40, 40)),  # pure insertion after line 40
        ("@@ -0,0 +1,9 @@", (0, 0)),  # new file
        ("@@ -1,80 +0,0 @@", (1, 80)),  # deleted file
    ],
)
def test_hunk_ranges_uses_lines_before_the_change(header: str, expected: tuple[int, int]) -> None:
    assert hunk_ranges(f"diff --git a/x b/x\n{header}\n") == {"x": [expected]}


# ---------------------------------------------------------------------------
# format_valid
# ---------------------------------------------------------------------------


def test_format_valid_real_diff() -> None:
    assert format_valid("diff --git a/x.py b/x.py\n@@ -1 +1 @@\n-old\n+new\n") == 1.0


def test_format_valid_empty_zero() -> None:
    assert format_valid("") == 0.0


def test_format_valid_no_diff_header_zero() -> None:
    """Just `+/-` lines with no `diff --git` header isn't a real patch."""
    assert format_valid("+something\n-something_else\n") == 0.0


def test_format_valid_header_no_changes_zero() -> None:
    """Header but no +/- changes (only file markers) isn't a real patch."""
    assert format_valid("diff --git a/x b/x\n--- a/x\n+++ b/x\n") == 0.0


# ---------------------------------------------------------------------------
# file_targeting (F1)
# ---------------------------------------------------------------------------


def test_file_targeting_exact_match_one() -> None:
    diff = "diff --git a/foo.py b/foo.py\n"
    assert file_targeting(diff, diff) == 1.0


def test_file_targeting_no_overlap_zero() -> None:
    o = "diff --git a/foo.py b/foo.py\n"
    p = "diff --git a/bar.py b/bar.py\n"
    assert file_targeting(o, p) == 0.0


def test_file_targeting_partial_recall_two_of_three() -> None:
    """Oracle touches {a, b, c}; predicted touches {a, b, d, e}. F1 should
    give substantial credit (TP=2, FN=1, FP=2 → F1 = 4/(4+1+2) ≈ 0.57)."""
    o = "diff --git a/a b/a\ndiff --git a/b b/b\ndiff --git a/c b/c\n"
    p = "diff --git a/a b/a\ndiff --git a/b b/b\ndiff --git a/d b/d\ndiff --git a/e b/e\n"
    got = file_targeting(o, p)
    assert got == pytest.approx(4 / 7)


def test_file_targeting_is_not_jaccard() -> None:
    """Sanity check that we use F1, not Jaccard. Same case as above:
    Jaccard would be 2/5 = 0.4; F1 = 4/7 ≈ 0.57. Verify we get F1.
    """
    o = "diff --git a/a b/a\ndiff --git a/b b/b\ndiff --git a/c b/c\n"
    p = "diff --git a/a b/a\ndiff --git a/b b/b\ndiff --git a/d b/d\ndiff --git a/e b/e\n"
    got = file_targeting(o, p)
    assert got > 0.5  # F1 region, not Jaccard


def test_file_targeting_both_empty_one() -> None:
    assert file_targeting("", "") == 1.0


def test_file_targeting_predicted_empty_zero() -> None:
    o = "diff --git a/foo.py b/foo.py\n"
    assert file_targeting(o, "") == 0.0


# ---------------------------------------------------------------------------
# size_sanity
# ---------------------------------------------------------------------------


def test_size_sanity_equal_sizes_one() -> None:
    diff = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
    assert size_sanity(diff, diff) == 1.0


def test_size_sanity_rampage_low() -> None:
    """Predicted is 10x oracle → score ~0.1."""
    o = "diff --git a/x b/x\n+a\n-a\n"  # 2 lines
    p_lines = "\n".join(["+a"] * 20)  # 20 lines
    p = f"diff --git a/x b/x\n{p_lines}\n"
    s = size_sanity(o, p)
    assert s == pytest.approx(2 / 20)


def test_size_sanity_predicted_empty_zero() -> None:
    o = "diff --git a/x b/x\n+a\n-a\n"
    assert size_sanity(o, "") == 0.0


def test_size_sanity_both_empty_one() -> None:
    assert size_sanity("", "") == 1.0


# ---------------------------------------------------------------------------
# region_overlap
# ---------------------------------------------------------------------------


def test_region_overlap_exact_match_one() -> None:
    diff = "diff --git a/x b/x\n@@ -10,3 +10,5 @@\n"
    assert region_overlap(diff, diff) == 1.0


def test_region_overlap_wrong_file_zero() -> None:
    o = "diff --git a/foo b/foo\n@@ -10,3 +10,5 @@\n"
    p = "diff --git a/bar b/bar\n@@ -10,3 +10,5 @@\n"
    assert region_overlap(o, p) == 0.0


def test_region_overlap_off_by_three_lines_within_slack() -> None:
    """Slack=5 lines: a hunk 3 lines off should still match."""
    o = "diff --git a/x b/x\n@@ -10,3 +10,3 @@\n"  # lines 10-12
    p = "diff --git a/x b/x\n@@ -15,3 +15,3 @@\n"  # lines 15-17, 3-line gap
    assert region_overlap(o, p) == 1.0


def test_region_overlap_off_by_far_no_match() -> None:
    """Slack=5: 50 lines off → no match."""
    o = "diff --git a/x b/x\n@@ -10,1 +10,1 @@\n"
    p = "diff --git a/x b/x\n@@ -100,1 +100,1 @@\n"
    assert region_overlap(o, p) == 0.0


def test_region_overlap_one_of_two_hunks_matched() -> None:
    o = "diff --git a/x b/x\n@@ -10,1 +10,1 @@\n@@ -50,1 +50,1 @@\n"
    p = "diff --git a/x b/x\n@@ -10,1 +10,1 @@\n"
    assert region_overlap(o, p) == 0.5


# The oracle adds 100 lines at the top and changes line 203 of the base file.
_ORACLE_WITH_SHIFT = "diff --git a/x b/x\n@@ -1,6 +1,106 @@\n@@ -200,7 +300,7 @@\n"


def test_region_overlap_same_fix_without_the_oracle_insertion() -> None:
    """Lines 200-206 are one of the oracle's two regions."""
    p = "diff --git a/x b/x\n@@ -200,7 +200,7 @@\n"
    assert region_overlap(_ORACLE_WITH_SHIFT, p) == 0.5


def test_region_overlap_edit_at_the_shifted_line_numbers_zero() -> None:
    """Base lines 300-306 are far from both regions, 1-6 and 200-206."""
    p = "diff --git a/x b/x\n@@ -300,7 +300,7 @@\n"
    assert region_overlap(_ORACLE_WITH_SHIFT, p) == 0.0


def test_region_overlap_oracle_deletion_above_the_fix() -> None:
    o = "diff --git a/x b/x\n@@ -1,106 +1,6 @@\n@@ -200,7 +100,7 @@\n"
    p = "diff --git a/x b/x\n@@ -200,7 +200,7 @@\n"
    assert region_overlap(o, p) == 0.5


def test_region_overlap_predicted_insertion_above_the_fix() -> None:
    """The prediction shifts its own fix; it still edits base lines 200-206."""
    o = "diff --git a/x b/x\n@@ -200,7 +200,7 @@\n"
    p = "diff --git a/x b/x\n@@ -1,6 +1,106 @@\n@@ -200,7 +300,7 @@\n"
    assert region_overlap(o, p) == 1.0


@pytest.mark.parametrize(("line", "expected"), [(45, 1.0), (46, 0.0), (35, 1.0), (34, 0.0)])
def test_region_overlap_slack_around_a_pure_insertion(line: int, expected: float) -> None:
    """An insertion after line 40 matches edits up to five lines away."""
    o = "diff --git a/x b/x\n@@ -40,0 +140,3 @@\n"
    p = f"diff --git a/x b/x\n@@ -{line},1 +{line},1 @@\n"
    assert region_overlap(o, p) == expected


def test_region_overlap_new_file_one() -> None:
    o = "diff --git a/x b/x\n@@ -0,0 +1,50 @@\n"
    p = "diff --git a/x b/x\n@@ -0,0 +1,3 @@\n"
    assert region_overlap(o, p) == 1.0


def test_region_overlap_deleted_file_covers_all_its_lines() -> None:
    deleted = "diff --git a/x b/x\n@@ -1,80 +0,0 @@\n"
    edited = "diff --git a/x b/x\n@@ -40,7 +40,7 @@\n"
    assert region_overlap(deleted, edited) == 1.0
    assert region_overlap(edited, deleted) == 1.0


def test_region_overlap_rename_is_keyed_by_the_new_path() -> None:
    renamed = "diff --git a/old b/new\n@@ -10,3 +10,3 @@\n"
    in_place = "diff --git a/old b/old\n@@ -10,3 +10,3 @@\n"
    at_new_path = "diff --git a/new b/new\n@@ -10,3 +10,3 @@\n"
    assert region_overlap(renamed, renamed) == 1.0
    assert region_overlap(renamed, in_place) == 0.0
    assert region_overlap(renamed, at_new_path) == 1.0


def test_region_overlap_empty_prediction_zero() -> None:
    assert region_overlap(_ORACLE_WITH_SHIFT, "") == 0.0


# ---------------------------------------------------------------------------
# similarity (changes-only)
# ---------------------------------------------------------------------------


def test_similarity_identical_one() -> None:
    diff = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
    assert similarity(diff, diff) == 1.0


def test_similarity_predicted_empty_zero() -> None:
    o = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
    assert similarity(o, "") == 0.0


def test_similarity_ignores_context_lines() -> None:
    """Context lines (no +/- prefix) must NOT contribute to similarity.

    Two diffs with the SAME +/- changes but different context should be
    scored as identical.
    """
    o = "diff --git a/x b/x\n@@ -1,3 +1,3 @@\n ctx_a\n-old\n+new\n ctx_b\n"
    p = "diff --git a/x b/x\n@@ -100,3 +100,3 @@\n different_ctx_1\n-old\n+new\n different_ctx_2\n"
    assert similarity(o, p) == 1.0


def test_normalize_changes_only_drops_metadata_and_context() -> None:
    raw = (
        "diff --git a/x b/x\n"
        "index 1..2 100644\n"
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,3 +1,3 @@\n"
        " context_line\n"
        "-old_line\n"
        "+new_line\n"
        " more_context\n"
    )
    out = _normalize_changes_only(raw)
    assert out == ["--- a/x", "+++ b/x", "-old_line", "+new_line"]


# ---------------------------------------------------------------------------
# llm_judge (network calls fully mocked)
# ---------------------------------------------------------------------------


def test_llm_judge_no_api_key_returns_none() -> None:
    score, status = llm_judge(instruction="i", oracle="o", predicted="p", api_key="")
    assert score is None
    assert status == "no_api_key"


def test_llm_judge_empty_predicted_returns_zero() -> None:
    score, status = llm_judge(instruction="i", oracle="o", predicted="", api_key="key")
    assert score == 0.0
    assert status == "empty_predicted"


def test_llm_judge_happy_path() -> None:
    """Mock the API to return a well-formed score."""
    fake_response = (
        b'{"content": [{"text": "{\\"score\\": 0.73, '
        b'\\"reasoning\\": \\"plausible fix in right region\\"}"}]}'
    )

    with mock.patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value.read.return_value = fake_response
        score, status = llm_judge(
            instruction="fix the bug",
            oracle="diff --git a/x b/x\n",
            predicted="diff --git a/x b/x\n+fix\n",
            api_key="sk-test",
        )
    assert score == pytest.approx(0.73)
    assert status == "ok"


def test_llm_judge_network_error_returns_none() -> None:
    import urllib.error

    with mock.patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("connection refused"),
    ):
        score, status = llm_judge(instruction="i", oracle="o", predicted="p", api_key="sk-test")
    assert score is None
    assert status == "network"


def test_llm_judge_parse_error_returns_none() -> None:
    """Model returns prose without a JSON object — judge should bail."""
    fake_response = b'{"content": [{"text": "Plain prose, no JSON object here at all"}]}'

    with mock.patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value.read.return_value = fake_response
        score, status = llm_judge(instruction="i", oracle="o", predicted="p", api_key="sk-test")
    assert score is None
    assert status == "missing_score"


@pytest.mark.parametrize("value", [1.5, -0.2, True, None, "1", float("nan"), float("inf")])
def test_llm_judge_rejects_invalid_score(value) -> None:
    fake_response = json.dumps({"content": [{"text": json.dumps({"score": value})}]}).encode()
    with mock.patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value.read.return_value = fake_response
        score, status = llm_judge(instruction="i", oracle="o", predicted="p", api_key="sk-test")
    assert score is None
    assert status == "invalid_score"


# ---------------------------------------------------------------------------
# llm_judge — routing: Anthropic by default, OpenAI-compatible via endpoint
# ---------------------------------------------------------------------------


_ENDPOINT = "http://127.0.0.1:8000/v1"
_OPENAI_STYLE_OK = (
    b'{"choices": [{"message": {"role": "assistant", '
    b'"content": "{\\"score\\": 0.6, \\"reasoning\\": \\"ok\\"}"}}]}'
)


def _judge_via(endpoint, response: bytes, **kw):
    """Run llm_judge with urlopen mocked; return (score, status, Request)."""
    with mock.patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value.read.return_value = response
        score, status = llm_judge(
            instruction="i",
            oracle="diff --git a/x b/x\n",
            predicted="diff --git a/x b/x\n+fix\n",
            api_key=kw.pop("api_key", "EMPTY"),
            endpoint=endpoint,
            **kw,
        )
        req = m.call_args.args[0]
    return score, status, req


def test_llm_judge_default_route_is_anthropic() -> None:
    fake = b'{"content": [{"text": "{\\"score\\": 0.5}"}]}'
    score, status, req = _judge_via(None, fake, api_key="sk-ant", model="claude-x")
    assert status == "ok" and score == pytest.approx(0.5)
    assert req.full_url == "https://api.anthropic.com/v1/messages"
    assert req.get_header("X-api-key") == "sk-ant"
    assert req.get_header("Authorization") is None
    assert "temperature" not in json.loads(req.data)  # default route untouched


def test_llm_judge_endpoint_uses_openai_compatible_route() -> None:
    score, status, req = _judge_via(_ENDPOINT, _OPENAI_STYLE_OK, model="Qwen/Qwen3.5-4B")
    assert status == "ok" and score == pytest.approx(0.6)
    assert req.full_url == _ENDPOINT + "/chat/completions"
    assert req.get_header("Authorization") == "Bearer EMPTY"
    assert req.get_header("X-api-key") is None
    body = json.loads(req.data)
    assert body["model"] == "Qwen/Qwen3.5-4B"
    assert body["messages"][0]["role"] == "user"
    assert body["temperature"] == 0  # greedy: small local judges are noisy otherwise


def test_llm_judge_endpoint_trailing_slash_and_explicit_key() -> None:
    _, status, req = _judge_via(_ENDPOINT + "/", _OPENAI_STYLE_OK, api_key="srv", model="m")
    assert status == "ok"
    assert req.full_url == _ENDPOINT + "/chat/completions"
    assert req.get_header("Authorization") == "Bearer srv"


def test_llm_judge_endpoint_requires_model() -> None:
    score, status = llm_judge(
        instruction="i", oracle="o", predicted="p", api_key="EMPTY", model="", endpoint=_ENDPOINT
    )
    assert score is None
    assert status == "no_judge_model"


def test_llm_judge_endpoint_anthropic_shaped_reply_is_parse_error() -> None:
    """A server answering in Anthropic's shape on the OpenAI route is a parse failure, not a crash."""
    anthropic_shaped = b'{"content": [{"text": "{\\"score\\": 0.9}"}]}'
    score, status, _ = _judge_via(_ENDPOINT, anthropic_shaped, model="m")
    assert score is None
    assert status == "parse"


def test_llm_judge_endpoint_null_content_is_missing_score() -> None:
    """Without a reported output limit, an empty answer follows the no-score policy."""
    null_content = b'{"choices": [{"message": {"content": null, "reasoning_content": "..."}}]}'
    score, status, _ = _judge_via(_ENDPOINT, null_content, model="m")
    assert score is None
    assert status == "missing_score"


@pytest.mark.parametrize("text", [None, "", '{"score":', '{"score": 1}'])
@pytest.mark.parametrize(
    ("endpoint", "stop_reason"),
    [(None, "max_tokens"), (None, "model_context_window_exceeded"), (_ENDPOINT, "length")],
)
def test_judge_output_limit_never_grades_a_partial_answer(endpoint, text, stop_reason):
    if endpoint:
        body = {
            "choices": [{"message": {"content": text}, "finish_reason": "length"}],
        }
    else:
        body = {
            "content": [] if text is None else [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
        }
    score, status, _ = _judge_via(endpoint, json.dumps(body).encode(), model="m")
    assert (score, status) == (None, "output_limit")


@pytest.mark.parametrize(
    "body",
    [
        # Anthropic refusal: HTTP 200, stop_reason "refusal", empty content.
        {"content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal"}},
        # Streaming-classifier refusal: partial text to discard.
        {"content": [{"type": "text", "text": '{"score": 1}'}], "stop_reason": "refusal"},
        # Empty answer.
        {"content": [], "stop_reason": "end_turn"},
    ],
)
def test_llm_judge_anthropic_refusal_or_empty_is_missing_score(body) -> None:
    score, status, _ = _judge_via(None, json.dumps(body).encode())
    assert (score, status) == (None, "missing_score")


@pytest.mark.parametrize(
    "body",
    [
        {"choices": [{"message": {"content": None, "refusal": "I can't help."}}]},
        {"choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]},
        {"choices": [{"message": {"content": '{"score": 1}'}, "finish_reason": "content_filter"}]},
        {"choices": [{"message": {"content": ""}}]},
    ],
)
def test_llm_judge_endpoint_refusal_or_filter_is_missing_score(body) -> None:
    score, status, _ = _judge_via(_ENDPOINT, json.dumps(body).encode(), model="m")
    assert (score, status) == (None, "missing_score")


@pytest.mark.parametrize(
    ("endpoint", "raw"),
    [
        (None, b"<html>bad gateway</html>"),
        (None, b'{"type": "error", "error": {"type": "overloaded_error"}}'),
        (None, b"[]"),
        (_ENDPOINT, b'{"error": {"message": "model not found"}}'),
        (_ENDPOINT, b'{"choices": []}'),
        (_ENDPOINT, b'{"choices": [{"message": "text"}]}'),
    ],
)
def test_llm_judge_wrong_shape_is_parse(endpoint, raw) -> None:
    score, status, _ = _judge_via(endpoint, raw, model="m")
    assert (score, status) == (None, "parse")


def test_llm_judge_endpoint_network_error() -> None:
    import urllib.error

    with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
        score, status = llm_judge(
            instruction="i",
            oracle="o",
            predicted="p",
            api_key="EMPTY",
            model="m",
            endpoint=_ENDPOINT,
        )
    assert score is None
    assert status == "network"


# ---------------------------------------------------------------------------
# _judge_config_from_env — what main() hands to llm_judge
# ---------------------------------------------------------------------------


_JUDGE_VARS = ("ANTHROPIC_API_KEY", "R2E_JUDGE_MODEL", "R2E_JUDGE_ENDPOINT", "R2E_JUDGE_API_KEY")


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in _JUDGE_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_judge_config_default_route_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    assert _judge_config_from_env() == ("", "claude-haiku-4-5-20251001", None)


def test_judge_config_default_route_with_key_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, ANTHROPIC_API_KEY=" sk-ant ", R2E_JUDGE_MODEL="claude-x")
    assert _judge_config_from_env() == ("sk-ant", "claude-x", None)


def test_judge_config_endpoint_withholds_anthropic_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(
        monkeypatch,
        ANTHROPIC_API_KEY="sk-ant",
        R2E_JUDGE_ENDPOINT=_ENDPOINT,
        R2E_JUDGE_MODEL="Qwen/Qwen3.5-4B",
    )
    api_key, model, endpoint = _judge_config_from_env()
    assert api_key == "EMPTY"
    assert (model, endpoint) == ("Qwen/Qwen3.5-4B", _ENDPOINT)


def test_judge_config_endpoint_explicit_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, R2E_JUDGE_ENDPOINT=_ENDPOINT, R2E_JUDGE_MODEL="m", R2E_JUDGE_API_KEY="srv")
    assert _judge_config_from_env() == ("srv", "m", _ENDPOINT)


def test_judge_config_endpoint_without_model_has_no_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch, R2E_JUDGE_ENDPOINT=_ENDPOINT)
    api_key, model, endpoint = _judge_config_from_env()
    assert api_key == "EMPTY"
    assert model == ""  # llm_judge turns this into status "no_judge_model"
    assert endpoint == _ENDPOINT


def test_judge_config_blank_endpoint_means_default_route(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, R2E_JUDGE_ENDPOINT="  ", ANTHROPIC_API_KEY="sk-ant")
    assert _judge_config_from_env() == ("sk-ant", "claude-haiku-4-5-20251001", None)


# ---------------------------------------------------------------------------
# combine — missing judges fail closed
# ---------------------------------------------------------------------------


_WEIGHTS = {
    "format_valid": 0.05,
    "size_sanity": 0.05,
    "file_targeting": 0.10,
    "region_overlap": 0.20,
    "similarity": 0.20,
    "llm_judge": 0.40,
}


def test_combine_all_components_present() -> None:
    comps: dict[str, float | None] = {
        "format_valid": 1.0,
        "size_sanity": 1.0,
        "file_targeting": 1.0,
        "region_overlap": 1.0,
        "similarity": 1.0,
        "llm_judge": 1.0,
    }
    assert combine(comps, _WEIGHTS) == pytest.approx(1.0)


def test_combine_judge_missing_returns_zero() -> None:
    """Similarity cannot substitute for missing correctness evidence."""
    comps: dict[str, float | None] = {
        "format_valid": 1.0,
        "size_sanity": 1.0,
        "file_targeting": 1.0,
        "region_overlap": 1.0,
        "similarity": 1.0,
        "llm_judge": None,
    }
    assert combine(comps, _WEIGHTS) == 0.0


def test_combine_partial_credit() -> None:
    """A valid judge preserves the weighted score."""
    comps: dict[str, float | None] = dict.fromkeys(_WEIGHTS, 0.5)
    assert combine(comps, _WEIGHTS) == pytest.approx(0.5)


def test_combine_all_none_returns_zero() -> None:
    comps: dict[str, float | None] = dict.fromkeys(_WEIGHTS, None)
    assert combine(comps, _WEIGHTS) == 0.0


# ---------------------------------------------------------------------------
# Default weights (post pilot-v4 retune)
# ---------------------------------------------------------------------------


def test_default_weights_sum_to_one() -> None:
    """The retuned defaults must still sum to 1.0 so reward stays in [0,1]."""
    from repo2rlenv.pipelines._pr_diff_verifier import _DEFAULT_WEIGHTS

    assert sum(_DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)


def test_default_weights_match_pilot_recommendations() -> None:
    """Codify the post-pilot retune so weights can't silently regress."""
    from repo2rlenv.pipelines._pr_diff_verifier import _DEFAULT_WEIGHTS

    assert _DEFAULT_WEIGHTS["format_valid"] == 0.0  # zero discriminative signal
    assert _DEFAULT_WEIGHTS["llm_judge"] >= 0.4  # most informative component
    assert (
        _DEFAULT_WEIGHTS["similarity"] < _DEFAULT_WEIGHTS["region_overlap"]
    )  # correlated → don't double-count


def _main_with_judge(tmp_path, monkeypatch, status):
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    diff = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
    for name, content in (("oracle", diff), ("predicted", diff), ("instruction", "Fix x")):
        (tmp_path / name).write_text(content)
    monkeypatch.setattr(verifier, "llm_judge", lambda **kwargs: (None, status))
    monkeypatch.setattr(verifier, "_read_weights_from_env", lambda: verifier._DEFAULT_WEIGHTS)
    assert (
        verifier.main(
            [
                str(tmp_path / "oracle"),
                str(tmp_path / "predicted"),
                str(tmp_path / "instruction"),
                "--out-dir",
                str(tmp_path / "out"),
            ]
        )
        == 0
    )
    return json.loads((tmp_path / "out/reward-details.json").read_text())


@pytest.mark.parametrize(
    "status", ["no_api_key", "no_judge_model", "network", "parse", "output_limit"]
)
def test_unavailable_judge_is_ungraded_even_for_oracle(tmp_path, monkeypatch, status):
    result = _main_with_judge(tmp_path, monkeypatch, status)
    assert result["final_reward"] is None
    assert result["evaluation_status"] == "ungraded"
    assert result["eval_trustworthy"] is False
    assert result["diagnostic_similarity"] == 1
    assert result["components"]["llm_judge"] is None
    assert result["judge_status"] == status
    # Ungraded: no reward file, so Harbor reports VERIFIER_FAILED.
    assert not (tmp_path / "out/reward.txt").exists()


@pytest.mark.parametrize("status", ["missing_score", "invalid_score"])
def test_unusable_judge_reply_is_a_graded_zero(tmp_path, monkeypatch, status):
    # The agent's patch is in the judge prompt, so it can provoke these replies:
    # dropping the rollout would let it dodge a failing episode.
    result = _main_with_judge(tmp_path, monkeypatch, status)
    assert result["final_reward"] == 0
    assert result["evaluation_status"] == "graded"
    assert result["eval_trustworthy"] is False
    assert result["judge_status"] == status
    assert (tmp_path / "out/reward.txt").read_text() == "0.000000\n"


def test_disabling_judge_never_enables_similarity_reward():
    assert combine(dict.fromkeys(_WEIGHTS, 1.0), {**_WEIGHTS, "llm_judge": 0}) == 0


@pytest.mark.parametrize("invalid", ["nan", "inf", "-1", "nope"])
def test_invalid_weight_overrides_keep_default(monkeypatch, invalid):
    from repo2rlenv.pipelines._pr_diff_verifier import _DEFAULT_WEIGHTS, _read_weights_from_env

    monkeypatch.setenv("R2E_W_JUDGE", invalid)
    assert _read_weights_from_env()["llm_judge"] == _DEFAULT_WEIGHTS["llm_judge"]


def test_large_relative_weights_do_not_overflow():
    assert combine(dict.fromkeys(_WEIGHTS, 0.5), dict.fromkeys(_WEIGHTS, 1e308)) == pytest.approx(
        0.5
    )


def test_disabled_judge_is_ungraded(tmp_path, monkeypatch):
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    weights = {**verifier._DEFAULT_WEIGHTS, "llm_judge": 0.0}
    monkeypatch.setattr(verifier, "_read_weights_from_env", lambda: weights)
    diff = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
    for name, content in (("oracle", diff), ("predicted", diff), ("instruction", "Fix x")):
        (tmp_path / name).write_text(content)
    args = [str(tmp_path / n) for n in ("oracle", "predicted", "instruction")]
    assert verifier.main([*args, "--out-dir", str(tmp_path / "out")]) == 0
    result = json.loads((tmp_path / "out/reward-details.json").read_text())
    assert result["judge_status"] == "disabled"
    assert result["evaluation_status"] == "ungraded" and result["final_reward"] is None
    assert not (tmp_path / "out/reward.txt").exists()


def _run_main(tmp_path, oracle, predicted):
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    for name, content in (("oracle", oracle), ("predicted", predicted), ("instruction", "Fix x")):
        (tmp_path / name).write_text(content)
    args = [str(tmp_path / n) for n in ("oracle", "predicted", "instruction")]
    assert verifier.main([*args, "--out-dir", str(tmp_path / "out")]) == 0
    return json.loads((tmp_path / "out/reward-details.json").read_text())


def test_patch_that_is_not_utf8_is_graded(tmp_path: Path) -> None:
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    raw = "diff --git a/x b/x\n@@ -1 +1 @@\n-café\n+cafés\n".encode("latin-1")
    (tmp_path / "predicted").write_bytes(raw)
    # What generation writes: `gh` and `git` output decoded with replacement.
    (tmp_path / "oracle").write_text(raw.decode("utf-8", errors="replace"), encoding="utf-8")
    (tmp_path / "instruction").write_text("Fix x")
    args = [str(tmp_path / n) for n in ("oracle", "predicted", "instruction")]
    with mock.patch.object(verifier, "llm_judge", return_value=(1.0, "ok")) as judge:
        assert verifier.main([*args, "--out-dir", str(tmp_path / "out")]) == 0
    assert "caf\ufffds" in judge.call_args.kwargs["predicted"]
    assert (tmp_path / "out/reward.txt").read_text() == "1.000000\n"


_SMALL = "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"


def test_main_removes_stale_reward_files_before_an_ungraded_result(tmp_path, monkeypatch):
    # A planted or earlier reward must not stand when this run is ungraded.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("R2E_JUDGE_ENDPOINT", raising=False)
    (tmp_path / "out").mkdir()
    (tmp_path / "out/reward.txt").write_text("1.0\n")
    (tmp_path / "out/reward.json").write_text('{"reward": 1}')
    result = _run_main(tmp_path, _SMALL, _SMALL)
    assert result["evaluation_status"] == "ungraded"
    assert not (tmp_path / "out/reward.txt").exists()
    assert not (tmp_path / "out/reward.json").exists()


def test_oversized_predicted_patch_is_a_graded_zero(tmp_path, monkeypatch):
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    monkeypatch.setattr(verifier, "llm_judge", lambda **kwargs: pytest.fail("judge called"))
    huge = "diff --git a/x b/x\n@@ -1 +1,1001 @@\n" + "+line\n" * 1001
    result = _run_main(tmp_path, _SMALL, huge)
    assert result["final_reward"] == 0
    assert result["evaluation_status"] == "graded"
    assert result["predicted_status"] == "predicted_too_large"
    assert (tmp_path / "out/reward.txt").read_text() == "0.000000\n"


def test_predicted_patch_over_the_byte_cap_is_not_read(tmp_path, monkeypatch):
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    monkeypatch.setattr(verifier, "_MAX_PREDICTED_BYTES", 10)
    monkeypatch.setattr(verifier, "llm_judge", lambda **kwargs: pytest.fail("judge called"))
    result = _run_main(tmp_path, _SMALL, _SMALL)
    assert result["predicted_status"] == "predicted_too_large"
    assert result["final_reward"] == 0


def test_size_cap_scales_with_the_oracle():
    from repo2rlenv.pipelines._pr_diff_verifier import predicted_too_large

    oracle = "diff --git a/x b/x\n" + "+a\n" * 500
    assert not predicted_too_large(oracle, "diff --git a/x b/x\n" + "+b\n" * 5000)
    assert predicted_too_large(oracle, "diff --git a/x b/x\n" + "+b\n" * 5001)
    assert not predicted_too_large(_SMALL, "diff --git a/x b/x\n" + "+b\n" * 1000)


def test_similarity_stays_fast_on_repeated_lines():
    import time

    oracle = "diff --git a/x b/x\n" + "+x\n" * 500
    predicted = "diff --git a/x b/x\n" + "+x\n+y\n" * 2500
    start = time.monotonic()
    value = similarity(oracle, predicted)
    assert 0 <= value <= 1
    # Exact matching takes ~35 s on this input; the fallback is near-instant.
    assert time.monotonic() - start < 5


# ---------------------------------------------------------------------------
# File names and changed lines as Git writes them
# ---------------------------------------------------------------------------


def _git_diff(repo: Path, base: dict[str, str], edited: dict[str, str | None]) -> str:
    """Commit ``base``, apply ``edited`` (``None`` deletes) and capture the patch."""

    def git(*args: str) -> str:
        identity = ["-c", "user.name=Example", "-c", "user.email=example@example.com"]
        command = ["git", "-C", str(repo), *identity, "-c", "commit.gpgsign=false", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout

    def write(files: dict[str, str | None]) -> None:
        for name, content in files.items():
            path = repo / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())

    repo.mkdir()
    write(base)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    write(edited)
    return capture(repo, git("rev-parse", "HEAD").strip()).decode()


_NAMES = [
    "src/a.py",
    "My App/b.py",
    "café.py",
    "中文 file.py",
    'say "hi".py',
    "back\\slash.py",
    "tab\there.py",
    "trailing ",
    "x b/x",
    "zz b/src/a.py",
]


@pytest.mark.parametrize("name", _NAMES)
def test_git_file_name_is_read_back(tmp_path: Path, name: str) -> None:
    diff = _git_diff(tmp_path / "r", {name: "1\n2\n"}, {name: "1\nTWO\n"})
    assert file_paths(diff) == {name}
    assert hunk_ranges(diff) == {name: [(1, 2)]}
    assert format_valid(diff) == 1.0


@pytest.mark.parametrize("name", ["My App/b.py", "café.py"])
def test_git_new_deleted_empty_and_renamed_files(tmp_path: Path, name: str) -> None:
    text = "".join(f"line {i}\n" for i in range(20))
    moved = f"moved {name}"
    new = _git_diff(tmp_path / "new", {"x": "1\n"}, {name: "1\n2\n"})
    assert hunk_ranges(new) == {name: [(0, 0)]}
    deleted = _git_diff(tmp_path / "deleted", {name: "1\n2\n"}, {name: None})
    assert hunk_ranges(deleted) == {name: [(1, 2)]}
    empty = _git_diff(tmp_path / "empty", {"x": "1\n"}, {name: ""})
    assert hunk_ranges(empty) == {name: []}
    binary = _git_diff(tmp_path / "binary", {name: "\0a"}, {name: "\0b"})
    assert hunk_ranges(binary) == {name: []}
    renamed = _git_diff(tmp_path / "renamed", {name: text}, {name: None, moved: text})
    assert "rename to " in renamed
    assert hunk_ranges(renamed) == {moved: []}


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("a/My App/run b/My App/run\nold mode 100644\nnew mode 100755", "My App/run"),
        ("a/old name b/new name\ncopy from old name\ncopy to new name", "new name"),
        ('a/x "b/caf\\303\\251"\nrename from x\nrename to "caf\\303\\251"', "café"),
        ("a/x b/x b/x b/x\nrename from x\nrename to x b/x b/x", "x b/x b/x"),
        ("My App/b.py My App/b.py", "My App/b.py"),  # diff.noprefix
        ("b/x.py b/x.py", "b/x.py"),  # diff.noprefix, in a folder named b
    ],
)
def test_file_paths_from_header_lines(header: str, expected: str) -> None:
    assert file_paths(f"diff --git {header}\n") == {expected}


def test_unreadable_name_counts_but_matches_no_other_file() -> None:
    hunk = "@@ -1 +1 @@\n-old\n+new\n"
    readable = f"diff --git a/z b/z\n{hunk}"
    unreadable = [
        f'diff --git "a/caf\\x" "b/caf\\x"\n{hunk}',  # not an escape Git writes
        f"diff --git a/x b/y b/z\n{hunk}",  # two ways to split, and no rename lines
    ]
    for diff in unreadable:
        for other in [readable, *(d for d in unreadable if d != diff)]:
            assert file_targeting(diff, other) == file_targeting(other, diff) == 0.0
            assert region_overlap(diff, other) == region_overlap(other, diff) == 0.0


def test_names_that_are_not_utf8_stay_distinct() -> None:
    names = [r"\351.py", r"\350.py", r"\303\251.py"]
    paths = [file_paths(f'diff --git "a/{n}" "b/{n}"\n') for n in names]
    assert len(set.union(*paths)) == 3


def test_changed_lines_that_look_like_file_markers_count(tmp_path: Path) -> None:
    base = {"a.sql": "-- one\n-- two\nselect 1;\n", "b.sql": "select 1;\n"}
    edited = {"a.sql": "++ three\nselect 1;\n", "b.sql": "select 2;\n"}
    diff = _git_diff(tmp_path / "r", base, edited)
    assert "\n--- one\n--- two\n+++ three\n" in diff
    assert _count_loc_changes(diff) == 5
    assert hunk_ranges(diff) == {"a.sql": [(1, 3)], "b.sql": [(1, 1)]}
    assert format_valid("diff --git a/x b/x\n@@ -1 +0,0 @@\n--- note\n") == 1.0


@pytest.mark.parametrize(
    ("hunks", "expected"),
    [
        ("@@ -0,0 +1 @@\n+++ i;\n", 1),  # new file with one line, `++ i;`
        ("@@ -1 +1 @@\n-end\n\\ No newline at end of file\n+++ i;\n", 2),
        # The next file's markers are not changes, with or without a Git header.
        ("@@ -1 +1 @@\n-old\n+new\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n-old\n+new\n", 4),
        ("@@ -1,3 +1,3 @@\ndiff --git a/y b/y\n--- a/y\n+++ b/y\n", 0),
    ],
)
def test_changed_lines_end_with_the_hunk(hunks: str, expected: int) -> None:
    assert _count_loc_changes(f"diff --git a/x b/x\n--- a/x\n+++ b/x\n{hunks}") == expected


def test_hunk_ranges_keeps_both_sections_of_a_type_change() -> None:
    """Git writes a file replaced by a symlink as a deletion and a new file."""
    deleted = "diff --git a/x b/x\n@@ -1,3 +0,0 @@\n-1\n-2\n-3\n"
    created = "diff --git a/x b/x\n@@ -0,0 +1 @@\n+target\n"
    assert hunk_ranges(deleted + created) == {"x": [(1, 3), (0, 0)]}


def test_only_a_newline_ends_a_changed_line(tmp_path: Path) -> None:
    """A page break or U+2028 inside a line must not shift the hunk's count."""
    diff = _git_diff(
        tmp_path / "r",
        {"x": "-- a\f-- b\u2028c\n-- d\nend"},
        {"x": "end\n"},
    )
    assert "\\ No newline at end of file" in diff
    assert _count_loc_changes(diff) == 4  # two comments, and `end` gains its newline
    assert "--- d" in _normalize_changes_only(diff)


def _reward(tmp_path: Path, monkeypatch, oracle: str, predicted: str) -> dict:
    from repo2rlenv.pipelines import _pr_diff_verifier as verifier

    monkeypatch.setattr(verifier, "llm_judge", lambda **kwargs: (0.8, "ok"))
    monkeypatch.setattr(verifier, "_read_weights_from_env", lambda: verifier._DEFAULT_WEIGHTS)
    return _run_main(tmp_path, oracle, predicted)


def test_reward_for_editing_the_wrong_spaced_file(tmp_path: Path, monkeypatch) -> None:
    """Both patches fix src/a.py. The oracle also edits b.py, the prediction z.py."""
    base = dict.fromkeys(["src/a.py", "My App/b.py", "My App/z.py"], "x\ny\n")
    fix = {"src/a.py": "x\nY\n"}
    oracle = _git_diff(tmp_path / "o", base, {**fix, "My App/b.py": "x\nY\n"})
    predicted = _git_diff(tmp_path / "p", base, {**fix, "My App/z.py": "x\nY\n"})
    result = _reward(tmp_path, monkeypatch, oracle, predicted)
    assert result["components"] == {
        "format_valid": 1.0,
        "size_sanity": 1.0,  # 4 changed lines each
        "file_targeting": 0.5,  # one shared, one missed, one extra: 2 / (2 + 1 + 1)
        "region_overlap": 0.5,  # one of the oracle's two hunks
        "similarity": 0.75,  # 8 lines each, all but z.py's two markers match
        "llm_judge": 0.8,
    }
    # 0.08 + 0.12 * 0.5 + 0.20 * 0.5 + 0.10 * 0.75 + 0.50 * 0.8
    assert result["final_reward"] == pytest.approx(0.715)


def test_deleted_sql_comments_do_not_trigger_the_size_cap(tmp_path: Path, monkeypatch) -> None:
    """Both delete 30 comments. The oracle adds 3 lines, the prediction 31."""
    base = {"q.sql": "".join(f"-- note {i}\n" for i in range(30)) + "select 0;\n"}

    def added(count: int) -> dict[str, str]:
        return {"q.sql": "select 0;\n" + "".join(f"select {i + 1};\n" for i in range(count))}

    oracle = _git_diff(tmp_path / "o", base, added(3))
    predicted = _git_diff(tmp_path / "p", base, added(31))
    result = _reward(tmp_path, monkeypatch, oracle, predicted)
    assert result["components"]["size_sanity"] == pytest.approx(33 / 61, abs=1e-6)
    # 35 and 63 lines with the markers; the oracle's 35 all match.
    assert result["components"]["similarity"] == pytest.approx(2 * 35 / 98, abs=1e-6)
    expected = 0.08 * 33 / 61 + 0.12 + 0.20 + 0.10 * 70 / 98 + 0.50 * 0.8
    assert result["final_reward"] == pytest.approx(expected, abs=1e-6)  # 0.834707, not 0.40


# ---------------------------------------------------------------------------
# Stored files that do not follow the repository's own .gitattributes
# ---------------------------------------------------------------------------

_CRLF = b"one\r\ntwo\r\n"


@pytest.fixture
def mismatched(tmp_path: Path) -> tuple[Path, str]:
    """A repository whose attributes were added after files they do not fit."""

    def git(*args: str) -> str:
        identity = ["-c", "user.name=Example", "-c", "user.email=example@example.com"]
        command = ["git", "-C", str(tmp_path), *identity, "-c", "commit.gpgsign=false", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    (tmp_path / "crlf.txt").write_bytes(_CRLF)
    (tmp_path / "wrong.inc").write_bytes(b"caf\xe9\n")
    (tmp_path / "app.py").write_bytes(b"x = 1\n")
    (tmp_path / "old.py").write_bytes(b"y = 1\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "files")
    # Git has no encoding called iso-8859, so adding an edited *.inc file fails.
    attributes = tmp_path / ".gitattributes"
    attributes.write_bytes(b"*.txt text\n*.inc working-tree-encoding=iso-8859\n")
    git("add", ".gitattributes")
    git("commit", "-qm", "attributes")
    # The image is built long before grading. Git trusts no timestamp as recent
    # as its index.
    built = time.time() - 3600
    for path in tmp_path.iterdir():
        if path.is_file():
            os.utime(path, (built, built))
    return tmp_path, git("rev-parse", "HEAD")


def test_untouched_files_are_not_edits(mismatched: tuple[Path, str]) -> None:
    repo, base = mismatched
    assert capture(repo, base) == b""


def test_only_the_edited_files_are_captured(mismatched: tuple[Path, str]) -> None:
    repo, base = mismatched
    (repo / "app.py").write_bytes(b"x = 2\n")
    (repo / "new.txt").write_bytes(b"new\n")
    (repo / "old.py").unlink()
    patch = capture(repo, base).decode()
    assert file_paths(patch) == {"app.py", "new.txt", "old.py"}
    assert "+x = 2" in patch and "+new" in patch and "-y = 1" in patch


def test_edit_to_a_mismatched_file_is_captured(mismatched: tuple[Path, str]) -> None:
    repo, base = mismatched
    (repo / "crlf.txt").write_bytes(_CRLF.replace(b"two", b"TWO"))
    patch = capture(repo, base).decode()
    assert file_paths(patch) == {"crlf.txt"}
    assert "+TWO" in patch


def test_same_bytes_with_another_file_type_are_captured(mismatched: tuple[Path, str]) -> None:
    repo, base = mismatched
    (repo / "crlf.txt").chmod(0o755)
    (repo / "app.py").rename(repo / "moved.py")
    (repo / "app.py").symlink_to("moved.py")
    patch = capture(repo, base).decode()
    assert file_paths(patch) == {"app.py", "crlf.txt", "moved.py"}
    assert "new mode 100755" in patch and "new file mode 120000" in patch


@pytest.mark.parametrize(
    "attributes",
    ["* text=auto\n", "* text eol=lf\n", "* text eol=crlf\n", "* ident\n", "* -text\n"],
)
def test_edited_attributes_hide_no_edit(mismatched: tuple[Path, str], attributes: str) -> None:
    repo, base = mismatched
    (repo / ".gitattributes").write_text(attributes)
    (repo / "app.py").write_bytes(b"x = 2\n")
    patch = capture(repo, base).decode()
    assert file_paths(patch) == {".gitattributes", "app.py"}
    assert "+x = 2" in patch
