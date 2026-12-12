# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes reverse test_artifacts."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import tarfile
import tempfile
import uuid
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.config import public_agent_metadata
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import safe_extract_archive
from repo2rlenv.pipelines.recipes.programgen.engine.models import CreateConfig
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
    _write_deterministic_tar_gz,
    validate_branch,
)

_TEST_NOT_FOUND = object()


def _programbench_tests_json_from_agent_branch_dict(data: dict) -> dict:
    branches: dict[str, dict] = {}
    raw_branches = data.get("branches", {})
    if not isinstance(raw_branches, dict):
        return {"branches": branches}
    for branch_name, raw_branch in raw_branches.items():
        if not isinstance(raw_branch, dict):
            continue
        branch_key = str(branch_name)
        branch = dict(raw_branch)
        branch["tests"] = [
            test_id
            for test_id in (
                _agent_branch_list_test_id(test, branch_key) for test in raw_branch.get("tests", [])
            )
            if test_id
        ]
        ignored_tests = raw_branch.get("ignored_tests", [])
        branch["ignored_tests"] = list(ignored_tests) if isinstance(ignored_tests, list) else []
        branches[branch_key] = branch
    normalized = dict(data)
    normalized["branches"] = branches
    return normalized


def _programbench_tests_json_from_agent_branch_list(data: dict) -> dict:
    branches: dict[str, dict] = {}
    for item in data.get("branches", []):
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
            test_id = _agent_branch_list_test_id(test, str(branch_name))
            if test_id:
                branch["tests"].append(test_id)
        ignored_tests = item.get("ignored_tests", [])
        if isinstance(ignored_tests, list):
            branch["ignored_tests"].extend(ignored_tests)
    return {"branches": branches}


def _agent_branch_list_test_id(item: object, branch_name: str) -> str | None:
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
        catalog_test_id,
    )

    return catalog_test_id(item, branch_name)


def _programbench_tests_json_from_agent_catalog(
    data: dict, source_branches: Path | None = None
) -> dict:
    branches: dict[str, dict] = {}
    for item in data.get("tests", []):
        if not isinstance(item, dict):
            continue
        branch_name = item.get("branch") or _branch_from_agent_test_id(item.get("id"))
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
            catalog_test_id,
        )

        explicit = str(item.get("id") or "").removeprefix(str(branch_name) + "/")
        if branch_name and explicit.startswith(("eval.tests.", "tests.", "eval/tests/", "tests/")):
            test_id = catalog_test_id(item, str(branch_name))
            branch = branches.setdefault(
                str(branch_name),
                {
                    "ignored": False,
                    "ignore_reason": "",
                    "tests": [],
                    "ignored_tests": [],
                },
            )
            branch["tests"].append(test_id)
            continue
        test_name = item.get("test")
        file_name = item.get("file")
        class_name = item.get("class")
        if source_branches is not None and branch_name:
            inferred = _infer_agent_catalog_test_fields(item, source_branches, str(branch_name))
            file_name = file_name or inferred.get("file")
            test_name = test_name or inferred.get("test")
            class_name = class_name or inferred.get("class")
        test_name, class_name = _normalize_agent_catalog_test_name(test_name, class_name)
        if not branch_name or not test_name or not file_name:
            continue
        test_id = catalog_test_id(
            {
                "file": file_name,
                "test": item.get("test") or test_name,
                "class": class_name,
            },
            str(branch_name),
        )
        branch = branches.setdefault(
            str(branch_name),
            {"ignored": False, "ignore_reason": "", "tests": [], "ignored_tests": []},
        )
        branch["tests"].append(test_id)
    return {"branches": branches}


def _branch_from_agent_test_id(raw_id: object) -> str | None:
    if not raw_id:
        return None
    text = str(raw_id)
    if "/" not in text:
        return None
    branch_name, _ = text.split("/", 1)
    return branch_name or None


def _infer_agent_catalog_test_fields(item: dict, source_branches: Path, branch_name: str) -> dict:
    raw_id = str(item.get("id") or "")
    suffix = raw_id.split("/", 1)[1] if "/" in raw_id else raw_id
    test_name = item.get("test")
    class_name = item.get("class")
    file_name = item.get("file")
    if not test_name:
        parsed_class, parsed_test = _parse_agent_test_id_suffix(suffix)
        test_name = parsed_test
        class_name = class_name or parsed_class
    test_name, class_name = _normalize_agent_catalog_test_name(test_name, class_name)
    if not file_name and test_name:
        located = _locate_agent_test_file(
            source_branches,
            branch_name,
            str(test_name),
            str(class_name) if class_name else None,
        )
        if located is not None:
            file_name, located_class = located
            class_name = class_name or located_class
    result = {"file": file_name, "test": test_name}
    if class_name:
        result["class"] = class_name
    return result


def _normalize_agent_catalog_test_name(
    test_name: object, class_name: object
) -> tuple[object, object]:
    if not test_name:
        return test_name, class_name
    parsed_class, parsed_test = _parse_agent_test_id_suffix(str(test_name))
    if not parsed_test:
        return test_name, class_name
    return parsed_test, class_name or parsed_class


def _parse_agent_test_id_suffix(suffix: str) -> tuple[str | None, str | None]:
    if "::" in suffix:
        parts = [part for part in suffix.split("::") if part]
        if not parts:
            return None, None
        test_name = parts[-1]
        class_name = None
        if len(parts) >= 2:
            raw_class_candidate = parts[-2]
            if not raw_class_candidate.endswith(".py") and not raw_class_candidate.startswith(
                "test_"
            ):
                class_candidate = raw_class_candidate.rsplit(".", 1)[-1]
                if class_candidate:
                    class_name = class_candidate
        return class_name, test_name or None
    parts = [part for part in suffix.split(".") if part]
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].startswith("test_"):
            class_name = parts[index - 1] if index > 0 and parts[index - 1][:1].isupper() else None
            return class_name, parts[index]
    return None, None


def _locate_agent_test_file(
    source_branches: Path,
    branch_name: str,
    test_name: str,
    class_name: str | None,
) -> tuple[str, str | None] | None:
    branch_src = source_branches / branch_name
    for tests_root in (branch_src / "eval" / "tests", branch_src / "tests", branch_src):
        if not tests_root.is_dir():
            continue
        for path in sorted(tests_root.glob("test_*.py")):
            located_class = _python_file_defines_test(path, test_name, class_name)
            if located_class is not _TEST_NOT_FOUND:
                return path.name, located_class
    return None


def _python_file_defines_test(path: Path, test_name: str, class_name: str | None) -> object:
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError):
        return _TEST_NOT_FOUND
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == test_name
            and class_name is None
        ):
            return None
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if (
                    isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name == test_name
                ) and (class_name is None or class_name == node.name):
                    return node.name
    return _TEST_NOT_FOUND


def _agent_test_artifacts_are_valid(tests_json: Path, branches_dir: Path) -> bool:
    try:
        data = json.loads(tests_json.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    branches = data.get("branches", {})
    if not isinstance(branches, dict) or not branches:
        return False
    for branch_name, branch in branches.items():
        if not isinstance(branch, dict):
            return False
        archive = branches_dir / f"{branch_name}.tar.gz"
        if not archive.is_file():
            return False
        if not _branch_archive_has_pytest_shape(archive):
            return False
        if not isinstance(branch.get("tests", []), list):
            return False
    return True


def _branch_archive_has_pytest_shape(archive: Path) -> bool:
    import tarfile

    try:
        with tarfile.open(archive, "r:gz") as tf:
            names = set(tf.getnames())
    except (OSError, tarfile.TarError):
        return False
    if _archive_names_have_pytest_shape(names, "eval"):
        return True
    prefixes = sorted({name.split("/", 1)[0] for name in names if "/" in name})
    return any(_archive_names_have_pytest_shape(names, f"{prefix}/eval") for prefix in prefixes)


def _archive_names_have_pytest_shape(names: set[str], eval_prefix: str) -> bool:
    has_run = f"{eval_prefix}/run.sh" in names
    has_test = any(
        name.startswith(f"{eval_prefix}/tests/test_") and name.endswith(".py") for name in names
    )
    return has_run and has_test


def _agent_declared_count(value: object) -> int | None:
    """Read diagnostic declarations, never an effective/validated test count."""
    if isinstance(value, list):
        return len(value)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        return int(value.strip())
    return None


def _agent_tests_summary(manifest: dict) -> dict:
    declared_anomalies = manifest.get("agent_metadata_anomalies")
    anomalies = dict(declared_anomalies) if isinstance(declared_anomalies, dict) else {}

    def list_field(key: str, value: object) -> list:
        if isinstance(value, list):
            return value
        # Keep the declaration without inventing IDs, categories or fixtures.
        anomalies[key] = value
        return []

    lists = {
        key: list_field(key, manifest.get(key, []))
        for key in (
            "generated_tests",
            "harvested_tests",
            "ignored_tests",
            "flagged_tests",
            "discarded_tests",
            "coverage_categories",
        )
    }
    fixture_manifest = manifest.get("fixture_manifest") or {
        "included": manifest.get("fixtures", []),
        "missing": [],
    }
    if not isinstance(fixture_manifest, dict):
        anomalies["fixture_manifest"] = fixture_manifest
        fixture_manifest = {}
    fixture_manifest = dict(fixture_manifest)
    for key in ("included", "missing"):
        fixture_manifest[key] = list_field(f"fixture_manifest.{key}", fixture_manifest.get(key, []))
    coverage = manifest.get("coverage", {"status": "unavailable"})
    if not isinstance(coverage, dict):
        anomalies["coverage"] = coverage
        coverage = {"status": "unavailable"}
    summary = {
        **lists,
        "generated_test_count": _agent_declared_count(manifest.get("generated_tests")) or 0,
        "harvested_test_count": _agent_declared_count(manifest.get("harvested_tests")) or 0,
        "ignored_test_count": _agent_declared_count(manifest.get("ignored_tests")) or 0,
        "fixture_manifest": fixture_manifest,
        "fixture_count": len(fixture_manifest["included"]),
        "coverage": coverage,
        "known_limitations": manifest.get("known_limitations", ""),
    }
    if anomalies:
        summary["agent_metadata_anomalies"] = anomalies
    for key in ("tests_json", "branches_dir"):
        if manifest.get(key):
            summary[key] = manifest[key]
    return summary


def lint_pytest_file(path: Path) -> dict:
    text = path.read_text(errors="ignore")
    findings: list[dict] = []
    severe_kinds = {
        "syntax-error",
        "no-assertions",
        "trivial-assertion",
        "exit-code-only",
    }
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return {
            "path": str(path),
            "passed": False,
            "findings": [{"kind": "syntax-error", "line": exc.lineno}],
        }

    asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    if not asserts:
        findings.append({"kind": "no-assertions", "line": 0})
    for node in asserts:
        expr = ast.unparse(node.test) if hasattr(ast, "unparse") else ""
        if expr in {"True", "proc", "result"}:
            findings.append({"kind": "trivial-assertion", "line": node.lineno, "expr": expr})
        if "returncode" in expr and len(asserts) == 1:
            findings.append({"kind": "exit-code-only", "line": node.lineno, "expr": expr})
        if " or " in expr:
            findings.append({"kind": "disjunctive-assertion", "line": node.lineno, "expr": expr})
        if " in " in expr:
            constants = [
                n.value
                for n in ast.walk(node)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ]
            if any(0 < len(value) <= 3 for value in constants):
                findings.append({"kind": "short-substring", "line": node.lineno, "expr": expr})
    has_severe = any(finding.get("kind") in severe_kinds for finding in findings)
    return {"path": str(path), "passed": not has_severe, "findings": findings}


def lint_tests_dir(path: Path) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    reports = [lint_pytest_file(test) for test in sorted(path.rglob("test_*.py"))]
    passed = sum(1 for report in reports if report["passed"])
    result = {
        "passed": passed,
        "total": len(reports),
        "pass_rate": passed / len(reports) if reports else 0.0,
        "reports": reports,
    }
    (path / "assertion_lint.json").write_text(json.dumps(result, indent=2, sort_keys=True))
    return result


def lint_branch_archives(branches_dir: Path) -> dict:
    reports = []
    for archive in sorted(branches_dir.glob("*.tar.gz")):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            safe_extract_archive(archive, root)
            archive_report = lint_tests_dir(root / "eval" / "tests")
            archive_report["branch"] = archive.name.removesuffix(".tar.gz")
            reports.append(archive_report)
    total_files = sum(report["total"] for report in reports)
    passed_files = sum(int(report["pass_rate"] * report["total"]) for report in reports)
    return {
        "passed": total_files > 0 and all(report["passed"] for report in reports),
        "total": total_files,
        "pass_rate": passed_files / total_files if total_files else 0.0,
        "branches": reports,
    }


def write_quality_report(
    *,
    path: Path,
    build_success: bool,
    test_count: int,
    assertion_lint: dict | None,
    docs_manifest: dict | None,
    dummy_validation: dict | None = None,
    coverage: dict | None = None,
    min_tests: int | None = None,
    min_coverage_categories: int = 4,
    layout_validation: dict | None = None,
    harbor_validation: dict | None = None,
    generated_tests: dict | None = None,
) -> dict:
    lint_pass_rate = (assertion_lint or {}).get("pass_rate", 0.0)
    docs_sanitized = bool(
        docs_manifest
        and (docs_manifest.get("included") or docs_manifest.get("generated_from_help"))
    )
    leak_scan_pass = (
        True if docs_manifest is None else bool(docs_manifest.get("leak_scan_pass", True))
    )
    dummy_ok = True if dummy_validation is None else _dummy_validation_ok(dummy_validation)
    gold_ok = True if dummy_validation is None else bool(dummy_validation.get("gold_passed", False))
    branch_ok = (
        True
        if dummy_validation is None
        # A validation payload must explicitly opt in to publication.  Falling
        # back to ``gold_ok`` lets legacy/malformed payloads bypass the branch
        # completeness gate (for example, missing rerun or archive metadata).
        else bool(dummy_validation.get("branch_publishable", False))
    )
    branch_rejections = {
        str(name): str(report.get("rejection_reason"))
        for name, report in (dummy_validation or {}).get("branches", {}).items()
        if isinstance(report, dict) and report.get("rejection_reason")
    }
    min_tests_ok = test_count >= (min_tests or 1)
    # harbor_validation is accepted only as a compatibility input for old
    # callers/artifacts. The check performed here is a deterministic task-layout
    # contract, not an executed Harbor trial, so new reports name it honestly.
    if layout_validation is None and harbor_validation is not None:
        layout_validation = harbor_validation
    layout_ok = True if layout_validation is None else bool(layout_validation.get("passed", False))
    generated_tests = generated_tests or {}
    strategy = generated_tests.get("strategy", "unknown")
    test_generation_source = generated_tests.get("test_generation_source")
    fallback_strategy = strategy in {
        "smoke-fallback",
        "agent-with-smoke-fallback",
        "deterministic-behavior-fallback",
        "dry-run",
        "unknown",
        "agent-required",
    }
    sdk_health_ok = bool((generated_tests.get("sdk_health_check") or {}).get("passed"))
    category_ok = len(generated_tests.get("coverage_categories", [])) >= int(
        min_coverage_categories
    )
    strategy_ok = (
        strategy in {"agent", "agent-revised"}
        and test_generation_source == "claude-code-sdk"
        and sdk_health_ok
        and bool(generated_tests.get("training_eligible", True))
        and not fallback_strategy
        and category_ok
    )
    non_docs_pass = (
        build_success
        and min_tests_ok
        and lint_pass_rate >= 0.9
        and dummy_ok
        and gold_ok
        and branch_ok
        and layout_ok
        and strategy_ok
    )
    recommended = non_docs_pass and docs_sanitized and leak_scan_pass
    report = {
        "build_success": build_success,
        "gold_tests_pass": gold_ok,
        "branch_publishable": branch_ok,
        "branch_rejections": branch_rejections,
        "dummy_tests_fail": dummy_ok,
        "test_count": test_count,
        "min_tests": min_tests or 1,
        "min_coverage_categories": int(min_coverage_categories),
        "min_tests_pass": min_tests_ok,
        "generation_strategy": strategy,
        "test_generation_source": test_generation_source or "unknown",
        "agent_provenance": public_agent_metadata(generated_tests).get("agent_provenance"),
        "sdk_health_check_pass": sdk_health_ok,
        "training_eligible": bool(generated_tests.get("training_eligible", False)),
        "generated_test_count": int(generated_tests.get("generated_test_count", 0)),
        "harvested_test_count": int(generated_tests.get("harvested_test_count", 0)),
        "ignored_test_count": int(generated_tests.get("ignored_test_count", 0)),
        "flagged_test_count": len(generated_tests.get("flagged_tests", [])),
        "discarded_test_count": len(generated_tests.get("discarded_tests", [])),
        "coverage_status": (coverage or {}).get("status", "unavailable"),
        "coverage_percent": (coverage or {}).get("percent"),
        "coverage_categories": generated_tests.get("coverage_categories", []),
        "assertion_lint_pass_rate": lint_pass_rate,
        "docs_sanitized": docs_sanitized,
        "cleanroom_leak_scan_pass": leak_scan_pass,
        "layout_validation": layout_validation
        or {
            "passed": True,
            "phase": "not-applicable",
        },
        "fixture_count": int(generated_tests.get("fixture_count", 0)),
        "recommended_for_training": recommended,
        "documentation_repairable": non_docs_pass and not recommended,
    }
    if fallback_strategy or test_generation_source == "fallback":
        report["rejection_reason"] = "fallback-tests-are-debug-only"
    elif not leak_scan_pass:
        report["rejection_reason"] = "cleanroom-documentation-leak-scan-failed"
    elif not docs_sanitized:
        report["rejection_reason"] = "cleanroom-usage-documentation-missing"
    elif not recommended:
        report["rejection_reason"] = generated_tests.get(
            "rejection_reason", "agent-test-generation-unavailable-or-low-quality"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True))
    return report


def _dummy_validation_ok(validation: dict) -> bool:
    if bool(validation.get("dummy_failed", False)):
        return True
    active_reports = [
        report
        for report in (validation.get("branches") or {}).values()
        if int(report.get("active_tests") or 0) > 0
    ]
    if not active_reports:
        return False
    for report in active_reports:
        if bool(report.get("dummy_failed", False)):
            continue
        if not _branch_report_only_failed_pruned_dummy_tests(report):
            return False
    return True


def _branch_report_only_failed_pruned_dummy_tests(report: dict) -> bool:
    if int(report.get("active_tests") or 0) >= int(report.get("expected_tests") or 0):
        return False
    for item in report.get("ignored_tests") or []:
        for reason in item.get("reasons") or []:
            if reason.get("id") == "dummy_pass":
                return True
    return False


def _required_agent_tests(config: CreateConfig) -> int:
    if config.tests.min_tests is not None:
        return int(config.tests.min_tests)
    if config.tests.min_agent_tests is not None:
        return int(config.tests.min_agent_tests)
    return 50


def _agent_tests_meet_gate(config: CreateConfig, manifest: dict) -> bool:
    validation = manifest.get("dummy_validation") or {}
    lint_report = manifest.get("assertion_lint") or {}
    return (
        manifest.get("test_generation_source") == "claude-code-sdk"
        and bool((manifest.get("sdk_health_check") or {}).get("passed"))
        and int(manifest.get("test_count", 0)) >= _required_agent_tests(config)
        and bool(validation.get("gold_passed", False))
        # Validation is an explicit allow-list.  Missing the field must never
        # turn an unvalidated artifact into a publishable one.
        and bool(validation.get("branch_publishable", False))
        and _agent_dummy_gate_passed(validation)
        and float(lint_report.get("pass_rate", 0.0)) >= 0.9
        and len(manifest.get("coverage_categories", []))
        >= int(config.tests.min_coverage_categories)
    )


def _agent_dummy_gate_passed(validation: dict) -> bool:
    if bool(validation.get("dummy_failed", False)):
        return True
    active_reports = [
        report
        for report in (validation.get("branches") or {}).values()
        if int(report.get("active_tests") or 0) > 0
    ]
    if not active_reports:
        return False
    for report in active_reports:
        if bool(report.get("dummy_failed", False)):
            continue
        if not _branch_report_pruned_dummy_passes(report):
            return False
    return True


def _branch_report_pruned_dummy_passes(report: dict) -> bool:
    if int(report.get("active_tests") or 0) >= int(report.get("expected_tests") or 0):
        return False
    for item in report.get("ignored_tests") or []:
        for reason in item.get("reasons") or []:
            if reason.get("id") == "dummy_pass":
                return True
    return False


def _test_generation_rejection_reason(config: CreateConfig, manifest: dict) -> str:
    if manifest.get("test_generation_source") == "fallback":
        return "fallback-tests-are-debug-only"
    validation_reason = str(manifest.get("last_validation_rejection_reason") or "").strip()
    if validation_reason:
        return validation_reason
    if agent_reason := _agent_failure_rejection_reason(str(manifest.get("last_agent_error") or "")):
        return agent_reason
    if not bool((manifest.get("sdk_health_check") or {}).get("passed")):
        health = manifest.get("sdk_health_check") or {}
        error = str(health.get("error") or "")
        coverage = manifest.get("coverage") if isinstance(manifest.get("coverage"), dict) else {}
        if (
            coverage.get("status") == "reference-executable-unusable"
            or "reference-executable-unusable" in error
        ):
            return f"reference-executable-unusable: {error or 'gold executable is not usable'}"
        lowered_error = error.lower()
        if "prompt is too long" in lowered_error or (
            "context" in lowered_error and "too long" in lowered_error
        ):
            return f"agent-context-too-large: {error or 'SDK health check exceeded the model context limit'}"
        if bool(health.get("retryable_api_error")):
            return f"agent-api-unavailable: {error or 'SDK health check failed'}"
        status_code = health.get("status_code")
        if status_code or "http 5" in error.lower() or "503" in error:
            return f"agent-test-generation-unavailable-or-low-quality: {error}"
        return "agent-test-generation-unavailable-or-low-quality"
    validation = manifest.get("dummy_validation") or {}
    if any(
        "test-catalog-id-mismatch" in str(report.get("rejection_reason", ""))
        for report in (validation.get("branches") or {}).values()
        if isinstance(report, dict)
    ):
        return "test-catalog-id-mismatch"
    if int(manifest.get("test_count", 0)) < _required_agent_tests(config):
        return "agent-test-count-below-threshold"
    coverage_count = len(manifest.get("coverage_categories", []) or [])
    min_coverage = int(config.tests.min_coverage_categories)
    if coverage_count < min_coverage:
        return f"agent-coverage-categories-below-threshold ({coverage_count} < {min_coverage})"
    return "agent-test-generation-unavailable-or-low-quality"


def _agent_failure_rejection_reason(error: str) -> str | None:
    text = str(error or "").strip()
    lowered = text.lower()
    if not lowered:
        return None
    if "agent-behavior-surface-exhausted" in lowered or "behavior_surface_exhausted" in lowered:
        return f"agent-behavior-surface-exhausted: {text}"
    if any(
        marker in lowered
        for marker in (
            "authentication_failed",
            "not logged in",
            "please run /login",
            "apikeysource: none",
        )
    ):
        return f"agent-authentication-failed: {text}"
    if "user has been banned" in lowered:
        return f"agent-test-generation-unavailable-or-low-quality: {text}"
    if any(
        marker in lowered for marker in ("too many requests", "rate limit", "rate_limit", "429")
    ):
        return f"agent-test-generation-unavailable-or-low-quality: {text}"
    if any(
        marker in lowered
        for marker in (
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "status=500",
            "status=502",
            "status=503",
            "status=504",
        )
    ):
        return f"agent-test-generation-unavailable-or-low-quality: {text}"
    if any(
        marker in lowered
        for marker in (
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "overloaded_error",
            "temporarily unavailable",
            "no available oauth accounts",
            "non-streaming requests are not allowed",
            "requirestream",
            "requires passthrough prompt placeholder cwd",
            "passthrough prompt placeholder cwd",
            "prompt is too long",
            "context length",
        )
    ):
        return f"agent-test-generation-unavailable-or-low-quality: {text}"
    if ("timed out" in lowered or "timeout" in lowered) and any(
        marker in lowered for marker in ("anthropic", "claude", "litellm", "api")
    ):
        return f"agent-test-generation-unavailable-or-low-quality: {text}"
    return None


def _count_tests(tests_json: Path) -> int:
    data = json.loads(tests_json.read_text())
    return sum(len(branch.get("tests", [])) for branch in data.get("branches", {}).values())


def _branch_names(tests_json: Path) -> list[str]:
    data = json.loads(tests_json.read_text())
    return sorted(data.get("branches", {}).keys())


def _active_coverage_categories(
    tests_json: Path, validation: dict, declared_categories: object
) -> list[str]:
    categories = [str(item).strip() for item in (declared_categories or []) if str(item).strip()]
    if not categories:
        return []
    try:
        data = json.loads(tests_json.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    branches = data.get("branches", {}) if isinstance(data, dict) else {}
    reports = validation.get("branches", {}) if isinstance(validation, dict) else {}
    active_explicit_labels: list[str] = []
    active_name_labels: list[str] = []
    saw_explicit_category = False
    for branch_name, branch in branches.items():
        branch_data = branch if isinstance(branch, dict) else {}
        report = reports.get(branch_name) if isinstance(reports, dict) else None
        if isinstance(report, dict):
            is_active = int(report.get("active_tests") or 0) > 0
        else:
            is_active = bool(branch_data.get("tests"))
        if not is_active:
            continue
        explicit_category = branch_data.get("category") or branch_data.get("coverage_category")
        if explicit_category:
            saw_explicit_category = True
            active_explicit_labels.append(str(explicit_category))
        active_name_labels.append(str(branch_name))
        active_name_labels.extend(str(item) for item in branch_data.get("tests", []) if item)
    if saw_explicit_category:
        return sorted(
            {
                category
                for category in categories
                if _coverage_category_has_active_label(category, active_explicit_labels)
            }
        )
    matched = sorted(
        {
            category
            for category in categories
            if _coverage_category_has_active_label(category, active_name_labels)
        }
    )
    return matched or categories


def _coverage_category_has_active_label(category: str, active_labels: list[str]) -> bool:
    category_norm = _coverage_label_norm(category)
    category_tokens = set(re.findall(r"[a-z0-9]+", str(category).lower()))
    for label in active_labels:
        label_norm = _coverage_label_norm(label)
        if not label_norm:
            continue
        if category_norm and (category_norm in label_norm or label_norm in category_norm):
            return True
        label_tokens = set(re.findall(r"[a-z0-9]+", str(label).lower()))
        if category_tokens & label_tokens:
            return True
    return False


def _coverage_label_norm(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def _ignored_tests_from_tests_json(tests_json: Path) -> list[dict]:
    data = json.loads(tests_json.read_text())
    ignored = []
    for branch_name, branch in data.get("branches", {}).items():
        for item in branch.get("ignored_tests", []):
            if isinstance(item, dict):
                ignored.append({"branch": branch_name, **item})
    return ignored


def _validate_branches(
    branches_dir: Path,
    tests_json: Path,
    gold: Path | None,
    enabled: bool,
    *,
    execution_env: dict[str, str] | None = None,
) -> dict:
    if not enabled or gold is None:
        return {
            "enabled": enabled,
            "gold_passed": False,
            "dummy_failed": False,
            "branches": {},
        }
    branch_reports = {}
    for branch_name in _branch_names(tests_json):
        branch_reports[branch_name] = validate_branch(
            branch_tar=branches_dir / f"{branch_name}.tar.gz",
            tests_json_path=tests_json,
            gold_executable=gold,
            timeout=300,
            executable_env=execution_env,
        )
    # Every declared branch participates in the aggregate, including an empty
    # branch.  Filtering empty branches here would let a malformed/partial
    # artifact escape publication.
    all_reports = list(branch_reports.values())
    publishable_reports = [
        report for report in all_reports if bool(report.get("branch_publishable"))
    ]
    report = {
        "enabled": True,
        "gold_passed": bool(all_reports)
        and len(publishable_reports) == len(all_reports)
        and all(report.get("gold_complete_passed", False) for report in all_reports),
        "dummy_failed": bool(all_reports)
        and all(report.get("dummy_failed", False) for report in all_reports),
        "branch_publishable": bool(all_reports)
        and len(publishable_reports) == len(all_reports)
        and all(report.get("gold_complete_passed", False) for report in all_reports),
        "branches": branch_reports,
    }
    # Keep the complete evidence for rejected attempts, not just aggregate
    # counters. The next agent needs exact IDs, failures and dummy outcomes.
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import atomic_write_json

    atomic_write_json(tests_json.with_suffix(".validation.json"), report)
    return report


def _validation_discarded_tests(validation: dict) -> list[dict]:
    discarded = []
    for branch, report in validation.get("branches", {}).items():
        for item in report.get("ignored_tests", []):
            for reason in item.get("reasons", []):
                discarded.append(
                    {
                        "id": item.get("name", branch),
                        "branch": branch,
                        "reason": reason.get("id"),
                    }
                )
        if not report.get("gold_passed", False) and not report.get("ignored_tests"):
            discarded.append({"id": branch, "reason": "gold-fail"})
        elif not report.get("dummy_failed", False) and not report.get("ignored_tests"):
            discarded.append({"id": branch, "reason": "dummy-pass"})
    return discarded


def _merge_discarded_tests(existing: list[dict], generated: list[dict]) -> list[dict]:
    merged = list(existing)
    seen = {(item.get("id"), item.get("reason")) for item in merged if isinstance(item, dict)}
    for item in generated:
        key = (item.get("id"), item.get("reason"))
        if key not in seen:
            merged.append(item)
            seen.add(key)
    return merged


def _recover_existing_agent_tests(
    tests_dir: Path,
    manifest_path: Path,
    branches_dir: Path,
    tests_json: Path,
    required_tests: int | None = None,
) -> dict | None:
    recovery_root = tests_dir / ".agent_recovery"
    if recovery_root.exists():
        shutil.rmtree(recovery_root)
    try:
        for index, candidate_manifest in enumerate(
            _agent_recovery_manifest_paths(tests_dir, manifest_path), start=1
        ):
            staged_tests = recovery_root / f"manifest_{index}" / "tests.json"
            staged_branches = recovery_root / f"manifest_{index}" / "branches"
            recovered = _adopt_agent_tests(candidate_manifest, staged_branches, staged_tests)
            if recovered is not None and _recovered_agent_tests_meet_threshold(
                staged_tests, required_tests
            ):
                _publish_agent_test_artifacts(
                    staged_tests, staged_branches, branches_dir, tests_json
                )
                recovered["tests_json"] = str(tests_json)
                recovered["branches_dir"] = str(branches_dir)
                return recovered

        for index, partial_root in enumerate(_agent_partial_recovery_roots(tests_dir), start=1):
            staged_tests = recovery_root / f"partial_{index}" / "tests.json"
            staged_branches = recovery_root / f"partial_{index}" / "branches"
            recovered = _adopt_partial_agent_tests(partial_root, staged_branches, staged_tests)
            if recovered is not None and _recovered_agent_tests_meet_threshold(
                staged_tests, required_tests
            ):
                _publish_agent_test_artifacts(
                    staged_tests, staged_branches, branches_dir, tests_json
                )
                recovered["tests_json"] = str(tests_json)
                recovered["branches_dir"] = str(branches_dir)
                return recovered
        return None
    finally:
        shutil.rmtree(recovery_root, ignore_errors=True)


def _snapshot_agent_test_evidence(state) -> Path | None:
    """Freeze mutable test artifacts and transcripts before recovery or repair.

    A semantic inventory binds the exact catalog/archive/validation bytes, not
    merely the IDs. Failed recovery and reused agent paths must not erase them.
    Snapshots live outside tests/ so they are never candidates for adoption.
    """
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
        atomic_write_json,
        sha256_file,
    )

    roots = [
        path
        for path in [state.root / "tests", *sorted(state.logs_dir.glob("test_agent_*"))]
        if path.exists() or path.is_symlink()
    ]
    if not roots:
        return None

    def inventory():
        entries = {}
        for root in roots:
            paths = (
                [root, *sorted(root.rglob("*"))]
                if root.is_dir() and not root.is_symlink()
                else [root]
            )
            for path in paths:
                name = path.relative_to(state.root).as_posix()
                info = path.lstat()
                row = {"mode": info.st_mode & 0o777}
                if path.is_symlink():
                    row.update(kind="symlink", target=os.readlink(path))
                elif path.is_file():
                    row.update(kind="file", bytes=info.st_size, sha256=sha256_file(path))
                elif path.is_dir():
                    row.update(kind="directory")
                else:
                    raise ValueError(f"unsupported test evidence: {path}")
                entries[name] = row
        return entries

    entries = inventory()
    directory = state.root / "test-evidence-history"
    directory.mkdir(exist_ok=True)
    archive_path = directory / (uuid.uuid4().hex + ".tar.gz")
    with tarfile.open(archive_path, "x:gz") as archive:
        for name, row in sorted(entries.items()):
            info = tarfile.TarInfo(name)
            info.mode = row["mode"]
            if row["kind"] == "file":
                info.size = row["bytes"]
                with (state.root / name).open("rb") as stream:
                    archive.addfile(info, stream)
            else:
                info.type = tarfile.SYMTYPE if row["kind"] == "symlink" else tarfile.DIRTYPE
                if row["kind"] == "symlink":
                    info.linkname = row["target"]
                archive.addfile(info)
    # Fail before any mutation if a live writer changed the captured inputs.
    if inventory() != entries:
        raise ValueError("test evidence changed while being preserved")
    with tarfile.open(archive_path) as archive:
        for member in archive:
            row = entries[member.name]
            if member.isfile():
                import hashlib

                stream = archive.extractfile(member)
                if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                    raise ValueError("test evidence snapshot differs from its source")
    atomic_write_json(
        archive_path.with_suffix(".json"),
        {
            "schema_version": "programgen.test-evidence-snapshot.v1",
            "source": str(state.root),
            "archive": archive_path.name,
            "archive_sha256": sha256_file(archive_path),
            "files": entries,
        },
    )
    return archive_path


def _recovered_agent_tests_meet_threshold(tests_json: Path, required_tests: int | None) -> bool:
    if required_tests is None:
        return True
    try:
        return _count_tests(tests_json) >= int(required_tests)
    except (OSError, json.JSONDecodeError):
        return False


def _agent_recovery_manifest_paths(tests_dir: Path, manifest_path: Path) -> list[Path]:
    paths: list[Path] = []
    if manifest_path.exists():
        paths.append(manifest_path)
    attempts_dir = tests_dir / "agent_attempts"
    if attempts_dir.is_dir():
        paths.extend(
            path for path in attempts_dir.glob("attempt_*/test_manifest.json") if path not in paths
        )
    return sorted(paths, key=lambda path: path.stat().st_mtime, reverse=True)


def _agent_partial_recovery_roots(tests_dir: Path) -> list[Path]:
    roots = [tests_dir]
    attempts_dir = tests_dir / "agent_attempts"
    if attempts_dir.is_dir():
        roots.extend(
            sorted(
                (path for path in attempts_dir.glob("attempt_*") if path.is_dir()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        )
    return sorted(
        roots,
        key=lambda path: (
            (path / "tests.json").stat().st_mtime_ns
            if (path / "tests.json").is_file()
            else path.stat().st_mtime_ns
        ),
        reverse=True,
    )


def _adopt_partial_agent_tests(
    tests_dir: Path, branches_dir: Path, tests_json: Path
) -> dict | None:
    source_tests = tests_dir / "tests.json"
    source_branches = tests_dir / "branches"
    if not source_tests.is_file() or not source_branches.is_dir():
        return None
    manifest = _partial_agent_tests_manifest(source_tests, source_branches)
    recovered = _adopt_agent_test_artifacts(
        manifest=manifest,
        manifest_path=tests_dir / "test_manifest.partial.json",
        source_tests=source_tests,
        source_branches=source_branches,
        branches_dir=branches_dir,
        tests_json=tests_json,
    )
    if recovered is not None:
        recovered["recovered_partial_agent_artifacts"] = True
    return recovered


def _partial_agent_tests_manifest(source_tests: Path, source_branches: Path) -> dict:
    generated_tests: list[str] = []
    coverage_categories: set[str] = set()
    try:
        data = json.loads(source_tests.read_text())
    except (OSError, json.JSONDecodeError):
        data = None
    items = (
        data if isinstance(data, list) else data.get("tests", []) if isinstance(data, dict) else []
    )
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            branch = item.get("branch") or _branch_from_agent_test_id(item.get("id"))
            test_name = item.get("test") or item.get("id") or item.get("name")
            if branch and test_name:
                generated_tests.append(f"{branch}/{test_name}")
            category = item.get("category")
            if category:
                coverage_categories.add(str(category))
    if isinstance(data, dict) and isinstance(data.get("branches"), dict):
        for branch_name, branch in data["branches"].items():
            if isinstance(branch, dict) and isinstance(branch.get("tests", []), list):
                for test_name in branch.get("tests", []):
                    generated_tests.append(f"{branch_name}/{test_name}")
    return {
        "tests_json": str(source_tests),
        "branches_dir": str(source_branches),
        "generated_tests": generated_tests,
        "harvested_tests": [],
        "ignored_tests": [],
        "flagged_tests": [],
        "discarded_tests": [],
        "coverage_categories": sorted(coverage_categories),
        "test_generation_source": "claude-code-sdk",
        "training_eligible": True,
        "fixture_manifest": {"included": [], "missing": []},
        "coverage": {"status": "recovered-partial"},
        "known_limitations": "Recovered from agent tests.json and branch archives because the final agent manifest was missing.",
    }


def _adopt_agent_tests(manifest_path: Path, branches_dir: Path, tests_json: Path) -> dict | None:
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    source_tests = _resolve_agent_artifact_path(manifest.get("tests_json"), manifest_path)
    source_branches = _resolve_agent_artifact_path(manifest.get("branches_dir"), manifest_path)
    if source_tests is None or source_branches is None:
        return None
    return _adopt_agent_test_artifacts(
        manifest=manifest,
        manifest_path=manifest_path,
        source_tests=source_tests,
        source_branches=source_branches,
        branches_dir=branches_dir,
        tests_json=tests_json,
    )


def _adopt_agent_test_artifacts(
    *,
    manifest: dict,
    manifest_path: Path,
    source_tests: Path,
    source_branches: Path,
    branches_dir: Path,
    tests_json: Path,
) -> dict | None:
    if not source_tests.is_file() or not source_branches.is_dir():
        return None
    try:
        prepared = _prepare_agent_test_artifacts(
            source_tests, source_branches, manifest_path.parent
        )
    except (OSError, shutil.Error):
        return None
    if prepared is None:
        return None
    source_tests, source_branches = prepared
    if not _agent_test_artifacts_are_valid(source_tests, source_branches):
        return None
    try:
        _publish_agent_test_artifacts(source_tests, source_branches, branches_dir, tests_json)
    except (OSError, shutil.Error):
        return None
    summary = _agent_tests_summary(manifest)
    summary["tests_json"] = str(tests_json)
    summary["branches_dir"] = str(branches_dir)
    return summary


def _publish_agent_test_artifacts(
    source_tests: Path, source_branches: Path, branches_dir: Path, tests_json: Path
) -> None:
    same_branches_dir = source_branches.resolve() == branches_dir.resolve()
    if same_branches_dir:
        branches_dir.mkdir(parents=True, exist_ok=True)
    else:
        if branches_dir.exists():
            shutil.rmtree(branches_dir)
        branches_dir.mkdir(parents=True, exist_ok=True)
    if source_tests.resolve() != tests_json.resolve():
        shutil.copy2(source_tests, tests_json)
    for branch_tar in sorted(source_branches.glob("*.tar.gz")):
        target = branches_dir / branch_tar.name
        if branch_tar.resolve() != target.resolve():
            shutil.copy2(branch_tar, target)
        _standardize_agent_branch_run_sh(target)


def _resolve_agent_artifact_path(raw_path: object, manifest_path: Path) -> Path | None:
    if not raw_path:
        return None
    path = Path(str(raw_path))
    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.append(manifest_path.parent / path)
        candidates.append(path)

    repo_root = _repo_root_for_agent_manifest(manifest_path)
    if repo_root is not None:
        if not path.is_absolute():
            candidates.append(repo_root / path)
        parts = path.parts
        for marker in (
            ("workspace", "Program-gen"),
            ("Program-gen",),
            ("pivot_production",),
        ):
            relative = _path_after_marker(parts, marker)
            if relative is not None:
                candidates.append(repo_root / relative)

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            return candidate
    return candidates[0] if candidates else path


def _repo_root_for_agent_manifest(manifest_path: Path) -> Path | None:
    path = manifest_path if manifest_path.is_absolute() else manifest_path.resolve()
    parts = path.parts
    if "pivot_production" in parts:
        index = parts.index("pivot_production")
        if index > 0:
            return Path(*parts[:index])
    for parent in (path.parent, *path.parents):
        if (parent / "src" / "programgen" / "pipeline.py").is_file():
            return parent
    return None


def _path_after_marker(parts: tuple[str, ...], marker: tuple[str, ...]) -> Path | None:
    for index in range(0, len(parts) - len(marker) + 1):
        if parts[index : index + len(marker)] == marker:
            relative_parts = parts[index + len(marker) :]
            if relative_parts:
                return Path(*relative_parts)
    return None


def _standardize_agent_branch_run_sh(branch_tar: Path) -> None:
    import tarfile
    import tempfile

    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            safe_extract_archive(branch_tar, root)
            eval_dir = _agent_archive_eval_dir(root)
            if not eval_dir.is_dir() or not (eval_dir / "tests").is_dir():
                return
            (eval_dir / "run.sh").write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                'cd "$(dirname "$0")/.."\n'
                "unset PYTEST_ADDOPTS\n"
                "python3 -m pytest eval/tests -q --junitxml=eval/results.xml\n"
            )
            (eval_dir / "run.sh").chmod(0o755)
            _remove_python_cache_files(root)
            extra_root = eval_dir.parent
            extra_entries = tuple(
                (child, child.name)
                for child in sorted(extra_root.iterdir())
                if child.name != "eval"
            )
            _write_deterministic_tar_gz(
                eval_dir, branch_tar, arcname="eval", extra_entries=extra_entries
            )
    except (OSError, tarfile.TarError):
        return


def _agent_archive_eval_dir(root: Path) -> Path:
    eval_dir = root / "eval"
    if eval_dir.is_dir() and (eval_dir / "tests").is_dir():
        return eval_dir
    wrapped = [
        child / "eval"
        for child in sorted(root.iterdir())
        if child.is_dir() and (child / "eval" / "tests").is_dir()
    ]
    return wrapped[0] if len(wrapped) == 1 else eval_dir


def _prepare_agent_test_artifacts(
    source_tests: Path, source_branches: Path, work_dir: Path
) -> tuple[Path, Path] | None:
    try:
        data = json.loads(source_tests.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, list):
        data = {"tests": data}
    if not isinstance(data, dict):
        return None
    branches = data.get("branches")
    # Partial/resumed and budget-exhausted sessions reach adoption directly.
    # Reject malformed lists before normalization can iterate numeric summaries,
    # split strings into fake IDs, or silently discard an invalid branch.
    if isinstance(branches, (dict, list)) and any(
        not isinstance(branch, dict) or not isinstance(branch.get("tests"), list)
        for branch in (branches.values() if isinstance(branches, dict) else branches)
    ):
        return None
    if isinstance(branches, dict):
        normalized_tests = _programbench_tests_json_from_agent_branch_dict(data)
    elif isinstance(branches, list):
        normalized_tests = _programbench_tests_json_from_agent_branch_list(data)
    elif isinstance(data.get("tests"), list):
        normalized_tests = _programbench_tests_json_from_agent_catalog(data, source_branches)
    else:
        return source_tests, source_branches
    if not normalized_tests.get("branches"):
        return None

    archive_sources = list(source_branches.glob("*.tar.gz"))
    if archive_sources:
        has_branch_sources = any(
            (source_branches / branch_name).is_dir()
            for branch_name in normalized_tests.get("branches", {})
        )
        if not has_branch_sources:
            if normalized_tests is data:
                return source_tests, source_branches
            normalized_tests_json = work_dir / "tests.normalized.json"
            normalized_tests_json.write_text(json.dumps(normalized_tests, indent=2, sort_keys=True))
            return normalized_tests_json, source_branches

    normalized_tests_json = work_dir / "tests.normalized.json"
    normalized_branches_dir = work_dir / "branches.normalized"
    if normalized_branches_dir.exists():
        shutil.rmtree(normalized_branches_dir)
    normalized_branches_dir.mkdir(parents=True, exist_ok=True)
    normalized_tests_json.write_text(json.dumps(normalized_tests, indent=2, sort_keys=True))

    for branch_name in normalized_tests["branches"]:
        branch_src = source_branches / branch_name
        if not branch_src.is_dir():
            return None
        branch_work = work_dir / f".{branch_name}-agent-work" / "eval"
        if branch_work.parent.exists():
            shutil.rmtree(branch_work.parent)
        eval_src = branch_src / "eval"
        if eval_src.is_dir():
            shutil.copytree(eval_src, branch_work)
        else:
            (branch_work / "tests").mkdir(parents=True, exist_ok=True)
            for path in sorted(branch_src.glob("test_*.py")):
                shutil.copy2(path, branch_work / "tests" / path.name)
            if (branch_src / "conftest.py").is_file():
                shutil.copy2(branch_src / "conftest.py", branch_work / "tests" / "conftest.py")
        (branch_work / "tests").mkdir(parents=True, exist_ok=True)
        if not any((branch_work / "tests").glob("test_*.py")):
            return None
        root_fixtures = branch_work.parent / "fixtures"
        for fixtures_dir in (
            source_branches / "fixtures",
            source_branches.parent / "fixtures",
            branch_src / "fixtures",
        ):
            if fixtures_dir.is_dir():
                shutil.copytree(fixtures_dir, branch_work / "fixtures", dirs_exist_ok=True)
                shutil.copytree(fixtures_dir, root_fixtures, dirs_exist_ok=True)
        run_sh = branch_work / "run.sh"
        run_sh.write_text(
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            'cd "$(dirname "$0")/.."\n'
            "unset PYTEST_ADDOPTS\n"
            "python3 -m pytest eval/tests -q --junitxml=eval/results.xml\n"
        )
        run_sh.chmod(0o755)
        _remove_python_cache_files(branch_work.parent)
        extra_entries = ((root_fixtures, "fixtures"),) if root_fixtures.is_dir() else None
        _write_deterministic_tar_gz(
            branch_work,
            normalized_branches_dir / f"{branch_name}.tar.gz",
            arcname="eval",
            extra_entries=extra_entries,
        )
    return normalized_tests_json, normalized_branches_dir


def _remove_python_cache_files(root: Path) -> None:
    for cache_dir in sorted(root.rglob("__pycache__"), reverse=True):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir)
    for pyc in root.rglob("*.pyc"):
        pyc.unlink(missing_ok=True)
