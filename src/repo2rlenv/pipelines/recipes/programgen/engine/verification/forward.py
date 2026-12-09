# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Recompute the NL2Repo publication checks against the complete instruction."""

from __future__ import annotations

import math
import re
import subprocess
from collections import Counter
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import sha256_file
from repo2rlenv.pipelines.recipes.programgen.engine.models import ComponentProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_review import (
    verify_coverage,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.measurement import (
    _parse_coverage_percent,
    _parse_test_output,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.mode import (
    _CRITIC_LEAK,
    contract_body_complete,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_api import (
    python_import_contract_digest,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.test_contracts import RepoProfile
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    TaskArtifacts,
    read_object,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.checks import Checks


def inspect_forward(view: TaskArtifacts, generation: dict | None) -> dict:
    checks = Checks()
    quality, catalog = view.quality(), read_object(view.catalog)
    document = (view.task / "instruction.md").read_text()
    words = len(document.split())
    expected = catalog.get("expected_test_count")
    checks.number("measured-test-floor", expected, 20)
    checks.require(
        "consistent-measured-denominator",
        expected
        == catalog.get("measured_test_count")
        == quality.get("measured_test_count")
        == quality.get("test_count"),
    )
    checks.require(
        "measured-not-enumerated",
        quality.get("test_count_source") == catalog.get("test_count_source") == "measured-suite",
    )
    checks.number("document-word-floor", words, 600)
    checks.require(
        "document-length-record-matches", quality.get("document", {}).get("word_count") == words
    )
    complete, missing = contract_body_complete(document)
    checks.require("reconstruction-contract-body", complete, missing=missing)
    checks.require("no-critic-notes", not _CRITIC_LEAK.search(document))
    for key in (
        "recommended_for_training",
        "doc_covers_direct",
        "doc_source_ok",
        "test_import_contract_passed",
        "test_import_contract_matches_profile",
        "test_payload_contract_passed",
        "tests_publishable",
    ):
        checks.require(key, quality.get(key) is True)
    checks.require("no-source-leak", quality.get("leak_scan", {}).get("leaked") is False)
    for key in (
        "missing_direct",
        "missing_public_imports",
        "missing_signatures",
        "unresolved_local_imports",
        "missing_profile_imports",
        "missing_instruction_imports",
        "nonportable_absolute_paths",
        "unresolved_external_commands",
    ):
        checks.require(key, quality.get(key) == [])
    selection = quality.get("selection") or {}
    checks.number("measured-pass-rate", selection.get("pass_rate"), 0.90, maximum=1)
    checks.number("configured-measured-floor", quality.get("min_measured_tests"), 20)
    checks.number("configured-pass-floor", selection.get("pass_rate_min"), 0.90, maximum=1)
    language = str(view.source().get("language") or "").lower()
    if language == "python":
        checks.number("python-line-coverage", selection.get("coverage"), 0.50, maximum=1)
        checks.number("configured-coverage-floor", selection.get("coverage_min"), 0.50, maximum=1)
        checks.require(
            "python-install-contract", quality.get("python_install_contract_passed") is True
        )
        entries = catalog.get("test_import_contract") or []
        digest = python_import_contract_digest(entries)
        checks.require(
            "test-import-contract-digest",
            bool(entries)
            and digest
            == catalog.get("test_import_contract_digest")
            == quality.get("test_import_contract_digest")
            == quality.get("profile_test_import_contract_digest"),
        )
    final = quality.get("final_image") or {}
    checks.require(
        "final-image-built-and-passed", final.get("built") is True and final.get("passed") is True
    )
    checks.number("final-image-reward", final.get("golden_pass_rate"), 0.90, maximum=1)
    for name in ("tests/test_patch.diff", "solution/golden.patch"):
        path = view.task / name
        result = subprocess.run(
            ["git", "apply", "--numstat", "--", str(path)],
            cwd=view.task,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        checks.require(
            "valid-patch:" + name,
            result.returncode == 0 and bool(result.stdout.strip()),
            returncode=result.returncode,
            diagnostic=result.stderr,
        )
    max_words = quality.get("document", {}).get("max_words")
    if type(max_words) is int and max_words > 0 and words > max_words:
        checks.require(
            "document-hard-pool-preserved",
            quality.get("document_pool") == quality.get("pool") == "hard"
            and quality.get("document_pool_reason") == "document-contract-exceeds-budget",
        )
    max_tests = quality.get("max_measured_tests")
    if type(max_tests) is int and max_tests > 0 and type(expected) is int and expected > max_tests:
        checks.require(
            "test-hard-pool-preserved",
            quality.get("test_pool") == "hard" and quality.get("pool") == "hard",
        )

    generation = generation or {}
    checks.require(
        "generation-evidence",
        generation.get("schema_version") == "programgen.generation-evidence.v1",
    )
    checks.require(
        "scoring-payload-bound-to-generation",
        generation.get("scoring_files") == view.generation_contract(),
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward import grader

    checks.require(
        "original-consumer-contract",
        sha256_file(view.task / "tests/grader.py") == sha256_file(Path(grader.__file__)),
    )
    checks.require(
        "catalog-bound-to-generation", generation.get("catalog_sha256") == sha256_file(view.catalog)
    )
    checks.require(
        "instruction-bound-to-generation",
        generation.get("instruction_sha256") == sha256_file(view.task / "instruction.md"),
    )
    checks.require(
        "source-commit-bound-to-generation",
        generation.get("source", {}).get("commit") == view.source().get("commit"),
    )
    inputs = generation.get("quality_inputs") or {}
    raw_selection = inputs.get("selection") or {}
    raw = str(raw_selection.get("raw_output") or "")
    parsed = _parse_test_output(raw, language=language) if raw else None
    checks.require("raw-measurement-evidence", parsed is not None)
    if parsed:
        checks.require(
            "measurement-counts-recomputed",
            parsed.get("total") == raw_selection.get("measured_test_count")
            and parsed.get("passed") == raw_selection.get("measured_passed_count"),
            parsed=parsed,
        )
        checks.require(
            "measurement-summary-matches-published",
            all(
                raw_selection.get(key) == selection.get(key)
                for key in ("measured_test_count", "measured_passed_count", "pass_rate", "coverage")
            ),
        )
        checks.require(
            "pass-rate-recomputed",
            type(parsed.get("total")) is int
            and parsed["total"] > 0
            and round(parsed["passed"] / parsed["total"], 4) == raw_selection.get("pass_rate"),
        )
        if language == "python":
            percent = _parse_coverage_percent(raw)
            measured_coverage = raw_selection.get("coverage")
            checks.require(
                "coverage-recomputed",
                percent is not None
                and type(measured_coverage) in (int, float)
                and math.isclose(percent / 100, measured_coverage, rel_tol=1e-6, abs_tol=1e-6),
            )
    profile = inputs.get("repo_profile")
    coverage = None
    checks.require(
        "profile-components-evidence", isinstance(profile, dict) and bool(profile.get("components"))
    )
    if isinstance(profile, dict) and profile.get("components"):
        profile = RepoProfile(
            **{**profile, "components": [ComponentProfile(**row) for row in profile["components"]]}
        )
        coverage = verify_coverage(document, profile)
        checks.require(
            "full-instruction-coverage-recomputed",
            coverage.get("covered") is True and coverage.get("direct_total", 0) > 0,
            coverage=coverage,
        )
        checks.require(
            "profile-contract-matches-hidden-suite",
            profile.test_import_contract == catalog.get("test_import_contract", []),
        )
    recorded_final = inputs.get("final_image") or {}
    checks.require(
        "final-image-evidence-matches",
        recorded_final.get("passed") is True
        and recorded_final.get("golden_pass_rate") == final.get("golden_pass_rate"),
    )
    outcomes = re.findall(
        r"(?m)^([^ \t\n]+::[^\n]+?)[ \t]+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", raw
    )
    return checks.report(
        expected_denominator=expected,
        document_words=words,
        enumerated=catalog.get("enumerated_test_count"),
        measured=selection,
        raw_measurement=parsed,
        observed_outcome_counts=dict(Counter(status for _, status in outcomes)),
        observed_test_ids=outcomes,
        collection_summaries=re.findall(r"(?m)^.*collected \d+[^\n]*", raw),
        document_coverage=coverage,
        pool=quality.get("pool"),
    )
