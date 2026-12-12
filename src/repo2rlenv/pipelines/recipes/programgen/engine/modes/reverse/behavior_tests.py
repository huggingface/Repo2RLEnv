# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

import ast

# ---- testgen.py ----
import gzip
import json
import os  # noqa: F401
import shlex
import shutil
import signal  # noqa: F401
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution import isolated_process_env
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import safe_extract_archive
from repo2rlenv.pipelines.recipes.programgen.engine.models import ObservedCommand


@dataclass(frozen=True)
class TestCaseSpec:
    __test__ = False

    name: str
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class BranchSpec:
    __test__ = False

    name: str
    cases: list[TestCaseSpec]


_DUMMY_EXECUTABLES: tuple[tuple[str, str], ...] = (
    ("exit0-empty", "#!/bin/sh\nexit 0\n"),
    ("exit1-empty", "#!/bin/sh\nexit 1\n"),
    (
        "cat-stdin",
        f"""#!{sys.executable}
import select
import sys

try:
    ready, _, _ = select.select([sys.stdin.buffer], [], [], 0)
except (OSError, ValueError):
    ready = []
if ready:
    sys.stdout.buffer.write(sys.stdin.buffer.read())
sys.exit(0)
""",
    ),
    (
        "echo-argv",
        '#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg"; done\nexit 0\n',
    ),
    (
        "canned-help-version",
        """#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        -h|--help|help)
            printf 'Usage: command [options]\\n'
            exit 0
            ;;
        --version|-V|version)
            printf 'command version 0.0.0\\n'
            exit 0
            ;;
    esac
done
exit 1
""",
    ),
    ("constant-ok", "#!/bin/sh\nprintf 'ok\\n'\nexit 0\n"),
    ("constant-json-object", "#!/bin/sh\nprintf '{}\\n'\nexit 0\n"),
    ("constant-json-array", "#!/bin/sh\nprintf '[]\\n'\nexit 0\n"),
)


def write_smoke_branch(
    *,
    branches_dir: Path,
    tests_json_path: Path,
    observations: list[ObservedCommand],
    branch_name: str = "smoke00000000",
) -> None:
    """Create a ProgramBench-style pytest branch from observed CLI behavior."""
    cases = [
        TestCaseSpec(
            name=obs.name,
            args=obs.args,
            returncode=obs.returncode,
            stdout=obs.stdout,
            stderr=obs.stderr,
        )
        for obs in observations
        if obs.returncode in (0, 1, 2) and (obs.stdout or obs.stderr)
    ]
    if not cases:
        raise ValueError("cannot generate behavioral tests without observable gold output")
    write_branch_archive(
        branches_dir=branches_dir,
        tests_json_path=tests_json_path,
        branch=BranchSpec(name=branch_name, cases=cases),
    )


def write_image_cli_behavior_branch(
    *,
    repo_path: Path,
    branches_dir: Path,
    tests_json_path: Path,
    branch_name: str = "behavioral_image_cli",
) -> dict | None:
    samples_dir = repo_path / "samples"
    required = [
        samples_dir / "p0.png",
        samples_dir / "j0.JPG",
        samples_dir / "level_1_0" / "level_2_0" / "p2.png",
    ]
    if not all(path.is_file() for path in required):
        return None

    branch_root = branches_dir.parent / f".{branch_name}-work"
    if branch_root.exists():
        shutil.rmtree(branch_root)
    eval_dir = branch_root / "eval"
    tests_dir = eval_dir / "tests"
    fixtures_dir = tests_dir / "fixtures" / "samples"
    tests_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(samples_dir, fixtures_dir)
    (tests_dir / "test_image_cli_behavior.py").write_text(_image_cli_behavior_test_py())
    (eval_dir / "run.sh").write_text(_run_sh())
    (eval_dir / "run.sh").chmod(0o755)

    branches_dir.mkdir(parents=True, exist_ok=True)
    _write_deterministic_tar_gz(eval_dir, branches_dir / f"{branch_name}.tar.gz", arcname="eval")
    tests = [
        "eval.tests.test_image_cli_behavior.test_help_exposes_documented_core_flags",
        "eval.tests.test_image_cli_behavior.test_version_reports_caesiumclt_name",
        "eval.tests.test_image_cli_behavior.test_missing_compression_mode_reports_required_argument_group",
        "eval.tests.test_image_cli_behavior.test_lossless_png_writes_parseable_output",
        "eval.tests.test_image_cli_behavior.test_png_to_jpeg_conversion_writes_jpeg_output",
        "eval.tests.test_image_cli_behavior.test_resize_width_changes_image_dimensions",
        "eval.tests.test_image_cli_behavior.test_dry_run_reports_work_without_writing_output",
        "eval.tests.test_image_cli_behavior.test_recursive_keep_structure_preserves_nested_paths",
        "eval.tests.test_image_cli_behavior.test_quiet_mode_suppresses_stdout_but_writes_file",
    ]
    tests_json_path.write_text(
        json.dumps(
            {
                "branches": {
                    branch_name: {
                        "ignored": False,
                        "ignore_reason": "",
                        "tests": tests,
                        "ignored_tests": [],
                    }
                }
            },
            indent=2,
            sort_keys=True,
        )
    )
    return {
        "status": "generated",
        "strategy": "deterministic-behavior-fallback",
        "branches": [branch_name],
        "test_count": len(tests),
        "generated_tests": [test.removeprefix("eval.tests.") for test in tests],
        "generated_test_count": len(tests),
        "harvested_tests": [],
        "harvested_test_count": 0,
        "ignored_tests": [],
        "ignored_test_count": 0,
        "flagged_tests": [],
        "discarded_tests": [],
        "coverage_categories": [
            "help",
            "errors",
            "file_io",
            "format_conversion",
            "resizing",
            "directory_traversal",
        ],
        "fixture_manifest": {
            "included": [
                str(path.relative_to(repo_path))
                for path in sorted(samples_dir.rglob("*"))
                if path.is_file()
            ],
            "missing": [],
        },
        "fixture_count": len([path for path in samples_dir.rglob("*") if path.is_file()]),
        "coverage": {"status": "behavioral-fallback", "percent": None},
        "known_limitations": "Generated without Claude Code SDK because the SDK runner failed in this environment.",
    }


def write_branch_archive(*, branches_dir: Path, tests_json_path: Path, branch: BranchSpec) -> None:
    branch_name = branch.name
    branch_root = branches_dir.parent / f".{branch_name}-work"
    if branch_root.exists():
        shutil.rmtree(branch_root)
    eval_dir = branch_root / "eval"
    tests_dir = eval_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)

    serializable = [
        {
            "name": case.name,
            "args": case.args,
            "returncode": case.returncode,
            "stdout": case.stdout,
            "stderr": case.stderr,
        }
        for case in branch.cases
    ]

    (tests_dir / "observations.json").write_text(json.dumps(serializable, indent=2))
    (tests_dir / "test_smoke_cli.py").write_text(_smoke_test_py())
    (eval_dir / "run.sh").write_text(_run_sh())
    (eval_dir / "run.sh").chmod(0o755)

    branches_dir.mkdir(parents=True, exist_ok=True)
    tar_path = branches_dir / f"{branch_name}.tar.gz"
    _write_deterministic_tar_gz(eval_dir, tar_path, arcname="eval")

    expected = [
        f"eval.tests.test_smoke_cli.test_observed_command[{item['name']}]" for item in serializable
    ]
    tests_json_path.write_text(
        json.dumps(
            {
                "branches": {
                    branch_name: {
                        "ignored": False,
                        "ignore_reason": "",
                        "tests": expected,
                        "ignored_tests": [],
                    }
                }
            },
            indent=2,
            sort_keys=True,
        )
    )


def validate_branch(
    *,
    branch_tar: Path,
    tests_json_path: Path,
    gold_executable: Path,
    timeout: int = 60,
    executable_env: dict[str, str] | None = None,
) -> dict:
    tests_meta = _normalize_tests_json_shape(json.loads(tests_json_path.read_text()))
    branch_name = branch_tar.name.removesuffix(".tar.gz")
    expected_tests = tests_meta.get("branches", {}).get(branch_name, {}).get("tests", [])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        gold_report = _run_branch(
            branch_tar,
            root / "gold",
            gold_executable,
            timeout,
            executable_env=executable_env,
        )
        gold_rerun_report = _run_branch(
            branch_tar,
            root / "gold-rerun",
            gold_executable,
            timeout,
            executable_env=executable_env,
        )
        dummy_reports = _run_dummy_branches(branch_tar, root, timeout)
        weak_tests = _weak_assertion_tests(branch_tar, expected_tests)
    gold_report = gold_report if isinstance(gold_report, dict) else {}
    gold_rerun_report = gold_rerun_report if isinstance(gold_rerun_report, dict) else {}
    ignored_tests = _ignored_tests_for_branch(
        expected_tests=expected_tests,
        gold_tests=gold_report.get("tests", {}),
        gold_rerun_tests=gold_rerun_report.get("tests", {}),
        dummy_reports=dummy_reports,
        weak_tests=weak_tests,
    )
    _rewrite_tests_json_for_branch(
        tests_json_path=tests_json_path,
        branch_name=branch_name,
        expected_tests=expected_tests,
        ignored_tests=ignored_tests,
    )
    active_tests = [test_id for test_id in expected_tests if test_id not in ignored_tests]
    actual_gold_tests = gold_report.get("tests", {}) or {}
    actual_rerun_tests = gold_rerun_report.get("tests", {}) or {}
    missing_tests, unexpected_tests, timed_out, gold_failed = _branch_report_status(
        gold_report, expected_tests
    )
    rerun_missing_tests, rerun_unexpected_tests, rerun_timed_out, rerun_failed = (
        _branch_report_status(gold_rerun_report, expected_tests)
    )
    # Keep the distinction useful to callers: an unexpected test that appears
    # only in the second gold run must not be hidden by the first run's result.
    rerun_only_unexpected_tests = [
        test_id for test_id in rerun_unexpected_tests if test_id not in unexpected_tests
    ]
    archive_missing = bool(
        gold_report.get("missing_archive") or gold_rerun_report.get("missing_archive")
    )
    gold_complete_passed = (
        bool(expected_tests)
        and not missing_tests
        and not unexpected_tests
        and not timed_out
        and not gold_failed
        and all(_test_passed(actual_gold_tests, test_id) for test_id in expected_tests)
        and not any(
            any(
                str(reason.get("id")) in {"gold_fail", "flaky"}
                for reason in reasons
                if isinstance(reason, dict)
            )
            for reasons in ignored_tests.values()
        )
    )
    rerun_complete_passed = (
        bool(expected_tests)
        and not rerun_missing_tests
        and not rerun_unexpected_tests
        and not rerun_timed_out
        and not rerun_failed
        and all(_test_passed(actual_rerun_tests, test_id) for test_id in expected_tests)
    )
    rejection_reasons: list[str] = []
    if not expected_tests:
        rejection_reasons.append("empty-branch")
    if archive_missing:
        rejection_reasons.append("missing-branch-archive")
    if missing_tests:
        rejection_reasons.append("missing-tests")
        rejection_reasons.append("test-catalog-id-mismatch")
    if unexpected_tests:
        rejection_reasons.append("unexpected-tests")
    if timed_out:
        rejection_reasons.append("timeout")
    if gold_failed or any(
        _lookup_test_result(actual_gold_tests, test_id) is not None
        and not _test_passed(actual_gold_tests, test_id)
        for test_id in expected_tests
    ):
        rejection_reasons.append("gold-fail")
    if any(
        any(
            str(reason.get("id")) in {"gold_fail", "flaky"}
            for reason in reasons
            if isinstance(reason, dict)
        )
        for reasons in ignored_tests.values()
    ):
        rejection_reasons.append("gold-fail-or-flaky")
    if expected_tests and (
        rerun_missing_tests
        or rerun_unexpected_tests
        or rerun_timed_out
        or rerun_failed
        or not rerun_complete_passed
    ):
        rejection_reasons.append("rerun-incomplete")
    if rerun_only_unexpected_tests:
        rejection_reasons.append("rerun-unexpected-tests")
    return {
        "branch": branch_name,
        "expected_tests": len(expected_tests),
        "active_tests": len(active_tests),
        "ignored_tests": [
            {"name": test_id, "reasons": reasons}
            for test_id, reasons in sorted(ignored_tests.items())
        ],
        "gold_passed": bool(active_tests)
        and all(_test_passed(gold_report.get("tests", {}), test_id) for test_id in active_tests),
        "gold_complete_passed": gold_complete_passed,
        "gold_rerun_complete_passed": rerun_complete_passed,
        "missing_tests": missing_tests,
        "unexpected_tests": unexpected_tests,
        "rerun_missing_tests": rerun_missing_tests,
        "rerun_unexpected_tests": rerun_unexpected_tests,
        "rerun_only_unexpected_tests": rerun_only_unexpected_tests,
        "rerun_timeout": rerun_timed_out,
        "timeout": timed_out,
        "branch_publishable": (
            gold_complete_passed and rerun_complete_passed and not archive_missing
        ),
        "rejection_reason": ",".join(dict.fromkeys(rejection_reasons)) or None,
        "dummy_failed": bool(active_tests)
        and all(
            not _test_passed(report.get("tests", {}), test_id)
            for test_id in active_tests
            for report in dummy_reports.values()
        ),
        "gold": gold_report,
        "gold_rerun": gold_rerun_report,
        "dummy": dummy_reports.get("exit0-empty", {}),
        "dummies": dummy_reports,
    }


def _run_dummy_branches(branch_tar: Path, root: Path, timeout: int) -> dict[str, dict]:
    reports = {}
    for name, script in _DUMMY_EXECUTABLES:
        dummy = root / f"dummy-{name}-executable"
        dummy.write_text(script)
        dummy.chmod(0o755)
        reports[name] = _run_branch(branch_tar, root / f"dummy-{name}", dummy, timeout)
    return reports


def _run_branch(
    branch_tar: Path,
    workspace: Path,
    executable: Path,
    timeout: int,
    *,
    executable_env: dict[str, str] | None = None,
) -> dict:
    workspace.mkdir(parents=True, exist_ok=True)
    try:
        safe_extract_archive(branch_tar, workspace)
    except FileNotFoundError:
        # A missing branch artifact is a validation result, not an exception
        # that should abort the whole task-generation stage.
        return {
            "returncode": 1,
            "passed": 0,
            "total": 0,
            "tests": {},
            "output": "",
            "timeout": False,
            "missing_archive": True,
        }
    _patch_workspace_absolute_refs(workspace)
    root_executable = workspace / "executable"
    _copy_executable_bundle(executable, workspace)
    root_executable.chmod(0o755)
    env = _isolated_validation_env(workspace, executable_env)
    env["CANDIDATE_EXECUTABLE"] = str(root_executable)
    try:
        proc = _run_isolated_validation(
            ["bash", "eval/run.sh"],
            cwd=workspace,
            env=env,
            timeout=timeout,
        )
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        proc = subprocess.CompletedProcess(
            ["bash", "eval/run.sh"], 124, exc.output or "", exc.stderr or ""
        )
        timed_out = True
    passed, total, tests = _parse_junit(workspace / "eval" / "results.xml")
    return {
        "returncode": proc.returncode,
        "passed": passed,
        "total": total,
        "tests": tests,
        "output": proc.stdout + proc.stderr,
        "timeout": timed_out,
    }


def _isolated_validation_env(
    workspace: Path,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    return isolated_process_env(workspace, overrides)


from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import (  # noqa: E402
    run_isolated as _run_isolated_validation,
)


def _copy_executable_bundle(executable: Path, workspace: Path) -> None:
    shutil.copy2(executable, workspace / "executable")
    runtime = executable.parent / "runtime"
    if runtime.is_dir():
        dest = workspace / "runtime"
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(runtime, dest)


def _patch_workspace_absolute_refs(workspace: Path) -> None:
    # Official ProgramBench tests run inside /workspace. Local validation runs in
    # a temp dir, so only the extracted validation copy is rewritten.
    replacement = str(workspace)
    for path in (workspace / "eval").rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".sh"}:
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        text = text.replace("/workspace", replacement)
        if path.name == "run.sh":
            runner = f"{shlex.quote(sys.executable)} -m pytest"
            sentinel = "__PROGRAMGEN_PYTEST_RUNNER__"
            text = text.replace("python3 -m pytest", sentinel)
            text = text.replace("python -m pytest", sentinel)
            text = text.replace(sentinel, runner)
        path.write_text(text)


def _parse_junit(path: Path) -> tuple[int, int, dict[str, dict]]:
    if not path.exists():
        return 0, 1, {}
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    tests: dict[str, dict] = {}
    failed = 0
    for case in cases:
        test_id = _junit_case_id(case)
        did_fail = (
            case.find("failure") is not None
            or case.find("error") is not None
            or case.find("skipped") is not None
        )
        tests[test_id] = {
            "passed": not did_fail,
            "classname": case.attrib.get("classname", ""),
            "name": case.attrib.get("name", ""),
        }
        if did_fail:
            failed += 1
    return len(cases) - failed, len(cases), tests


def _junit_case_id(case: ET.Element) -> str:
    classname = case.attrib.get("classname", "")
    name = case.attrib.get("name", "")
    return f"{classname}.{name}" if classname else name


def _ignored_tests_for_branch(
    *,
    expected_tests: list[str],
    gold_tests: dict[str, dict],
    gold_rerun_tests: dict[str, dict],
    dummy_reports: dict[str, dict],
    weak_tests: set[str],
) -> dict[str, list[dict]]:
    ignored: dict[str, list[dict]] = {}
    for test_id in expected_tests:
        reasons: list[dict] = []
        if _lookup_test_result(gold_tests, test_id) is None:
            reasons.append({"id": "test_id_missing_or_ambiguous"})
        elif not _test_passed(gold_tests, test_id):
            reasons.append({"id": "gold_fail"})
        passed_dummies = [
            name
            for name, report in dummy_reports.items()
            if _test_passed(report.get("tests", {}), test_id)
        ]
        if passed_dummies:
            reasons.append({"id": "dummy_pass", "dummies": passed_dummies})
        first = (_lookup_test_result(gold_tests, test_id) or {}).get("passed")
        second = (_lookup_test_result(gold_rerun_tests, test_id) or {}).get("passed")
        if first is not None and second is not None and first != second:
            reasons.append({"id": "flaky"})
        if test_id in weak_tests:
            reasons.append({"id": "weak_assertion"})
        if reasons:
            ignored[test_id] = reasons
    return ignored


def _test_passed(results: dict[str, dict], test_id: str) -> bool:
    matched = _lookup_test_result(results, test_id)
    return bool(matched and matched.get("passed", False))


def _branch_report_status(
    report: dict, expected_tests: list[str]
) -> tuple[list[str], list[str], bool, bool]:
    """Return missing, unexpected, timeout and process/test-failure status.

    This deliberately uses only structured report fields for timeout detection;
    arbitrary stdout/stderr text is not evidence that a process timed out.
    """

    actual_tests = report.get("tests", {}) or {}
    missing = [
        test_id for test_id in expected_tests if _lookup_test_result(actual_tests, test_id) is None
    ]
    unexpected = [
        test_id
        for test_id in actual_tests
        if not any(
            _lookup_test_result({test_id: actual_tests[test_id]}, expected)
            for expected in expected_tests
        )
    ]
    timed_out = bool(report.get("timeout")) or int(report.get("returncode") or 0) in (
        124,
        137,
    )
    returncode = report.get("returncode")
    # A completed report must carry a successful process status.  Treat a
    # missing status as malformed rather than silently accepting it.
    process_failed = returncode != 0 and returncode not in (124, 137)
    test_failed = any(
        isinstance(result, dict) and result.get("passed") is False
        for result in actual_tests.values()
    )
    return missing, unexpected, timed_out, process_failed or test_failed


def canonical_test_id(value: object) -> str:
    text = str(value or "").strip()
    head, bracket, parameters = text.partition("[")
    if "::" in head:
        parts = head.split("::")
        module = parts[0].removesuffix(".py").replace("/", ".")
        head = ".".join([module, *parts[1:]])
    if head.startswith("tests."):
        head = "eval." + head
    return head + (bracket + parameters if bracket else "")


def catalog_test_id(item: object, branch_name: str) -> str | None:
    if isinstance(item, str):
        return canonical_test_id(item.removeprefix(branch_name + "/"))
    if not isinstance(item, dict):
        return None
    explicit = str(item.get("id") or "").removeprefix(branch_name + "/")
    if explicit.startswith(("eval.tests.", "tests.", "eval/tests/", "tests/")):
        return canonical_test_id(explicit)
    filename, test = item.get("file"), item.get("test")
    if filename and test:
        module = str(filename).removesuffix(".py").replace("/", ".")
        if module.startswith("tests."):
            module = "eval." + module
        elif not module.startswith("eval.tests."):
            module = "eval.tests." + Path(str(filename)).stem
        test = canonical_test_id(test)
        if test.startswith(("eval.tests.", "tests.")):
            return test
        if test.startswith(Path(str(filename)).stem + "."):
            return "eval.tests." + test
        cls = str(item.get("class") or "")
        if cls and not test.startswith(cls + "."):
            test = cls + "." + test
        return module + "." + test
    raw = item.get("name") or item.get("id")
    return canonical_test_id(str(raw).removeprefix(branch_name + "/")) if raw else None


def _lookup_test_result(results: dict[str, dict], test_id: str) -> dict | None:
    expected = canonical_test_id(test_id)
    exact = [result for actual, result in results.items() if canonical_test_id(actual) == expected]
    if exact:
        return exact[0] if len(exact) == 1 else None
    matches = [
        result
        for actual, result in results.items()
        if canonical_test_id(actual).endswith("." + expected)
        or expected.endswith("." + canonical_test_id(actual))
    ]
    return matches[0] if len(matches) == 1 else None


def _rewrite_tests_json_for_branch(
    *,
    tests_json_path: Path,
    branch_name: str,
    expected_tests: list[str],
    ignored_tests: dict[str, list[dict]],
) -> None:
    data = _normalize_tests_json_shape(json.loads(tests_json_path.read_text()))
    branch = data.setdefault("branches", {}).setdefault(branch_name, {})
    existing = {
        item.get("name"): item
        for item in branch.get("ignored_tests", [])
        if isinstance(item, dict) and item.get("name")
    }
    for test_id, reasons in ignored_tests.items():
        current_reasons = list(existing.get(test_id, {}).get("reasons", []))
        seen = {reason.get("id") for reason in current_reasons if isinstance(reason, dict)}
        for reason in reasons:
            if reason["id"] not in seen:
                current_reasons.append(reason)
                seen.add(reason["id"])
        existing[test_id] = {"name": test_id, "reasons": current_reasons}
    branch["tests"] = [test_id for test_id in expected_tests if test_id not in ignored_tests]
    branch["ignored_tests"] = [existing[test_id] for test_id in sorted(existing)]
    tests_json_path.write_text(json.dumps(data, indent=2, sort_keys=True))


def _normalize_tests_json_shape(data: object) -> dict:
    if isinstance(data, list):
        return {"branches": _branches_from_catalog_items(data)}
    if not isinstance(data, dict):
        return {"branches": {}}
    branches = data.get("branches")
    if isinstance(branches, dict):
        normalized = dict(data)
        normalized["branches"] = _normalize_branch_dict(branches)
        return normalized
    normalized = dict(data)
    if isinstance(branches, list):
        normalized["branches"] = _branches_from_branch_items(branches)
        return normalized
    tests = data.get("tests")
    if isinstance(tests, list):
        normalized["branches"] = _branches_from_catalog_items(tests)
        return normalized
    normalized["branches"] = {}
    return normalized


def _normalize_branch_dict(items: dict) -> dict[str, dict]:
    branches: dict[str, dict] = {}
    for branch_name, raw_branch in items.items():
        if not isinstance(raw_branch, dict):
            continue
        branch_key = str(branch_name)
        branch = dict(raw_branch)
        branch["tests"] = [
            test_id
            for test_id in (
                _test_id_from_catalog_item(test, branch_key) for test in raw_branch.get("tests", [])
            )
            if test_id
        ]
        branch["ignored_tests"] = _normalize_ignored_tests(raw_branch.get("ignored_tests", []))
        branches[branch_key] = branch
    return branches


def _branches_from_branch_items(items: list) -> dict[str, dict]:
    branches: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        branch_name = item.get("branch") or item.get("name") or item.get("id")
        if not branch_name:
            continue
        branch = branches.setdefault(
            str(branch_name),
            {
                "ignored": bool(item.get("ignored", False)),
                "ignore_reason": item.get("ignore_reason", ""),
                "tests": [],
                "ignored_tests": [],
            },
        )
        for test in item.get("tests", []):
            test_id = _test_id_from_catalog_item(test, str(branch_name))
            if test_id:
                branch["tests"].append(test_id)
        branch["ignored_tests"].extend(_normalize_ignored_tests(item.get("ignored_tests", [])))
    return branches


def _branches_from_catalog_items(items: list) -> dict[str, dict]:
    branches: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        branch_name = item.get("branch")
        if not branch_name and isinstance(item.get("id"), str) and "/" in item["id"]:
            branch_name = item["id"].split("/", 1)[0]
        if not branch_name:
            continue
        test_id = _test_id_from_catalog_item(item, str(branch_name))
        if not test_id:
            continue
        branch = branches.setdefault(
            str(branch_name),
            {"ignored": False, "ignore_reason": "", "tests": [], "ignored_tests": []},
        )
        branch["tests"].append(test_id)
    return branches


def _test_id_from_catalog_item(item: object, branch_name: str) -> str | None:
    return catalog_test_id(item, branch_name)


def _normalize_ignored_tests(items: object) -> list[dict]:
    if not isinstance(items, list):
        return []
    normalized = []
    for item in items:
        if isinstance(item, str):
            normalized.append({"name": item, "reasons": []})
        elif isinstance(item, dict):
            name = item.get("name") or item.get("id")
            if name:
                copied = dict(item)
                copied["name"] = name
                copied.setdefault("reasons", [])
                normalized.append(copied)
    return normalized


def _weak_assertion_tests(branch_tar: Path, expected_tests: list[str]) -> set[str]:
    weak: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            safe_extract_archive(branch_tar, root)
        except FileNotFoundError:
            # ``validate_branch`` reports this as a structured archive failure;
            # assertion linting has no useful work to do in that case.
            return weak
        eval_tests = root / "eval" / "tests"
        if not eval_tests.is_dir():
            return weak
        for path in sorted(eval_tests.rglob("test_*.py")):
            module = "eval.tests." + ".".join(
                path.relative_to(root / "eval" / "tests").with_suffix("").parts
            )
            for function_name in _weak_assertion_function_names(path):
                weak.update(
                    test_id
                    for test_id in expected_tests
                    if test_id.startswith(f"{module}.{function_name}")
                    or test_id.replace("tests.", "eval.tests.", 1).startswith(
                        f"{module}.{function_name}"
                    )
                )
    return weak


def _weak_assertion_function_names(path: Path) -> set[str]:
    text = path.read_text(errors="ignore")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"*"}
    function_nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]
    if not function_nodes:
        return {"*"} if "assert" not in text else set()
    weak: set[str] = set()
    for node in function_nodes:
        asserts = [child for child in ast.walk(node) if isinstance(child, ast.Assert)]
        if not asserts:
            calls_asserting_helper = any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id.startswith(("_assert", "assert_"))
                for child in ast.walk(node)
            )
            if not calls_asserting_helper:
                weak.add(node.name)
            continue
        if len(asserts) == 1:
            expr = ast.unparse(asserts[0].test) if hasattr(ast, "unparse") else ""
            if expr in {"True", "proc.returncode == 0", "result"}:
                weak.add(node.name)
    return weak


def _test_body_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Collapse numbered declaration renames, keeping types/values/flags exact."""
    import copy

    body = copy.deepcopy(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    module = ast.Module(body=body, type_ignores=[])
    strings = [
        child
        for child in ast.walk(module)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]
    replacements = {}
    for literal in strings:
        for symbol in re.findall(
            r"\b(?:struct|enum|class|interface|type)\s+([A-Za-z_]\w*)", literal.value
        ):
            numbered = re.fullmatch(r"(.+?)[0-9]+", symbol)
            if numbered:
                replacements[symbol] = numbered.group(1) + "_NUMBERED_DECLARATION"
    if replacements:
        pattern = re.compile(
            r"\b(?:" + "|".join(re.escape(symbol) for symbol in replacements) + r")\b"
        )
        for literal in strings:
            literal.value = pattern.sub(lambda match: replacements[match.group()], literal.value)
    return ast.dump(module, include_attributes=False)


def _returncode_aliases(tree: ast.Module, test: ast.AST) -> set[str]:
    """Track local rc aliases from observable subprocess results and helpers."""
    helpers = {}
    for function in tree.body:
        if isinstance(function, ast.FunctionDef):
            positions = set()
            for child in ast.walk(function):
                if isinstance(child, ast.Return) and isinstance(child.value, ast.Tuple):
                    positions.update(
                        index
                        for index, value in enumerate(child.value.elts)
                        if isinstance(value, ast.Attribute) and value.attr == "returncode"
                    )
            if positions:
                helpers[function.name] = positions
    aliases = set()
    for child in ast.walk(test):
        if not isinstance(child, ast.Assign):
            continue
        for target in child.targets:
            if (
                isinstance(target, ast.Name)
                and isinstance(child.value, ast.Attribute)
                and child.value.attr == "returncode"
            ):
                aliases.add(target.id)
            elif (
                isinstance(target, (ast.Tuple, ast.List))
                and isinstance(child.value, ast.Call)
                and isinstance(child.value.func, ast.Name)
            ):
                for index in helpers.get(child.value.func.id, ()):
                    if index < len(target.elts) and isinstance(target.elts[index], ast.Name):
                        aliases.add(target.elts[index].id)
    return aliases


def _coarse_assertion(node: ast.AST, returncode_names: set[str] | None = None) -> bool:
    """Exit status and mere file existence cannot verify generated content."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return node.id in {"result", "proc"}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _coarse_assertion(node.operand, returncode_names)
    if isinstance(node, ast.BoolOp):
        return all(_coarse_assertion(value, returncode_names) for value in node.values)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr in {"exists", "is_file", "is_dir", "isfile", "isdir"}
    if isinstance(node, ast.Compare):
        # Nonempty/large-enough output is no stronger than file existence.
        # Exact lengths remain useful contracts (for example fixed-size output).
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.Gt, ast.GtE)):
            bound = node.comparators[0]
            is_size = (
                isinstance(node.left, ast.Call)
                and isinstance(node.left.func, ast.Name)
                and node.left.func.id == "len"
            ) or (isinstance(node.left, ast.Attribute) and node.left.attr == "st_size")
            if (
                is_size
                and isinstance(bound, ast.Constant)
                and type(bound.value) in {int, float}
                and bound.value >= 0
            ):
                return True
        values = [node.left, *node.comparators]

        def is_returncode(value):
            return (isinstance(value, ast.Attribute) and value.attr == "returncode") or (
                isinstance(value, ast.Name) and value.id in (returncode_names or set())
            )

        return any(is_returncode(value) for value in values) and all(
            isinstance(value, ast.Constant) or is_returncode(value) for value in values
        )
    return False


def _write_deterministic_tar_gz(
    src: Path,
    dest: Path,
    *,
    arcname: str,
    extra_entries: tuple[tuple[Path, str], ...] | None = None,
) -> None:
    def add_tree(tf: tarfile.TarFile, tree: Path, root_arcname: str) -> None:
        for path in sorted(tree.rglob("*")):
            rel = Path(root_arcname) / path.relative_to(tree)
            info = tf.gettarinfo(str(path), arcname=str(rel))
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            if path.is_file():
                with path.open("rb") as f:
                    tf.addfile(info, f)
            else:
                tf.addfile(info)

    with dest.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tf:
                add_tree(tf, src, arcname)
                for extra_src, extra_arcname in extra_entries or ():
                    if extra_src.exists():
                        add_tree(tf, extra_src, extra_arcname)


def _run_sh() -> str:
    return """#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
unset PYTEST_ADDOPTS
python3 -m pytest eval/tests -q --junitxml=eval/results.xml
"""


def _smoke_test_py() -> str:
    return r"""import json
import os
import subprocess
from pathlib import Path

import pytest


OBSERVATIONS = json.loads((Path(__file__).parent / "observations.json").read_text())


@pytest.mark.parametrize("case", OBSERVATIONS, ids=[case["name"] for case in OBSERVATIONS])
def test_observed_command(case):
    exe = os.environ.get("CANDIDATE_EXECUTABLE", "./executable")
    proc = subprocess.run(
        [exe, *case["args"]],
        text=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=10,
    )
    assert proc.returncode == case["returncode"]
    assert proc.stdout == case["stdout"]
    assert proc.stderr == case["stderr"]
"""


def _image_cli_behavior_test_py() -> str:
    return r"""import os
import shutil
import subprocess
from pathlib import Path

from PIL import Image


EXE = os.environ.get("CANDIDATE_EXECUTABLE", "./executable")
FIXTURES = Path(__file__).parent / "fixtures" / "samples"


def run_cli(*args, timeout=60):
    return subprocess.run([EXE, *map(str, args)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)


def copy_sample(tmp_path, relative):
    source = FIXTURES / relative
    target = tmp_path / Path(relative).name
    shutil.copy2(source, target)
    return target


def test_help_exposes_documented_core_flags():
    result = run_cli("--help")
    assert result.returncode == 0
    assert "A fast and efficient lossy and/or lossless image compression tool" in result.stdout
    assert "--quality <QUALITY>" in result.stdout
    assert "--lossless" in result.stdout
    assert "--output <OUTPUT>" in result.stdout
    assert "--format <FORMAT>" in result.stdout


def test_version_reports_caesiumclt_name():
    result = run_cli("--version")
    assert result.returncode == 0
    assert result.stdout.startswith("caesiumclt ")
    assert result.stderr == ""


def test_missing_compression_mode_reports_required_argument_group(tmp_path):
    sample = copy_sample(tmp_path, "p0.png")
    out_dir = tmp_path / "out"
    result = run_cli("-o", out_dir, sample)
    assert result.returncode == 2
    assert "required arguments were not provided" in result.stderr
    assert "--quality <QUALITY>" in result.stderr
    assert "--lossless" in result.stderr


def test_lossless_png_writes_parseable_output(tmp_path):
    sample = copy_sample(tmp_path, "p0.png")
    out_dir = tmp_path / "out"
    result = run_cli("--lossless", "-o", out_dir, sample)
    output = out_dir / "p0.png"
    assert result.returncode == 0
    assert "Compressed 1 files (1 success, 0 skipped, 0 errors)" in result.stdout
    assert output.is_file()
    with Image.open(sample) as original, Image.open(output) as compressed:
        assert compressed.format == "PNG"
        assert compressed.size == original.size


def test_png_to_jpeg_conversion_writes_jpeg_output(tmp_path):
    sample = copy_sample(tmp_path, "p0.png")
    out_dir = tmp_path / "out"
    result = run_cli("-q", "80", "--format", "jpeg", "-o", out_dir, sample)
    output = out_dir / "p0.jpg"
    assert result.returncode == 0
    assert "Compressed 1 files (1 success, 0 skipped, 0 errors)" in result.stdout
    assert output.is_file()
    with Image.open(output) as converted:
        assert converted.format == "JPEG"
        assert converted.size[0] > 0
        assert converted.size[1] > 0


def test_resize_width_changes_image_dimensions(tmp_path):
    sample = copy_sample(tmp_path, "p0.png")
    out_dir = tmp_path / "out"
    result = run_cli("--lossless", "--width", "20", "-o", out_dir, sample)
    output = out_dir / "p0.png"
    assert result.returncode == 0
    assert output.is_file()
    with Image.open(output) as resized:
        assert resized.size[0] == 20
        assert resized.size[1] > 0


def test_dry_run_reports_work_without_writing_output(tmp_path):
    sample = copy_sample(tmp_path, "p0.png")
    out_dir = tmp_path / "out"
    result = run_cli("--lossless", "--dry-run", "-o", out_dir, sample)
    assert result.returncode == 0
    assert "Compressed 1 files (1 success, 0 skipped, 0 errors)" in result.stdout
    assert not out_dir.exists()


def test_recursive_keep_structure_preserves_nested_paths(tmp_path):
    source_tree = tmp_path / "input"
    shutil.copytree(FIXTURES, source_tree)
    out_dir = tmp_path / "out"
    result = run_cli("--lossless", "-R", "-S", "-o", out_dir, source_tree)
    nested_output = out_dir / "level_1_0" / "level_2_0" / "p2.png"
    assert result.returncode == 0
    assert "Compressed 7 files (7 success, 0 skipped, 0 errors)" in result.stdout
    assert nested_output.is_file()
    with Image.open(nested_output) as image:
        assert image.format == "PNG"


def test_quiet_mode_suppresses_stdout_but_writes_file(tmp_path):
    sample = copy_sample(tmp_path, "j0.JPG")
    out_dir = tmp_path / "out"
    result = run_cli("--lossless", "--quiet", "-o", out_dir, sample)
    output = out_dir / "j0.JPG"
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert output.is_file()
"""


# ---- official_tests.py ----

import re  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402
from typing import Any  # noqa: E402

DEFAULT_PROGRAMBENCH_TESTS_DIR = Path("ProgramBench/src/programbench/data/tasks")
DEFAULT_OFFICIAL_TESTS_BASE_URL = (
    "https://huggingface.co/datasets/programbench/ProgramBench-Tests/resolve/main"
)
TEST_DEF_RE = re.compile(r"(^|\n)\s*def\s+test_[a-zA-Z0-9_]+\s*\(")
FLAG_RE = re.compile(r"(?<!\w)--?[a-zA-Z][a-zA-Z0-9-]*")


def import_programbench_tests(
    *,
    instance_id: str,
    branches_dir: Path,
    tests_json_path: Path,
    local_tasks_dir: Path | None = None,
    official_tests_base_url: str | None = None,
) -> dict[str, Any]:
    """Copy ProgramBench official tests for explicit replay/diagnostic runs."""
    task_dir = _find_task_dir(instance_id, local_tasks_dir or DEFAULT_PROGRAMBENCH_TESTS_DIR)
    if task_dir is None:
        raise FileNotFoundError(f"ProgramBench metadata not found for {instance_id}")
    source_tests_json = task_dir / "tests.json"
    if not source_tests_json.is_file():
        raise FileNotFoundError(f"missing official tests.json: {source_tests_json}")

    metadata = json.loads(source_tests_json.read_text())
    branches = sorted(metadata.get("branches", {}).keys())
    if not branches:
        raise ValueError(f"official tests.json has no branches for {instance_id}")

    if branches_dir.exists():
        shutil.rmtree(branches_dir)
    branches_dir.mkdir(parents=True, exist_ok=True)
    tests_json_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_tests_json, tests_json_path)

    analyses = {}
    for branch in branches:
        archive = _resolve_archive(
            instance_id=instance_id,
            branch=branch,
            task_dir=task_dir,
            base_url=official_tests_base_url or DEFAULT_OFFICIAL_TESTS_BASE_URL,
            cache_dir=branches_dir.parent / ".official-cache",
        )
        target = branches_dir / f"{branch}.tar.gz"
        if archive.resolve() != target.resolve():
            shutil.copy2(archive, target)
        analyses[branch] = analyze_test_archive(target)

    official_test_count = sum(
        len(item.get("tests", [])) for item in metadata.get("branches", {}).values()
    )
    ignored_test_count = sum(
        len(item.get("ignored_tests", [])) for item in metadata.get("branches", {}).values()
    )
    coverage_categories = sorted(
        {category for analysis in analyses.values() for category in analysis["coverage_categories"]}
    )
    fixture_paths = sorted(
        {fixture for analysis in analyses.values() for fixture in analysis["fixtures"]}
    )
    fixture_count = len(fixture_paths)
    manifest = {
        "status": "generated",
        "strategy": "programbench-replay",
        "programbench_replay": True,
        "branches": branches,
        "test_count": official_test_count,
        "official_branch_count": len(branches),
        "official_test_count": official_test_count,
        "ignored_test_count": ignored_test_count,
        "coverage_categories": coverage_categories,
        "fixture_count": fixture_count,
        "fixtures": fixture_paths,
        "archive_analysis": analyses,
        "coverage": {"status": "official", "categories": coverage_categories},
    }
    (tests_json_path.parent / "test_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True)
    )
    return manifest


def analyze_test_archive(archive: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        safe_extract_archive(archive, root)
        test_files = sorted((root / "eval" / "tests").glob("test_*.py"))
        fixture_files = [
            path
            for path in root.rglob("*")
            if path.is_file() and _is_fixture_path(path.relative_to(root))
        ]
        flags: set[str] = set()
        categories: set[str] = set()
        test_defs = 0
        assertion_patterns: set[str] = set()
        for test_file in test_files:
            text = test_file.read_text(errors="ignore")
            test_defs += _count_pytest_defs(text)
            flags.update(FLAG_RE.findall(text))
            categories.add(_coverage_category(test_file.stem))
            if "assert" in text:
                assertion_patterns.add("assert")
            if "returncode" in text:
                assertion_patterns.add("returncode")
            if ".exists()" in text or "os.path.exists" in text:
                assertion_patterns.add("file-exists")
            if "stat().st_size" in text or "getsize" in text:
                assertion_patterns.add("file-size")
            if "PIL" in text or "Image.open" in text:
                assertion_patterns.add("image-parse")
        return {
            "test_files": len(test_files),
            "test_defs": test_defs,
            "fixtures": sorted(str(path.relative_to(root)) for path in fixture_files),
            "fixture_count": len(fixture_files),
            "flags": sorted(flags),
            "coverage_categories": sorted(categories),
            "assertion_patterns": sorted(assertion_patterns),
            "has_eval_run": (root / "eval" / "run.sh").is_file(),
        }


def extract_official_fixtures(branches_dir: Path, assets_dir: Path) -> dict[str, Any]:
    assets_dir.mkdir(parents=True, exist_ok=True)
    included: set[str] = set()
    for archive in sorted(branches_dir.glob("*.tar.gz")):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            safe_extract_archive(archive, root)
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(root)
                if not _is_fixture_path(rel):
                    continue
                out = assets_dir / rel
                if not out.exists():
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, out)
                included.add(str(rel))
    manifest = {"included": sorted(included), "source": "programbench-replay-archives"}
    (assets_dir / "official_fixtures_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True)
    )
    return manifest


def _find_task_dir(instance_id: str, local_tasks_dir: Path) -> Path | None:
    direct = local_tasks_dir / instance_id
    if direct.is_dir():
        return direct
    if local_tasks_dir.is_dir():
        matches = sorted(local_tasks_dir.glob(f"{instance_id}*"))
        for match in matches:
            if (match / "tests.json").is_file():
                return match
    return None


def _is_fixture_path(rel: Path) -> bool:
    return bool(rel.parts) and rel.parts[0] in {"samples", "fixtures", "testdata"}


def _resolve_archive(
    *,
    instance_id: str,
    branch: str,
    task_dir: Path,
    base_url: str,
    cache_dir: Path,
) -> Path:
    for candidate in (
        task_dir / "tests" / f"{branch}.tar.gz",
        task_dir / f"{branch}.tar.gz",
    ):
        if candidate.is_file():
            return candidate
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{branch}.tar.gz"
    if target.is_file():
        return target
    quoted_instance = urllib.parse.quote(instance_id, safe="")
    quoted_branch = urllib.parse.quote(branch, safe="")
    url = f"{base_url.rstrip('/')}/{quoted_instance}/tests/{quoted_branch}.tar.gz"
    urllib.request.urlretrieve(url, target)
    return target


def _count_pytest_defs(text: str) -> int:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return len(TEST_DEF_RE.findall(text))
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    )


def _coverage_category(stem: str) -> str:
    name = stem.removeprefix("test_")
    return name or "unknown"
