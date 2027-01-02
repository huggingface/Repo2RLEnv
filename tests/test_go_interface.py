"""`test_interface="describe"`: the minimum Go declarations the hidden tests need."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from repo2rlenv.pipelines._go_interface import (
    INTERFACE_HEADING,
    base_compile_errors,
    describe_interface,
)

BASE = "package shapes\n\nfunc Square(side int) int { return side * side }\n"
GOLD = (
    BASE + "\n// Rect is a rectangle.\ntype Rect struct {\n\tWidth, Height int\n}\n\n"
    "func (r Rect) Area() int { return multiply(r.Width, r.Height) }\n\n"
    "func multiply(a, b int) int { return a * b }\n"
)
# A correct fix written only from the described interface, with other internals.
ALTERNATIVE = (
    BASE + "\ntype Rect struct{ Width, Height int }\n\n"
    "func (r Rect) Area() (area int) {\n\tfor i := 0; i < r.Height; i++ {\n"
    "\t\tarea += r.Width\n\t}\n\treturn area\n}\n"
)
TEST = (
    'package shapes\n\nimport "testing"\n\nfunc TestRectArea(t *testing.T) {\n'
    "\tif got := (Rect{Width: 2, Height: 3}).Area(); got != 6 {\n"
    '\t\tt.Fatalf("Area() = %d, want 6", got)\n\t}\n}\n'
)
TEST_PATCH = "".join(f"+{line}\n" for line in TEST.splitlines())
SOURCE, TEST_FILE = "shapes/area.go", "shapes/area_test.go"
UNDEFINED_RECT = f"{TEST_FILE}:6:13: undefined: Rect\n"


def _describe(
    base_log: str,
    *,
    after: str = GOLD,
    tests: dict[str, str] | None = None,
    test_patch: str = TEST_PATCH,
):
    return describe_interface(
        before={SOURCE: BASE},
        after={SOURCE: after},
        tests=tests or {TEST_FILE: TEST},
        modules={".": "example.org"},
        base_log=base_log,
        test_patch=test_patch,
    )


def test_an_undefined_type_is_described_by_its_declarations_without_bodies():
    report = _describe(f"# example.org/shapes [example.org/shapes.test]\n{UNDEFINED_RECT}")
    assert report.status == "described"
    assert report.section.startswith(INTERFACE_HEADING)
    assert "type Rect struct {\n\tWidth, Height int\n}" in report.section
    assert "func (r Rect) Area() int\n" in report.section
    assert "multiply" not in report.section  # unexported and not named by the tests
    assert "return" not in report.section


def test_a_base_run_that_compiles_needs_no_interface():
    report = _describe('{"Action":"fail","Package":"example.org/shapes","Test":"TestRectArea"}\n')
    assert report.status == "not_needed"
    assert report.section == ""


def test_a_compile_error_it_cannot_read_is_uncertain():
    report = _describe(
        f"{TEST_FILE}:7:5: cannot use x (variable of type int) as string value in argument\n"
    )
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("cannot use x (variable of type int) as string value in argument",)


def test_a_missing_name_the_gold_patch_does_not_declare_is_uncertain():
    report = _describe(UNDEFINED_RECT + f"{TEST_FILE}:8:3: undefined: Perimeter\n")
    assert report.status == "uncertain"
    assert report.unresolved == ("Perimeter",)


def test_a_section_that_repeats_a_hidden_test_line_is_uncertain():
    line = "ExpectedAnswerForTheHiddenCase string"
    after = GOLD + f"\ntype Fixture struct {{\n\t{line}\n}}\n"
    report = _describe(
        UNDEFINED_RECT + f"{TEST_FILE}:3:7: undefined: Fixture\n",
        after=after,
        tests={TEST_FILE: TEST + "\nvar _ = Fixture{}\n"},
        test_patch=TEST_PATCH + f"+\t{line}\n",
    )
    assert report.status == "uncertain"
    assert report.unresolved == (f"copies a hidden test line: {line}",)


def _with_test_use(name: str) -> dict[str, str]:
    return {TEST_FILE: TEST + f"\nvar _ = {name}\n"}


def _undefined(name: str) -> str:
    return f"{TEST_FILE}:11:9: undefined: {name}\n"


@pytest.mark.parametrize(
    ("declaration", "shown"),
    [
        ('var Expected = "the-reference-answer"', "var Expected string"),
        ('const Expected = "the-reference-answer"', "const Expected string"),
        ("var Expected = 42", "var Expected int"),
        ('var Expected string = "the-reference-answer"', "var Expected string"),
    ],
)
def test_a_value_is_described_by_its_type_never_its_initializer(declaration, shown):
    report = _describe(
        UNDEFINED_RECT + _undefined("Expected"),
        after=GOLD + f"\n{declaration}\n",
        tests=_with_test_use("Expected"),
    )
    assert report.status == "described"
    assert f"{shown}\n" in report.section
    assert "the-reference-answer" not in report.section
    assert "42" not in report.section


def test_a_value_whose_type_only_its_initializer_gives_is_uncertain():
    report = _describe(
        UNDEFINED_RECT + _undefined("Limit"),
        after=GOLD + "\nconst Limit = 2 * maxSide\n\nconst maxSide = 21\n",
        tests=_with_test_use("Limit"),
    )
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("Limit: only its value gives its type",)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("Client", "type Client struct { Public struct { secretAlgorithm string } }"),
        ("Client", "type Client = struct { secretAlgorithm string }"),
        ("Green", "type Color int\nconst (\nRed Color = 1337 + iota\nGreen\n)"),
    ],
)
def test_unsafe_declaration_suppresses_the_whole_description(name, source):
    report = _describe(
        UNDEFINED_RECT + _undefined(name),
        after=GOLD + source + "\n",
        tests=_with_test_use(name),
    )
    assert report.status == "uncertain"
    assert report.section == ""
    assert "secretAlgorithm" not in str(report.metadata())
    assert "1337" not in str(report.metadata())


def test_an_iota_block_is_described_but_a_block_of_spelled_values_is_not():
    iota = "type Color int\n\nconst (\n\tRed Color = iota\n\tGreen\n)\n"
    described = _describe(
        UNDEFINED_RECT + _undefined("Green"), after=GOLD + iota, tests=_with_test_use("Green")
    )
    assert described.status == "described"
    assert "const (\n\tRed Color = iota\n\tGreen\n)" in described.section

    spelled = 'const (\n\tAnswer = "the-reference-answer"\n\tAlias\n)\n'
    uncertain = _describe(
        UNDEFINED_RECT + _undefined("Alias"), after=GOLD + spelled, tests=_with_test_use("Alias")
    )
    assert uncertain.status == "uncertain"
    assert uncertain.unresolved == ("Alias: only its value gives its type",)


def test_a_new_struct_is_described_by_its_exported_fields_only():
    client = "type Client struct {\n\tPublic int\n\tsecretAlgorithm int\n}\n"
    report = _describe(
        UNDEFINED_RECT + _undefined("Client"),
        after=GOLD + client,
        tests=_with_test_use("Client{}"),
    )
    assert report.status == "described"
    assert "type Client struct {\n\tPublic int\n\t// unexported fields omitted\n}" in report.section
    assert "secretAlgorithm" not in report.section


def test_an_unexported_helper_the_tests_call_is_uncertain():
    report = _describe(
        UNDEFINED_RECT + _undefined("multiply"), tests=_with_test_use("multiply(2, 3)")
    )
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("multiply",)


def test_an_unexported_type_a_listed_declaration_needs_is_uncertain():
    after = BASE + "\ntype rect struct{ w, h int }\n\nfunc Area(r rect) int { return r.w * r.h }\n"
    report = _describe(_undefined("Area"), after=after, tests=_with_test_use("Area"))
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("rect: unexported, so not described",)


def test_an_interface_over_the_line_limit_is_uncertain_not_truncated():
    functions = "".join(f"\nfunc Api{i:03}() int {{ return {i} }}\n" for i in range(305))
    uses = "".join(f"\nvar _ = Api{i:03}()" for i in range(305))
    report = _describe(
        _undefined("Api304"), after=BASE + functions, tests={TEST_FILE: TEST + uses + "\n"}
    )
    assert report.status == "uncertain"
    assert report.section == ""
    assert report.unresolved == ("the interface is 306 lines, over the 300-line limit",)


@pytest.mark.parametrize(
    ("message", "missing"),
    [
        ("undefined: shapes.Rect", "Rect"),
        ("r.Area undefined (type Rect has no field or method Area)", "Area"),
        ("too many arguments in call to shapes.Square", "Square"),
        ("unknown field Depth in struct literal of type Rect", "Depth"),
    ],
)
def test_compile_errors_name_what_the_tests_miss(message, missing):
    errors = base_compile_errors(f"{TEST_FILE}:6:13: {message}\n", [TEST_FILE])
    assert errors.missing == {missing}
    assert errors.unreadable == ()


def test_compile_errors_outside_the_hidden_tests_are_not_evidence():
    errors = base_compile_errors("shapes/area.go:3:1: undefined: Rect\n", [TEST_FILE])
    assert not errors


def test_compile_errors_are_read_from_go_test_json_build_output():
    event = {"ImportPath": "example.org/shapes [example.org/shapes.test]", "Action": "build-output"}
    log = json.dumps({**event, "Output": UNDEFINED_RECT}) + "\n"
    assert base_compile_errors(log, [TEST_FILE]).missing == {"Rect"}


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain not installed")
def test_with_go_the_base_fails_the_gold_and_an_alternative_fix_pass(tmp_path: Path):
    (tmp_path / "go.mod").write_text("module example.org\n\ngo 1.20\n", encoding="utf-8")
    (tmp_path / "shapes").mkdir()
    (tmp_path / TEST_FILE).write_text(TEST, encoding="utf-8")
    env = {**os.environ, "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOFLAGS": "", "GOWORK": "off"}

    def go_test(source: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / SOURCE).write_text(source, encoding="utf-8")
        return subprocess.run(
            ["go", "test", "-json", "./..."],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    base = go_test(BASE)
    assert base.returncode != 0
    report = _describe(base.stdout + base.stderr)
    assert report.status == "described"
    assert go_test(GOLD).returncode == 0
    assert go_test(ALTERNATIVE).returncode == 0


class _LocalSandbox:
    """Runs a sandbox command against a local checkout standing in for /workspace."""

    def __init__(self, workspace: Path):
        self.workspace = workspace

    def exec(self, command: str, timeout: int = 60):
        from repo2rlenv.bootstrap.docker import ExecResult

        done = subprocess.run(
            ["bash", "-c", command.replace("/workspace", str(self.workspace))],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return ExecResult(done.returncode, done.stdout, done.stderr, 0.0)


def _checkout(tmp_path: Path):
    """A Git checkout at the base commit, with the gold patch and test patch as diffs."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout

    git("init", "-q")
    (tmp_path / "shapes").mkdir()
    (tmp_path / "go.mod").write_text("module example.org\n\ngo 1.20\n", encoding="utf-8")
    (tmp_path / SOURCE).write_text(BASE, encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (tmp_path / SOURCE).write_text(GOLD, encoding="utf-8")
    patch = git("diff")
    git("checkout", "-q", "--", ".")
    (tmp_path / TEST_FILE).write_text(TEST, encoding="utf-8")
    git("add", "-N", TEST_FILE)
    test_patch = git("diff")
    (tmp_path / TEST_FILE).unlink()
    git("reset", "-q")
    return base, patch, test_patch, git


def test_sources_are_read_from_a_scratch_index_without_touching_the_checkout(tmp_path: Path):
    from repo2rlenv.pipelines.pr_runtime_validate import go_interface_sources

    base, patch, test_patch, git = _checkout(tmp_path)
    sources = go_interface_sources(
        _LocalSandbox(tmp_path), base, patch, test_patch, [SOURCE, TEST_FILE]
    )
    assert sources is not None
    assert sources.before == {SOURCE: BASE}
    assert sources.after == {SOURCE: GOLD}
    assert sources.tests == {TEST_FILE: TEST}
    assert sources.modules == {".": "example.org"}
    assert (tmp_path / SOURCE).read_text(encoding="utf-8") == BASE
    assert git("status", "--porcelain") == ""


def test_a_source_patch_that_does_not_apply_gives_no_sources(tmp_path: Path):
    from repo2rlenv.pipelines.pr_runtime_validate import go_interface_sources

    base, patch, test_patch, git = _checkout(tmp_path)
    broken = patch.replace("side * side", "side + side")
    assert broken != patch
    sources = go_interface_sources(
        _LocalSandbox(tmp_path), base, broken, test_patch, [SOURCE, TEST_FILE]
    )
    assert sources is None
    assert (tmp_path / SOURCE).read_text(encoding="utf-8") == BASE
    assert git("status", "--porcelain") == ""
