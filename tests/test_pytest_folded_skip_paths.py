"""Folded pytest skips must keep distinct file locations even when paths contain spaces."""

from __future__ import annotations

import pytest

from repo2rlenv.log_parsers.pytest_parser import parse_pytest
from repo2rlenv.pipelines import _pr_runtime_verifier as verifier


@pytest.fixture(params=[parse_pytest, verifier.parse_pytest], ids=["canonical", "standalone"])
def parser(request):
    return request.param


def test_folded_skips_keep_paths_with_spaces(parser):
    log = (
        "SKIPPED [1] unit tests/test_io.py:3: requires network\n"
        "SKIPPED [1] unit tests/test_math.py:4: port :8080: down: retry\n"
    )
    assert parser(log) == {
        "unit tests/test_io.py:3:": "SKIPPED",
        "unit tests/test_math.py:4:": "SKIPPED",
    }


@pytest.mark.parametrize(
    "location", [r"C:\my project\test_io.py:", r"C:\my project\test_io.py:12:"]
)
def test_folded_skip_keeps_windows_drive_and_path(parser, location):
    log = f"SKIPPED [2] {location} requires network\r\n"
    assert parser(log) == {location: "SKIPPED"}


def test_colored_folded_skip(parser):
    log = "\x1b[33mSKIPPED\x1b[0m [1] unit tests/test_io.py:3: requires network\n"
    assert parser(log) == {"unit tests/test_io.py:3:": "SKIPPED"}


def test_folded_skip_preserves_only_whitespace_inside_path(parser):
    log = "SKIPPED  [3]   unit  tests/test_io.py:7:\trequires network\n"
    assert parser(log) == {"unit  tests/test_io.py:7:": "SKIPPED"}


def test_unfolded_skip_keeps_node_id(parser):
    node = "unit tests/test_io.py::test_read[a b]"
    assert parser(f"SKIPPED {node} - reason: offline\n") == {node: "SKIPPED"}
