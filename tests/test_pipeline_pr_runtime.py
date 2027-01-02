"""Unit tests for the pr_runtime pipeline.

We don't actually drive Docker here — that's covered by manual end-to-end
runs against real repos. These tests pin the pure-Python bits:

  * split_patch_and_test_patch — the SWE-bench heuristic
  * build_eval_script        — the test.sh that ships in each task
  * _files_in_patch / _word_count / lite_filter behavior
  * pipeline contract conformance (requires_bootstrap=True)
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint
from repo2rlenv.github import PullRequestSummary
from repo2rlenv.log_parsers import parse_logs
from repo2rlenv.pipelines import _pr_runtime_verifier
from repo2rlenv.pipelines._mutants import Edit, Mutants
from repo2rlenv.pipelines.pr_runtime import (
    PRRuntimePipeline,
    _build_instruction,
    _count_new_test_funcs,
    _difficulty_bucket,
    _files_in_patch,
    _is_non_bug_pr,
    _linked_issue_number,
    _path_is_test,
    _reflow_pr_body,
    _strip_info_leak,
    build_environment_dockerfile,
    build_eval_script,
    normalize_test_cmds_for_runtime,
    split_patch_and_test_patch,
    targeted_test_cmds_for_pr,
)

# --- diff split ---------------------------------------------------------------


_SAMPLE_DIFF = """\
diff --git a/src/foo.py b/src/foo.py
index abc..def 100644
--- a/src/foo.py
+++ b/src/foo.py
@@ -1,3 +1,4 @@
 def add(a, b):
-    return a - b
+    return a + b
+    # fix the off-by-one
diff --git a/tests/test_foo.py b/tests/test_foo.py
index 111..222 100644
--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -1,2 +1,3 @@
 def test_add():
-    assert add(2, 3) == -1  # buggy expectation
+    assert add(2, 3) == 5
+    assert add(0, 0) == 0
"""


def test_split_patch_and_test_patch_separates_by_path():
    patch, test_patch = split_patch_and_test_patch(_SAMPLE_DIFF)
    # Source hunk goes into patch
    assert "src/foo.py" in patch
    assert "tests/test_foo.py" not in patch
    # Test hunk goes into test_patch
    assert "tests/test_foo.py" in test_patch
    assert "src/foo.py" not in test_patch


def test_split_patch_handles_empty_diff():
    patch, test_patch = split_patch_and_test_patch("")
    assert patch == "" and test_patch == ""


def test_split_patch_handles_no_test_files():
    diff = """\
diff --git a/lib/util.py b/lib/util.py
@@ -1 +1 @@
-x = 1
+x = 2
"""
    patch, test_patch = split_patch_and_test_patch(diff)
    assert "lib/util.py" in patch
    assert test_patch == ""


def test_split_patch_renames_to_test_dir_count_as_test():
    """A file moving INTO tests/ should be in test_patch."""
    diff = """\
diff --git a/src/foo.py b/tests/test_foo.py
@@ -1 +1 @@
-x = 1
+x = 2
"""
    patch, test_patch = split_patch_and_test_patch(diff)
    # Either side being a test path classifies the hunk as a test patch
    assert "tests/test_foo.py" in test_patch
    assert patch == ""


@pytest.mark.parametrize(
    ("source_name", "test_name"),
    [
        ("src.py", "tests/test space.py"),
        ("src.py", "tests/test 中文.py"),
        ("src.py", "tests/test\tname.py"),
        ("src.py", 'tests/test"name.py'),
        ("src/源 file.py", "tests/test_ordinary.py"),
        ("src/a b/utility.py", "tests/test space.py"),
    ],
)
def test_split_real_git_diff_with_spaced_or_quoted_paths(
    tmp_path: Path, source_name: str, test_name: str
) -> None:
    for name in (source_name, test_name):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.com",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    for name in (source_name, test_name):
        (tmp_path / name).write_text("new\n", encoding="utf-8")
    diff = subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "core.quotePath=true", "diff"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    patch, test_patch = split_patch_and_test_patch(diff)

    assert patch.count("diff --git ") == 1
    assert test_patch.count("diff --git ") == 1
    assert _files_in_patch(patch) == [source_name]
    assert _files_in_patch(test_patch) == [test_name]


@pytest.mark.parametrize(
    ("source_name", "target_name"),
    [
        ("src/old name.py", "tests/test new name.py"),
        ("a/old name.py", "b/tests/test new name.py"),
        ("b/old name.py", "a/tests/test new name.py"),
    ],
)
def test_split_rename_without_hunks_to_spaced_test_path(
    tmp_path: Path, source_name: str, target_name: str
) -> None:
    source = tmp_path / source_name
    target = tmp_path / target_name
    source.parent.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    source.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.com",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(tmp_path), "mv", source_name, target_name], check=True)
    diff = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--find-renames"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    patch, test_patch = split_patch_and_test_patch(diff)

    assert patch == ""
    assert test_patch == diff
    assert _files_in_patch(test_patch) == [target_name]


def test_path_is_test_heuristic():
    # True positives: files inside test directories
    assert _path_is_test("tests/test_foo.py")
    assert _path_is_test("src/e2e/something.py")
    assert _path_is_test("module/testing/util.py")
    # True positives: filename-level markers
    assert _path_is_test("src/foo_test.py")
    assert _path_is_test("pkg/util_test.go")
    assert _path_is_test("components/Foo.spec.ts")
    # True negatives: source files
    assert not _path_is_test("src/foo.py")
    assert not _path_is_test("")
    # True negatives: docs that happen to contain "test"/"testing" in path
    # (THE bug we shipped — `docs/testing.md` shouldn't be classified as a test)
    assert not _path_is_test("docs/testing.md")
    assert not _path_is_test("docs/test_strategy.md")
    assert not _path_is_test("examples/test_app.py")
    # True negatives: source files with "testing" in the path
    # (e.g. click's src/click/testing.py is the CliRunner module, not a test)
    assert not _path_is_test("src/click/testing.py")


def test_path_is_test_matches_jsx_tsx_and_module_js_test_files():
    # jest and vitest pick these up by default; colocated React tests are
    # usually `.test.tsx`, so missing them dropped the PR as `no_test_patch`
    assert _path_is_test("src/Button.test.tsx")
    assert _path_is_test("src/Button.spec.jsx")
    assert _path_is_test("src/util.test.mjs")
    assert _path_is_test("src/util.spec.cts")
    assert not _path_is_test("src/Button.tsx")
    assert not _path_is_test("src/test.config.ts")


def test_files_in_patch_returns_unique_paths():
    paths = _files_in_patch(_SAMPLE_DIFF)
    assert paths == ["src/foo.py", "tests/test_foo.py"]


# --- eval script --------------------------------------------------------------


def test_build_eval_script_captures_log_and_test_cmds():
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch=_SAMPLE_DIFF,  # any non-empty diff works for the heredoc test
        test_cmds=["pytest -x tests/"],
    )
    # The suite output is captured to a log file the verifier can parse.
    assert "/logs/verifier/test_output.log" in script
    assert "pytest -x tests/" in script
    assert "/workspace" in script and "safe.directory" in script


def test_build_eval_script_tolerates_no_test_files():
    """If test_patch is empty, the reset step shouldn't reference any files."""
    script = build_eval_script(base_commit="b" * 40, test_patch="", test_cmds=["pytest"])
    assert "git cat-file -e" not in script
    assert "pytest" in script


def test_build_eval_script_resets_test_files_one_at_a_time():
    """`git checkout <base> -- a b` refuses every path when one is missing at
    base, and test patches usually add a test file, so the reset runs per file
    and removes the files the patch creates."""
    script = build_eval_script(base_commit="a" * 40, test_patch=_SAMPLE_DIFF, test_cmds=["pytest"])
    assert "for f in src/foo.py tests/test_foo.py; do" in script
    assert f'git cat-file -e {"a" * 40}:"$f"' in script
    assert f'git checkout {"a" * 40} -- "$f"' in script
    assert 'rm -f -- "$f"' in script


def test_build_eval_script_joins_multiple_test_cmds_with_and():
    """Bootstrap-recorded test_cmds may have multiple steps; they share one shell."""
    script = build_eval_script(
        base_commit="c" * 40,
        test_patch="",
        test_cmds=["export PATH=/opt/bin:$PATH", "pytest --collect-only"],
    )
    assert "export PATH=/opt/bin:$PATH && pytest --collect-only" in script


def test_build_eval_script_runs_tests_before_the_verdict():
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest -v"], fail_to_pass=["t"]
    )
    assert "exit 0" in script  # reward.txt is the verdict, not bash exit code
    launch = script.find("launcher.py")
    verdict = script.find('"$SCRIPT_DIR/verifier.py"')
    assert 0 <= launch < script.find('TEST_EXIT_CODE="$R2E_LAUNCH_OUT"') < verdict


def test_build_eval_script_binary_fallback_when_no_f2p():
    """No F2P oracle (e.g. --skip-validation): binary exit-code reward, and the
    details file still says the run was graded."""
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest -v"], fail_to_pass=None
    )
    assert 'verifier.py" --' not in script
    assert 'echo "$R2E_REWARD" > /logs/verifier/reward.txt' in script
    assert '"evaluation_status": "graded"' in script
    assert "/logs/verifier/reward-details.json" in script


def test_build_eval_script_graded_reads_artifacts_from_tests_dir():
    """test.sh reads the plain verifier.py + f2p.json + p2p.json from /tests."""
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch="",
        test_cmds=["pytest -v"],
        fail_to_pass=["tests/t.py::t_fix"],
        pass_to_pass=["tests/t.py::t_keep"],
    )
    assert "SCRIPT_DIR=/tests" in script
    assert '"$R2E_PY" -B -I -S "$SCRIPT_DIR/verifier.py"' in script
    assert '"$SCRIPT_DIR/f2p.json"' in script and '"$SCRIPT_DIR/p2p.json"' in script
    assert "base64" not in script  # no baked blobs


@pytest.mark.parametrize(
    ("test_cmds", "language", "log"),
    [
        pytest.param(
            # `npm test` frozen to its script body: no runner named any more.
            ['export PATH="$PWD/node_modules/.bin:$PATH" && ( kcd-scripts test )'],
            "node",
            "PASS src/__tests__/sum.js\n  sum\n    ✓ adds (2 ms)\n    ✓ subtracts (1 ms)\n",
            id="npm-script",
        ),
        pytest.param(
            ["make test"],
            "python",
            "tests/test_sum.py::test_adds PASSED [ 50%]\n"
            "tests/test_sum.py::test_subtracts PASSED [100%]\n",
            id="wrapper",
        ),
    ],
)
def test_verifier_parses_the_log_as_validation_did(tmp_path, test_cmds, language, log):
    """Validation falls back on the language when the command names no runner.
    The verifier must use the same parser, or the reference fix scores 0."""
    statuses = parse_logs(test_cmds, log, language=language)
    assert len(statuses) == 2
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch="",
        test_cmds=test_cmds,
        language=language,
        fail_to_pass=sorted(statuses),
    )
    (tmp_path / "f2p.json").write_text(json.dumps(sorted(statuses)))
    (tmp_path / "p2p.json").write_text("[]")
    (tmp_path / "test_output.log").write_text(log, encoding="utf-8")
    # The verifier call exactly as test.sh makes it, with its paths moved here.
    call = next(line for line in script.splitlines() if "verifier.py" in line and "--f2p" in line)
    for variable, value in {
        "$SCRIPT_DIR": tmp_path,
        "/logs/verifier": tmp_path,
        "$TEST_EXIT_CODE": 0,
        "$R2E_TIMED_OUT": 0,
    }.items():
        call = call.replace(variable, str(value))
    argv = shlex.split(call)
    assert _pr_runtime_verifier.main(argv[argv.index(f"{tmp_path}/verifier.py") + 1 :]) == 0
    details = json.loads((tmp_path / "reward-details.json").read_text())
    assert details["parse_status"] == "ok"
    assert details["reward"] == 1.0


def test_the_mutant_check_reads_run_a_with_the_same_runner():
    mutants = Mutants(
        originals={},
        edits=[Edit("tests/test_sum.py", "test_adds", 0, 1, "x")],
        ids_by_function={"test_adds": ["tests/test_sum.py::test_adds"]},
    )
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch="",
        test_cmds=["make test"],
        language="python",
        fail_to_pass=["tests/test_sum.py::test_adds"],
        mutants=mutants,
    )
    calls = [line for line in script.splitlines() if '"$SCRIPT_DIR/verifier.py" --' in line]
    assert len(calls) == 2
    assert any("--claimed" in call for call in calls)
    assert all("--runner pytest" in call for call in calls)


def test_an_unsafe_image_leaves_the_run_ungraded():
    # The launcher refuses before any test code runs when a path root later
    # imports or executes from is writable by the test user.
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest -v"], fail_to_pass=["t"]
    )
    assert "unsafe_image) r2e_finish ungraded unsafe_image" in script


def test_build_eval_script_maps_verifier_exit_statuses():
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest -v"], fail_to_pass=["t"]
    )
    # 3: an unreadable /tests input; anything else parsing the tests' output: graded 0.
    assert "-eq 3 ] && r2e_finish ungraded verifier_error" in script
    assert "r2e_finish graded log_unparseable" in script


def test_build_eval_script_maps_rebuild_exit_statuses():
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest"], copy_timeout=210
    )
    assert "--copy-timeout 210" in script
    assert "3) r2e_finish ungraded submission_rebuild_failed" in script
    assert "4) r2e_finish ungraded submission_restore_failed" in script
    # An out-of-memory kill while reading the agent's tree is the agent's doing.
    assert "*) r2e_finish graded submission_rebuild_crashed" in script


def test_build_eval_script_passes_the_submission_limit_to_the_rebuild():
    default = build_eval_script(base_commit="a" * 40, test_patch="", test_cmds=["pytest"])
    raised = build_eval_script(
        base_commit="a" * 40,
        test_patch="",
        test_cmds=["pytest"],
        max_submission_bytes=64 * 1024 * 1024,
    )
    assert "--max-bytes" not in default
    assert "--pristine /opt/r2e/pristine --max-bytes 67108864 " in raised


def test_runtime_aux_files_shape():
    """The graded path ships verifier.py + f2p.json + p2p.json as task files."""
    from repo2rlenv.pipelines.pr_runtime import _runtime_aux_files

    aux = _runtime_aux_files(["tests/t.py::a", "tests/t.py::b"], ["tests/t.py::keep"])
    assert set(aux) == {"tests/verifier.py", "tests/f2p.json", "tests/p2p.json"}
    import json as _json

    assert _json.loads(aux["tests/f2p.json"]) == ["tests/t.py::a", "tests/t.py::b"]
    assert _json.loads(aux["tests/p2p.json"]) == ["tests/t.py::keep"]
    assert "def grade" in aux["tests/verifier.py"]  # real verifier source


def test_build_eval_script_no_toolchain_dirs_for_python():
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["pytest -v"], language="python"
    )
    assert "/usr/local/go/bin" not in script and ".cargo/bin" not in script


@pytest.mark.parametrize(
    ("language", "directory"), [("go", "/usr/local/go/bin"), ("rust", ".cargo/bin")]
)
def test_build_eval_script_toolchain_dirs_reach_the_test_command_only(language, directory):
    script = build_eval_script(
        base_commit="a" * 40, test_patch="", test_cmds=["make test"], language=language
    )
    child = next(line for line in script.splitlines() if line.startswith("R2E_CHILD_PATH="))
    assert directory in child
    # Root's own steps keep a fixed PATH.
    assert "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" in script


def test_build_eval_script_restores_pytest_config_before_tests():
    """conftest.py and the pytest ini files are reset to base before the hidden
    test patch is applied and the suite runs."""
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch=_SAMPLE_DIFF,
        test_cmds=["pytest -v"],
        fail_to_pass=["tests/test_foo.py::test_add"],
    )
    assert "R2E_PYTEST_CONFIG_GUARD" in script
    reset_pos = script.find("R2E_PYTEST_CONFIG_GUARD")
    assert 0 <= reset_pos < script.find("EOF_R2E_TEST_PATCH") < script.find("launcher.py")


def test_reflow_drops_checklist_and_html_comments():
    body = (
        "This fixes a real bug in the parser.\n\n"
        "<!-- please fill the template -->\n\n"
        "## Checklist\n"
        "- [ ] tests added\n"
        "- [ ] docs updated\n"
    )
    out = _reflow_pr_body(body)
    assert "real bug in the parser" in out
    assert "Checklist" not in out
    assert "fill the template" not in out
    assert "[ ] tests added" not in out


def test_reflow_collapses_blank_lines_and_caps_length():
    body = "Problem.\n\n\n\n\nMore." + ("x" * 5000)
    out = _reflow_pr_body(body)
    assert "\n\n\n" not in out
    assert len(out) <= 4100  # capped (+ truncation marker)


def test_difficulty_bucket():
    assert _difficulty_bucket(1, 3) == "trivial"
    assert _difficulty_bucket(2, 15) == "small"
    assert _difficulty_bucket(1, 50) == "medium"
    assert _difficulty_bucket(3, 200) == "large"


# --- info-leak strip + issue sourcing + non-bug filter -----------------------


def test_strip_info_leak_removes_shas_and_refs():
    text = (
        "This PR cherry-picks c3535905 from main.\n"
        "See https://github.com/pallets/click/pull/3504 and fixes #3458.\n"
        "Background in [#1234](https://github.com/x/y/issues/1234)."
    )
    out = _strip_info_leak(text)
    assert "c3535905" not in out
    assert "pull/3504" not in out
    assert "#3458" not in out
    assert "#1234" not in out


def test_strip_info_leak_keeps_real_prose():
    text = "The parser crashes on empty input because the index is off by one."
    assert _strip_info_leak(text) == text


def test_reflow_drops_tests_added_section():
    """A 'Tests added/updated' block names the grading tests — must be cut."""
    body = (
        "The completion output isn't escaped for fish.\n\n"
        "### Tests added / updated\n"
        "- test_fish_format_completion_escapes_help\n"
    )
    out = _reflow_pr_body(body)
    assert "completion output isn't escaped" in out
    assert "test_fish_format_completion_escapes_help" not in out


# An issue template (here urfave/cli's bug report) puts its checklist before the
# report itself.
_ISSUE_TEMPLATE_BODY = (
    "## My urfave/cli version is\n\n"
    "v3 (latest)\n\n"
    "## Checklist\n\n"
    "- [x] Are you running the latest v3 release?\n"
    "- [x] Did you perform a search about this problem?\n\n"
    "## Describe the bug\n\n"
    "The bash completion script starts with a shebang, but completion files are sourced.\n\n"
    "## Expected behavior\n\n"
    "The file starts with a comment or completion code directly.\n"
)


def test_reflow_keeps_issue_template_sections_after_checklist():
    out = _reflow_pr_body(_ISSUE_TEMPLATE_BODY)
    assert "v3 (latest)" in out
    assert "starts with a shebang" in out
    assert "starts with a comment or completion code" in out
    assert "Checklist" not in out
    assert "Are you running the latest" not in out


def test_reflow_still_cuts_test_section_after_checklist():
    """Skipping a checklist must not let a later test section through."""
    body = (
        "The parser crashes on empty input.\n\n"
        "## Checklist\n"
        "- [x] tests added\n\n"
        "## Tests added\n"
        "- test_parser_empty_input\n\n"
        "## Notes\n"
        "Reviewed with the maintainers.\n"
    )
    out = _reflow_pr_body(body)
    assert "parser crashes on empty input" in out
    assert "test_parser_empty_input" not in out
    assert "Reviewed with the maintainers" not in out


# Some PR templates (here pylint's) ask for the type of change before the description.
_CHANGE_TYPE_FIRST_BODY = (
    "## Type of Changes\n\n"
    "<!-- Leave the corresponding lines for the applicable type of change: -->\n\n"
    "|     | Type                   |\n"
    "| --- | ---------------------- |\n"
    "| ✓   | :bug: Bug fix          |\n\n"
    "## Description\n\n"
    "A property with an uninferable base is reported as not callable.\n"
)


def test_reflow_keeps_description_after_change_type():
    out = _reflow_pr_body(_CHANGE_TYPE_FIRST_BODY)
    assert out == (
        "## Description\n\nA property with an uninferable base is reported as not callable."
    )


def test_reflow_skips_change_type_and_checklist_before_description():
    """Rich's template puts both sections first."""
    body = (
        "## Type of changes\n\n- [x] Bug fix\n\n"
        "## Checklist\n\n- [x] I've added tests for new code.\n\n"
        "## Description\n\nThe render height can become negative.\n"
    )
    assert _reflow_pr_body(body) == "## Description\n\nThe render height can become negative."


def test_reflow_still_cuts_test_section_after_change_type():
    body = _CHANGE_TYPE_FIRST_BODY + "\n## Tests added\n- test_uninferable_property\n"
    out = _reflow_pr_body(body)
    assert "uninferable base" in out
    assert "test_uninferable_property" not in out


def test_reflow_still_cuts_from_change_type_after_description():
    """After the description, the rest of the template is boilerplate."""
    body = (
        "The router drops a trailing slash.\n\n"
        "## Type of change\n\n- [x] Bug fix\n\n"
        "## Commit formatting\n\nUse emojis in commit messages.\n"
    )
    assert _reflow_pr_body(body) == "The router drops a trailing slash."


def test_build_instruction_keeps_issue_template_report():
    from types import SimpleNamespace

    def fetch_issue(owner, name, number, *, token=None):
        assert (owner, name, number) == ("urfave", "cli", 2259)
        return "completion should not have shebang", _ISSUE_TEMPLATE_BODY

    pr = PullRequestSummary(
        number=2317,
        title="fix: drop shebang from bash completion template",
        body="Fixes #2259",
        state="closed",
        merged_at="2026-01-01T00:00:00Z",
        base_ref="main",
        base_sha="0" * 40,
        head_sha="1" * 40,
        is_draft=False,
        url="https://github.com/urfave/cli/pull/2317",
        changed_files=["autocomplete/bash_autocomplete"],
    )
    instr = _build_instruction(
        pr, "urfave", "cli", provider=SimpleNamespace(fetch_issue=fetch_issue)
    )
    assert "**Title:** completion should not have shebang" in instr
    assert "starts with a shebang" in instr


def test_linked_issue_number():
    assert _linked_issue_number("blah\nFixes #3458 thanks") == 3458
    assert _linked_issue_number("Closes #12, #13") == 12
    assert _linked_issue_number("no refs here") is None
    # markdown-link form (common in PR bodies): `fixes [#3458](url)`
    assert _linked_issue_number("fixes [#3458](https://github.com/x/y/issues/3458)") == 3458


def test_linked_issue_number_ignores_pr_template_examples():
    body = "<!--\nExample: fixes #123\n-->\n\nFixes [#3458](https://github.com/x/y/issues/3458)"
    assert _linked_issue_number(body) == 3458


def test_linked_issue_number_handles_markdown_link_destinations():
    pr = "https://github.com/owner/repo/pull/7"

    # Exact #444 reproducer: cross-repo angle-bracketed link must not shadow local issue #42.
    repro = "Fixes [#31](<https://github.com/other/project/issues/31>)\nCloses #42"
    assert _linked_issue_number(repro, pr_url=pr) == 42
    assert _linked_issue_number(repro.splitlines()[0], pr_url=pr) is None
    assert _linked_issue_number("Closes #42", pr_url=pr) == 42

    # Same-repo angle-bracketed links and optional Markdown link titles resolve properly.
    assert (
        _linked_issue_number("Fixes [#31](<https://github.com/owner/repo/issues/31>)", pr_url=pr)
        == 31
    )
    assert (
        _linked_issue_number(
            'Fixes [#31](<https://github.com/owner/repo/issues/31> "the bug")', pr_url=pr
        )
        == 31
    )
    assert (
        _linked_issue_number(
            "Fixes [#31](https://github.com/owner/repo/issues/31 'the bug')", pr_url=pr
        )
        == 31
    )
    assert (
        _linked_issue_number(
            'Fixes [#31](<https://github.com/other/project/issues/31> "the bug")', pr_url=pr
        )
        is None
    )

    # Non-HTTP, relative, reference-style, and malformed Markdown links never fall back to label.
    for body in (
        "Fixes [#31][other-ref]",
        "Fixes [#31](/other/project/issues/31)",
        "Fixes [#31](mailto:dev@example.com)",
        "Fixes [#31](<https://github.com/other/project/issues/31)",
        "Fixes [#31](https://github.com/owner/repo/issues/31>)",
        "Fixes [#31 ](https://github.com/other/project/issues/31)",
    ):
        assert _linked_issue_number(body, pr_url=pr) is None, body

    # Bare bracketed ref and prose parenthetical after space still resolve.
    assert _linked_issue_number("Fixes [#42]", pr_url=pr) == 42
    assert _linked_issue_number("Fixes [#42] (see note)", pr_url=pr) == 42

    # Commit-message shorthand (no pr_url) keeps working with angle-bracketed destinations.
    assert _linked_issue_number("Fixes [#31](<https://github.com/other/project/issues/31>)") == 31


def test_is_non_bug_pr():
    assert _is_non_bug_pr("Backport #3504 from main to stable")
    assert _is_non_bug_pr("Bump version to 8.4.2")
    assert _is_non_bug_pr('Revert "fix the thing"')
    assert _is_non_bug_pr("cherry-pick fix into stable")
    assert not _is_non_bug_pr("Fix crash in argument parsing")


def test_is_non_bug_pr_catches_merge_forward():
    """Merge-forward / branch-sync PRs are not bug fixes (audit P1)."""
    assert _is_non_bug_pr("Merge stable into main")
    assert _is_non_bug_pr("Merge Stable into master")
    assert _is_non_bug_pr("merge branch 'release' into develop")
    assert _is_non_bug_pr("Sync stable")
    assert _is_non_bug_pr("merge main")
    # a real fix that merely mentions merge behavior is kept
    assert not _is_non_bug_pr("Fix merge conflict resolution in config loader")


def test_build_eval_script_fails_closed_on_patch_apply():
    """If the hidden test_patch can't apply, score 0 + flag — never run
    against stale/native tests (audit P1)."""
    script = build_eval_script(
        base_commit="a" * 40,
        test_patch=_SAMPLE_DIFF,
        test_cmds=["pytest -v"],
        fail_to_pass=["tests/test_foo.py::test_add"],
    )
    assert "R2E_APPLY_RC" in script
    assert "r2e_finish graded test_patch_apply_failed" in script
    assert script.find("R2E_APPLY_RC") < script.find("test_output.log")


def test_build_instruction_falls_back_to_pr_when_no_issue():
    """No linked issue + no owner/name → use the PR body, leak-stripped."""
    from repo2rlenv.github import PullRequestSummary

    pr = PullRequestSummary(
        number=1,
        title="Fix crash on empty input",
        body="The CLI crashes on empty input. cherry-pick abcdef1234567 later.",
        state="closed",
        merged_at="2026-01-01T00:00:00Z",
        base_ref="main",
        base_sha="0" * 40,
        head_sha="1" * 40,
        is_draft=False,
        url="https://github.com/x/y/pull/1",
        changed_files=["src/x.py"],
    )
    instr = _build_instruction(pr)  # no owner/name → no issue fetch
    assert "Fix crash on empty input" in instr
    assert "abcdef1234567" not in instr  # SHA leak stripped


# --- build_environment_dockerfile --------------------------------------------


def test_environment_dockerfile_resets_to_base_commit():
    """P1 fix: image must be at PR base_commit, not bootstrap HEAD.

    Without this, the model writes its patch against base_commit's line
    context but Harbor tries to apply it against bootstrap-HEAD's lines,
    so patches fail to apply.
    """
    dockerfile = build_environment_dockerfile(
        bootstrap_image="local/r2e/foo:abc",
        base_commit="d777956105fde08e01dd895dde2b86ccdf558d59",
    )
    assert "FROM local/r2e/foo:abc" in dockerfile
    assert "WORKDIR /workspace" in dockerfile
    # The reset must use the specific base_commit, not just any sha
    assert "git reset --hard d777956105fde08e01dd895dde2b86ccdf558d59" in dockerfile
    # And there should be a fetch in case the commit isn't in the shallow clone
    assert "git fetch" in dockerfile
    # Order matters: FROM → WORKDIR → fetch → reset
    pos_from = dockerfile.find("FROM ")
    pos_workdir = dockerfile.find("WORKDIR")
    pos_fetch = dockerfile.find("git fetch")
    pos_reset = dockerfile.find("git reset")
    assert pos_from < pos_workdir < pos_fetch < pos_reset


# --- _count_new_test_funcs ---------------------------------------------------


def test_count_new_test_funcs_python():
    """Counts +def test_* and +class .*Test in unified diffs."""
    diff = """\
+def test_one():
+    assert True
+
+    def test_method_inner(self):
+        pass
+
+class TestSomething:
+    def test_method(self):
+        pass
"""
    assert _count_new_test_funcs(diff) == 4


def test_count_new_test_funcs_ignores_modifications():
    """Lines without leading + (e.g. context lines, removals) don't count."""
    diff = """\
 def test_existing():
-def test_removed():
+def test_added():
     # context test_misleading docstring
+    # this is +just a comment with test_ word
"""
    # Only +def test_added() matches; everything else is removed/context/comment
    assert _count_new_test_funcs(diff) == 1


def test_count_new_test_funcs_handles_empty():
    assert _count_new_test_funcs("") == 0
    assert _count_new_test_funcs("   \n  ") == 0


def test_count_new_test_funcs_go_and_js():
    """Cross-language: Go's `func TestX(` and JS's `it(`/`test(`/`describe(`."""
    diff = """\
+func TestParseConfig(t *testing.T) {
+}
+it('returns 200', () => {});
+test('returns 200', () => {});
+describe('module', () => {});
"""
    # 1 Go + 1 it() + 1 test() + 1 describe() = 4
    assert _count_new_test_funcs(diff) == 4


# --- normalize_test_cmds_for_runtime -----------------------------------------


def test_normalize_strips_collect_only():
    """Bootstrap often records `--collect-only` for the fast smoke gate; we need
    actual test execution at validation time."""
    assert normalize_test_cmds_for_runtime(["pytest --collect-only"]) == ["pytest -v -rfEp"]
    assert normalize_test_cmds_for_runtime(["pytest --collect-only tests/"]) == [
        "pytest tests/ -v -rfEp"
    ] or normalize_test_cmds_for_runtime(["pytest --collect-only tests/"]) == [
        "pytest  tests/ -v -rfEp"
    ]


def test_normalize_strips_short_co():
    assert normalize_test_cmds_for_runtime(["pytest --co"]) == ["pytest -v -rfEp"]


def test_normalize_pytest_alias_gets_verbose_output():
    assert normalize_test_cmds_for_runtime(["py.test -q"]) == ["py.test -v -rfEp"]
    assert normalize_test_cmds_for_runtime([".venv/bin/py.test --quiet tests/"]) == [
        ".venv/bin/py.test tests/ -v -rfEp"
    ]


def test_normalize_preserves_existing_verbose():
    assert normalize_test_cmds_for_runtime(["pytest -v tests/"]) == ["pytest -v -rfEp tests/"]
    assert normalize_test_cmds_for_runtime(["pytest -vv"]) == ["pytest -vv -rfEp"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest -v && ruff check", "pytest -v -rfEp && ruff check"),
        (
            "pytest -v tests/a.py; pytest -vv tests/b.py",
            "pytest -v -rfEp tests/a.py; pytest -vv -rfEp tests/b.py",
        ),
        ("pip install -v . && pytest -v", "pip install -v . && pytest -v -rfEp"),
        ("pytest -v -ra tests/", "pytest -v -rafEp tests/"),
        ("pytest -v -rfEp", "pytest -v -rfEp"),
        ("pytest -v -r fE", "pytest -v -r fEp"),
        ("pytest -ra", "pytest -rafEp -v"),
        ("pytest -r=fE", "pytest -r=fEp -v"),
        ("pip install pytest && pytest -q", "pip install pytest && pytest -v -rfEp"),
        ("pytest -v -k 'safe -ra'", "pytest -v -rfEp -k 'safe -ra'"),
        ('pytest -v -k "fEp"', 'pytest -v -rfEp -k "fEp"'),
        ("pytest -q && echo done", "pytest -v -rfEp && echo done"),
        ("pytest -v -- -ra", "pytest -v -rfEp -- -ra"),
        ("pytest -v -ra; pytest -v", "pytest -v -rafEp; pytest -v -rfEp"),
        ("pytest -v -rfEp; pytest -v", "pytest -v -rfEp; pytest -v -rfEp"),
    ],
)
def test_normalize_pytest_lists_passed_tests(command, expected):
    assert normalize_test_cmds_for_runtime([command]) == [expected]
    assert normalize_test_cmds_for_runtime([expected]) == [expected]


def test_normalize_unittest_gets_verbosity():
    # Without -v, unittest prints only dots and no test name is parseable.
    assert normalize_test_cmds_for_runtime(["python -m unittest"]) == ["python -m unittest -v"]
    assert normalize_test_cmds_for_runtime(["python -m unittest discover -s tests"]) == [
        "python -m unittest discover -s tests -v"
    ]
    # Django's runner counts verbosity instead of toggling it.
    assert normalize_test_cmds_for_runtime(["./manage.py test"]) == ["./manage.py test -v 2"]
    # Already verbose ⇒ keep
    assert normalize_test_cmds_for_runtime(["python manage.py test demo -v 2"]) == [
        "python manage.py test demo -v 2"
    ]
    # Django's in-repo runtests.py takes --verbosity, not a -v count.
    assert normalize_test_cmds_for_runtime(["python tests/runtests.py"]) == [
        "python tests/runtests.py --verbosity 2"
    ]
    assert normalize_test_cmds_for_runtime(["python tests/runtests.py --verbosity 3"]) == [
        "python tests/runtests.py --verbosity 3"
    ]


def test_normalize_go_test_gets_json_and_count_flags():
    """`go test -json` retains package identity and reports build failures.

    `-count=1` keeps go from serving a cached result instead of running the tests.
    """
    assert normalize_test_cmds_for_runtime(["go test ./..."]) == ["go test -json -count=1 ./..."]
    # Already structured and uncached ⇒ no change
    assert normalize_test_cmds_for_runtime(["go test -json -count=1 ./..."]) == [
        "go test -json -count=1 ./..."
    ]


def test_normalize_cargo_strips_quiet():
    """`cargo test -q` swallows per-test lines; strip it to recover parseable output."""
    expected = ["cargo test --no-fail-fast --message-format=json"]
    assert normalize_test_cmds_for_runtime(["cargo test -q"]) == expected
    assert normalize_test_cmds_for_runtime(["cargo test --quiet"]) == expected
    assert normalize_test_cmds_for_runtime(["cargo test"]) == expected


def test_normalize_jest_adds_verbose_and_strips_silent():
    assert normalize_test_cmds_for_runtime(["jest"]) == ["jest --verbose"]
    assert normalize_test_cmds_for_runtime(["jest --silent"]) == ["jest --verbose"]
    # Already verbose ⇒ keep
    assert normalize_test_cmds_for_runtime(["jest --verbose"]) == ["jest --verbose"]


def test_normalize_vitest_uses_verbose_reporter():
    # `vitest --verbose` exits with `CACError: Unknown option`.
    assert normalize_test_cmds_for_runtime(["npx vitest run"]) == [
        "npx vitest run --reporter=verbose"
    ]
    assert normalize_test_cmds_for_runtime(["npx vitest run --verbose --silent"]) == [
        "npx vitest run --reporter=verbose"
    ]
    # An explicit reporter is the repo's choice ⇒ keep
    assert normalize_test_cmds_for_runtime(["vitest run --reporter=junit"]) == [
        "vitest run --reporter=junit"
    ]


def test_normalize_mocha_uses_spec_reporter():
    # mocha has no `--verbose`, so `mocha --verbose a.spec.js` reads the file
    # as the flag's value and never runs it.
    assert normalize_test_cmds_for_runtime(["npx mocha"]) == ["npx mocha --reporter spec"]
    assert normalize_test_cmds_for_runtime(["mocha --verbose --silent"]) == [
        "mocha --reporter spec"
    ]
    # An explicit reporter is the repo's choice ⇒ keep
    assert normalize_test_cmds_for_runtime(["mocha -R dot"]) == ["mocha -R dot"]
    assert normalize_test_cmds_for_runtime(["mocha --reporter=tap"]) == ["mocha --reporter=tap"]


def test_targeted_mocha_keeps_every_test_file():
    cmds = targeted_test_cmds_for_pr(
        normalize_test_cmds_for_runtime(["npx mocha"]), ["test/a.spec.js", "test/b.spec.js"]
    )
    assert cmds == ["npx mocha --reporter spec test/a.spec.js test/b.spec.js"]


def test_normalize_strips_trailing_pipe_head_or_tail():
    """Bootstrap agents sometimes save commands with a `| head -N` tail truncator.

    targeted_test_cmds_for_pr appends test files at the end, which lands them
    AFTER the pipe and breaks the shell. Strip the tail truncator BEFORE
    appending test args.

    Regression test for v0.8.2 e2e finding on pallets/click bootstrap.
    """
    assert normalize_test_cmds_for_runtime(["python -m pytest -q 2>&1 | head -50"]) == [
        "python -m pytest -v -rfEp"
    ]
    assert normalize_test_cmds_for_runtime(["pytest 2>&1 | tail -n 100"]) == ["pytest -v -rfEp"]


def test_normalize_strips_quiet_flag():
    """-q suppresses per-test names; -v and -q cancel each other in pytest 9 (verbosity
    counter). Strip -q so the log parser gets named PASSED/FAILED lines.

    Regression test: bootstrap agents often save `pytest -q` or `pytest --quiet`
    because --collect-only exits 0 and -q reduces noise during exploration.
    """
    assert normalize_test_cmds_for_runtime(["python -m pytest -q"]) == ["python -m pytest -v -rfEp"]
    assert normalize_test_cmds_for_runtime(["python -m pytest --quiet tests/"]) == [
        "python -m pytest tests/ -v -rfEp"
    ]
    assert normalize_test_cmds_for_runtime(["pytest -q --tb=short"]) == [
        "pytest --tb=short -v -rfEp"
    ]


def test_normalize_strips_dev_null_redirect():
    """`> /dev/null` or `&> /dev/null` would also swallow output we need to parse."""
    assert normalize_test_cmds_for_runtime(["go test ./... > /dev/null"]) == [
        "go test -json -count=1 ./..."
    ]
    assert normalize_test_cmds_for_runtime(["pytest &> /dev/null"]) == ["pytest -v -rfEp"]


def test_normalize_strips_bare_2_redirect_1():
    assert normalize_test_cmds_for_runtime(["pytest 2>&1"]) == ["pytest -v -rfEp"]


def test_normalize_npm_test_unchanged_when_wrapper():
    """`npm test` is a wrapper — we can't safely add jest flags through it."""
    # Just verify it doesn't crash and doesn't corrupt the cmd
    out = normalize_test_cmds_for_runtime(["npm test"])
    assert out == ["npm test"]


# --- targeted_test_cmds_for_pr ----------------------------------------------


def test_targeted_appends_test_files_to_pytest():
    """pytest -v becomes pytest -v tests/foo.py when test_patch touches foo."""
    out = targeted_test_cmds_for_pr(["pytest -v"], ["tests/test_foo.py", "tests/test_bar.py"])
    assert out == ["pytest -v tests/test_foo.py tests/test_bar.py"]


def test_targeted_appends_test_files_to_pytest_alias():
    out = targeted_test_cmds_for_pr([".venv/bin/py.test -v"], ["tests/test_foo.py"])
    assert out == [".venv/bin/py.test -v tests/test_foo.py"]


def test_targeted_go_test_replaces_dot_dot_dot_with_packages():
    """`go test ./...` → `go test ./pkg/foo` when the test_patch only touches pkg/foo."""
    out = targeted_test_cmds_for_pr(
        ["go test -v ./..."],
        ["pkg/foo/foo_test.go", "pkg/foo/bar_test.go"],
    )
    # Both test files are in pkg/foo, so we get one package
    assert out == ["go test -v ./pkg/foo"]


def test_targeted_go_test_handles_multiple_packages():
    out = targeted_test_cmds_for_pr(
        ["go test -v ./..."],
        ["pkg/a/a_test.go", "pkg/b/b_test.go"],
    )
    assert "./pkg/a" in out[0]
    assert "./pkg/b" in out[0]


@pytest.mark.parametrize("separator", ["-args", "--args", "--"])
@pytest.mark.parametrize(
    ("packages", "expected"),
    [("", " ./pkg"), (" ./...", " ./pkg"), (" ./pinned", " ./pinned")],
)
def test_targeted_go_keeps_test_binary_arguments(separator, packages, expected):
    """Only the Go driver takes packages, even if a test argument looks like one."""
    suffix = f" {separator} -fixture ./..."
    commands = normalize_test_cmds_for_runtime([f"go test{packages}{suffix}"])
    targeted = targeted_test_cmds_for_pr(commands, ["pkg/parser_test.go"])
    assert targeted == [f"go test -json -count=1{expected}{suffix}"]
    assert targeted_test_cmds_for_pr(targeted, ["pkg/parser_test.go"]) == targeted


def test_targeted_go_inserts_package_before_test_binary_flags():
    assert targeted_test_cmds_for_pr(["go test -args -update"], ["pkg/parser_test.go"]) == [
        "go test ./pkg -args -update"
    ]


def test_targeted_jest_appends_test_files():
    """Jest accepts positional file paths like pytest."""
    out = targeted_test_cmds_for_pr(["jest --verbose"], ["src/foo.test.ts", "src/bar.test.js"])
    assert "src/foo.test.ts" in out[0]
    assert "src/bar.test.js" in out[0]


def test_targeted_cargo_no_op():
    """Cargo targeting waits for the base manifests in validation."""
    out = targeted_test_cmds_for_pr(["cargo test"], ["src/lib.rs", "tests/integration_test.rs"])
    assert out == ["cargo test"]


def test_targeted_npm_test_passes_through():
    """npm test is a wrapper; we can't safely append positional args."""
    assert targeted_test_cmds_for_pr(["npm test"], ["src/foo.test.ts"]) == ["npm test"]


def test_targeted_skips_when_no_test_files():
    """Empty test_files → don't touch the command."""
    assert targeted_test_cmds_for_pr(["pytest -v"], []) == ["pytest -v"]


def test_targeted_skips_when_pytest_already_has_path():
    """If user already passed a path argument, don't double-up."""
    out = targeted_test_cmds_for_pr(["pytest -v tests/"], ["tests/test_foo.py"])
    assert out == ["pytest -v tests/"]


def test_targeted_filters_non_py_test_files():
    """Snapshot fixtures / YAML test data shouldn't end up as pytest args."""
    out = targeted_test_cmds_for_pr(
        ["pytest -v"],
        ["tests/snapshots/foo.json", "tests/test_real.py"],
    )
    assert out == ["pytest -v tests/test_real.py"]


# --- pipeline contract --------------------------------------------------------


def test_pr_runtime_requires_bootstrap_attr():
    assert PRRuntimePipeline.requires_bootstrap is True


def test_pr_runtime_rejects_missing_bootstrap():
    """Constructing without a BootstrapResult should fail loudly (not silently emit broken tasks)."""
    from repo2rlenv.spec.input import (
        GenerationInput,
        LLMSpec,
        OutputSpec,
        PipelineName,
        PipelineSpec,
        RepoSpec,
    )
    from repo2rlenv.spec.options import PRRuntimeOptions

    gen_input = GenerationInput(
        repo=RepoSpec(url="huggingface/trl"),
        pipeline=PipelineSpec(name=PipelineName.PR_RUNTIME, options={}),
        llm=LLMSpec(provider="anthropic", model="claude-sonnet-4-6"),
        output=OutputSpec(destination="./out", org="x", dataset_name="y"),
    )
    options = PRRuntimeOptions()
    with pytest.raises(RuntimeError, match="requires a BootstrapResult"):
        PRRuntimePipeline(gen_input, options, bootstrap=None)


# --- _pre_filter: require_linked_issue ---------------------------------------


def _make_pr(
    body: str,
    *,
    title: str = "Fix crash in argument parsing",
    number: int = 1,
) -> PullRequestSummary:
    """Return a merged, non-draft PR with one changed file."""
    return PullRequestSummary(
        number=number,
        title=title,
        body=body,
        state="MERGED",
        merged_at="2026-09-28T10:00:00Z",
        base_ref="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        is_draft=False,
        url="https://github.com/owner/repo/pull/1",
        changed_files=["src/foo.py"],
    )


def _make_pipeline(require_linked_issue: bool | None) -> PRRuntimePipeline:
    """Build a PRRuntimePipeline for _pre_filter tests.

    Args:
        require_linked_issue: Explicit value to pass to PRRuntimeOptions, or
            None to use the default options (the regression case we want to pin).
    """
    from repo2rlenv.spec.input import (
        GenerationInput,
        LLMSpec,
        OutputSpec,
        PipelineName,
        PipelineSpec,
        RepoSpec,
    )
    from repo2rlenv.spec.options import PRRuntimeOptions

    gen_input = GenerationInput(
        repo=RepoSpec(url="huggingface/trl"),
        pipeline=PipelineSpec(name=PipelineName.PR_RUNTIME, options={}),
        llm=LLMSpec(provider="anthropic", model="claude-sonnet-4-6"),
        output=OutputSpec(destination="./out", org="x", dataset_name="y"),
    )
    options_kwargs = {}
    if require_linked_issue is not None:
        options_kwargs["require_linked_issue"] = require_linked_issue
    options = PRRuntimeOptions(**options_kwargs)
    bootstrap = BootstrapResult(
        image_digest="sha256:" + "0" * 64,
        image_tag="local/test",
        language=LanguageHint.PYTHON,
        repo="huggingface/trl",
        ref="a" * 40,
        rebuild_cmds=[],
        test_cmds=["pytest"],
        smoke_passed=True,
        iterations=1,
        build_time_sec=1.0,
        llm_provider="anthropic/claude-sonnet-4-6",
    )
    return PRRuntimePipeline(gen_input, options, bootstrap=bootstrap)


@pytest.mark.parametrize(
    "body",
    [
        "Fixes https://github.com/owner/repo/issues/42",
        "PR to fix:\r\n- https://github.com/owner/repo/issues/42\r\n"
        "- https://github.com/other/other/issues/98",
        "Closes [the report](https://github.com/Owner/Repo/issues/42#issuecomment-1)",
        "Resolves https://github.com/owner/repo/issues/42.",
        "Fixes https://github.com/other/repo/issues/31\nCloses #42",
        "Fixes [#31](<https://github.com/other/project/issues/31>)\nCloses #42",
    ],
)
def test_same_project_issue_reference_drives_filter_and_instruction(body):
    def fetch_issue(owner, name, number, *, token=None):
        assert (owner, name, number) == ("owner", "repo", 42)
        return "Missing context", "The callback receives no context."

    pr = _make_pr(body)
    assert _make_pipeline(require_linked_issue=True)._pre_filter(pr) is None
    instruction = _build_instruction(
        pr, "owner", "repo", provider=SimpleNamespace(fetch_issue=fetch_issue)
    )
    assert "The callback receives no context." in instruction
    assert "github.com" not in instruction


@pytest.mark.parametrize(
    "body",
    [
        "Fixes https://github.com/other/repo/issues/42",
        "Fixes [#42](https://github.com/other/repo/issues/42)",
        "Fixes [#42](<https://github.com/other/repo/issues/42>)",
        'Fixes [#42](<https://github.com/other/repo/issues/42> "other")',
        "Fixes [#42][other-ref]",
        "Fixes [#42](/other/repo/issues/42)",
        "Fixes https://github.com/owner/repo/pull/42",
        "Fixes https://example.org/owner/repo/issues/42",
        "See https://github.com/owner/repo/issues/42",
        "<!-- Fixes https://github.com/owner/repo/issues/42 -->",
    ],
)
def test_unrelated_issue_url_does_not_trigger_a_lookup(body):
    pr = _make_pr(body)
    assert _make_pipeline(require_linked_issue=True)._pre_filter(pr) == "no_linked_issue"
    _build_instruction(pr, "owner", "repo", provider=SimpleNamespace())


def test_gitlab_subgroup_issue_link():
    url = "https://gitlab.com/org/team/repo/-/merge_requests/8"
    body = "Fixes https://gitlab.com/org/team/repo/-/issues/46"
    assert _linked_issue_number(body, pr_url=url) == 46


def test_branch_title_only_skips_empty_templates():
    pipeline = _make_pipeline(require_linked_issue=False)
    assert pipeline._pre_filter(_make_pr("<!-- Fill me in -->", title="Stable")) == "non_bug_pr"
    assert pipeline._pre_filter(_make_pr("Restore stable sorting.", title="Stable")) is None
    assert pipeline._pre_filter(_make_pr("", title="Stable sort loses equal keys")) is None


def test_pre_filter_require_linked_issue_skips_without_linked_issue():
    pipeline = _make_pipeline(require_linked_issue=True)
    pr = _make_pr("Fix the parser crash.\n\nNo issue link here.")
    assert pipeline._pre_filter(pr) == "no_linked_issue"


def test_pre_filter_require_linked_issue_ignores_commented_reference():
    pipeline = _make_pipeline(require_linked_issue=True)
    pr = _make_pr("Fix the parser crash.\n\n<!-- Closes #123 -->")
    assert pipeline._pre_filter(pr) == "no_linked_issue"


def test_pre_filter_require_linked_issue_keeps_with_linked_issue():
    pipeline = _make_pipeline(require_linked_issue=True)
    pr = _make_pr("Fix the parser crash.\n\nCloses #123")
    assert pipeline._pre_filter(pr) is None


def test_pre_filter_require_linked_issue_disabled_keeps_without_linked_issue():
    pipeline = _make_pipeline(require_linked_issue=False)
    pr = _make_pr("Fix the parser crash.\n\nNo issue link here.")
    assert pipeline._pre_filter(pr) is None


def test_pre_filter_require_linked_issue_default_keeps_without_linked_issue():
    """Regression: default options must not require a linked issue."""
    pipeline = _make_pipeline(None)
    pr = _make_pr("Fix the parser crash.\n\nNo issue link here.")
    assert pipeline._pre_filter(pr) is None


def test_separate_verifier_grades_a_runner_config_change_zero_and_pins_profiles():
    script = build_eval_script(
        "a" * 40,
        "",
        ["cargo test"],
        language="rust",
        fail_to_pass=["t"],
        pass_to_pass=[],
    )
    assert 'R2E_GUARD_ENV="$(mktemp)"' in script
    # Exit 2 (a changed setting) and any other guard failure are both graded 0.
    assert "r2e_finish graded runner_config_changed" in script
    assert "r2e_finish graded test_config_reset_failed" in script
    assert script.index('"$R2E_RESET_RC" -eq 2') < script.index('"$R2E_RESET_RC" -eq 0')
    assert '. "$R2E_GUARD_ENV"' in script
    assert "--writable /workspace --fresh-copy CARGO_HOME" in script


def test_separate_verifier_launcher_argv_is_the_same_for_every_run():
    script = build_eval_script("a" * 40, "", ["pytest t.py"], fail_to_pass=["t"])
    # Fixed names in a root-only directory, renamed afterwards.
    assert "--log /logs/verifier/run/output.log --seconds-out /logs/verifier/run/seconds" in script
    assert "chmod 700 /logs/verifier" in script and "mkdir -m 700 /logs/verifier/run" in script
    assert "cleanup_failed) r2e_finish graded test_cleanup_failed" in script


def test_pr_split_uses_the_grading_rule():
    diff = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+b\n"
        for p in ("pkg/a.go", "pkg/testdata/golden.json", "Tests/x.py", "docs/tests/e.py")
    )
    source, tests = split_patch_and_test_patch(diff)
    assert "pkg/testdata/golden.json" in tests and "Tests/x.py" in tests
    assert "pkg/a.go" in source and "docs/tests/e.py" in source


_DIFF = """diff --git a/src/foo.py b/src/foo.py
--- a/src/foo.py
+++ b/src/foo.py
@@ -1 +1 @@
-x = 1
+x = 2
diff --git a/tests/test_foo.py b/tests/test_foo.py
--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -1 +1,3 @@
 import foo
+def test_x():
+    assert foo.x == 2
"""


def test_a_failing_candidate_is_counted_and_the_run_continues(monkeypatch, tmp_path):
    from repo2rlenv.bootstrap.docker import DockerError
    from repo2rlenv.pipelines import pr_runtime, pr_runtime_validate

    pipeline = _make_pipeline(require_linked_issue=False)
    prs = [_make_pr("Fix it.", number=n) for n in (1, 2, 3)]

    class Provider:
        def list_merged_prs(self, *args, **kwargs):
            return prs

        def fetch_pr_diff(self, *args, **kwargs):
            return _DIFF

    sandboxes = []

    class Sandbox:
        cleaned = False

        def cleanup(self):
            self.cleaned = True

    def start():
        sandboxes.append(Sandbox())
        return sandboxes[-1]

    errors = iter([DockerError("daemon went away"), ValueError("bad patch"), None])

    def validate(**kwargs):
        error = next(errors)
        if error is not None:
            raise error
        return pr_runtime_validate.ValidationOutcome(test_cmds=["pytest"], status="ok")

    monkeypatch.setattr(pr_runtime, "provider_for", lambda repo: Provider())
    monkeypatch.setattr(pr_runtime, "resolve_repo_token", lambda *a: None)
    monkeypatch.setattr(pipeline, "_start_validation_sandbox", start)
    monkeypatch.setattr(pr_runtime_validate, "validate_pr", validate)

    result = pipeline.run(tmp_path)

    assert result.candidates == 3
    assert result.skip_reasons == {
        "infra_error": 1,
        "candidate_error": 1,
        "no_fail_to_pass": 1,
    }
    # The infrastructure failure replaced the sandbox; the candidate failure didn't.
    assert len(sandboxes) == 2
    assert all(sandbox.cleaned for sandbox in sandboxes)


def test_a_described_interface_is_appended_to_the_instruction_and_recorded():
    from repo2rlenv.pipelines._go_interface import InterfaceReport

    pipeline = _make_pipeline(None)
    pr = _make_pr("Add rectangles.\n\nNo issue link here.")
    args = ("+fix\n", "+test\n")
    kwargs = {"fail_to_pass": ["t"], "pass_to_pass": [], "validation_status": "verified"}
    plain = pipeline._build_task(pr, *args, **kwargs)
    section = "## Interface the tests use\n\n```go\nfunc Area() int\n```"
    described = pipeline._build_task(
        pr, *args, **kwargs, interface=InterfaceReport("described", section=section)
    )
    assert described.instruction == f"{plain.instruction}\n\n{section}"
    assert described.repo2env["pr_runtime"]["test_interface"] == {
        "status": "described",
        "unresolved": [],
    }
    assert described.test_script == plain.test_script
    assert "test_interface" not in plain.repo2env["pr_runtime"]


def test_an_uncertain_interface_leaves_the_instruction_unchanged():
    from repo2rlenv.pipelines._go_interface import InterfaceReport

    pipeline = _make_pipeline(None)
    pr = _make_pr("Add rectangles.\n\nNo issue link here.")
    kwargs = {"fail_to_pass": ["t"], "pass_to_pass": [], "validation_status": "verified"}
    plain = pipeline._build_task(pr, "+fix\n", "+test\n", **kwargs)
    uncertain = pipeline._build_task(
        pr,
        "+fix\n",
        "+test\n",
        **kwargs,
        interface=InterfaceReport("uncertain", unresolved=("Perimeter",)),
    )
    assert uncertain.instruction == plain.instruction
    assert uncertain.repo2env["pr_runtime"]["test_interface"] == {
        "status": "uncertain",
        "unresolved": ["Perimeter"],
    }


def test_describe_is_unsupported_outside_go():
    report = _make_pipeline(None)._describe_interface(None, "a" * 40, "+fix\n", "+test\n", "")
    assert report.status == "unsupported"


def test_describe_is_uncertain_when_the_patches_do_not_apply(monkeypatch):
    from repo2rlenv.pipelines import pr_runtime_validate

    pipeline = _make_pipeline(None)
    monkeypatch.setattr(pipeline.bootstrap, "language", LanguageHint.GO)
    monkeypatch.setattr(pr_runtime_validate, "go_interface_sources", lambda *args: None)
    report = pipeline._describe_interface(None, "a" * 40, "+fix\n", "+test\n", "")
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("the patches don't apply to a scratch index",)


def test_configured_test_cmds_replace_the_bootstrap_ones(monkeypatch, tmp_path):
    from repo2rlenv.pipelines import pr_runtime, pr_runtime_validate

    pipeline = _make_pipeline(require_linked_issue=False)
    pipeline.options.test_cmds = ["pytest -m unit"]

    class Provider:
        def list_merged_prs(self, *args, **kwargs):
            return [_make_pr("Fix it.")]

        def fetch_pr_diff(self, *args, **kwargs):
            return _DIFF

    validated: list[list[str]] = []

    def validate(**kwargs):
        validated.append(kwargs["test_cmds"])
        return pr_runtime_validate.ValidationOutcome(test_cmds=kwargs["test_cmds"], status="ok")

    monkeypatch.setattr(pr_runtime, "provider_for", lambda repo: Provider())
    monkeypatch.setattr(pr_runtime, "resolve_repo_token", lambda *a: None)
    monkeypatch.setattr(pipeline, "_start_validation_sandbox", lambda: None)
    monkeypatch.setattr(pr_runtime_validate, "validate_pr", validate)

    pipeline.run(tmp_path)

    assert validated == [["pytest -m unit -v -rfEp tests/test_foo.py"]]


# Git writes no `---`/`+++` lines for a deleted empty file.
_DELETED_TESTS_DIFF = """diff --git a/tests/__init__.py b/tests/__init__.py
deleted file mode 100644
index e69de29..0000000
diff --git a/tests/test_old.py b/tests/test_old.py
deleted file mode 100644
index 3333333..0000000
--- a/tests/test_old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def test_old():
-    assert True
diff --git a/pkg/old_test.go b/pkg/old_test.go
deleted file mode 100644
index 4444444..0000000
--- a/pkg/old_test.go
+++ /dev/null
@@ -1 +0,0 @@
-package pkg
"""


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # pytest runs nothing if one of its path arguments is missing
        ("pytest", f"{normalize_test_cmds_for_runtime(['pytest'])[0]} tests/test_foo.py"),
        # the package of a deleted Go test can still hold other tests
        ("go test ./...", "go test -json -count=1 ./pkg"),
    ],
)
def test_deleted_test_files_are_not_passed_to_the_test_command(
    monkeypatch, tmp_path, command, expected
):
    from repo2rlenv.pipelines import pr_runtime, pr_runtime_validate

    pipeline = _make_pipeline(require_linked_issue=False)
    pipeline.options.test_cmds = [command]

    class Provider:
        def list_merged_prs(self, *args, **kwargs):
            return [_make_pr("Fix it.")]

        def fetch_pr_diff(self, *args, **kwargs):
            return _DIFF + _DELETED_TESTS_DIFF

    validated: list[list[str]] = []

    def validate(**kwargs):
        validated.append(kwargs["test_cmds"])
        return pr_runtime_validate.ValidationOutcome(test_cmds=kwargs["test_cmds"], status="ok")

    monkeypatch.setattr(pr_runtime, "provider_for", lambda repo: Provider())
    monkeypatch.setattr(pr_runtime, "resolve_repo_token", lambda *a: None)
    monkeypatch.setattr(pipeline, "_start_validation_sandbox", lambda: None)
    monkeypatch.setattr(pr_runtime_validate, "validate_pr", validate)

    pipeline.run(tmp_path)

    assert validated == [[expected]]


def test_an_interrupted_run_resumes_without_revalidating_settled_prs(monkeypatch, tmp_path):
    from repo2rlenv.bootstrap.docker import DockerError
    from repo2rlenv.pipelines import pr_runtime, pr_runtime_validate

    prs = [_make_pr("Fix it.", number=n) for n in (1, 2, 3, 4)]
    for pr in prs:  # each PR gets its own base, so validations can be told apart
        pr.base_sha = str(pr.number) * 40

    class Provider:
        def list_merged_prs(self, *args, **kwargs):
            return prs

        def fetch_pr_diff(self, *args, **kwargs):
            return _DIFF

    class Sandbox:
        def cleanup(self):
            pass

    ok = pr_runtime_validate.ValidationOutcome(
        fail_to_pass=["tests/test_foo.py::test_x"], test_cmds=["pytest"], status="ok"
    )
    empty = pr_runtime_validate.ValidationOutcome(test_cmds=["pytest"], status="ok")
    validated = []
    sandboxes = []

    def run(results, **options):
        pipeline = _make_pipeline(require_linked_issue=False)
        pipeline.options = pipeline.options.model_copy(update=options)

        def validate(**kwargs):
            validated.append(kwargs["base_commit"])
            result = results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr(
            pipeline, "_start_validation_sandbox", lambda: sandboxes.append(1) or Sandbox()
        )
        monkeypatch.setattr(pr_runtime_validate, "validate_pr", validate)
        validated.clear()
        sandboxes.clear()
        return pipeline.run(tmp_path / "out")

    monkeypatch.setattr(pr_runtime, "provider_for", lambda repo: Provider())
    monkeypatch.setattr(pr_runtime, "resolve_repo_token", lambda *a: None)

    # PR 1 emits, 2 has no F2P, 3 hits Docker, and the run is killed during 4.
    with pytest.raises(KeyboardInterrupt):
        run([ok, empty, DockerError("daemon went away"), KeyboardInterrupt()])
    assert (tmp_path / "out.journal.json").is_file()

    # Only the infrastructure failure and the interrupted PR are validated again.
    result = run([ok, ok], resume=True)
    assert validated == ["3" * 40, "4" * 40]
    assert (result.candidates, result.emitted) == (4, 3)
    assert result.skip_reasons == {"no_fail_to_pass": 1}

    # Nothing left to do: no sandbox, no validation, the same totals.
    result = run([], resume=True)
    assert (validated, sandboxes) == ([], [])
    assert (result.emitted, result.skip_reasons) == (3, {"no_fail_to_pass": 1})

    # An emitted task edited after emission no longer matches its recorded bundle hash.
    instruction = next((tmp_path / "out").glob("*-1/instruction.md"))
    instruction.write_text(instruction.read_text() + "\nedited\n")
    run([ok], resume=True)
    assert validated == ["1" * 40]

    # A flaky repository can retry its skips explicitly.
    run([empty], resume=True, retry_skipped=True)
    assert validated == ["2" * 40]


def test_resume_is_refused_for_a_pr_chain(tmp_path):
    from repo2rlenv.spec.options import PRChainOptions

    pipeline = _make_pipeline(require_linked_issue=False)
    chain = PRChainOptions(checkout=tmp_path, numbers=[1, 2])
    pipeline.options = pipeline.options.model_copy(update={"chain": chain, "resume": True})

    with pytest.raises(ValueError, match="does not apply to PR chains"):
        pipeline.run(tmp_path / "out")
