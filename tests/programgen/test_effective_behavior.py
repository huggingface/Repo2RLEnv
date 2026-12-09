# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
"""Optional semantic audit screens padding without changing legacy pruning."""

from __future__ import annotations

import json
import tarfile

from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
    _weak_assertion_tests,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.tests import (
    _agent_attempt_feedback,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import suite_inventory


def check(tmp_path, source, names):
    tests = tmp_path / "eval/tests"
    tests.mkdir(parents=True)
    (tests / "test_tool.py").write_text(source)
    archive = tmp_path / "branch.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.add(tmp_path / "eval", arcname="eval")
    ids = ["eval.tests.test_tool." + name for name in names]
    # The default construction gate follows dev exactly. These stricter tests
    # describe the optional semantic audit, which never changes the catalog.
    assert _weak_assertion_tests(archive, ids) == set()
    catalog = tmp_path / "tests.json"
    catalog.write_text(json.dumps({"branches": {"branch": {"tests": ids}}}))
    inventory = suite_inventory(catalog, tmp_path)
    excluded = {row["id"] for row in inventory["records"].values() if row["static_exclusions"]}
    for group in inventory["static_duplicate_groups"]:
        excluded.update(inventory["records"][key]["id"] for key in sorted(group)[1:])
    return excluded


def test_class_weak_assertions_do_not_hide_behind_qualified_ids(tmp_path):
    found = check(
        tmp_path,
        """class TestTool:
    def test_1(self):
        result = run()
        assert result.returncode == 0
        assert output.exists()
    def test_10(self):
        assert run().stdout == "specific generated function"
""",
        ["TestTool.test_1", "TestTool.test_10"],
    )
    assert found == {"eval.tests.test_tool.TestTool.test_1"}


def test_repeated_body_in_same_scope_is_not_additional_coverage(tmp_path):
    found = check(
        tmp_path,
        '''class TestTool:
    def test_first(self):
        assert run("int").stdout == "func equal(int) bool"
    def test_renamed(self):
        """An alternate test name is not a different behavior."""
        assert run("int").stdout == "func equal(int) bool"
    def test_string(self):
        assert run("string").stdout == "func equal(string) bool"
class TestOtherContext:
    def test_first(self):
        assert run("int").stdout == "func equal(int) bool"
''',
        [
            "TestTool.test_first",
            "TestTool.test_renamed",
            "TestTool.test_string",
            "TestOtherContext.test_first",
        ],
    )
    assert found == {"eval.tests.test_tool.TestTool.test_renamed"}


def test_fixture_parameters_remain_distinct_effective_cases(tmp_path):
    found = check(
        tmp_path,
        """import pytest
@pytest.mark.parametrize("kind", ["int", "string"])
def test_generation(kind):
    assert run(kind).stdout == expected(kind)
""",
        ["test_generation[int]", "test_generation[string]"],
    )
    assert found == set()


def test_repair_feedback_includes_actual_ids_and_gold_failure_output(tmp_path):
    feedback = _agent_attempt_feedback(
        attempt=1,
        required_tests=200,
        pre_validation_count=220,
        active_count=3,
        lint_report={"pass_rate": 1},
        rejection_reason="test-catalog-id-mismatch",
        attempt_dir=tmp_path,
        validation={
            "branches": {
                "generation": {
                    "rejection_reason": "missing-tests",
                    "missing_tests": ["test_wrong"],
                    "unexpected_tests": ["TestGenerator.test_real[int]"],
                    "gold": {"output": "FileNotFoundError: fixtures/valid_input.rs"},
                }
            }
        },
    )
    assert "TestGenerator.test_real[int]" in feedback
    assert "FileNotFoundError: fixtures/valid_input.rs" in feedback
    assert "adopted_tests.validation.json" in feedback


def test_repair_feedback_prioritizes_collection_and_catalog_over_pruned_padding(tmp_path):
    # Real mixed-v11 feedback exhausted all four examples on alphabetically
    # earlier dummy-pass branches, hiding a syntax error in output_validation.
    branches = {
        f"early_{index}": {
            "branch_publishable": True,
            "rejection_reason": None,
            "ignored_tests": [{"name": "test_weak", "reasons": [{"id": "dummy_pass"}]}],
            "gold": {"returncode": 0, "output": "all passed"},
        }
        for index in range(8)
    }
    branches.update(
        {
            "syntax": {
                "branch_publishable": False,
                "rejection_reason": "test-catalog-id-mismatch",
                "missing_tests": ["eval.tests.test_output.test_real"],
                "gold": {
                    "returncode": 2,
                    "output": "eval/tests/test_output.py:22\n"
                    "E   SyntaxError: unterminated f-string literal\n"
                    + "unrelated summary\n"
                    * 200,
                },
            },
            "dependency": {
                "branch_publishable": False,
                "rejection_reason": "gold-fail",
                "gold": {
                    "returncode": 1,
                    "output": "FileNotFoundError: [Errno 2] No such file or directory: 'go'",
                },
            },
            "catalog": {
                "branch_publishable": False,
                "rejection_reason": "test-catalog-id-mismatch",
                "missing_tests": ["eval.tests.test_flags.Test.test_flags[flag0]"],
                "unexpected_tests": ["eval.tests.test_flags.TestFlags.test_flags[-autoname-None]"],
                "gold": {"returncode": 0, "output": "all passed"},
            },
            "rerun": {
                "branch_publishable": False,
                "rejection_reason": "rerun-incomplete",
                "gold": {"returncode": 0, "output": "all passed"},
                "gold_rerun": {
                    "returncode": 1,
                    "output": "AssertionError: fresh workspace missing fixture",
                },
            },
        }
    )
    feedback = _agent_attempt_feedback(
        attempt=1,
        required_tests=200,
        pre_validation_count=283,
        active_count=49,
        lint_report={"pass_rate": 1},
        rejection_reason="test-catalog-id-mismatch",
        attempt_dir=tmp_path,
        validation={"branches": branches},
    )
    for text in [
        "SyntaxError: unterminated f-string literal",
        "directory: 'go'",
        "TestFlags.test_flags[-autoname-None]",
        "fresh workspace missing fixture",
    ]:
        assert text in feedback
    assert len(feedback) < 16000


def test_numbered_inline_declarations_are_not_new_behavior_but_types_are(tmp_path):
    found = check(
        tmp_path,
        """def test_first():
    source.write_text("pub struct Data0 { pub value: i32 }")
    content = generate(source)
    assert "Data0" in content
def test_numbered_clone():
    source.write_text("pub struct Data1 { pub value: i32 }")
    content = generate(source)
    assert "Data1" in content
def test_different_type():
    source.write_text("pub struct Data2 { pub value: i64 }")
    content = generate(source)
    assert "Data2" in content
def test_numeric_boundary():
    source.write_text("pub struct Data3 { pub value: i32 }")
    content = generate(source, limit=32)
    assert "Data3" in content
def test_other_numeric_boundary():
    source.write_text("pub struct Data4 { pub value: i32 }")
    content = generate(source, limit=64)
    assert "Data4" in content
""",
        [
            "test_first",
            "test_numbered_clone",
            "test_different_type",
            "test_numeric_boundary",
            "test_other_numeric_boundary",
        ],
    )
    assert found == {"eval.tests.test_tool.test_numbered_clone"}


def test_tuple_returncode_and_nonempty_file_are_not_content_assertions(tmp_path):
    found = check(
        tmp_path,
        """def run_cmd(args):
    result = subprocess.run(args)
    return result.returncode, result.stdout, result.stderr
def test_only_length():
    rc, out, err = run_cmd(["generate"])
    assert rc == 0
    assert len(out) > 10
def test_only_size():
    rc, out, err = run_cmd(["generate"])
    assert rc == 0
    assert file.exists()
    assert file.stat().st_size > 0
def test_content():
    rc, out, err = run_cmd(["generate"])
    assert rc == 0
    assert out == "data class Record(val id: Int)"
def test_exact_length_contract():
    rc, out, err = run_cmd(["generate", "--size", "32"])
    assert rc == 0
    assert len(out) == 32
""",
        ["test_only_length", "test_only_size", "test_content", "test_exact_length_contract"],
    )
    assert found == {"eval.tests.test_tool.test_only_length", "eval.tests.test_tool.test_only_size"}
