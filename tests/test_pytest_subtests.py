"""A failed subtest fails its test, although pytest can print PASSED for that test."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from repo2rlenv.log_parsers.pytest_parser import parse_pytest
from repo2rlenv.pipelines import _pr_runtime_verifier as verifier


@pytest.fixture(params=[parse_pytest, verifier.parse_pytest], ids=["canonical", "standalone"])
def parser(request):
    return request.param


# Result lines of real runs of one file (pytest 9.2.0; 8.4.2 with pytest-subtests 0.15.0).
_PYTEST_9 = """\
test_a.py::T::test_bare
test_a.py::T::test_bare PASSED                                           [ 16%]
test_a.py::T::test_lines
test_a.py::T::test_lines PASSED                                          [ 33%]
test_a.py::T::test_named
test_a.py::T::test_named PASSED                                          [ 50%]
test_a.py::T::test_ok
test_a.py::T::test_ok PASSED                                             [ 66%]
test_a.py::T::test_skips
test_a.py::T::test_skips PASSED                                          [ 83%]
test_a.py::test_fixture[a b] SUBFAILED[m] (k=1)                          [100%]
test_a.py::test_fixture[a b] FAILED                                      [100%]
=========================== short test summary info ============================
SUBFAILED(<subtest>) test_a.py::T::test_bare - AssertionError: False is not true
SUBFAILED[line 1
line 2] (i=1) test_a.py::T::test_lines - AssertionError: False is not true
SUBFAILED[see b.py::c - d] (v='x) y::z [1]') test_a.py::T::test_named - Asser...
SUBFAILED[m] (k=1) test_a.py::test_fixture[a b] - assert False
FAILED test_a.py::test_fixture[a b] - contains 1 failed subtest
"""
_PYTEST_9_XDIST = """\
[gw1] [ 16%] SUBFAILED[see b.py::c - d] (v="'x) y::z [1]'") test_a.py::T::test_named
[gw0] [ 33%] SUBFAILED(<subtest>) test_a.py::T::test_bare
[gw0] [ 33%] PASSED test_a.py::T::test_bare
[gw1] [ 33%] PASSED test_a.py::T::test_named
[gw1] [ 50%] SUBPASSED(i='0') test_a.py::T::test_ok
[gw1] [ 50%] PASSED test_a.py::T::test_ok
[gw0] [ 66%] SUBFAILED[line 1
line 2] (i='1') test_a.py::T::test_lines
[gw0] [ 66%] PASSED test_a.py::T::test_lines
[gw1] [ 83%] SUBSKIPPED(i='0') test_a.py::T::test_skips
[gw1] [ 83%] PASSED test_a.py::T::test_skips
[gw0] [100%] SUBFAILED[m] (k='1') test_a.py::test_fixture[a b]
[gw0] [100%] FAILED test_a.py::test_fixture[a b]
"""
_PLUGIN = """\
test_a.py::T::test_bare PASSED                                           [ 16%]
test_a.py::T::test_lines PASSED                                          [ 33%]
test_a.py::T::test_named PASSED                                          [ 50%]
test_a.py::T::test_ok PASSED                                             [ 66%]
test_a.py::T::test_skips PASSED                                          [ 83%]
test_a.py::test_fixture[a b] [m] (k=1) SUBFAIL                           [100%]
test_a.py::test_fixture[a b] PASSED                                      [100%]
=========================== short test summary info ============================
(<subtest>) SUBFAIL test_a.py::T::test_bare - AssertionError: False is not true
[line 1
line 2] (i=1) SUBFAIL test_a.py::T::test_lines - AssertionError: False is not true
[see b.py::c - d] (v='x) y::z [1]') SUBFAIL test_a.py::T::test_named - Assert...
[m] (k=1) SUBFAIL test_a.py::test_fixture[a b] - assert False
"""


@pytest.mark.parametrize(
    "log", [_PYTEST_9, _PYTEST_9_XDIST, _PLUGIN], ids=["pytest9", "xdist", "plugin"]
)
def test_failed_subtest_fails_the_test_that_ran_it(parser, log):
    assert parser(log) == {
        "test_a.py::T::test_bare": "FAILED",
        "test_a.py::T::test_lines": "FAILED",
        "test_a.py::T::test_named": "FAILED",
        "test_a.py::T::test_ok": "PASSED",
        "test_a.py::T::test_skips": "PASSED",
        "test_a.py::test_fixture[a b]": "FAILED",
    }


@pytest.mark.parametrize(
    "summary",
    [
        "SUBFAILED[see test_a.py::test_other for details] test_a.py::test_bad",
        "SUBFAILED[see test_a.py::test_other\nfor details] (i=1) test_a.py::test_bad",
        "[gw0] [100%] SUBFAILED(i=1) test_a.py::test_bad[a b]",
        "SUBFAILED(i=1) test_a.py::test_bad[a b] - expected test_a.py::test_other to pass",
    ],
)
def test_subtest_uses_parent_id_and_ignores_references_to_other_tests(parser, summary):
    parent = "test_a.py::test_bad[a b]" if "[a b]" in summary else "test_a.py::test_bad"
    log = f"{parent} PASSED\ntest_a.py::test_other PASSED\n{summary}\n"
    assert parser(log) == {parent: "FAILED", "test_a.py::test_other": "PASSED"}


@pytest.mark.parametrize("failure", ["SUBFAILED[x] (v='x) y')", "[x] (i=1) SUBFAIL"])
def test_subtest_with_spaces_in_path(parser, failure):
    parent = "unit tests/test_a.py::T::test_bad"
    other = "unit tests/test_a.py::T::test_ok"
    # The runtime's -rfEp lists the failed subtest and the passing parent.
    log = f"{failure} {parent} - AssertionError\nPASSED {parent}\nPASSED {other}\n"
    assert parser(log) == {parent: "FAILED", other: "PASSED"}


@pytest.mark.parametrize("directory", ["unit (special) tests", "unit [old] tests"])
@pytest.mark.parametrize("failure", ["SUBFAILED(i=1)", "[small] (i=1) SUBFAIL"])
def test_subtest_path_can_contain_description_delimiters(parser, directory, failure):
    # The shorter node ID is a different test, even though it ends the same way.
    suffix = "tests/test_spaces.py::T::test_bad"
    parent = f"{directory}/test_spaces.py::T::test_bad"
    log = f"{failure} {parent} - AssertionError\nPASSED {suffix}\nPASSED {parent}\n"
    assert parser(log) == {parent: "FAILED", suffix: "PASSED"}


# `-vv -rA`: an inherited test, and pytest's own subtest lines in the captured output.
_PYTEST_9_ALL = """\
test_b.py::T::test_inherited <- base.py
test_b.py::T::test_inherited <- base.py PASSED                           [ 50%]
test_b.py::T::test_next
test_b.py::T::test_next PASSED                                           [100%]
==================================== PASSES ====================================
_______________________________ T.test_inherited _______________________________
----------------------------- Captured stdout call -----------------------------
SUBFAILED(i=0)                   [ 50%]
_________________________________ T.test_next __________________________________
----------------------------- Captured stdout call -----------------------------
SUBPASSED(i=0)                                   [100%]
test_b.py::T::test_next SUBPASSED(i=1)                                   [100%]
=========================== short test summary info ============================
PASSED test_b.py::T::test_inherited
PASSED test_b.py::T::test_next
SUBFAILED(i=0) test_b.py::T::test_inherited - AssertionError: False is not true
"""


def test_only_the_test_that_ran_the_failed_subtest_fails(parser):
    assert parser(_PYTEST_9_ALL) == {
        "test_b.py::T::test_inherited <- base.py": "FAILED",
        "test_b.py::T::test_inherited": "FAILED",
        "test_b.py::T::test_next": "PASSED",
    }


@pytest.mark.parametrize("printed", ["ERROR SUBFAILED(i=0)", "ERROR SUBFAILED(i=0) <- a::b"])
def test_printed_line_cannot_hide_a_failed_subtest(parser, printed):
    result = parser(printed + "\n" + _PYTEST_9_ALL)
    assert result["test_b.py::T::test_inherited"] == "FAILED"


_SUITE = """\
import unittest
import conv

class T(unittest.TestCase):
    def test_slug(self):
        for raw, want in [("A b", "a-b"), ("a_b", "a-b")]:
            with self.subTest(raw=raw):
                self.assertEqual(conv.slug(raw), want)

    def test_title(self):
        for raw, want in [("a b", "A B"), ("x", "X")]:
            with self.subTest(raw=raw):
                self.assertEqual(conv.title(raw), want)
"""
_BUG = (
    'def slug(s):\n    return s.lower().replace(" ", "-")\n\ndef title(s):\n    return s.title()\n'
)
_FIX = _BUG.replace('"-")', '"-").replace("_", "-")')
_REGRESSION = _FIX.replace("s.title()", "s")


def _run_suite(repo: Path, source: str) -> tuple[str, int]:
    """Log and exit code of the installed pytest on `_SUITE`, run as a task runs it."""
    repo.mkdir()
    (repo / "conv.py").write_text(source)
    (repo / "test_conv.py").write_text(_SUITE)
    command = [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider"]
    env = dict(os.environ, PYTEST_ADDOPTS="")
    run = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    return run.stdout, run.returncode


def test_subtest_regression_is_not_rewarded(tmp_path: Path):
    before = parse_pytest(_run_suite(tmp_path / "bug", _BUG)[0])
    after = parse_pytest(_run_suite(tmp_path / "fix", _FIX)[0])
    slug, title = "test_conv.py::T::test_slug", "test_conv.py::T::test_title"
    assert before == {slug: "FAILED", title: "PASSED"}
    assert after == {slug: "PASSED", title: "PASSED"}

    log, exit_code = _run_suite(tmp_path / "regression", _REGRESSION)
    log_path, f2p, p2p = tmp_path / "log", tmp_path / "f2p.json", tmp_path / "p2p.json"
    log_path.write_text(log)
    f2p.write_text(json.dumps([slug]))
    p2p.write_text(json.dumps([title]))
    argv = ["--log", str(log_path), "--f2p", str(f2p), "--p2p", str(p2p)]
    argv += ["--out-dir", str(tmp_path / "out"), "--runner", "pytest"]
    assert verifier.main([*argv, "--exit-code", str(exit_code)]) == 0
    details = json.loads((tmp_path / "out" / "reward-details.json").read_text())
    assert (details["reward"], details["resolved"]) == (0.0, False)
    assert details["regressions"] == [title]
