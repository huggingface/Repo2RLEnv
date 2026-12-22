"""Changed Rust tests select their Cargo packages in the base workspace."""

from __future__ import annotations

import pytest

from repo2rlenv.pipelines._cargo_runner import freeze_cargo_commands
from repo2rlenv.pipelines._grader_tools import is_test_path

_BASE = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/slow"]',
    "crates/a/Cargo.toml": '[package]\nname = "alpha-lib"',
    "crates/b/Cargo.toml": '[package]\nname = "beta"',
    "crates/slow/Cargo.toml": '[package]\nname = "slow"',
}
_A = "crates/a/tests/api.rs"


@pytest.mark.parametrize("path", ["src/tests.rs", "src/tests_api.rs", "src/api_tests.rs"])
def test_rust_module(path):
    assert is_test_path(path)
    assert not is_test_path("src/tester.rs")


@pytest.mark.parametrize("runner", ["cargo test", "cargo nextest run"])
def test_workspace_selection(runner):
    files = [_A, "crates/a/src/tests.rs", "crates/b/tests/api.rs"]
    commands = [f"{runner} --all -- --nocapture", runner]
    assert freeze_cargo_commands(commands, files, _BASE.get) == [
        f"{runner} -p alpha-lib -p beta -- --nocapture",
        f"{runner} -p alpha-lib -p beta",
    ]


@pytest.mark.parametrize(
    "args",
    [
        "-p beta",
        "-pbeta",
        "--package=beta",
        "--manifest-path other.toml",
        "--workspace --exclude slow",
        "--workspace && cargo build",
    ],
)
def test_preserve_explicit_or_compound_command(args):
    commands = [f"cargo test {args}"]
    assert freeze_cargo_commands(commands, [_A], _BASE.get) == commands


@pytest.mark.parametrize("other", ["crates/slow/tests/t.rs", "other/tests/t.rs", "missing.rs"])
def test_never_select_a_partial_set(other):
    assert freeze_cargo_commands(["cargo test --workspace"], [_A, other], _BASE.get) == [
        "cargo test --workspace"
    ]


def test_nested_workspace():
    base = {f"rust/{key}": value for key, value in _BASE.items()}
    commands = ["cd rust && cargo test --workspace"]
    assert freeze_cargo_commands(commands, ["rust/" + _A], base.get) == [
        "cd rust && cargo test -p alpha-lib"
    ]
    assert freeze_cargo_commands(commands, [_A], base.get) == commands
