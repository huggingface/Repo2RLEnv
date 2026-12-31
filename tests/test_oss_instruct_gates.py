"""Quality gates on code_instruct and equivalence_tests candidates."""

from __future__ import annotations

from pathlib import Path

from repo2rlenv.pipelines._oss_instruct import (
    check_equivalence_test_strength,
    check_repo_anchoring,
    check_symbol_collision,
    check_test_strength,
    detect_repo_package,
    list_repo_top_level_symbols,
    task_fingerprint,
    task_fingerprints,
)

# ---------------------------------------------------------------------------
# detect_repo_package
# ---------------------------------------------------------------------------


def test_detect_repo_package_from_src_layout(tmp_path: Path):
    (tmp_path / "src" / "foo").mkdir(parents=True)
    (tmp_path / "src" / "foo" / "__init__.py").write_text("")
    assert detect_repo_package(tmp_path, "foo") == "foo"


def test_detect_repo_package_from_flat_layout(tmp_path: Path):
    (tmp_path / "bar").mkdir()
    (tmp_path / "bar" / "__init__.py").write_text("")
    assert detect_repo_package(tmp_path, "bar") == "bar"


def test_detect_repo_package_dash_to_underscore(tmp_path: Path):
    (tmp_path / "flask_restful").mkdir()
    (tmp_path / "flask_restful" / "__init__.py").write_text("")
    assert detect_repo_package(tmp_path, "flask-restful") == "flask_restful"


def test_detect_repo_package_pyproject(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "coolpkg"\n')
    (tmp_path / "src" / "coolpkg").mkdir(parents=True)
    (tmp_path / "src" / "coolpkg" / "__init__.py").write_text("")
    assert detect_repo_package(tmp_path, "some-other-name") == "coolpkg"


def test_detect_repo_package_attrs_special_case(tmp_path: Path):
    (tmp_path / "src" / "attr").mkdir(parents=True)
    (tmp_path / "src" / "attr" / "__init__.py").write_text("")
    assert detect_repo_package(tmp_path, "attrs") == "attr"


def test_detect_repo_package_missing_returns_none(tmp_path: Path):
    assert detect_repo_package(tmp_path, "nonexistent") is None


# ---------------------------------------------------------------------------
# list_repo_top_level_symbols
# ---------------------------------------------------------------------------


def test_list_repo_top_level_symbols_collects(tmp_path: Path):
    pkg = tmp_path / "foo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("class Public: ...\ndef helper(): ...\n")
    (pkg / "sub.py").write_text("class Nested: ...\n_priv = 1\n")
    names = list_repo_top_level_symbols(tmp_path, "foo")
    assert "Public" in names
    assert "helper" in names
    assert "Nested" in names
    assert "_priv" not in names


def test_list_repo_top_level_symbols_missing_pkg(tmp_path: Path):
    assert list_repo_top_level_symbols(tmp_path, "nope") == set()


def test_list_repo_top_level_symbols_swallows_corrupt(tmp_path: Path):
    pkg = tmp_path / "foo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("class OK: ...\n")
    (pkg / "broken.py").write_text("def x( ; syntax error\n")
    names = list_repo_top_level_symbols(tmp_path, "foo")
    assert "OK" in names  # corrupt file is skipped, not fatal


# ---------------------------------------------------------------------------
# check_repo_anchoring
# ---------------------------------------------------------------------------


def test_check_repo_anchoring_accepts_used_import():
    code = "from click import ParamType\n\nclass MyParam(ParamType):\n    pass\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert ok, reason


def test_check_repo_anchoring_accepts_submodule_import():
    code = "from click.core import Context\n\ndef helper(ctx: Context) -> None:\n    pass\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert ok, reason


def test_check_repo_anchoring_accepts_bare_import():
    code = "import click\n\nclass X:\n    ctx = click.get_current_context\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert ok, reason


def test_check_repo_anchoring_rejects_missing_import():
    code = "class MyClass:\n    def foo(self):\n        return 42\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert not ok
    assert reason == "no_repo_import"


def test_check_repo_anchoring_rejects_unused_import():
    code = "from click import ParamType\n\nclass MyClass:\n    def foo(self):\n        return 42\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert not ok
    assert reason == "repo_import_unused"


def test_check_repo_anchoring_rejects_wrong_package():
    code = "from flask import Flask\n\nclass MyClass:\n    app = Flask\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert not ok
    assert reason == "no_repo_import"


def test_check_repo_anchoring_reports_syntax_error():
    code = "def broken( :\n"
    ok, reason = check_repo_anchoring(code, "click")
    assert not ok
    assert reason.startswith("solution_syntax_error:")


def test_check_repo_anchoring_accepts_single_line_import_and_use():
    code = "from click import ParamType; result = ParamType()\n"
    assert check_repo_anchoring(code, "click") == (True, "")
    bare = "import click; result = click.Command('x')\n"
    assert check_repo_anchoring(bare, "click") == (True, "")


def test_check_repo_anchoring_rejects_comment_docstring_and_string_mentions():
    code = '''\
from click import ParamType

def solve(x):
    """Mention ParamType in docstring only."""
    # TODO: use ParamType later
    note = "ParamType"
    return x + len(note)
'''
    assert check_repo_anchoring(code, "click") == (False, "repo_import_unused")


def test_check_repo_anchoring_rejects_rebound_without_loading():
    code = """\
from click import ParamType

ParamType = object

def solve():
    return 42
"""
    assert check_repo_anchoring(code, "click") == (False, "repo_import_unused")


def test_check_repo_anchoring_rejects_relative_import():
    code = "from .click import ParamType\n\nclass MyParam(ParamType):\n    pass\n"
    assert check_repo_anchoring(code, "click") == (False, "no_repo_import")


# ---------------------------------------------------------------------------
# check_symbol_collision
# ---------------------------------------------------------------------------


def test_check_symbol_collision_accepts_novel():
    code = "class TaskThing:\n    pass\n\ndef helper_fn():\n    pass\n"
    ok, _ = check_symbol_collision(code, {"ParamType", "get_app_dir"})
    assert ok


def test_check_symbol_collision_rejects_class():
    code = "class ParamType:\n    pass\n"
    ok, reason = check_symbol_collision(code, {"ParamType"})
    assert not ok
    assert reason == "symbol_collides_with_repo:ParamType"


def test_check_symbol_collision_rejects_function():
    code = "def get_app_dir(name):\n    return name\n"
    ok, reason = check_symbol_collision(code, {"get_app_dir"})
    assert not ok
    assert "get_app_dir" in reason


def test_check_symbol_collision_ignores_nested():
    code = "class Outer:\n    class ParamType:\n        pass\n"
    ok, _ = check_symbol_collision(code, {"ParamType"})
    assert ok  # only top-level definitions collide


# ---------------------------------------------------------------------------
# check_test_strength
# ---------------------------------------------------------------------------


def test_check_test_strength_accepts_rigorous():
    code = """\
from task_module import compute
import pytest

def test_positive():
    assert compute(2, 3) == 5
    assert compute(0, 0) == 0

def test_negative():
    assert compute(-1, 1) == 0

def test_raises():
    with pytest.raises(ValueError):
        compute(None, 1)
"""
    ok, reason = check_test_strength(code, "Function must raise ValueError on None input.")
    assert ok, reason


def test_check_test_strength_rejects_trivial_assert():
    code = """\
from task_module import compute

def test_a():
    assert True
    assert compute(1) == 1

def test_b():
    assert compute(2) == 2
    assert compute(3) == 3
"""
    ok, reason = check_test_strength(code, "Compute stuff.")
    assert not ok
    assert reason == "trivial_assert_present"


def test_check_test_strength_rejects_too_few_asserts():
    code = "from task_module import x\n\ndef test_a():\n    assert x() == 1\n"
    ok, reason = check_test_strength(code, "Return 1.")
    assert not ok
    assert reason == "too_few_asserts"


def test_overwritten_tests_do_not_contribute_assertions():
    code = "".join(f"def test_double():\n    assert double({i}) == {2 * i}\n" for i in range(3))
    assert check_test_strength(code, "Double a number.") == (False, "too_few_asserts")


def test_async_redefinition_hides_a_synchronous_test():
    code = "def test_double():\n    assert double(1) == 2\nasync def test_double(): pass\n"
    assert check_test_strength(code, "Double a number.") == (False, "no_test_functions")


def test_overwritten_test_does_not_cover_the_error_case():
    code = """\
def test_double():
    with pytest.raises(ValueError):
        double(None)

def test_double():
    assert double(0) == 0
    assert double(1) == 2
    assert double(2) == 4
"""
    assert check_test_strength(code, "Reject invalid input.") == (False, "missing_pytest_raises")


def test_check_test_strength_accepts_raises_in_helper():
    code = """\
from pytest import raises

def check_invalid():
    with raises(ValueError):
        double(None)

def test_double():
    check_invalid()
    assert double(0) == 0
    assert double(1) == 2
    assert double(2) == 4
"""
    assert check_test_strength(code, "Reject invalid input.") == (True, "")


def test_check_test_strength_rejects_missing_raises_for_error_instruction():
    code = """\
from task_module import compute

def test_a():
    assert compute(1) == 1
    assert compute(2) == 2
    assert compute(3) == 3
"""
    ok, reason = check_test_strength(code, "Function must raise ValueError on invalid input.")
    assert not ok
    assert reason == "missing_pytest_raises"


def test_check_test_strength_syntax_error():
    ok, reason = check_test_strength("def test_x( ; broken\n", "hi")
    assert not ok
    assert reason.startswith("test_syntax_error:")


def test_check_test_strength_no_test_functions():
    ok, reason = check_test_strength(
        "from task_module import x\n\nresult = x()\nassert result == 1\n", "hi"
    )
    assert not ok
    assert reason == "no_test_functions"


# ---------------------------------------------------------------------------
# check_equivalence_test_strength
# ---------------------------------------------------------------------------


def test_equivalence_counts_distinct_test_names():
    code = "".join(
        f"def test_double():\n    assert double({i}) == reference_double({i})\n" for i in range(5)
    )
    assert check_equivalence_test_strength(code, "double") == (False, "too_few_test_functions:1<5")


def test_equivalence_checks_only_the_last_definition_of_each_test():
    valid = "".join(
        f"def test_{i}():\n    assert double({i}) == reference_double({i})\n" for i in range(5)
    )
    weak = "def test_0():\n    assert reference_double(0) == 0\n"
    assert check_equivalence_test_strength(weak + valid, "double") == (True, "")
    assert check_equivalence_test_strength(valid + weak, "double") == (
        False,
        "test_fn_missing_both_names:test_0",
    )


# ---------------------------------------------------------------------------
# task_fingerprint
# ---------------------------------------------------------------------------


def test_task_fingerprint_stable_across_whitespace():
    a = "Implement a function `frobnicate` that returns 42."
    b = "  Implement    a   function `frobnicate` that returns 42.   "
    assert task_fingerprint(a) == task_fingerprint(b)


def test_task_fingerprint_case_insensitive():
    a = "IMPLEMENT A FUNCTION"
    b = "implement a function"
    assert task_fingerprint(a) == task_fingerprint(b)


def test_task_fingerprint_differs_on_content():
    a = "Implement a function called frobnicate."
    b = "Implement a class called Widget."
    assert task_fingerprint(a) != task_fingerprint(b)


def test_task_fingerprints_catches_reworded_but_same_class():
    # Two reworded problem statements that both produce the SAME class.
    # Iter1 audit surfaced this exact failure mode (RangedFloatType ×2).
    p1 = "Implement a click ParamType `RangedFloatType` accepting a float in [min, max]. Wire it into a click.Command with --value."
    p2 = "Design a click.Option accepting a float in [lo, hi] using a custom `RangedFloatType`."
    sol = "from click import ParamType\n\nclass RangedFloatType(ParamType):\n    def convert(self, value, param, ctx):\n        return float(value)\n"
    fps1 = task_fingerprints(p1, sol)
    fps2 = task_fingerprints(p2, sol)
    assert fps1 & fps2  # overlap on the symbol-set signal


def test_task_fingerprints_ignores_private_helpers():
    p = "Same problem statement here."
    sol_a = "class X:\n    pass\n\ndef _helper_a():\n    pass\n"
    sol_b = "class X:\n    pass\n\ndef _helper_b():\n    pass\n"
    # Private helpers ignored → symbol signals match; problem signals also match
    assert task_fingerprints(p, sol_a) == task_fingerprints(p, sol_b)


def test_task_fingerprints_distinct_when_all_signals_differ():
    fps1 = task_fingerprints("Do foo.", "class Foo:\n    pass\n")
    fps2 = task_fingerprints("Do bar.", "class Bar:\n    pass\n")
    assert not (fps1 & fps2)
