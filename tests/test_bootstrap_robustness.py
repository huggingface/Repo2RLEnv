"""v0.8.1 robustness plumbing: post-commit verify + budget enforcement.

No live Docker / live LLM in these tests — everything is mocked. The point
is to lock in the contract that the agent loop honors max_llm_spend_usd
and that the runner runs an authoritative verify on the committed image.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import venv
from unittest import mock

import pytest

from repo2rlenv.bootstrap import agent
from repo2rlenv.bootstrap import runner as runner_mod
from repo2rlenv.bootstrap.docker import ExecResult
from repo2rlenv.bootstrap.runner import _verify_committed_image

# ----------------------------------------------------------------------------
# Verify step: replay test_cmds in a fresh container from the committed image.
# ----------------------------------------------------------------------------


def _exec_result(exit_code: int, out: str = "", err: str = "") -> ExecResult:
    return ExecResult(exit_code=exit_code, stdout=out, stderr=err, duration_sec=0.1)


def test_verify_empty_test_cmds_passes():
    ok, detail = _verify_committed_image("local/foo:abc", [], platform="linux/amd64")
    assert ok
    assert "skip" in detail.lower()


def test_verify_passes_on_pytest_exit_zero():
    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(0, "5 passed in 0.4s")):
        ok, detail = _verify_committed_image(
            "local/foo:abc", ["python -m pytest -q"], platform="linux/amd64"
        )
    assert ok
    assert "exit=0" in detail


def test_verify_passes_on_pytest_exit_one_tests_failed():
    """pytest exit 1 = tests ran but some failed. That's an env-fine signal."""
    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(1, "1 failed, 2 passed")):
        ok, _ = _verify_committed_image(
            "local/foo:abc", ["python -m pytest -q"], platform="linux/amd64"
        )
    assert ok


def test_verify_passes_on_pytest_exit_five_no_tests_collected():
    """pytest exit 5 = no tests collected. Still means the env runs."""
    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(5, "no tests collected")):
        ok, _ = _verify_committed_image(
            "local/foo:abc", ["python -m pytest -q"], platform="linux/amd64"
        )
    assert ok


def test_verify_fails_on_env_level_error():
    """Exit 2/127 = pytest binary missing, env broken."""
    with mock.patch.object(
        runner_mod, "_run", return_value=_exec_result(127, err="pytest: not found")
    ):
        ok, detail = _verify_committed_image(
            "local/foo:abc", ["python -m pytest -q"], platform="linux/amd64"
        )
    assert not ok
    assert "exit=127" in detail


def test_verify_joins_multiple_test_cmds_with_and():
    """Multiple test_cmds must run as ONE shell so env-var exports carry over."""
    captured: list[list[str]] = []

    def fake_run(args, *, timeout, **kw):
        captured.append(list(args))
        return _exec_result(0)

    with mock.patch.object(runner_mod, "_run", side_effect=fake_run):
        _verify_committed_image(
            "local/foo:abc",
            ["export PATH=/opt/x/bin:$PATH", "python -m pytest --collect-only -q"],
            platform="linux/amd64",
        )

    assert len(captured) == 1, "must be a single docker run call"
    args = captured[0]
    assert "docker" in args[0] and "run" in args
    script = args[-1]
    assert "&&" in script
    assert script.startswith("export PATH=")


# ----------------------------------------------------------------------------
# Cost cap: agent loop must short-circuit when total_cost crosses max_spend_usd.
# ----------------------------------------------------------------------------


def test_agent_loop_short_circuits_when_cost_budget_hit():
    """First LLM call returns a high cost; loop must abort with success=False."""

    class FakeLLM:
        provider = "anthropic"
        model = "claude-sonnet-4-6"
        qualified_name = "anthropic/claude-sonnet-4-6"
        api_key_env = None
        endpoint = None
        timeout_sec = 60

    class FakeResponse:
        content = "Thought: looking\nAction: BASH\nInput: ls"
        cost_usd = 5.50  # above the 1.0 cap
        usage = None
        prompt_tokens = 100
        completion_tokens = 50

    fake_sandbox = mock.Mock()
    fake_sandbox.exec.return_value = _exec_result(0, "files...")

    with mock.patch.object(agent, "complete", return_value=FakeResponse()):
        outcome = agent.run_agent_loop(
            fake_sandbox,
            repo="owner/name",
            ref="a" * 40,
            language=runner_mod.LanguageHint.PYTHON,
            base_image="python:3.12-slim",
            llm=FakeLLM(),  # type: ignore[arg-type]
            max_iterations=20,
            max_seconds=600,
            max_spend_usd=1.0,
        )

    # The first call cost $5.50 which is above the $1 cap. The loop should
    # execute that turn (the cap check happens at the *start* of the loop),
    # then abort on the SECOND iteration when it re-checks total_cost.
    assert not outcome.success
    assert "cost budget exceeded" in outcome.reason
    assert outcome.iterations <= 2


def test_agent_loop_respects_max_iterations_with_no_cost_cap():
    """If max_spend_usd is None, loop runs until max_iterations or success."""

    class FakeLLM:
        provider = "anthropic"
        model = "claude-sonnet-4-6"
        qualified_name = "anthropic/claude-sonnet-4-6"
        api_key_env = None
        endpoint = None
        timeout_sec = 60

    class FakeResponse:
        content = "Thought: think\nAction: BASH\nInput: ls"
        cost_usd = 0.0
        usage = None
        prompt_tokens = 10
        completion_tokens = 5

    fake_sandbox = mock.Mock()
    fake_sandbox.exec.return_value = _exec_result(0, "files")

    with mock.patch.object(agent, "complete", return_value=FakeResponse()):
        outcome = agent.run_agent_loop(
            fake_sandbox,
            repo="owner/name",
            ref="a" * 40,
            language=runner_mod.LanguageHint.PYTHON,
            base_image="python:3.12-slim",
            llm=FakeLLM(),  # type: ignore[arg-type]
            max_iterations=3,
            max_seconds=600,
            max_spend_usd=None,
        )

    assert not outcome.success
    assert outcome.iterations == 3
    assert "max_iterations" in outcome.reason


# ----------------------------------------------------------------------------
# Temperature handling: newer reasoning models reject the param.
# ----------------------------------------------------------------------------


def test_temperature_suppressed_for_opus_4_7():
    from repo2rlenv.llm import _supports_temperature

    assert not _supports_temperature("claude-opus-4-7")
    assert _supports_temperature("claude-sonnet-4-6")


def test_temperature_suppressed_for_gpt_5_family():
    from repo2rlenv.llm import _supports_temperature

    assert not _supports_temperature("gpt-5.5")
    assert not _supports_temperature("gpt-5-5-2026-04-23")
    assert _supports_temperature("gpt-4o")


def test_temperature_suppressed_for_reasoning_models():
    from repo2rlenv.llm import _supports_temperature

    assert not _supports_temperature("o1-preview")
    assert not _supports_temperature("o3-mini")


def test_qwen_via_hf_router_supports_temperature():
    from repo2rlenv.llm import _supports_temperature

    assert _supports_temperature("Qwen/Qwen3-Coder-480B-A35B-Instruct:together")


# ----------------------------------------------------------------------------
# BootstrapResult: new verify fields surface from the runner.
# ----------------------------------------------------------------------------


def test_bootstrap_result_has_verify_fields():
    from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint

    result = BootstrapResult(
        image_digest="sha256:abc",
        image_tag="local/foo:abc",
        language=LanguageHint.PYTHON,
        repo="owner/name",
        ref="a" * 40,
        rebuild_cmds=["pip install -e ."],
        test_cmds=["python -m pytest"],
        smoke_passed=True,
        iterations=5,
        build_time_sec=120.0,
        llm_provider="anthropic/claude-sonnet-4-6",
    )
    assert hasattr(result, "verify_passed")
    assert hasattr(result, "verify_detail")
    assert hasattr(result, "python_constraints")
    # Defaults
    assert result.verify_passed is False
    assert result.verify_detail == ""
    assert result.python_constraints == []


def test_capture_python_constraints_filters_and_uses_venv_prefix():
    from repo2rlenv.bootstrap.runner import _capture_python_constraints

    captured_args: list[list[str]] = []

    def fake_run(args, *, timeout, **kw):
        captured_args.append(list(args))
        return _exec_result(
            0,
            out="\n".join(
                [
                    "pip==25.0",
                    "pytest_asyncio==0.24.0",
                    "pytest==8.3.5",
                    "pytest-asyncio==0.24.0",
                    "python-apt==2.7.7ubuntu3",
                    "Flask==3.1.0",
                ]
            ),
        )

    with mock.patch.object(runner_mod, "_run", side_effect=fake_run):
        pins = _capture_python_constraints(
            "local/r2e-bootstrap/pallets__flask:abc123",
            [". /workspace/.venv/bin/activate && python -m pytest -q"],
            platform="linux/amd64",
        )

    assert len(captured_args) == 1
    assert ". /workspace/.venv/bin/activate && " in captured_args[0][-1]
    assert pins == ["Flask==3.1.0", "pytest==8.3.5", "pytest-asyncio==0.24.0"]


def test_python_snapshot_warnings_do_not_echo_inputs_or_output(caplog):
    from repo2rlenv.bootstrap.python_pins import pin_python_installs

    marker = "private-snapshot-test-value"
    cmd = f"bash -c 'pip install {marker}'"
    assert pin_python_installs(cmd) == cmd
    assert runner_mod._capture_python_constraints("local/test", [cmd]) == []
    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(1, err=marker)) as run:
        assert runner_mod._capture_python_constraints("local/test", ["python -m pytest"]) == []
    args = run.call_args.args[0]
    assert args[args.index("--network") + 1] == "none"
    assert "unpinned" in caplog.text and "exit=1" in caplog.text
    assert marker not in caplog.text


def test_capture_python_constraints_returns_empty_on_probe_failure():
    from repo2rlenv.bootstrap.runner import _capture_python_constraints

    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(1, err="boom")):
        pins = _capture_python_constraints(
            "local/r2e-bootstrap/pallets__flask:abc123",
            ["python -m pytest"],
            platform="linux/amd64",
        )
    assert pins == []


def test_probe_python_script_compiles_and_runs_cleanly():
    import io
    from contextlib import redirect_stdout

    from repo2rlenv.bootstrap.python_pins import (
        _PROBE_PYTHON_SCRIPT,
        sanitize_python_constraints,
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(_PROBE_PYTHON_SCRIPT, "<probe>", "exec"), {})
    raw = buf.getvalue()
    pins = sanitize_python_constraints(raw)
    assert pins == [line for line in raw.splitlines() if line]
    assert not any(line.lower().startswith("pip==") for line in pins)


@pytest.mark.parametrize(
    "test_cmds",
    [
        [],
        ["make test"],
        ["tox -e py312"],
        ["uv run --with pytest pytest"],
        ["(cd backend && pytest)"],
        ["cd backend || true", "pytest"],
        ["cd a && .venv/bin/pytest", "cd ../b && .venv/bin/pytest"],
        [".venv/bin/python -m pytest", "python -m pytest"],
        ["PATH=$(pwd)/bin:$PATH pytest"],
    ],
)
def test_ambiguous_test_interpreter_is_reported_and_not_probed(test_cmds, caplog):
    with mock.patch.object(runner_mod, "_run") as run:
        assert runner_mod._capture_python_constraints("local/image:tag", test_cmds) == []
    run.assert_not_called()
    assert "cannot identify the test interpreter" in caplog.text


def test_snapshot_without_the_test_runner_is_rejected(caplog):
    with mock.patch.object(runner_mod, "_run", return_value=_exec_result(0, out="click==8.1.8\n")):
        assert runner_mod._capture_python_constraints("local/image:tag", ["uv run pytest"]) == []
    assert "has no pytest" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
@pytest.mark.parametrize(
    "test_cmd",
    [
        "cd backend && . .venv/bin/activate && pytest -q 2>&1 | tail -5",
        "cd backend && .venv/bin/python -m pytest",
        "PATH=$PWD/backend/.venv/bin:$PATH pytest",
        pytest.param(
            "cd backend && uv run pytest",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="requires uv"),
        ),
        pytest.param(
            "uv run --project backend python -m pytest",
            marks=pytest.mark.skipif(shutil.which("uv") is None, reason="requires uv"),
        ),
    ],
)
def test_nested_project_pins_round_trip(tmp_path, test_cmd):
    """Pins come from backend/.venv, not a root .venv, and reach the inline recipe."""
    from repo2rlenv.registry.integration import _build_clean_recipe

    for project, version in ((tmp_path, "1.0.0"), (tmp_path / "backend", "8.3.5")):
        venv.create(project / ".venv", symlinks=True)
        (project / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.12"\n'
        )
        site = next((project / ".venv" / "lib").glob("python*/site-packages"))
        dist = site / f"pytest-{version}.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text(f"Name: pytest\nVersion: {version}\n")
        launcher = project / ".venv" / "bin" / "pytest"
        launcher.write_text(f"#!{project}/.venv/bin/python\n")
        launcher.chmod(0o755)

    def run_locally(args, *, timeout, **kwargs):
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        done = subprocess.run(
            ["bash", "-c", args[-1]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        return _exec_result(done.returncode, out=done.stdout, err=done.stderr)

    with mock.patch.object(runner_mod, "_run", side_effect=run_locally):
        pins = runner_mod._capture_python_constraints("local/image:tag", [test_cmd])
    assert pins == ["pytest==8.3.5"]

    recipe = _build_clean_recipe(
        "acme",
        "mono",
        {
            "language": "python",
            "rebuild_cmds": ["cd backend && .venv/bin/pip install pytest"],
            "test_cmds": [test_cmd],
            "python_constraints": pins,
        },
    )
    assert "printf '%s\\n' pytest==8.3.5 > /tmp/r2e-constraints.txt" in recipe
    assert "cd backend && .venv/bin/pip install -c /tmp/r2e-constraints.txt pytest" in recipe


def _make_venv_with_pytest_dist(project, version: str = "8.3.5"):
    venv.create(project / ".venv", symlinks=True)
    site = next((project / ".venv" / "lib").glob("python*/site-packages"))
    dist = site / f"pytest-{version}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: pytest\nVersion: {version}\n", encoding="utf-8")
    return project / ".venv" / "bin"


def _run_probe_locally(cwd, shell: str = "bash", extra_env: dict[str, str] | None = None):
    def runner(args, *, timeout, **kwargs):
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        if extra_env:
            env.update(extra_env)
        done = subprocess.run(
            [shell, "-c", args[-1]],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        return _exec_result(done.returncode, out=done.stdout, err=done.stderr)

    return runner


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
@pytest.mark.parametrize("shell", ["bash", "/bin/sh"])
@pytest.mark.parametrize(
    ("subdir", "header_kind", "test_cmd_template"),
    [
        ("app", "env", "PATH=$PWD/app/.venv/bin:$PATH pytest -q"),
        ("app", "env_dash_dash", "PATH=$PWD/app/.venv/bin:$PATH pytest -q"),
        ("app", "env_split_flags", "PATH=$PWD/app/.venv/bin:$PATH pytest -q"),
        ("app", "env_split_multi", "PATH=$PWD/app/.venv/bin:$PATH pytest -q"),
        ("app", "direct_flag", "app/.venv/bin/pytest -q"),
        ("app", "direct_multi_flag", "app/.venv/bin/pytest -q"),
        ("app", "leading_space", "app/.venv/bin/pytest -q"),
        ("app", "crlf", "app/.venv/bin/pytest -q"),
        ("app", "no_newline", "app/.venv/bin/pytest -q"),
        ("app", "sh_unquoted", "app/.venv/bin/pytest -q"),
        ("my app", "sh_single_quoted", '"my app/.venv/bin/pytest" -q'),
        ("my app", "sh_double_quoted", '"my app/.venv/bin/pytest" -q'),
        ("my app", "sh_double_quoted_flag", '"my app/.venv/bin/pytest" -q'),
        ("app's dir", "sh_single_quote_escape", '"app\'s dir/.venv/bin/pytest" -q'),
        ("app's dir", "sh_backslash_quote_escape", '"app\'s dir/.venv/bin/pytest" -q'),
        ("app[1]", "sh_single_quoted", "'app[1]/.venv/bin/pytest' -q"),
        ("app", "sh_env", "PATH=$PWD/app/.venv/bin:$PATH app/.venv/bin/pytest -q"),
        ("app", "sh_env_bare_flag", "PATH=$PWD/app/.venv/bin:$PATH app/.venv/bin/pytest -q"),
        ("app", "env_sh_wrapper", "app/.venv/bin/pytest -q"),
        ("my app", "sh_env_quoted_py", '"my app/.venv/bin/pytest" -q'),
    ],
)
def test_pytest_probe_supports_standard_launcher_shebangs(
    tmp_path, shell, subdir, header_kind, test_cmd_template
):
    project = tmp_path / subdir
    project.mkdir(parents=True)
    bin_dir = _make_venv_with_pytest_dist(project, "8.3.5")
    py = str(bin_dir / "python")
    sq_py = "'" + py.replace("'", "'\"'\"'") + "'"
    bsq_py = "'" + py.replace("'", "'\\''") + "'"
    headers = {
        "env": "#!/usr/bin/env python3\n",
        "env_dash_dash": "#!/usr/bin/env -- python3\n",
        "env_split_flags": "#!/usr/bin/env -S python3 -s\n",
        "env_split_multi": "#!/usr/bin/env -S python3 -E -s\n",
        "direct_flag": f"#!{py} -s\n",
        "direct_multi_flag": f"#!{py} -Es\n",
        "leading_space": f"#!   {py}  \n",
        "crlf": f"#!{py}\r\n",
        "no_newline": f"#!{py}",
        "sh_unquoted": f"#!/bin/sh\n'''exec' {py} \"$0\" \"$@\"\n' '''\n",
        "sh_single_quoted": f"#!/bin/sh\n'''exec' {sq_py} \"$0\" \"$@\"\n' '''\n",
        "sh_double_quoted": f"#!/bin/sh\n'''exec' \"{py}\" \"$0\" \"$@\"\n' '''\n",
        "sh_double_quoted_flag": f"#!/bin/sh\n'''exec' \"{py}\" -s \"$0\" \"$@\"\n' '''\n",
        "sh_single_quote_escape": f"#!/bin/sh\n'''exec' {sq_py} \"$0\" \"$@\"\n' '''\n",
        "sh_backslash_quote_escape": f"#!/bin/sh\n'''exec' {bsq_py} \"$0\" \"$@\"\n' '''\n",
        "sh_env": "#!/bin/sh\n'''exec' /usr/bin/env python3 \"$0\" \"$@\"\n' '''\n",
        "sh_env_bare_flag": "#!/bin/sh\n'''exec' env python3 -s \"$0\" \"$@\"\n' '''\n",
        "env_sh_wrapper": f"#!/usr/bin/env sh\n'''exec' {sq_py} \"$0\" \"$@\"\n' '''\n",
        "sh_env_quoted_py": f"#!/bin/sh\n'''exec' /usr/bin/env \"{py}\" \"$0\" \"$@\"\n' '''\n",
    }
    launcher = bin_dir / "pytest"
    launcher.write_bytes(headers[header_kind].encode("utf-8"))
    launcher.chmod(0o755)

    with mock.patch.object(runner_mod, "_run", side_effect=_run_probe_locally(tmp_path, shell)):
        pins = runner_mod._capture_python_constraints("local/image:tag", [test_cmd_template])
    assert pins == ["pytest==8.3.5"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
def test_pytest_probe_handles_real_long_path_pip_or_uv_launcher(tmp_path):
    """Real pip/uv launchers in >127-byte paths emit #!/bin/sh '''exec' wrappers."""
    deep = tmp_path / ("nested_workspace_" * 8) / "service"
    deep.mkdir(parents=True)
    bin_dir = _make_venv_with_pytest_dist(deep, "8.3.5")
    py = str(bin_dir / "python")
    assert len(py) > 127

    launcher = bin_dir / "pytest"
    # Match uv/distlib's exact POSIX long-path header format.
    launcher.write_text(
        f"#!/bin/sh\n'''exec' '{py}' \"$0\" \"$@\"\n' '''\n# -*- coding: utf-8 -*-\nimport sys\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    rel_pytest = launcher.relative_to(tmp_path).as_posix()
    with mock.patch.object(runner_mod, "_run", side_effect=_run_probe_locally(tmp_path)):
        pins = runner_mod._capture_python_constraints("local/image:tag", [f"{rel_pytest} -q"])
    assert pins == ["pytest==8.3.5"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
def test_pytest_probe_forwards_no_user_site_shebang_flag(tmp_path):
    """Shebang flags like `-s` must be forwarded so user-site packages aren't misattributed."""
    user_base = tmp_path / "userbase"
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    user_site = user_base / "lib" / py_ver / "site-packages"
    user_dist = user_site / "useronly-1.2.3.dist-info"
    user_dist.mkdir(parents=True)
    (user_dist / "METADATA").write_text("Name: useronly\nVersion: 1.2.3\n", encoding="utf-8")

    # Venv with system-site-packages sees PYTHONUSERBASE unless `-s` is passed.
    project = tmp_path / "app"
    project.mkdir()
    venv.create(project / ".venv", symlinks=True, system_site_packages=True)
    site = next((project / ".venv" / "lib").glob("python*/site-packages"))
    dist = site / "pytest-8.3.5.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: pytest\nVersion: 8.3.5\n", encoding="utf-8")
    bin_dir = project / ".venv" / "bin"
    launcher = bin_dir / "pytest"
    extra_env = {"PYTHONUSERBASE": str(user_base)}

    # Control: without `-s`, user-site packages appear in the probe output.
    launcher.write_text(f"#!{bin_dir / 'python'}\n", encoding="utf-8")
    launcher.chmod(0o755)
    with mock.patch.object(
        runner_mod, "_run", side_effect=_run_probe_locally(tmp_path, extra_env=extra_env)
    ):
        without_flag = runner_mod._capture_python_constraints(
            "local/image:tag", ["app/.venv/bin/pytest"]
        )
    assert "pytest==8.3.5" in without_flag
    assert "useronly==1.2.3" in without_flag

    # With `-s` on the shebang, the probe forwards `-s` and excludes user-site.
    launcher.write_text(f"#!{bin_dir / 'python'} -s\n", encoding="utf-8")
    with mock.patch.object(
        runner_mod, "_run", side_effect=_run_probe_locally(tmp_path, extra_env=extra_env)
    ):
        with_flag = runner_mod._capture_python_constraints(
            "local/image:tag", ["app/.venv/bin/pytest"]
        )
    assert "pytest==8.3.5" in with_flag
    assert "useronly==1.2.3" not in with_flag


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
@pytest.mark.parametrize("shell", ["bash", "/bin/sh"])
@pytest.mark.parametrize(
    "content",
    [
        b"#!/bin/sh\necho hi\n",
        b'#!/bin/bash\npytest "$@"\n',
        b"#!/usr/bin/env bash\n",
        b"#!/usr/bin/env -i python3\n",
        b"#!/usr/bin/env python3 -s\n",
        b"#!python3\n",
        b"#!env python3\n",
        b"#!/usr/bin/python3 -E -s\n",
        b"#!/nonexistent/bin/sh\n'''exec' '/usr/bin/python3' \"$0\" \"$@\"\n' '''\n",
        b"#!/bin/sh\n'''exec' '/bin/sh' \"$0\" \"$@\"\n' '''\n",
        b"#!/usr/bin/python3 -c 'import pathlib; pathlib.Path(\"pwned\").touch()'\n",
        b"#!/usr/bin/python3; touch pwned\n",
        b"#!/bin/sh\n'''exec' '/usr/bin/python3'$(touch pwned) \"$0\" \"$@\"\n' '''\n",
        b"#!/bin/sh\n'''exec' \"/usr/bin/python3$(touch pwned)\" \"$0\" \"$@\"\n' '''\n",
        b"#!/bin/sh\n'''exec' '/usr/bin/python3' -c 'touch' \"$0\" \"$@\"\n' '''\n",
        b"#!/bin/sh\n'''exec' '/usr/bin/python3' \"$0\" \"$@\" ; touch pwned\n' '''\n",
        b"",
        b"\x7fELF\x02\x01\x01\x00",
    ],
)
def test_pytest_probe_rejects_non_python_or_unsafe_launchers(tmp_path, shell, content):
    launcher = tmp_path / "pytest"
    launcher.write_bytes(content)
    launcher.chmod(0o755)

    with mock.patch.object(runner_mod, "_run", side_effect=_run_probe_locally(tmp_path, shell)):
        pins = runner_mod._capture_python_constraints("local/image:tag", ["./pytest"])
    assert pins == []
    assert not (tmp_path / "pwned").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell")
def test_pytest_probe_rejects_non_python_binary_under_python_named_dir(tmp_path):
    """A shell script under a directory containing 'python' must not be probed as Python."""
    fake_dir = tmp_path / "my-python-project" / "bin"
    fake_dir.mkdir(parents=True)
    fake_sh = fake_dir / "sh"
    fake_sh.write_text("#!/bin/sh\necho pytest==9.9.9\n", encoding="utf-8")
    fake_sh.chmod(0o755)

    launcher = tmp_path / "pytest"
    launcher.write_text(f"#!{fake_sh}\n", encoding="utf-8")
    launcher.chmod(0o755)

    with mock.patch.object(runner_mod, "_run", side_effect=_run_probe_locally(tmp_path)):
        pins = runner_mod._capture_python_constraints("local/image:tag", ["./pytest"])
    assert pins == []
