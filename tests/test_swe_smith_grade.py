"""Offline tests for the standalone SWE-Smith separate-verifier grader."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from repo2rlenv.pipelines.recipes.swe_smith import grade
from repo2rlenv.quality.test_results import parse_junit

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group verifier")


def _setup_grade_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver_source: str, contract: dict
) -> tuple[Path, Path, Path]:
    root = tmp_path.resolve()
    tests_dir = root / "tests"
    logs_dir = root / "logs" / "verifier"
    workspace = root / "workspace"
    tests_dir.mkdir(parents=True)
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "mod.py").write_text("def add(a, b):\n    return a + b\n")
    (tests_dir / "test_results.py").write_text(
        Path(parse_junit.__code__.co_filename).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tests_dir / "test_driver.py").write_text(driver_source, encoding="utf-8")
    contract = {"submitted_files": ["src/mod.py"], **contract}
    (tests_dir / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    def map_path(value: object) -> Path:
        text = str(value)
        if text in {"/tests", "/logs/verifier", "/workspace"}:
            return root / text.lstrip("/")
        return Path(text)

    real_popen = subprocess.Popen
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0

    def patched_popen(command, *args, **kwargs):
        rewritten = [sys.executable, "-I", str(tests_dir / "test_driver.py"), *command[3:]]
        kwargs["cwd"] = str(workspace)
        if not is_root or sys.platform == "win32":
            kwargs.pop("user", None)
            kwargs.pop("group", None)
            kwargs.pop("extra_groups", None)
        return real_popen(rewritten, *args, **kwargs)

    monkeypatch.setattr(grade, "Path", map_path)
    monkeypatch.setattr("os.chown", lambda *args: None, raising=False)
    monkeypatch.setattr(grade.subprocess, "Popen", patched_popen)
    return tests_dir, logs_dir, workspace


def test_grade_main_writes_timeout_result_and_kills_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    pid_file = tmp_path / "grandchild.pid"
    tmp_pid_file = tmp_path / "grandchild.pid.tmp"
    driver = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"with open({str(tmp_pid_file)!r}, 'w', encoding='utf-8') as fh:\n"
        "    fh.write(str(child.pid))\n"
        f"os.replace({str(tmp_pid_file)!r}, {str(pid_file)!r})\n"
        "time.sleep(30)\n"
    )
    _, logs_dir, _ = _setup_grade_env(
        tmp_path,
        monkeypatch,
        driver,
        {
            "test_paths": ["tests/test_mod.py"],
            "expected_passes": ["tests/test_mod.py::test_add"],
            "timeout_sec": 0.3,
        },
    )
    killed_groups: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy_killpg(pgid: int, sig: int) -> None:
        killed_groups.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(grade.os, "killpg", spy_killpg)
    grade.main()

    assert (logs_dir / "reward.txt").read_text(encoding="utf-8") == "0\n"
    result = json.loads((logs_dir / "result.json").read_text(encoding="utf-8"))
    assert result == {"passed": False, "reason": "timeout"}
    assert len(killed_groups) == 1 and killed_groups[0][1] == signal.SIGKILL
    if sys.platform == "linux" and pid_file.exists():
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        status_file = Path(f"/proc/{grandchild_pid}/status")
        deadline = time.monotonic() + 1.0
        dead = False
        while time.monotonic() < deadline:
            if not status_file.exists():
                dead = True
                break
            status = status_file.read_text(encoding="utf-8", errors="replace")
            if any(
                line.startswith("State:") and line.split()[1] in {"Z", "X"}
                for line in status.splitlines()
            ):
                dead = True
                break
            time.sleep(0.02)
        assert dead, f"grandchild {grandchild_pid} still alive after SIGKILL"


def test_grade_main_handles_non_utf8_junit_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = (
        "import sys\n"
        "report = next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--junitxml='))\n"
        "open(report, 'wb').write(b'\\xff\\xfe<testsuite/>')\n"
    )
    _, logs_dir, _ = _setup_grade_env(
        tmp_path,
        monkeypatch,
        driver,
        {
            "test_paths": ["tests/test_mod.py"],
            "expected_passes": ["tests/test_mod.py::test_add"],
            "timeout_sec": 10,
        },
    )
    grade.main()

    assert (logs_dir / "reward.txt").read_text(encoding="utf-8") == "0\n"
    result = json.loads((logs_dir / "result.json").read_text(encoding="utf-8"))
    assert result == {"passed": False, "returncode": 0, "reason": "invalid_report"}


def test_grade_main_passing_run_scores_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    driver = (
        "import sys\n"
        "report = next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--junitxml='))\n"
        "open(report, 'w').write("
        '\'<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.test_mod" name="test_add"/>'
        "</testsuite></testsuites>')\n"
    )
    _, logs_dir, _ = _setup_grade_env(
        tmp_path,
        monkeypatch,
        driver,
        {
            "test_paths": ["tests/test_mod.py"],
            "expected_passes": ["tests.test_mod::test_add"],
            "timeout_sec": 10,
        },
    )
    grade.main()

    assert (logs_dir / "reward.txt").read_text(encoding="utf-8") == "1\n"
    result = json.loads((logs_dir / "result.json").read_text(encoding="utf-8"))
    assert result == {
        "passed": True,
        "returncode": 0,
        "statuses": {"tests.test_mod::test_add": "passed"},
    }
