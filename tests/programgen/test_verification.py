# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
"""Independent verification must fail closed on wrong IDs, missing proof and corruption."""

from __future__ import annotations

import io
import json
import tarfile
from importlib.resources import files
from pathlib import Path

import pytest

from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    file_hashes,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import (
    SCHEMA,
    execution_binding,
    suite_inventory,
    verify_semantic_review,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.verify import verify_task


def reviewed_suite(tmp_path):
    source = """def test_real():
    result = run_program("serialize", "nested")
    assert result == '{"items":[{"name":"nested"}]}'

def test_copy():
    result = run_program("serialize", "nested")
    assert result == '{"items":[{"name":"nested"}]}'

def test_constant(tmp_path):
    assert 1 == 1

def test_other():
    result = run_program("parse", "invalid-json")
    assert result == 'unexpected token at line 1'
"""
    ids = [
        "eval.tests.test_api." + name
        for name in ["test_real", "test_copy", "test_constant", "test_other"]
    ]
    catalog = tmp_path / "tests.json"
    catalog.write_text(json.dumps({"branches": {"api": {"tests": ids}}}))
    branches = tmp_path / "branches"
    branches.mkdir()
    with tarfile.open(branches / "api.tar.gz", "w:gz") as archive:
        data = source.encode()
        info = tarfile.TarInfo("eval/tests/test_api.py")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    inventory = suite_inventory(catalog, branches)
    validation = {
        "branches": {
            "api": {
                "branch_publishable": True,
                **{
                    name: {
                        "tests": {key: {"passed": passed} for key in ids},
                        "output": "pytest timing 0.10s",
                    }
                    for name, passed in [("gold", True), ("gold_rerun", True), ("dummy", False)]
                },
            }
        }
    }
    records = {}
    for key, row in inventory["records"].items():
        location = row["sources"][0]
        quote = "\n".join(source.splitlines()[location["start"] - 1 : location["end"]])
        records[key] = {
            "status": "effective",
            "reason": "resolved fixture and exact assertion",
            "core": True,
            "category": "serialization",
            "scenario_key": key,
            "behavior": "exact structured output",
            "input_evidence": [{"path": "api/eval/tests/test_api.py", "quote": quote}],
            "assertion_evidence": [{"path": "api/eval/tests/test_api.py", "quote": quote}],
        }
    review = {
        "schema_version": SCHEMA,
        "catalog_sha256": inventory["catalog_sha256"],
        "archives": inventory["archives"],
        "validation_sha256": execution_binding(validation),
        "records": records,
        "cross_suite_review": {
            "reviewed_keys": list(records),
            "exclude": [],
            "categories": {
                "serialization": {
                    "description": "structured serialization",
                    "witnesses": list(records),
                }
            },
        },
    }
    return review, inventory, validation


def test_constant_and_renamed_copy_do_not_inflate_lower_bound(tmp_path):
    review, inventory, validation = reviewed_suite(tmp_path)
    report = verify_semantic_review(review, inventory, validation)
    assert report["consumer_denominator_unchanged"] == 4
    assert report["effective_lower_bound"] == 2
    assert report["verified_coverage_category_count"] == 1
    assert not report["passed"]
    assert len(review["records"]) == 4
    # Merely declaring another category supplies no behavioral witness.
    review["cross_suite_review"]["categories"]["fake-category"] = {
        "description": "label only",
        "witnesses": [],
    }
    assert (
        verify_semantic_review(review, inventory, validation)["verified_coverage_category_count"]
        == 1
    )


def test_citation_to_another_real_test_cannot_certify_this_id(tmp_path):
    review, inventory, validation = reviewed_suite(tmp_path)
    row = review["records"]["api/eval.tests.test_api.test_other"]
    for field in ["input_evidence", "assertion_evidence"]:
        row[field] = review["records"]["api/eval.tests.test_api.test_real"][field]
    report = verify_semantic_review(review, inventory, validation)
    assert report["effective_lower_bound"] == 1
    assert (
        "missing-citation-to-this-test-body"
        in report["excluded_ids"]["api/eval.tests.test_api.test_other"]
    )


def test_new_execution_ids_and_failures_invalidate_semantic_evidence(tmp_path):
    review, inventory, validation = reviewed_suite(tmp_path)
    unchanged = execution_binding(validation)
    validation["branches"]["api"]["gold"]["output"] = "pytest timing 1.25s"
    assert execution_binding(validation) == unchanged
    validation["branches"]["api"]["gold_rerun"]["tests"]["eval.tests.test_api.test_other"][
        "passed"
    ] = False
    report = verify_semantic_review(review, inventory, validation)
    assert "semantic-execution-binding" in report["errors"]
    assert report["effective_lower_bound"] == 1


@pytest.mark.parametrize(
    "change", ["missing-id", "invalid-record", "changed-archive", "wrong-branch-citation"]
)
def test_incomplete_or_unbound_reviews_fail(tmp_path, change):
    review, inventory, validation = reviewed_suite(tmp_path)
    key = "api/eval.tests.test_api.test_other"
    if change == "missing-id":
        del review["records"][key]
    elif change == "invalid-record":
        review["records"][key] = {"status": "unknown"}
    elif change == "changed-archive":
        inventory["archives"]["api.tar.gz"] = "changed"
    else:
        review["records"][key]["assertion_evidence"][0]["path"] = "different/eval/tests/test_api.py"
    assert not verify_semantic_review(review, inventory, validation)["passed"]


def test_payload_hashes_bind_permissions_links_and_nested_evidence_names(tmp_path):
    (tmp_path / "payload").write_text("original")
    (tmp_path / "reference").symlink_to("/container-only/reference")
    (tmp_path / ".programgen-verification").mkdir()
    first = file_hashes(tmp_path, exclude=(".programgen-verification",))
    (tmp_path / ".programgen-verification/report.json").write_text("{}")
    assert file_hashes(tmp_path, exclude=(".programgen-verification",)) == first
    (tmp_path / "workspace/.programgen-verification").mkdir(parents=True)
    (tmp_path / "workspace/.programgen-verification/hidden").write_text("payload")
    assert "workspace/.programgen-verification/hidden" in file_hashes(
        tmp_path, exclude=(".programgen-verification",)
    )
    (tmp_path / "payload").chmod(0o755)
    assert file_hashes(tmp_path)["payload"] != first["payload"]
    assert first["reference"] == "symlink:/container-only/reference"


def nl_layout(tmp_path):
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.toml").write_text(
        '[metadata]\nprogramgen_mode="forward"\ncommit="' + "a" * 40 + '"\n'
    )
    (task / "quality_report.json").write_text(
        json.dumps({"mode": "forward", "recommended_for_training": True})
    )
    for name in [
        "instruction.md",
        "environment/Dockerfile",
        "tests/test.sh",
        "tests/grader.py",
        "tests/tests.json",
        "tests/test_patch.diff",
        "solution/solve.sh",
        "solution/golden.patch",
    ]:
        file = task / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("{}" if name.endswith(".json") else "malformed fixture")
    return task


def test_layout_success_does_not_claim_quality_or_consumer_success(tmp_path):
    task = nl_layout(tmp_path)
    layout = verify_task(task, level="layout")
    assert layout["passed"] and not layout["certified"]
    assert layout["quality"]["status"] == layout["consumer"]["status"] == "unverified"
    strict = verify_task(task, level="quality")
    assert not strict["passed"] and not strict["certified"]
    assert "valid-patch:tests/test_patch.diff" in strict["quality"]["errors"]
    assert "raw-measurement-evidence" in strict["quality"]["errors"]
    assert strict["consumer"]["status"] == "unverified"
    assert strict["task_payload_unchanged"]


def test_consumer_failure_is_retained_and_cannot_certify(tmp_path, monkeypatch):
    import repo2rlenv.pipelines.recipes.programgen.engine.verification.verify as verification

    task = nl_layout(tmp_path)
    monkeypatch.setattr(
        verification, "inspect_forward", lambda *args: {"passed": True, "errors": []}
    )
    monkeypatch.setattr(
        verification,
        "replay_consumer",
        lambda *args, **kwargs: {"passed": False, "error": "offline golden failed"},
    )
    result = verify_task(task)
    assert (
        not result["passed"]
        and not result["certified"]
        and result["consumer"]["status"] == "failed"
    )
    assert (
        json.loads((Path(result["evidence_directory"]) / "result.json").read_text())["error"]
        == result["error"]
    )


@pytest.mark.parametrize("isolation_failure", [True, False])
def test_certification_distinguishes_source_leak_from_runtime_failure(
    tmp_path, monkeypatch, isolation_failure
):
    import repo2rlenv.pipelines.recipes.programgen.engine.verification.verify as verification
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config
    from repo2rlenv.pipelines.recipes.programgen.engine.pipeline import QualityRejected
    from repo2rlenv.pipelines.recipes.programgen.engine.production import (
        _config_fingerprint,
        _implementation_fingerprint,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import production_policy

    task = nl_layout(tmp_path)
    evidence = task / ".programgen-verification"
    evidence.mkdir()
    config = load_create_config(repo="owner/repo", mode="forward")
    (evidence / "generation.json").write_text(
        json.dumps(
            {
                "policy": production_policy(config),
                "config_fingerprint": _config_fingerprint(config),
                "implementation_sha256": _implementation_fingerprint(),
            }
        )
    )
    report = {
        "certified": False,
        "error": "retained failure",
        "evidence_directory": str(tmp_path / "evidence"),
        "consumer": {"source-isolation": {"result": {"passed": False}}}
        if isolation_failure
        else {"error": "dependencies failed"},
    }
    monkeypatch.setattr(verification, "verify_task", lambda *args, **kwargs: report)
    expected = QualityRejected if isolation_failure else ValueError
    with pytest.raises(expected, match="retained failure"):
        verification.certify_task(task, config=config, work=tmp_path / "work")


def test_semantic_submissions_retry_mechanically_and_reuse_bound_cache(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics as semantics
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config

    review, _inventory, validation = reviewed_suite(tmp_path)
    calls = []

    def run(self, request):
        calls.append(request)
        if len(calls) == 1:
            request.manifest_path.write_text("{bad JSON")
        else:
            data = (
                {"records": review["records"]}
                if request.metadata["part"].startswith("batch")
                else review["cross_suite_review"]
            )
            request.manifest_path.write_text(json.dumps(data))
        request.log_path.write_text("preserved model submission")
        return SimpleNamespace(success=True, error=None)

    monkeypatch.setattr(semantics.AgentRunner, "run", run)
    config = load_create_config(
        repo="fixture/repo",
        config_path=Path(
            str(files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets/reverse.toml"))
        ),
    )
    kwargs = dict(
        catalog=tmp_path / "tests.json",
        branches=tmp_path / "branches",
        validation=validation,
        config=config,
        workspace=tmp_path / "review",
    )
    result = semantics.review_test_suite(**kwargs)
    assert len(calls) == 3 and "Previous review" in calls[1].prompt
    assert calls[0].manifest_path.read_text() == "{bad JSON"
    assert not result["passed"] and result["effective_lower_bound"] == 2
    semantics.review_test_suite(**kwargs)
    assert len(calls) == 3
    assert all(0 < call.config.timeout_seconds <= config.agent.timeout_seconds for call in calls)


def test_semantic_failed_submissions_remain_bounded_across_resume(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics as semantics
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config

    _, _, validation = reviewed_suite(tmp_path)
    calls = []

    def run(self, request):
        calls.append(request)
        request.manifest_path.write_text("{}")
        return SimpleNamespace(success=True, error=None)

    monkeypatch.setattr(semantics.AgentRunner, "run", run)
    config = load_create_config(
        repo="fixture/repo",
        config_path=Path(
            str(files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets/reverse.toml"))
        ),
    )
    for _ in range(2):
        with pytest.raises(ValueError, match="three bounded submissions"):
            semantics.review_test_suite(
                catalog=tmp_path / "tests.json",
                branches=tmp_path / "branches",
                validation=validation,
                config=config,
                workspace=tmp_path / "review",
            )
    assert len(calls) == 3 and len(list((tmp_path / "review").glob("*/*.errors.json"))) == 3


def test_semantic_batches_share_one_deadline(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    import repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics as semantics
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config

    _, _, validation = reviewed_suite(tmp_path)
    clock = [100.0]
    calls = []
    monkeypatch.setattr(semantics.time, "monotonic", lambda: clock[0])

    def run(self, request):
        calls.append(request)
        clock[0] += 6
        request.manifest_path.write_text("{}")
        return SimpleNamespace(success=True, error=None)

    monkeypatch.setattr(semantics.AgentRunner, "run", run)
    config = load_create_config(
        repo="fixture/repo",
        config_path=Path(
            str(files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets/reverse.toml"))
        ),
    )
    config = replace(config, agent=replace(config.agent, timeout_seconds=5))
    with pytest.raises(TimeoutError, match="shared attempt budget"):
        semantics.review_test_suite(
            catalog=tmp_path / "tests.json",
            branches=tmp_path / "branches",
            validation=validation,
            config=config,
            workspace=tmp_path / "review",
        )
    assert len(calls) == 1


def test_batch_context_is_exact_navigation_and_preserves_unresolved_ids(tmp_path):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import _batch_context

    _, inventory, validation = reviewed_suite(tmp_path)
    keys = sorted(inventory["records"])[:2]
    unresolved = "api/eval.tests.test_api.test_dynamic[case-one]"
    inventory["records"][unresolved] = {
        "id": unresolved.split("/", 1)[1],
        "branch": "api",
        "sources": [],
        "static_exclusions": [],
    }
    context = _batch_context(inventory, validation, [*keys, unresolved])
    assert set(context["records"]) == {*keys, unresolved}
    assert context["records"][unresolved]["source_excerpts"] == []
    assert context["records"][unresolved]["original_execution_verified"] is False
    for key in keys:
        row = context["records"][key]
        assert "status" not in row and row["original_execution_verified"] is True
        for excerpt in row["source_excerpts"]:
            original = inventory["files"][excerpt["path"]]
            assert excerpt["text"] == "".join(
                original.splitlines(keepends=True)[excerpt["start"] - 1 : excerpt["end"]]
            )
            assert excerpt["text"] in original


@pytest.mark.parametrize("tamper", [None, "inventory", "context", "quotes"])
def test_semantic_review_keeps_transcripts_outside_cwd_and_protects_navigation(
    tmp_path, monkeypatch, tamper
):
    from types import SimpleNamespace

    import repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics as semantics
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config

    review, _, validation = reviewed_suite(tmp_path)
    calls = []

    def run(self, request):
        calls.append(request)
        assert not request.log_path.is_relative_to(request.cwd)
        assert not list(request.cwd.rglob("*.jsonl"))
        assert "need not be globally unique" in request.prompt
        if request.metadata["part"].startswith("batch"):
            context = request.cwd / (request.metadata["part"] + ".input.json")
            data = json.loads(context.read_text())
            assert set(data["records"]) == set(review["records"])
            if tamper:
                target = (
                    request.cwd / "inventory.json"
                    if tamper == "inventory"
                    else request.cwd / "source_quotes.py"
                    if tamper == "quotes"
                    else context
                )
                target.chmod(0o644)
                target.write_text("{}")
            response = {"records": review["records"]}
        else:
            response = review["cross_suite_review"]
        request.manifest_path.write_text(json.dumps(response))
        request.log_path.write_text("original model transcript")
        return SimpleNamespace(success=True, error=None)

    monkeypatch.setattr(semantics.AgentRunner, "run", run)
    config = load_create_config(
        repo="fixture/repo",
        config_path=Path(
            str(files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets/reverse.toml"))
        ),
    )
    kwargs = dict(
        catalog=tmp_path / "tests.json",
        branches=tmp_path / "branches",
        validation=validation,
        config=config,
        workspace=tmp_path / "review",
    )
    if tamper:
        with pytest.raises(ValueError, match="modified its evidence inputs"):
            semantics.review_test_suite(**kwargs)
        assert len(calls) == 1
    else:
        result = semantics.review_test_suite(**kwargs)
        assert not result["passed"] and result["effective_lower_bound"] == 2
        assert all(
            (tmp_path / "review" / row["log_path"]).is_file() for row in result["reviewer_runs"]
        )
        semantics.review_test_suite(**kwargs)
        assert len(calls) == 2


def test_review_quote_helper_preserves_source_escapes_unicode_and_crlf(tmp_path):
    import runpy

    from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import _SOURCE_QUOTES

    helper = tmp_path / "source_quotes.py"
    helper.write_text(_SOURCE_QUOTES)
    source = tmp_path / "inputs/api/test_example.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(
        'fixture = "\u4f8b\\n\\tvalue"\r\nassert actual == fixture\r\n'.encode("utf-8")
    )
    before = source.read_bytes()
    cite = runpy.run_path(str(helper))["cite"]
    result = cite("api/test_example.py", 1, 2)
    assert result == {
        "path": "api/test_example.py",
        "quote": before.decode("utf-8").removesuffix("\r\n"),
    }
    assert result["quote"] in before.decode("utf-8")
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    "path,start,end",
    [
        ("../outside.py", 1, 1),
        ("/outside.py", 1, 1),
        ("api/../test.py", 1, 1),
        ("api/test.py", 0, 1),
        ("api/test.py", 2, 1),
        ("api/test.py", 1, 3),
        ("api/test.py", True, 1),
        ("api/test.py", 1, 1.0),
        ("api/test.py", 2, 2),
    ],
)
def test_review_quote_helper_refuses_invalid_evidence_ranges(tmp_path, path, start, end):
    import runpy

    from repo2rlenv.pipelines.recipes.programgen.engine.verification.semantics import _SOURCE_QUOTES

    helper = tmp_path / "source_quotes.py"
    helper.write_text(_SOURCE_QUOTES)
    source = tmp_path / "inputs/api/test.py"
    source.parent.mkdir(parents=True)
    source.write_text("assert actual == expected\n\n")
    cite = runpy.run_path(str(helper))["cite"]
    with pytest.raises(ValueError):
        cite(path, start, end)


def test_reference_positive_control_requires_original_binary_hash_before_docker(tmp_path):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import _replay_reverse

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/tests.json").write_text(
        json.dumps({"branches": {"one": {"tests": ["test_one"]}}})
    )
    (tmp_path / "environment/oracle").mkdir(parents=True)
    (tmp_path / "environment/oracle/executable").write_text("different binary")
    (tmp_path / "task.toml").write_text('[metadata]\nreference_sha256="' + "0" * 64 + '"\n')
    (tmp_path / "task_manifest.json").write_text(json.dumps({"reference": {"sha256": "0" * 64}}))

    def unexpected(*args, **kwargs):
        pytest.fail("a changed reference must fail before any Docker call")

    with pytest.raises(ValueError, match="reference build differs"):
        _replay_reverse(
            tmp_path, tmp_path / "evidence", "prefix", "label", {}, unexpected, unexpected, None
        )
