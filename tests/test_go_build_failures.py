"""Package-scoped Go failures must agree at generation and grading time."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from repo2rlenv.bootstrap.docker import ExecResult
from repo2rlenv.log_parsers import parse_logs
from repo2rlenv.pipelines import _pr_runtime_verifier as verifier
from repo2rlenv.pipelines import pr_runtime_validate as validate
from repo2rlenv.pipelines.pr_runtime import normalize_test_cmds_for_runtime


def _event(action, package="example.org/broken", **fields):
    return json.dumps({"Action": action, "Package": package, **fields}) + "\n"


def _parse(log):
    generated = parse_logs(["go test -json ./..."], log)
    assert generated == verifier.parse_logs("go", log)
    return generated


@pytest.mark.parametrize(
    "failure",
    [
        _event("fail", FailedBuild="example.org/broken [example.org/broken.test]"),
        _event("output", Output="FAIL\texample.org/broken [build failed]\n") + _event("fail"),
    ],
)
def test_explicit_build_failure_is_scoped_to_package(failure):
    log = failure + _event("pass", "example.org/working", Test="TestParse")
    assert _parse(log) == {
        "example.org/broken": "ERROR",
        "example.org/working::TestParse": "PASSED",
    }


def test_same_named_tests_and_subtests_do_not_collide_across_packages():
    log = (
        _event("fail", Test="TestParse/sub")
        + _event("pass", "example.org/working", Test="TestParse/sub")
        + _event("pass", Test="TestParse/sub")
    )
    assert _parse(log) == {
        "example.org/broken::TestParse/sub": "FAILED",
        "example.org/working::TestParse/sub": "PASSED",
    }


def test_package_failure_without_build_evidence_does_not_infer_missing_tests():
    assert _parse(_event("fail")) == {}
    assert _parse(_event("output", Output="FAIL\texample.org/broken [build failed]\n")) == {}
    assert (
        _parse(_event("output", Output="FAIL\tother/package [build failed]\n") + _event("fail"))
        == {}
    )


def test_test_output_cannot_forge_a_result_or_build_failure():
    log = (
        _event("output", Test="TestParse", Output=_event("pass", Test="TestFake"))
        + _event("output", Test="TestParse", Output="FAIL\texample.org/broken [build failed]\n")
        + _event("fail", Test="TestParse")
        + _event("fail")
        + "--- PASS: TestFake (0.00s)\n"
    )
    assert _parse(log) == {"example.org/broken::TestParse": "FAILED"}


def test_repeated_command_build_failure_invalidates_earlier_pass():
    log = _event("pass", Test="TestParse") + _event("fail", FailedBuild="example.org/dependency")
    assert _parse(log) == {
        "example.org/broken": "ERROR",
        "example.org/broken::TestParse": "ERROR",
    }


@pytest.mark.parametrize(
    "line", ['{"Action":', "[]", '{"Action":[],"Package":"p"}', '{"Action":"pass","Package":[]}']
)
def test_malformed_events_are_ignored(line):
    assert _parse(line) == {}


def test_legacy_text_remains_readable():
    assert _parse("--- PASS: TestParse (0.00s)\n") == {"TestParse": "PASSED"}


@pytest.mark.parametrize(
    "command",
    [
        "go test -json=false ./...",
        "go test -json=true ./...",
        "go test -json ./...",
        "go test --json=false ./...",
        "go test -json=0 ./...",
        "go test --json=FALSE ./...",
    ],
)
def test_normalized_json_cannot_be_disabled_and_is_idempotent(command):
    normalized = normalize_test_cmds_for_runtime([command])
    assert normalized == ["go test -json -count=1 ./..."]
    assert normalize_test_cmds_for_runtime(normalized) == normalized


@pytest.mark.parametrize("separator", ["-args", "--args", "--"])
def test_test_binary_arguments_are_preserved(separator):
    assert normalize_test_cmds_for_runtime([f"go test ./... {separator} -json=false"]) == [
        f"go test -json -count=1 ./... {separator} -json=false"
    ]


def test_explicit_go_repeat_count_is_preserved():
    assert normalize_test_cmds_for_runtime(["go test --count=2 ./..."]) == [
        "go test -json --count=2 ./..."
    ]


def _validate(monkeypatch, pre, post, *, rerun=None):
    logs = iter([pre, post, rerun if rerun is not None else post, post])
    monkeypatch.setattr(validate, "_fetch_base_commit", lambda *a, **k: True)
    monkeypatch.setattr(validate, "_ensure_python", lambda *a: True)
    monkeypatch.setattr(validate, "_stage", lambda *a, **k: None)
    monkeypatch.setattr(validate, "_validate_mutants", lambda **k: None)

    def run(*args):
        body = next(logs)
        return ExecResult(
            0,
            "R2E_REBUILD_STATUS=ok\nR2E_START_TEST_OUTPUT\n" + body + "R2E_END_TEST_OUTPUT\n",
            "",
            0.1,
        )

    monkeypatch.setattr(validate._Stopwatch, "run", run)
    sandbox = SimpleNamespace(exec=lambda *a, **k: ExecResult(0, "", "", 0.1))
    return validate.validate_pr(
        sandbox=sandbox,
        base_commit="a" * 40,
        patch="",
        test_patch="",
        test_cmds=["go test -json -count=1 ./..."],
        language="go",
    )


def test_validation_promotes_only_tests_in_the_failed_package(monkeypatch):
    pre = _event("fail", FailedBuild="example.org/broken") + _event(
        "pass", "example.org/working", Test="TestParse"
    )
    post = (
        _event("pass", Test="TestParse")
        + _event("pass", "example.org/working", Test="TestParse")
        + _event("pass", "example.org/working", Test="TestUnseen")
        + _event("skip", Test="TestSkip")
    )
    outcome = _validate(monkeypatch, pre, post)
    assert outcome.status == "verified"
    assert outcome.fail_to_pass == ["example.org/broken::TestParse"]
    assert outcome.pass_to_pass == ["example.org/working::TestParse"]
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(post), "go")["reward"]
        == 1
    )
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(pre), "go")["reward"] == 0
    )


def test_flaky_post_fix_test_is_not_inferred(monkeypatch):
    pre = _event("fail", FailedBuild="example.org/broken")
    outcome = _validate(
        monkeypatch, pre, _event("pass", Test="TestParse"), rerun=_event("fail", Test="TestParse")
    )
    assert outcome.status == "failed"
    assert outcome.fail_to_pass == []
    assert outcome.flaky == ["example.org/broken::TestParse"]


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain not installed")
def test_real_go_build_error_and_duplicate_test_names(tmp_path, monkeypatch):
    (tmp_path / "go.mod").write_text("module example.org\n\ngo 1.20\n", encoding="utf-8")
    for package in ("broken", "working"):
        directory = tmp_path / package
        directory.mkdir()
        source = (
            "func Value() int { return 1 }"
            if package == "broken"
            else "func New() int { return 2 }"
        )
        (directory / "value.go").write_text(f"package {package}\n{source}\n", encoding="utf-8")
        (directory / "value_test.go").write_text(
            f'package {package}\nimport "testing"\n'
            'func TestParse(t *testing.T) { if New() != 2 { t.Fatal("wrong value") } }\n',
            encoding="utf-8",
        )
    env = {
        **os.environ,
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOWORK": "off",
        "GOENV": "off",
        "GOFLAGS": "",
        "CGO_ENABLED": "0",
    }
    command = shlex.split(normalize_test_cmds_for_runtime(["go test ./..."])[0])

    def run():
        return subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )

    pre = run()
    assert pre.returncode != 0
    (tmp_path / "broken/value.go").write_text(
        "package broken\nfunc New() int { return 2 }\n", encoding="utf-8"
    )
    post = run()
    assert post.returncode == 0, post.stderr
    outcome = _validate(monkeypatch, pre.stdout, post.stdout)
    assert outcome.status == "verified"
    assert outcome.fail_to_pass == ["example.org/broken::TestParse"]
    assert outcome.pass_to_pass == ["example.org/working::TestParse"]
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(post.stdout), "go")[
            "reward"
        ]
        == 1
    )
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(pre.stdout), "go")[
            "reward"
        ]
        == 0
    )


def test_go_subtest_parent_is_within_the_same_package():
    status = {
        "example.org/a::TestParse": "FAILED",
        "example.org/a::TestParse/sub": "FAILED",
        "example.org/b::TestParse/sub": "FAILED",
    }
    result = verifier.grade(["example.org/a::TestParse"], [], status, "go")
    assert result["untracked_failed"] == ["example.org/b::TestParse/sub"]


def test_unfinished_test_is_marked_failed_on_package_crash():
    log = (
        _event("start")
        + _event("run", Test="TestPass")
        + _event("pass", Test="TestPass")
        + _event("run", Test="TestCrash")
        + _event("output", Test="TestCrash", Output="fatal error: concurrent map writes\n")
        + _event("fail")
    )
    assert _parse(log) == {
        "example.org/broken::TestPass": "PASSED",
        "example.org/broken::TestCrash": "FAILED",
    }


def test_unfinished_subtest_chain_marks_subtest_and_ancestors_failed():
    log = (
        _event("start")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/ok")
        + _event("pass", Test="TestParent/ok")
        + _event("run", Test="TestParent/hang")
        + _event("run", Test="TestParent/hang/deep")
        + _event("fail")
    )
    assert _parse(log) == {
        "example.org/broken::TestParent/ok": "PASSED",
        "example.org/broken::TestParent": "FAILED",
        "example.org/broken::TestParent/hang": "FAILED",
        "example.org/broken::TestParent/hang/deep": "FAILED",
    }


def test_paused_parallel_test_is_not_blamed_when_sequential_test_crashes():
    log = (
        _event("start")
        + _event("run", Test="TestParallel")
        + _event("pause", Test="TestParallel")
        + _event("run", Test="TestSeqCrash")
        + _event("fail")
    )
    assert _parse(log) == {"example.org/broken::TestSeqCrash": "FAILED"}


def test_parallel_subtests_blame_only_common_parent_on_crash():
    log = (
        _event("start")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/sub1")
        + _event("pause", Test="TestParent/sub1")
        + _event("run", Test="TestParent/sub2")
        + _event("pause", Test="TestParent/sub2")
        + _event("cont", Test="TestParent/sub1")
        + _event("cont", Test="TestParent/sub2")
        + _event("fail")
    )
    assert _parse(log) == {"example.org/broken::TestParent": "FAILED"}


def test_unrelated_parallel_tests_are_not_blamed_on_ambiguous_crash():
    log = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail")
    )
    assert _parse(log) == {}


def test_repeated_run_crash_invalidates_earlier_pass():
    single = (
        _event("start")
        + _event("run", Test="TestFlaky")
        + _event("pass", Test="TestFlaky")
        + _event("run", Test="TestFlaky")
        + _event("fail")
    )
    assert _parse(single) == {"example.org/broken::TestFlaky": "FAILED"}

    ambiguous = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pass", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pass", Test="TestParB")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail")
    )
    assert _parse(ambiguous) == {}

    keep_prior_failure = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("fail", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pass", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail")
    )
    assert _parse(keep_prior_failure) == {"example.org/broken::TestParA": "FAILED"}


def test_completed_benchmark_is_not_blamed_when_later_benchmark_fails():
    log = (
        _event("start")
        + _event("run", Test="BenchmarkOk")
        + _event("output", Test="BenchmarkOk", Output="BenchmarkOk-8\t1\t10 ns/op\n")
        + _event("run", Test="BenchmarkFail")
        + _event("fail", Test="BenchmarkFail")
        + _event("fail")
    )
    assert _parse(log) == {"example.org/broken::BenchmarkFail": "FAILED"}


def test_package_start_clears_stale_active_tests_from_truncated_run():
    log = (
        _event("start")
        + _event("run", Test="TestTruncated")
        + _event("start")
        + _event("run", Test="TestCrash")
        + _event("fail")
    )
    assert _parse(log) == {"example.org/broken::TestCrash": "FAILED"}


def test_package_failure_after_all_tests_pass_preserves_passing_tests():
    log = (
        _event("start")
        + _event("run", Test="TestOk")
        + _event("pass", Test="TestOk")
        + _event("fail")
    )
    assert _parse(log) == {"example.org/broken::TestOk": "PASSED"}


def test_interleaved_packages_track_active_tests_independently():
    log = (
        _event("start", "example.org/a")
        + _event("start", "example.org/b")
        + _event("run", "example.org/a", Test="TestCrashA")
        + _event("run", "example.org/b", Test="TestPassB")
        + _event("fail", "example.org/a")
        + _event("pass", "example.org/b", Test="TestPassB")
        + _event("pass", "example.org/b")
    )
    assert _parse(log) == {
        "example.org/a::TestCrashA": "FAILED",
        "example.org/b::TestPassB": "PASSED",
    }


def test_mutant_verdict_accepts_go_mutant_that_crashes_mid_test():
    run_a_log = (
        _event("start")
        + _event("run", Test="TestKeep")
        + _event("pass", Test="TestKeep")
        + _event("run", Test="TestFix")
        + _event("pass", Test="TestFix")
        + _event("pass")
    )
    run_b_log = (
        _event("start")
        + _event("run", Test="TestKeep")
        + _event("pass", Test="TestKeep")
        + _event("run", Test="TestFix")
        + _event("fail")
    )
    verdict = verifier.mutant_verdict(
        ["example.org/broken::TestFix"],
        _parse(run_a_log),
        _parse(run_b_log),
        ["example.org/broken::TestKeep", "example.org/broken::TestFix"],
        exit_code_b=1,
        exit_nonzero=True,
    )
    assert verdict is None


def test_many_active_tests_on_package_crash_parse_in_linear_time():
    import time

    lines = [_event("start")]
    lines.extend(_event("run", Test=f"TestPar{i}") for i in range(10_000))
    lines.append(_event("fail"))
    log = "".join(lines)
    started = time.monotonic()
    assert _parse(log) == {}
    assert time.monotonic() - started < 2.0


def test_parallel_direct_panic_does_not_blame_innocent_peers():
    top_level = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail", Test="TestParA")
        + _event("fail")
    )
    assert _parse(top_level) == {"example.org/broken::TestParA": "FAILED"}

    subtest_peer = (
        _event("start")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/sub1")
        + _event("pause", Test="TestParent/sub1")
        + _event("run", Test="TestParent/sub2")
        + _event("pause", Test="TestParent/sub2")
        + _event("cont", Test="TestParent/sub1")
        + _event("cont", Test="TestParent/sub2")
        + _event("run", Test="TestParent/sub2/child")
        + _event("fail", Test="TestParent/sub1")
        + _event("fail", Test="TestParent")
        + _event("fail")
    )
    assert _parse(subtest_peer) == {
        "example.org/broken::TestParent/sub1": "FAILED",
        "example.org/broken::TestParent": "FAILED",
    }

    # Sequential failures must NOT suppress blaming a later crashing test or subtest.
    seq_after_fail = (
        _event("start")
        + _event("run", Test="TestFirst")
        + _event("fail", Test="TestFirst")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/sub1")
        + _event("fail", Test="TestParent/sub1")
        + _event("run", Test="TestParent/sub2")
        + _event("fail")
    )
    assert _parse(seq_after_fail) == {
        "example.org/broken::TestFirst": "FAILED",
        "example.org/broken::TestParent": "FAILED",
        "example.org/broken::TestParent/sub1": "FAILED",
        "example.org/broken::TestParent/sub2": "FAILED",
    }

    # Once a parallel batch finishes cleanly, a later crash is still blamed normally.
    after_parallel_batch = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail", Test="TestParA")
        + _event("pass", Test="TestParB")
        + _event("run", Test="TestLaterCrash")
        + _event("fail")
    )
    assert _parse(after_parallel_batch) == {
        "example.org/broken::TestParA": "FAILED",
        "example.org/broken::TestParB": "PASSED",
        "example.org/broken::TestLaterCrash": "FAILED",
    }

    # Repeated run: run 1 passes both, run 2 TestParA panics while TestParB is active.
    repeated_direct_panic = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pass", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pass", Test="TestParB")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail", Test="TestParA")
        + _event("fail")
    )
    assert _parse(repeated_direct_panic) == {"example.org/broken::TestParA": "FAILED"}

    # Unsynchronized parallel panic: TestParA emits cont+fail before TestParB emits cont.
    unsync_top_level = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("fail", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("fail")
    )
    assert _parse(unsync_top_level) == {"example.org/broken::TestParA": "FAILED"}

    # Unsynchronized parallel subtest panic: sub1 + TestParent fail before sub2 emits cont.
    unsync_subtest = (
        _event("start")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/sub1")
        + _event("pause", Test="TestParent/sub1")
        + _event("run", Test="TestParent/sub2")
        + _event("pause", Test="TestParent/sub2")
        + _event("cont", Test="TestParent/sub1")
        + _event("fail", Test="TestParent/sub1")
        + _event("fail", Test="TestParent")
        + _event("cont", Test="TestParent/sub2")
        + _event("fail")
    )
    assert _parse(unsync_subtest) == {
        "example.org/broken::TestParent/sub1": "FAILED",
        "example.org/broken::TestParent": "FAILED",
    }

    # Unsynchronized parallel parent whose sequential subtest panics before sibling cont.
    unsync_par_parent_sub = (
        _event("start")
        + _event("run", Test="TestParParent")
        + _event("pause", Test="TestParParent")
        + _event("run", Test="TestParSibling")
        + _event("pause", Test="TestParSibling")
        + _event("cont", Test="TestParParent")
        + _event("run", Test="TestParParent/sub1")
        + _event("fail", Test="TestParParent/sub1")
        + _event("fail", Test="TestParParent")
        + _event("cont", Test="TestParSibling")
        + _event("fail")
    )
    assert _parse(unsync_par_parent_sub) == {
        "example.org/broken::TestParParent/sub1": "FAILED",
        "example.org/broken::TestParParent": "FAILED",
    }

    # Sequential failure before barrier opens must NOT suppress blaming a lone parallel crash.
    seq_fail_then_par_crash = (
        _event("start")
        + _event("run", Test="TestParCrash")
        + _event("pause", Test="TestParCrash")
        + _event("run", Test="TestSeqFail")
        + _event("fail", Test="TestSeqFail")
        + _event("cont", Test="TestParCrash")
        + _event("fail")
    )
    assert _parse(seq_fail_then_par_crash) == {
        "example.org/broken::TestSeqFail": "FAILED",
        "example.org/broken::TestParCrash": "FAILED",
    }


def test_grouped_parallel_failure_is_cleared_before_later_sibling_crash():
    # Grouped parallel subtests finish cleanly before a later sequential subtest crashes.
    grouped = (
        _event("start")
        + _event("run", Test="TestGrouped")
        + _event("run", Test="TestGrouped/group")
        + _event("run", Test="TestGrouped/group/sub1")
        + _event("pause", Test="TestGrouped/group/sub1")
        + _event("run", Test="TestGrouped/group/sub2")
        + _event("pause", Test="TestGrouped/group/sub2")
        + _event("cont", Test="TestGrouped/group/sub1")
        + _event("cont", Test="TestGrouped/group/sub2")
        + _event("fail", Test="TestGrouped/group/sub1")
        + _event("pass", Test="TestGrouped/group/sub2")
        + _event("fail", Test="TestGrouped/group")
        + _event("run", Test="TestGrouped/after_group_crash")
        + _event("fail")
    )
    assert _parse(grouped) == {
        "example.org/broken::TestGrouped": "FAILED",
        "example.org/broken::TestGrouped/group": "FAILED",
        "example.org/broken::TestGrouped/group/sub1": "FAILED",
        "example.org/broken::TestGrouped/group/sub2": "PASSED",
        "example.org/broken::TestGrouped/after_group_crash": "FAILED",
    }

    # Outer parent also holds a paused parallel peer while an inner parallel group finishes.
    parent_paused_and_group = (
        _event("start")
        + _event("run", Test="TestParent")
        + _event("run", Test="TestParent/par_peer_crash")
        + _event("pause", Test="TestParent/par_peer_crash")
        + _event("run", Test="TestParent/group")
        + _event("run", Test="TestParent/group/g1")
        + _event("pause", Test="TestParent/group/g1")
        + _event("run", Test="TestParent/group/g2")
        + _event("pause", Test="TestParent/group/g2")
        + _event("cont", Test="TestParent/group/g1")
        + _event("cont", Test="TestParent/group/g2")
        + _event("fail", Test="TestParent/group/g1")
        + _event("pass", Test="TestParent/group/g2")
        + _event("fail", Test="TestParent/group")
        + _event("cont", Test="TestParent/par_peer_crash")
        + _event("fail")
    )
    assert _parse(parent_paused_and_group) == {
        "example.org/broken::TestParent": "FAILED",
        "example.org/broken::TestParent/group": "FAILED",
        "example.org/broken::TestParent/group/g1": "FAILED",
        "example.org/broken::TestParent/group/g2": "PASSED",
        "example.org/broken::TestParent/par_peer_crash": "FAILED",
    }

    # TestParA has a normal subtest failure while TestParB runs, then TestParB passes
    # and TestParA's next sequential subtest crashes.
    par_peer_passes_then_sub_crashes = (
        _event("start")
        + _event("run", Test="TestParA")
        + _event("pause", Test="TestParA")
        + _event("run", Test="TestParB")
        + _event("pause", Test="TestParB")
        + _event("cont", Test="TestParA")
        + _event("cont", Test="TestParB")
        + _event("run", Test="TestParA/sub1")
        + _event("fail", Test="TestParA/sub1")
        + _event("pass", Test="TestParB")
        + _event("run", Test="TestParA/sub2_crash")
        + _event("fail")
    )
    assert _parse(par_peer_passes_then_sub_crashes) == {
        "example.org/broken::TestParA": "FAILED",
        "example.org/broken::TestParA/sub1": "FAILED",
        "example.org/broken::TestParB": "PASSED",
        "example.org/broken::TestParA/sub2_crash": "FAILED",
    }


def test_parallel_slash_subtests_blame_only_common_parent():
    forward = (
        _event("start")
        + _event("run", Test="TestSlash")
        + _event("run", Test="TestSlash/foo")
        + _event("pause", Test="TestSlash/foo")
        + _event("run", Test="TestSlash/foo/bar")
        + _event("pause", Test="TestSlash/foo/bar")
        + _event("cont", Test="TestSlash/foo")
        + _event("cont", Test="TestSlash/foo/bar")
        + _event("fail")
    )
    assert _parse(forward) == {"example.org/broken::TestSlash": "FAILED"}

    reversed_order = (
        _event("start")
        + _event("run", Test="TestSlash")
        + _event("run", Test="TestSlash/foo/bar")
        + _event("pause", Test="TestSlash/foo/bar")
        + _event("run", Test="TestSlash/foo")
        + _event("pause", Test="TestSlash/foo")
        + _event("cont", Test="TestSlash/foo/bar")
        + _event("cont", Test="TestSlash/foo")
        + _event("fail")
    )
    assert _parse(reversed_order) == {"example.org/broken::TestSlash": "FAILED"}

    direct_panic = (
        _event("start")
        + _event("run", Test="TestSlash")
        + _event("run", Test="TestSlash/foo")
        + _event("pause", Test="TestSlash/foo")
        + _event("run", Test="TestSlash/foo/bar")
        + _event("pause", Test="TestSlash/foo/bar")
        + _event("cont", Test="TestSlash/foo")
        + _event("cont", Test="TestSlash/foo/bar")
        + _event("fail", Test="TestSlash/foo/bar")
        + _event("fail", Test="TestSlash")
        + _event("fail")
    )
    assert _parse(direct_panic) == {
        "example.org/broken::TestSlash": "FAILED",
        "example.org/broken::TestSlash/foo/bar": "FAILED",
    }


def test_certain_unfinished_matches_pairwise_oracle():
    import random

    from repo2rlenv.log_parsers import go_parser

    def ancestors(node: str, parents: dict[str, str | None]) -> set[str]:
        out: set[str] = set()
        cur: str | None = node
        while cur is not None:
            out.add(cur)
            cur = parents.get(cur)
        return out

    def oracle(
        running: set[str],
        parents: dict[str, str | None],
        failed_peers: set[str],
    ) -> set[str]:
        anc = {n: ancestors(n, parents) for n in running | failed_peers}
        return {
            r
            for r in running
            if all(r in anc[x] or x in anc[r] for x in running)
            and all(r in anc[p] for p in failed_peers)
        }

    rng = random.Random(0)
    for _ in range(2_000):
        count = rng.randint(1, 10)
        nodes: list[str] = []
        parents: dict[str, str | None] = {}
        for i in range(count):
            parent = rng.choice(nodes) if nodes and rng.random() < 0.7 else None
            # Deliberately include slash-containing sibling names too.
            seg = rng.choice([f"s{i}", f"foo/{i}", f"foo/bar/{i}"])
            name = f"{parent}/{seg}" if parent is not None else f"Test{i}"
            parents[name] = parent
            nodes.append(name)
        running = {n for n in nodes if rng.random() < 0.6}
        if not running:
            running.add(rng.choice(nodes))
        remaining = [n for n in nodes if n not in running]
        failed_peers = {n for n in remaining if rng.random() < 0.35}
        expected = oracle(running, parents, failed_peers)
        assert go_parser._certain_unfinished(running, parents, failed_peers) == expected
        assert verifier._certain_unfinished(running, parents, failed_peers) == expected


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain not installed")
def test_real_go_goroutine_panic_and_subtest_timeout_validate_and_grade(tmp_path, monkeypatch):
    (tmp_path / "go.mod").write_text("module example.org\n\ngo 1.20\n", encoding="utf-8")
    panic_pkg = tmp_path / "panicpkg"
    timeout_pkg = tmp_path / "timeoutpkg"
    panic_pkg.mkdir()
    timeout_pkg.mkdir()
    (panic_pkg / "work.go").write_text(
        "package panicpkg\n"
        "func Run(done chan struct{}) {\n"
        '\tgo func() { panic("boom in goroutine") }()\n'
        "\t<-done\n"
        "}\n",
        encoding="utf-8",
    )
    (panic_pkg / "work_test.go").write_text(
        'package panicpkg\nimport "testing"\n'
        "func TestKeep(t *testing.T) {}\n"
        "func TestGoroutinePanic(t *testing.T) { Run(make(chan struct{})) }\n",
        encoding="utf-8",
    )
    (timeout_pkg / "wait.go").write_text(
        'package timeoutpkg\nimport "time"\nfunc Wait() { time.Sleep(5 * time.Second) }\n',
        encoding="utf-8",
    )
    (timeout_pkg / "wait_test.go").write_text(
        'package timeoutpkg\nimport "testing"\n'
        "func TestSubTimeout(t *testing.T) {\n"
        '\tt.Run("ok", func(t *testing.T) {})\n'
        '\tt.Run("hang", func(t *testing.T) { Wait() })\n'
        "}\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOWORK": "off",
        "GOENV": "off",
        "GOFLAGS": "",
        "CGO_ENABLED": "0",
    }
    command = shlex.split(normalize_test_cmds_for_runtime(["go test -timeout 1s ./..."])[0])

    def run():
        return subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )

    pre = run()
    assert pre.returncode != 0
    (panic_pkg / "work.go").write_text(
        "package panicpkg\nfunc Run(done chan struct{}) { go func() { close(done) }(); <-done }\n",
        encoding="utf-8",
    )
    (timeout_pkg / "wait.go").write_text("package timeoutpkg\nfunc Wait() {}\n", encoding="utf-8")
    post = run()
    assert post.returncode == 0, post.stderr

    outcome = _validate(monkeypatch, pre.stdout, post.stdout)
    assert outcome.status == "verified"
    assert outcome.fail_to_pass == [
        "example.org/panicpkg::TestGoroutinePanic",
        "example.org/timeoutpkg::TestSubTimeout",
        "example.org/timeoutpkg::TestSubTimeout/hang",
    ]
    assert outcome.pass_to_pass == [
        "example.org/panicpkg::TestKeep",
        "example.org/timeoutpkg::TestSubTimeout/ok",
    ]
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(post.stdout), "go")[
            "reward"
        ]
        == 1
    )
    assert (
        verifier.grade(outcome.fail_to_pass, outcome.pass_to_pass, _parse(pre.stdout), "go")[
            "reward"
        ]
        == 0
    )


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain not installed")
def test_real_go_parallel_direct_panic_and_slash_subtests(tmp_path):
    (tmp_path / "go.mod").write_text("module example.org\n\ngo 1.20\n", encoding="utf-8")
    direct_pkg = tmp_path / "directpanic"
    unsync_pkg = tmp_path / "unsyncpanic"
    subdirect_pkg = tmp_path / "subdirectpanic"
    slash_pkg = tmp_path / "slashpkg"
    direct_pkg.mkdir()
    unsync_pkg.mkdir()
    subdirect_pkg.mkdir()
    slash_pkg.mkdir()

    (direct_pkg / "direct_test.go").write_text(
        'package directpanic\nimport (\n\t"testing"\n\t"time"\n)\n'
        "var ready = make(chan struct{})\n"
        'func TestParA(t *testing.T) { t.Parallel(); <-ready; panic("direct panic") }\n'
        "func TestParB(t *testing.T) { t.Parallel(); close(ready); time.Sleep(5 * time.Second) }\n",
        encoding="utf-8",
    )
    (unsync_pkg / "unsync_test.go").write_text(
        'package unsyncpanic\nimport (\n\t"testing"\n\t"time"\n)\n'
        'func TestParPanic(t *testing.T) { t.Parallel(); panic("unsync panic") }\n'
        "func TestParPeer1(t *testing.T) { t.Parallel(); time.Sleep(5 * time.Second) }\n"
        "func TestParPeer2(t *testing.T) { t.Parallel(); time.Sleep(5 * time.Second) }\n"
        "func TestParPeer3(t *testing.T) { t.Parallel(); time.Sleep(5 * time.Second) }\n"
        "func TestParPeer4(t *testing.T) { t.Parallel(); time.Sleep(5 * time.Second) }\n",
        encoding="utf-8",
    )
    (subdirect_pkg / "sub_test.go").write_text(
        'package subdirectpanic\nimport (\n\t"testing"\n\t"time"\n)\n'
        "func TestParent(t *testing.T) {\n"
        "\tready := make(chan struct{})\n"
        '\tt.Run("sub1", func(t *testing.T) { t.Parallel(); <-ready; panic("sub panic") })\n'
        '\tt.Run("sub2", func(t *testing.T) { t.Parallel(); close(ready); time.Sleep(5 * time.Second) })\n'
        "}\n",
        encoding="utf-8",
    )
    (slash_pkg / "slash_test.go").write_text(
        'package slashpkg\nimport (\n\t"testing"\n\t"time"\n)\n'
        "func TestSlash(t *testing.T) {\n"
        "\tready := make(chan struct{})\n"
        '\tt.Run("foo", func(t *testing.T) { t.Parallel(); close(ready); time.Sleep(5 * time.Second) })\n'
        '\tt.Run("foo/bar", func(t *testing.T) {\n'
        "\t\tt.Parallel()\n"
        "\t\t<-ready\n"
        '\t\tgo func() { panic("goroutine panic") }()\n'
        "\t\tselect {}\n"
        "\t})\n"
        "}\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOWORK": "off",
        "GOENV": "off",
        "GOFLAGS": "",
        "CGO_ENABLED": "0",
    }
    command = shlex.split(normalize_test_cmds_for_runtime(["go test -timeout 5s ./..."])[0])
    res = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert res.returncode != 0
    assert _parse(res.stdout) == {
        "example.org/directpanic::TestParA": "FAILED",
        "example.org/unsyncpanic::TestParPanic": "FAILED",
        "example.org/subdirectpanic::TestParent": "FAILED",
        "example.org/subdirectpanic::TestParent/sub1": "FAILED",
        "example.org/slashpkg::TestSlash": "FAILED",
    }
