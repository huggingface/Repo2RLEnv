"""Cargo test identities must survive generation-time and standalone parsing."""

from __future__ import annotations

import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from repo2rlenv.log_parsers import parse_logs
from repo2rlenv.log_parsers.cargo_parser import parse_cargo_test
from repo2rlenv.pipelines import _pr_runtime_verifier as verifier
from repo2rlenv.pipelines.pr_runtime import normalize_test_cmds_for_runtime


@pytest.fixture(
    params=[parse_cargo_test, verifier.parse_cargo_test], ids=["canonical", "standalone"]
)
def parser(request):
    return request.param


# `cargo test --no-fail-fast` on rustc 1.98.1: unit tests, an integration test
# binary and doctests, covering every libtest test mode.
_REAL_LOG = """\
    Finished `test` profile [unoptimized + debuginfo] target(s) in 0.13s
     Running unittests src/lib.rs (target/debug/deps/cargo_modes-9311986e2699f121)

running 8 tests
test tests::ignored_plain ... ignored
test tests::ignored_should_panic ... ignored
test tests::ignored_with_reason ... ignored, needs network
test tests::adds ... ok
test tests::does_not_panic - should panic ... FAILED
test tests::broken ... FAILED
test tests::panics_on_zero - should panic ... ok
test tests::panics_with_message - should panic ... ok

failures:

---- tests::does_not_panic stdout ----
note: test did not panic as expected at src/lib.rs:77:8
---- tests::broken stdout ----

thread 'tests::broken' (1925040) panicked at src/lib.rs:60:9:
assertion `left == right` failed
  left: 3
 right: 4
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace


failures:
    tests::broken
    tests::does_not_panic

test result: FAILED. 3 passed; 2 failed; 3 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--lib`
     Running tests/integration.rs (target/debug/deps/integration-080ad6c4078d82ed)

running 2 tests
test integration_adds ... ok
test integration_panics - should panic ... ok

test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

   Doc-tests cargo_modes

running 8 tests
test src/lib.rs - add (line 38) ... ignored
test src/lib.rs - add (line 34) - compile ... ok
test src/lib.rs - add (line 30) - compile fail ... ok
test src/lib.rs - math::div (line 10) ... ok
test src/lib.rs - math::div (line 16) ... ok
test src/lib.rs - add (line 26) ... ok
test src/lib.rs - (line 3) ... ok
test src/lib.rs - add (line 42) ... FAILED

failures:

---- src/lib.rs - add (line 42) stdout ----
Test executable failed (exit status: 101).

failures:
    src/lib.rs - add (line 42)

test result: FAILED. 6 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 1.19s

error: doctest failed, to rerun pass `--doc`
"""


def test_real_cargo_log_keeps_every_libtest_result(parser):
    assert parser(_REAL_LOG) == {
        "tests::ignored_plain": "SKIPPED",
        "tests::ignored_should_panic": "SKIPPED",
        "tests::ignored_with_reason": "SKIPPED",
        "tests::adds": "PASSED",
        "tests::does_not_panic": "FAILED",
        "tests::broken": "FAILED",
        "tests::panics_on_zero": "PASSED",
        "tests::panics_with_message": "PASSED",
        "integration_adds": "PASSED",
        "integration_panics": "PASSED",
        "src/lib.rs - add": "FAILED",
        "src/lib.rs - math::div": "PASSED",
        "src/lib.rs": "PASSED",
    }


@pytest.mark.parametrize("mode", ["should panic", "compile fail", "compile"])
@pytest.mark.parametrize(("word", "status"), [("ok", "PASSED"), ("FAILED", "FAILED")])
def test_test_mode_is_not_part_of_the_identity(parser, mode, word, status):
    assert parser(f"test tests::divide_by_zero - {mode} ... {word}\n") == {
        "tests::divide_by_zero": status
    }


def test_doctest_identity_ignores_line_numbers(parser):
    before = "test src/lib.rs - math::div (line 10) - compile fail ... ok\n"
    after = "test src/lib.rs - math::div (line 17) - compile fail ... ok\n"
    assert parser(before) == parser(after) == {"src/lib.rs - math::div": "PASSED"}


@pytest.mark.parametrize(
    ("words", "status"),
    [
        (["ok", "FAILED", "ignored"], "FAILED"),
        (["ok", "ignored"], "PASSED"),
        (["ignored", "ignored"], "SKIPPED"),
    ],
)
def test_worst_status_among_an_items_doctests_wins_in_any_order(parser, words, status):
    for order in itertools.permutations(words):
        log = "".join(
            f"test src/lib.rs - add (line {10 + 4 * i}) ... {word}\n"
            for i, word in enumerate(order)
        )
        assert parser(log) == {"src/lib.rs - add": status}


def test_padded_names_and_ignore_reasons(parser):
    log = (
        "test tests::short          ... ok\n"
        "test tests::panics         - should panic ... ok\n"
        "test tests::slow ... ignored, needs network\n"
    )
    assert parser(log) == {
        "tests::short": "PASSED",
        "tests::panics": "PASSED",
        "tests::slow": "SKIPPED",
    }


def test_repeated_unit_test_keeps_failure(parser):
    log = "test tests::flaky ... FAILED\ntest tests::flaky ... ok\n"
    assert parser(log) == {"tests::flaky": "FAILED"}


@pytest.mark.parametrize(
    "log",
    [
        "",
        "test result: FAILED. 3 passed; 2 failed; 3 ignored; 0 measured; 0 filtered out\n",
        "failures:\n    tests::broken\n    src/lib.rs - add (line 42)\n",
        "---- src/lib.rs - add (line 42) stdout ----\n",
        "test tests::unfinished ... \n",
        "test tests::unknown ... running\n",
    ],
)
def test_summary_failure_blocks_and_unrelated_lines(parser, log):
    assert parser(log) == {}


# `cargo test --no-fail-fast -- --nocapture --test-threads=1` on rustc 1.95.0.
# With one test at a time, a test that prints puts its output after
# `test NAME ... ` and its status ends up alone on a later line. A failing
# doctest does the same.
_NOCAPTURE_LOG = (
    """\
     Running unittests src/lib.rs (target/debug/deps/demo-3af6bebe87b72ac6)

running 6 tests
test tests::ignored ... ignored, needs network
test tests::panics_loudly - should panic ... about to panic

thread 'tests::panics_loudly' (8564182) panicked at src/lib.rs:23:54:
boom
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace
ok
test tests::quiet ... ok
test tests::reads_port ... parsing 8080
ok
test tests::rejects_empty ... parsing empty
ok

thread 'tests::rejects_empty' (8564185) panicked at src/lib.rs:18:69:
assertion `left == right` failed
  left: None
 right: Some(0)
FAILED
"""
    # libtest's trailing space, then the blank line the test printed.
    + "test tests::starts_with_blank_line ... \n"
    + """\
done
ok

failures:

failures:
    tests::rejects_empty

test result: FAILED. 4 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--lib`
   Doc-tests demo

running 2 tests
test src/lib.rs - parse_port (line 1) ... ok
test src/lib.rs - parse_port (line 5) ... Test executable failed (exit status: 101).

stderr:

thread 'main' (8564272) panicked at /tmp/rustdoctestPO0jrX/doctest_bundle_2024.rs:14:1:
assertion `left == right` failed
  left: None
 right: Some(0)
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace

FAILED

failures:

failures:
    src/lib.rs - parse_port (line 5)

test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s

all doctests ran in 0.46s; merged doctests compilation took 0.16s
error: doctest failed, to rerun pass `--doc`
"""
)


def test_status_after_a_tests_own_output_belongs_to_that_test(parser):
    assert parser(_NOCAPTURE_LOG) == {
        "tests::ignored": "SKIPPED",
        "tests::panics_loudly": "PASSED",
        "tests::quiet": "PASSED",
        "tests::reads_port": "PASSED",
        # It printed `ok` itself before failing.
        "tests::rejects_empty": "FAILED",
        "tests::starts_with_blank_line": "PASSED",
        # The failing doctest counts, not only the passing one.
        "src/lib.rs - parse_port": "FAILED",
    }


@pytest.mark.parametrize(
    "end",
    [
        "failures:\n",
        "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n",
        "     Running tests/api.rs (target/debug/deps/api-0123abcd)\n",
        "   Doc-tests demo\n",
    ],
)
def test_status_after_the_run_ends_is_not_claimed(parser, end):
    # The `ok` comes after the run moved on, so it is no test's status.
    log = f"test tests::unfinished ... starting\n{end}ok\n\ntest result: ok. 0 passed; 0 failed\n"
    assert parser(log) == {}


# The test printed `ok`, then overflowed its stack and took the binary down.
_CRASH_LOG = """\
     Running tests/overflow.rs (target/debug/deps/overflow-f973ca2d0ddfdb39)

running 2 tests
test handles_deep_input ... warming up
ok

thread 'handles_deep_input' (8503683) has overflowed its stack
fatal runtime error: stack overflow, aborting
error: test failed, to rerun pass `--test overflow`

Caused by:
  process didn't exit successfully: `/w/target/debug/deps/overflow-f973ca2d0ddfdb39 --nocapture` (signal: 6, SIGABRT: process abort signal)
"""


@pytest.mark.parametrize(
    "end",
    [
        "",
        "   Doc-tests crashy\n\nrunning 0 tests\n\ntest result: ok. 0 passed; 0 failed\n",
        # A custom harness may print a summary without `running N tests`.
        "     Running tests/z.rs (target/debug/deps/z-0123abcd)\n\ntest result: ok. 0 passed\n",
        # `cargo test -v` prints a header that doesn't name the binary the same way.
        "\nrunning 0 tests\n\ntest result: ok. 0 passed; 0 failed\n",
    ],
)
def test_status_printed_before_the_binary_stops_is_not_claimed(parser, end):
    assert parser(_CRASH_LOG + end) == {}


def test_status_word_with_output_glued_on_is_left_alone(parser):
    # Parallel `--nocapture`: another test's `print!` lands right after `ok`,
    # then other tests print a bare `ok` and `FAILED`.
    log = (
        "test tests::a_quiet ... okno newline\n"
        "ok\n"
        "FAILED\n"
        "test tests::b_prints_then_passes ... ok\n"
        "\ntest result: ok. 2 passed; 0 failed\n"
    )
    assert parser(log) == {"tests::b_prints_then_passes": "PASSED"}


# One test at a time with `--nocapture`, rustc 1.95.0. These tests fail without a
# panic message, after output with no final newline, so `FAILED` is glued on.
_GLUED_FAILED_LOG = """\
running 3 tests
test tests::result_err_after_partial_line ... config ok
Error: "rejected 8080"
checking 8080...FAILED
test tests::should_panic_but_does_not - should panic ... looked up the book
no panic hereFAILED
test tests::z_after ... ok

failures:

---- tests::should_panic_but_does_not stdout ----
note: test did not panic as expected at src/lib.rs:14:8

failures:
    tests::result_err_after_partial_line
    tests::should_panic_but_does_not

test result: FAILED. 1 passed; 2 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
"""


def test_failed_after_output_without_a_newline(parser):
    assert parser(_GLUED_FAILED_LOG) == {
        "tests::result_err_after_partial_line": "FAILED",
        "tests::should_panic_but_does_not": "FAILED",
        "tests::z_after": "PASSED",
    }


@pytest.mark.parametrize(
    "output",
    [
        "start\nok\nFAILED",
        # No newline before libtest's `FAILED`.
        "start\nok\nchecking...FAILED",
        # The test also prints a line that looks like the start of another test.
        "start\nok\ntest other ... \nFAILED",
        # The first word printed reads as the status.
        "ok so far\nFAILED",
    ],
)
def test_printed_ok_cannot_hide_a_failure(parser, output):
    summary = "\nfailures:\n\nfailures:\n    tests::x\n\ntest result: FAILED. 1 passed; 1 failed\n"
    status = parser(f"test tests::x ... {output}\ntest tests::y ... ok\n{summary}")
    assert status["tests::x"] == "FAILED"
    assert status["tests::y"] == "PASSED"


def test_printed_ok_and_test_line_before_a_crash_are_not_claimed(parser):
    log = "test tests::x ... start\nok\ntest other ... \nfatal runtime error: stack overflow\n"
    assert parser(log) == {}


def test_status_after_a_finished_test_is_not_claimed(parser):
    # The first test's status is glued to its output, so the later `ok` isn't its own.
    log = "test tests::x ... dotsok\ntest tests::y ... ok\nok\n\ntest result: ok. 2 passed\n"
    assert parser(log) == {"tests::y": "PASSED"}


def test_child_summary_does_not_claim_the_parents_printed_ok(parser):
    # The test printed `ok`, ran its own binary for another test, then aborted.
    log = """\
running 2 tests
test tests::helper ... ok
test tests::respawns_then_aborts ... checking
ok

running 1 test
test tests::helper ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 1 filtered out; finished in 0.00s

error: test failed, to rerun pass `--lib`
"""
    assert parser(log) == {"tests::helper": "PASSED"}


def test_successes_list_is_not_read_as_failures(parser):
    # `cargo test -- --show-output`, where a passing test printed `failures:`.
    log = """\
running 2 tests
test tests::a_reports ... ok
test tests::b_prints ... ok

successes:

---- tests::a_reports stdout ----
report
failures:
    none

---- tests::b_prints stdout ----
hello


successes:
    tests::a_reports
    tests::b_prints

test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
"""
    assert parser(log) == {"tests::a_reports": "PASSED", "tests::b_prints": "PASSED"}


@pytest.mark.skipif(shutil.which("cargo") is None, reason="Rust toolchain not installed")
def test_real_nocapture_run_on_one_test_thread_keeps_tests_that_print(tmp_path: Path):
    """`RUST_TEST_THREADS=1` runs tests one at a time, as a single CPU does."""
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "ports"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8"
    )
    (tmp_path / "src").mkdir()
    tests = """
#[cfg(test)]
mod tests {
    #[test]
    fn parses() {
        println!("parsing");
        assert_eq!(super::port("8080"), Some(8080));
    }

    #[test]
    fn rejects_text() {
        assert_eq!(super::port("x"), None);
    }
}
"""
    lib = tmp_path / "src/lib.rs"
    buggy = "pub fn port(s: &str) -> Option<u16> { s.parse().ok().filter(|p| *p < 1024) }\n"
    lib.write_text(buggy + tests, encoding="utf-8")
    env = {
        **os.environ,
        "CARGO_NET_OFFLINE": "true",
        "CARGO_TERM_COLOR": "never",
        "CARGO_TARGET_DIR": str(tmp_path / "target"),
        "RUSTFLAGS": "",
        "RUST_TEST_THREADS": "1",
    }
    [command] = normalize_test_cmds_for_runtime(["cargo test -- --nocapture"])

    def run() -> dict[str, str]:
        log = subprocess.run(
            shlex.split(command),
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            timeout=600,
        ).stdout
        assert "test tests::parses ... parsing\n" in log, log
        status = parse_logs([command], log)
        assert status == verifier.parse_logs("cargo", log)
        return status

    pre = run()
    lib.write_text(
        "pub fn port(s: &str) -> Option<u16> { s.parse().ok() }\n" + tests, encoding="utf-8"
    )
    post = run()
    parses, rejects = "ports/lib/ports::tests::parses", "ports/lib/ports::tests::rejects_text"
    assert pre == {parses: "FAILED", rejects: "PASSED"}
    assert post == {parses: "PASSED", rejects: "PASSED"}
    assert verifier.grade([parses], [rejects], post, "cargo")["reward"] == 1.0


def test_long_lines_do_not_stall_parsing():
    # Isolate the timeout so a backtracking regression cannot hang the suite.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from repo2rlenv.log_parsers.cargo_parser import parse_cargo_test\n"
            "from repo2rlenv.pipelines._pr_runtime_verifier import parse_cargo_test as standalone\n"
            "noise = ['test' + ' ' * 200000 + 'x', 'test x' + ' ' * 200000 + 'y',\n"
            "         'test ' + ' ... ' * 100000, 'test x' + ' ...' * 100000]\n"
            "log = '\\n'.join(noise) + '\\ntest tests::adds ... ok\\n'\n"
            "for parser in (parse_cargo_test, standalone):\n"
            "    assert parser(log) == {'tests::adds': 'PASSED'}\n",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# A real fix whose new test is `#[should_panic]`, captured before the fix, with
# the gold patch, and with an agent patch that is correct but adds a helper
# above `div`, which moves its doctest from line 3 to line 9.
_PRE_LOG = """\
     Running tests/div.rs (target/debug/deps/div-5716e1d9d44460c2)

running 2 tests
test divides ... ok
test rejects_zero - should panic ... FAILED

failures:

---- rejects_zero stdout ----
note: test did not panic as expected at tests/div.rs:8:4

failures:
    rejects_zero

test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--test div`
   Doc-tests scenario

running 1 test
test src/lib.rs - div (line 3) ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.32s

error: 1 target failed:
    `--test div`
"""
_GOLD_LOG = """\
     Running tests/div.rs (target/debug/deps/div-5716e1d9d44460c2)

running 2 tests
test divides ... ok
test rejects_zero - should panic ... ok

test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

   Doc-tests scenario

running 1 test
test src/lib.rs - div (line 3) ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.32s
"""
_AGENT_LOG = _GOLD_LOG.replace("(line 3)", "(line 9)")


def test_shifted_doctest_keeps_a_correct_patch_at_full_reward(tmp_path: Path):
    pre, gold = parse_cargo_test(_PRE_LOG), parse_cargo_test(_GOLD_LOG)
    f2p = [
        name for name, status in pre.items() if status == "FAILED" and gold.get(name) == "PASSED"
    ]
    p2p = [
        name for name, status in pre.items() if status == "PASSED" and gold.get(name) == "PASSED"
    ]
    assert f2p == ["rejects_zero"]
    assert p2p == ["divides", "src/lib.rs - div"]

    # Run the verifier in isolation, with no installed repo2rlenv imports.
    standalone = tmp_path / "verifier.py"
    standalone.write_text(Path(verifier.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "out.log").write_text(_AGENT_LOG, encoding="utf-8")
    (tmp_path / "f2p.json").write_text(json.dumps(f2p), encoding="utf-8")
    (tmp_path / "p2p.json").write_text(json.dumps(p2p), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(standalone),
            "--log",
            "out.log",
            "--f2p",
            "f2p.json",
            "--p2p",
            "p2p.json",
            "--runner",
            "cargo",
            "--exit-code",
            "0",
            "--out-dir",
            "rewards",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    details = json.loads((tmp_path / "rewards/reward-details.json").read_text())
    assert details["reward"] == 1.0
    assert details["resolved"] is True
    assert details["regressions"] == []
