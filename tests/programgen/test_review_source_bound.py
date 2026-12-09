# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
"""A structural impossibility can reject early, never certify task quality."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import CreateConfig
from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.tests import (
    _review_attempt,
    _review_source_bound,
    _semantic_rejection,
)


def suite(root, *, resolved=200, unresolved=0):
    branches = root / "branches"
    branches.mkdir()
    code = "\n".join(
        f"def test_{i}(program):\n    assert program({i}) == {i + 1}\n" for i in range(resolved)
    ).encode()
    with tarfile.open(branches / "core.tar.gz", "w:gz") as archive:
        item = tarfile.TarInfo("eval/tests/test_core.py")
        item.size = len(code)
        archive.addfile(item, io.BytesIO(code))
    ids = [f"eval.tests.test_core.test_{i}" for i in range(resolved)]
    ids += [
        f"eval.tests.test_core.eval.tests.test_core.test_missing_{i}" for i in range(unresolved)
    ]
    catalog = root / "tests.json"
    catalog.write_text(json.dumps({"branches": {"core": {"tests": ids}}}))
    return catalog, branches


@pytest.mark.parametrize("resolved,unresolved", [(0, 396), (199, 1), (150, 100)])
def test_insufficient_exact_source_definitions_reject_without_model_calls(
    tmp_path, monkeypatch, resolved, unresolved
):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification import semantics

    catalog, branches = suite(tmp_path, resolved=resolved, unresolved=unresolved)
    original = {p.name: p.read_bytes() for p in [catalog, *branches.iterdir()]}
    monkeypatch.setattr(
        semantics, "review_test_suite", lambda **kwargs: pytest.fail("impossible source bound")
    )
    report = _review_attempt(
        CreateConfig(repo="owner/repo"), StageState(tmp_path / "state"), catalog, branches, {}
    )
    assert report["passed"] is False and report["semantic_review_performed"] is False
    assert report["effective_upper_bound"] == resolved
    assert "effective_lower_bound" not in report and "records" not in report
    assert len(report["unresolved_ids"]) == unresolved
    assert "No semantic review was performed" in _semantic_rejection(report)
    assert Path(report["evidence"]).is_file()
    assert original == {p.name: p.read_bytes() for p in [catalog, *branches.iterdir()]}


def test_resolving_200_definitions_still_requires_complete_semantic_review(tmp_path, monkeypatch):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification import semantics

    catalog, branches = suite(tmp_path, resolved=200, unresolved=1)
    expected = {"passed": False, "effective_lower_bound": 197, "errors": ["duplicate scenarios"]}
    calls = []

    def review(**kwargs):
        calls.append(kwargs)
        return expected

    monkeypatch.setattr(semantics, "review_test_suite", review)
    assert (
        _review_attempt(
            CreateConfig(repo="owner/repo"), StageState(tmp_path / "state"), catalog, branches, {}
        )
        is expected
    )
    assert len(calls) == 1


def test_explicit_higher_floor_still_applies(tmp_path):
    catalog, branches = suite(tmp_path, resolved=200)
    config = CreateConfig(repo="owner/repo")
    config = replace(config, tests=replace(config.tests, min_agent_tests=201))
    result = _review_source_bound(config, StageState(tmp_path / "state"), catalog, branches)
    assert result["required"] == 201 and result["effective_upper_bound"] == 200


def test_invalid_catalog_is_an_error_not_a_quality_verdict(tmp_path):
    catalog, branches = suite(tmp_path)
    catalog.write_text("not json")
    with pytest.raises(ValueError):
        _review_source_bound(
            CreateConfig(repo="owner/repo"), StageState(tmp_path / "state"), catalog, branches
        )
