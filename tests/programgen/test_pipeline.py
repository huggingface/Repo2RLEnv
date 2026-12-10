from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution.base import CommandResult, RemoteCommandError
from repo2rlenv.execution.lifecycle import save_record
from repo2rlenv.pipelines.recipes.programgen import pipeline as module
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    TaskArtifacts,
    file_hashes,
    json_digest,
)
from repo2rlenv.pipelines.recipes.programgen.export import annotate_task, certified_export
from repo2rlenv.spec.input import GenerationInput
from repo2rlenv.spec.programgen_options import ProgramGenOptions


def test_author_image_cache_avoids_another_registry_request(tmp_path):
    image = "sha256:" + "a" * 64
    worker = Mock()
    worker.exec.return_value = CommandResult(0, image + "\n")
    pipeline = SimpleNamespace(options=SimpleNamespace(tool_backend="docker"))
    assert (
        module.ProgramGenPipeline._prepare_tools(
            pipeline, worker, tmp_path, reverse=False, python="/test/python"
        )
        == image
    )
    assert worker.exec.call_count == 1
    assert json.loads((tmp_path / "author-image.json").read_text()) == {
        "image": image,
        "cached": True,
    }


def test_author_image_pull_failure_retains_diagnostics(tmp_path):
    worker = Mock()
    worker.exec.side_effect = [
        CommandResult(1, "", "No such image"),
        CommandResult(1, "", "Synthetic registry failure"),
    ]
    pipeline = SimpleNamespace(options=SimpleNamespace(tool_backend="docker"))
    with pytest.raises(RemoteCommandError, match=r"author-image-pull\.json"):
        module.ProgramGenPipeline._prepare_tools(
            pipeline, worker, tmp_path, reverse=False, python="/test/python"
        )
    assert json.loads((tmp_path / "author-image-pull.json").read_text())["stderr"] == (
        "Synthetic registry failure"
    )
    assert not (tmp_path / "author-image.json").exists()


def test_author_image_inspection_requires_an_immutable_id(tmp_path):
    worker = Mock()
    worker.exec.return_value = CommandResult(0, "")
    pipeline = SimpleNamespace(options=SimpleNamespace(tool_backend="docker"))
    with pytest.raises(ValueError, match="immutable image ID"):
        module.ProgramGenPipeline._prepare_tools(
            pipeline, worker, tmp_path, reverse=False, python="/test/python"
        )


def task_fixture(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "task.toml").write_text(
        '[task]\nname="programgen/example"\n[metadata]\nrepository="example/repo"\n'
        f'commit="{"a" * 40}"\nprogramgen_mode="forward"\n'
    )
    (path / "instruction.md").write_text("Implement the fixture API.")
    for relative, value in {
        "environment/Dockerfile": "FROM python:3.12-slim\n",
        "solution/solve.sh": "#!/bin/sh\nexit 0\n",
        "tests/test.sh": "#!/bin/sh\nexit 1\n",
    }.items():
        file = path / relative
        file.parent.mkdir()
        file.write_text(value)


def seal_fixture(evidence: Path, result: dict) -> None:
    task = evidence / "export/example"
    task_fixture(task)
    annotate_task(task, org="tests")
    certificate = task / ".programgen-verification/certification"
    digest = json_digest(TaskArtifacts.open(task).payload())
    save_record(
        certificate / "result.json",
        {
            "certified": True,
            "level": "full",
            "payload_sha256": digest,
        },
    )
    result.update(
        export="export/example",
        generation={
            "verification": {
                "fixture": {
                    "certified": True,
                    "payload_sha256": digest,
                    "certificate_sha256": hashlib.sha256(
                        (certificate / "result.json").read_bytes()
                    ).hexdigest(),
                    "evidence_sha256": json_digest(file_hashes(certificate)),
                }
            }
        },
    )
    save_record(evidence / "result.json", result)


def test_labels_do_not_claim_independent_quality_and_certificate_binds_bytes(tmp_path):
    result = {"status": "promoted"}
    seal_fixture(tmp_path, result)
    task = certified_export(tmp_path, result)
    configuration = tomllib.loads((task / "task.toml").read_text())
    assert configuration["task"]["name"] == "tests/example"
    label = configuration["metadata"]["repo2env"]["evaluation"]
    assert label["status"] == "needs_repair"
    assert "shared_verifier_runtime" in label["reason_codes"]
    (task / "tests/test.sh").write_text("exit 0")
    with pytest.raises(ValueError, match="certificate"):
        certified_export(tmp_path, result)


def test_ntfs_controller_stops_before_creating_paid_work(campaign, monkeypatch, tmp_path):
    input, options, ledger, calls = campaign
    monkeypatch.setattr(module.sys, "platform", "win32")
    with pytest.raises(ValueError, match="POSIX controller"):
        module.ProgramGenPipeline(input, options).run(tmp_path / "out")
    assert not calls
    assert ledger.status()["operations"] == []


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    ledger = BudgetLedger(tmp_path / "budget.sqlite3", limit_usd="10")
    source = tmp_path / "candidates.jsonl"
    source.write_text(json.dumps({"repo": "example/repo", "commit": "a" * 40, "mode": "forward"}))
    worker_receipt = tmp_path / "worker.json"
    save_record(
        worker_receipt,
        {
            "state": "running",
            "ledger": str(ledger.path.resolve()),
            "worker_id": "fixture-worker",
            "spec": {"provider": "daytona", "timeout_sec": 7200},
            "started_at": datetime.now(UTC).isoformat(),
        },
    )
    rates = {
        "model": "fixture",
        "context_tokens": 1000,
        "input": "1",
        "output": "2",
        "cache_read": ".1",
        "cache_write_5m": "1.25",
        "cache_write_1h": "2",
        "source": "synthetic test rates",
    }
    options = ProgramGenOptions(rates=rates, target=1)
    input = GenerationInput.model_validate(
        {
            "source": {"kind": "seeds", "path": source},
            "pipeline": {
                "name": "repo_reconstruct",
                "recipe": "programgen",
                "options": options.model_dump(),
            },
            "output": {
                "destination": str(tmp_path / "out"),
                "org": "tests",
                "dataset_name": "fixture",
            },
            "execution": {
                "worker_receipt": worker_receipt,
                "runtime_wheel": tmp_path / "runtime.whl",
                "campaign_dir": tmp_path,
                "run_id": "fixture",
            },
        }
    )
    evidence = tmp_path / "remote/fixture-0000"
    seal_fixture(
        evidence,
        {
            "candidate_id": "fixture-0000",
            "status": "promoted",
            "budget": {"accounted_usd": "0.250000", "reserved_usd": "0.000000"},
        },
    )
    archive = tmp_path / "remote.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.add(evidence, arcname=evidence.name)
    calls = []

    class Worker:
        id = "fixture-worker"

        def exec(self, *args, **kwargs):
            class Result:
                def checked(self, message):
                    return self

            return Result()

        def upload(self, *args):
            pass

        def download(self, remote, local):
            shutil.copyfile(
                archive if remote.endswith("tar.gz") else evidence / "result.json", local
            )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only-not-a-real-key")
    monkeypatch.setattr(module, "connect_worker", lambda *args: Worker())
    monkeypatch.setattr(module, "check_runtime_wheel", lambda path: "b" * 64)
    monkeypatch.setattr(module, "install_runtime", lambda *args: "b" * 64)
    monkeypatch.setattr(module, "prepare_docker", lambda *args: None)
    monkeypatch.setattr(
        module.ProgramGenPipeline, "_prepare_tools", lambda *args, **kw: "sha256:" + "c" * 64
    )
    monkeypatch.setattr(module, "launch_job", lambda *args, **kwargs: calls.append("launch"))
    monkeypatch.setattr(
        module, "observe_job", lambda *args, **kw: {"state": "completed", "returncode": 0}
    )
    return input, options, ledger, calls


def test_completed_run_resumes_offline_without_spending_again(campaign):
    input, options, ledger, calls = campaign
    assert (
        module.ProgramGenPipeline(input, options).run(Path(input.output.destination)).emitted == 1
    )
    assert ledger.status()["accounted_usd"] == "0.250000"
    input.execution.resume = True
    input.execution.worker_receipt.unlink()  # Downloaded evidence needs no cloud account.
    assert (
        module.ProgramGenPipeline(input, options).run(Path(input.output.destination)).emitted == 1
    )
    assert calls == ["launch"]


def test_lost_launch_response_resumes_observation_without_duplicate_dispatch(campaign, monkeypatch):
    input, options, ledger, calls = campaign

    def lost_response(*args, **kwargs):
        calls.append("launch")
        raise TimeoutError("Synthetic lost response after dispatch")

    monkeypatch.setattr(module, "launch_job", lost_response)
    with pytest.raises(TimeoutError):
        module.ProgramGenPipeline(input, options).run(Path(input.output.destination))
    assert ledger.status()["reserved_usd"] == "5.000000"
    input.execution.resume = True
    assert (
        module.ProgramGenPipeline(input, options).run(Path(input.output.destination)).emitted == 1
    )
    assert calls == ["launch"]
    assert ledger.status()["reserved_usd"] == "0.000000"


def test_resume_rejects_changed_inputs(campaign):
    input, options, _, _ = campaign
    module.ProgramGenPipeline(input, options).run(Path(input.output.destination))
    input.execution.resume = True
    input.source.path.write_text(input.source.path.read_text().replace("a" * 40, "b" * 40))
    with pytest.raises(ValueError, match="changed"):
        module.ProgramGenPipeline(input, options).run(Path(input.output.destination))


def test_duplicate_and_unpinned_candidates_are_rejected(tmp_path):
    source = tmp_path / "seeds.jsonl"
    row = {"repo": "example/repo", "commit": "a" * 40, "mode": "forward"}
    source.write_text(json.dumps(row) + "\n" + json.dumps(row))
    with pytest.raises(ValueError, match="one revision"):
        module.load_candidates(source)
    row["commit"] = "main"
    source.write_text(json.dumps(row))
    with pytest.raises(ValueError, match="commit"):
        module.load_candidates(source)
