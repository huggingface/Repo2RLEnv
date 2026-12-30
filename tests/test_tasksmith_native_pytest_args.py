"""Native GPU check_context must forward profile.options.pytest_args consistently."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("harbor")

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution import harbor_modal
from repo2rlenv.quality.loop.client import RunBudget
from repo2rlenv.spec.recipe_options import PythonRepositoryProfile
from repo2rlenv.tasksmith.models import Design, Options, Profile
from repo2rlenv.tasksmith.native_stages import NativeStages, check_context


def _make_fake_env(commands: list[tuple[str, str | None, int | None]], *, xml_for_context):
    class FakeModalEnvironment:
        def __init__(self, *, environment_dir, **kwargs):
            self.environment_dir = Path(environment_dir)
            self._image = SimpleNamespace(object_id="im-fixture")
            self.stopped = False

        async def start(self, *, force_build: bool = False):
            return None

        async def exec(
            self, command: str, *, cwd: str | None = None, timeout_sec: int | None = None
        ):
            commands.append((command, cwd, timeout_sec))
            if command.startswith("python -c "):
                return SimpleNamespace(
                    stdout=json.dumps({"torch": "2.11.0", "cuda": "12.8", "devices": ["L4"]}),
                    stderr="",
                    return_code=0,
                )
            if command == "python -m pip freeze":
                return SimpleNamespace(stdout="pytest==9.0.3\n", stderr="", return_code=0)
            broken = (self.environment_dir / "source/lib/core.py").is_file() and (
                self.environment_dir / "source/lib/core.py"
            ).read_text() == "value = 0\n"
            return SimpleNamespace(
                stdout="",
                stderr="",
                return_code=1 if broken else 0,
            )

        async def download_file(self, remote: str, local: Path):
            assert remote == "/tmp/results.xml"
            local.write_text(xml_for_context(self.environment_dir))

        async def stop(self):
            self.stopped = True

    return FakeModalEnvironment


def _gpu_profile(pytest_args: list[str]) -> Profile:
    return Profile(
        reasoning="Exercise the changed CUDA kernel using offline repository tests.",
        resource="gpu",
        options=PythonRepositoryProfile(
            source_paths=["lib"],
            test_paths=["tests"],
            test_selectors=["tests/test_core.py::test_kernel"],
            pytest_args=pytest_args,
            use_system_site_packages=True,
        ),
        dependency_inputs=["pyproject.toml"],
        upstream_test_rationale="Focused offline tests cover the changed GPU code path.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pytest_args",
    [
        ["--noconftest", "-k", "test_kernel and not slow"],
        [],
    ],
)
async def test_check_context_forwards_profile_pytest_args(tmp_path, monkeypatch, pytest_args):
    commands: list[tuple[str, str | None, int | None]] = []
    created = []
    xml = '<testsuite><testcase classname="tests.test_core" name="test_kernel"/></testsuite>'
    base_fake = _make_fake_env(commands, xml_for_context=lambda _: xml)

    class RecordingEnv(base_fake):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created.append(self)

    monkeypatch.setattr(harbor_modal, "MeteredModalEnvironment", RecordingEnv)
    ledger = BudgetLedger(tmp_path / "budget.sqlite3", limit_usd="10")
    budget = RunBudget(ledger, "native-pytest-args", "10")
    profile = _gpu_profile(pytest_args)

    parsed = await check_context(
        tmp_path / "context",
        profile,
        tmp_path / "check",
        budget,
        gpus=1,
    )

    assert parsed.returncode == 0
    assert parsed.statuses == {"tests.test_core::test_kernel": "passed"}
    assert len(created) == 1 and created[0].stopped is True
    assert harbor_modal.ACCOUNTING.get() is None

    pytest_cmd, cwd, timeout_sec = commands[-1]
    assert cwd == "/workspace"
    assert timeout_sec == profile.options.test_timeout_sec
    assert shlex.split(pytest_cmd) == [
        "python",
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "tests/test_core.py::test_kernel",
        *pytest_args,
        "-q",
        "--tb=short",
        "--junitxml=/tmp/results.xml",
    ]


def test_native_construct_matches_exported_contract_pytest_args(tmp_path, monkeypatch):
    commands: list[tuple[str, str | None, int | None]] = []

    def junit_for(context: Path) -> str:
        broken = (context / "source/lib/core.py").read_text() == "value = 0\n"
        failure = "<failure>mismatch</failure>" if broken else ""
        return (
            "<testsuite>"
            f'<testcase classname="tests.test_core" name="test_kernel">{failure}</testcase>'
            '<testcase classname="tests.test_core" name="test_adjacent"/>'
            "</testsuite>"
        )

    monkeypatch.setattr(
        harbor_modal,
        "MeteredModalEnvironment",
        _make_fake_env(commands, xml_for_context=junit_for),
    )

    base = tmp_path / "base"
    for name, text in {
        "lib/core.py": "value = 1\n",
        "tests/test_core.py": "def test_kernel():\n    assert True\n\ndef test_adjacent():\n    assert True\n",
    }.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    defective = tmp_path / "defective/lib"
    defective.mkdir(parents=True)
    (defective / "core.py").write_text("value = 0\n")

    pytest_args = ["--noconftest", "-m", "not slow"]
    profile = _gpu_profile(pytest_args)
    design = Design(
        instruction="Restore the expected GPU kernel output while preserving neighboring public behavior and error handling.",
        requirements=[
            {
                "behavior": "Compute the documented output value on CUDA tensors.",
                "verification": "Compare the output tensor against an independent expectation.",
                "source_evidence": "lib/core.py",
            }
        ],
        verifier_rationale="Verify both the changed kernel output and an unchanged adjacent case.",
        wrong_solution_ideas=["Return a zero tensor."],
        valid_alternative_ideas=["Compute the same output via an equivalent expression."],
    )
    source = {
        "id": "fixture",
        "source_files": ["lib/core.py"],
        "url": "https://example.org/pull/1",
        "head": "h",
        "base": "b",
        "source_diff": "diff",
        "workspace_strategy": "head_minus_source_patch",
    }
    ready = {"base": str(base), "defective": str(defective.parent), "removed": []}
    ledger = BudgetLedger(tmp_path / "budget.sqlite3", limit_usd="10")
    runner = SimpleNamespace(options=Options(gpus=1), budget=RunBudget(ledger, "native-c", "10"))

    result = NativeStages(runner).construct(
        tmp_path / "candidate",
        "construct-1",
        source,
        profile.model_dump(),
        design.model_dump(),
        ready,
    )

    assert result["status"] == "completed", result
    pytest_invocations = [
        shlex.split(cmd) for cmd, _, _ in commands if cmd.startswith("python -m pytest ")
    ]
    assert len(pytest_invocations) == 2
    expected_argv = [
        "python",
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "tests/test_core.py::test_kernel",
        *pytest_args,
        "-q",
        "--tb=short",
        "--junitxml=/tmp/results.xml",
    ]
    assert pytest_invocations == [expected_argv, expected_argv]

    contract = json.loads(
        (
            tmp_path
            / "candidate/native/construct-1"
            / result["value"]["task_relative"]
            / "tests/contract.json"
        ).read_text()
    )
    assert contract["pytest_args"] == pytest_args
