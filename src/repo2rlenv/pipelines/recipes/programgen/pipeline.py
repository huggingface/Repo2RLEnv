"""Recoverable cloud controller for pinned ProgramGen candidates."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution.artifacts import (
    check_runtime_wheel,
    install_runtime,
    runtime_python,
    unpack_evidence,
)
from repo2rlenv.execution.base import connect_worker
from repo2rlenv.execution.jobs import launch_job, observe_job
from repo2rlenv.execution.lifecycle import prepare_docker, save_record
from repo2rlenv.locking import lock_file
from repo2rlenv.pipelines.base import PipelineResult
from repo2rlenv.pipelines.recipes.programgen.export import certified_export, task_payload_hash
from repo2rlenv.pipelines.recipes.repository.runner import RemoteGenerationPipeline
from repo2rlenv.spec.input import PipelineName, SeedSource
from repo2rlenv.spec.programgen_options import CandidateJob, CandidateSource
from repo2rlenv.usage.client import generation


def load_candidates(path: Path) -> tuple[list[CandidateSource], str]:
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("ProgramGen candidate manifest exceeds 2 MiB")
    raw = path.read_bytes()
    candidates = [
        CandidateSource.model_validate_json(line) for line in raw.splitlines() if line.strip()
    ]
    if not 1 <= len(candidates) <= 1000:
        raise ValueError("Provide between 1 and 1000 pinned candidate rows")
    identities = {(item.repo.lower(), item.mode) for item in candidates}
    if len(identities) != len(candidates):
        raise ValueError("Use one revision per repository and mode in a candidate manifest")
    return candidates, hashlib.sha256(raw).hexdigest()


class ProgramGenPipeline(RemoteGenerationPipeline):
    name = PipelineName.REPO_RECONSTRUCT
    recipe_id = "programgen"
    supported_languages = None

    def __init__(self, input, options, bootstrap=None):
        super().__init__(input, options, bootstrap)
        if not isinstance(input.source, SeedSource):
            raise ValueError("ProgramGen requires a pinned repository JSONL seed manifest")
        if input.llm is not None:
            raise ValueError("ProgramGen takes its model and prices from options.rates")
        self.candidates, self.source_hash = load_candidates(input.source.path)

    @generation
    def run(self, out_dir: Path) -> PipelineResult:
        if sys.platform == "win32":
            raise ValueError(
                "ProgramGen certificates require a POSIX controller; use Linux or macOS"
            )
        run = self.input.execution.campaign_dir / "runs" / self.input.execution.run_id
        run.mkdir(parents=True, exist_ok=True)
        # An observation reconnect is allowed, two controllers for one run are not.
        with (run / "controller.lock").open("a+b") as handle:
            lock_file(handle)
            return self._run(run, out_dir.resolve())

    def _run(self, run: Path, out_dir: Path) -> PipelineResult:
        execution = self.input.execution
        wheel_hash = check_runtime_wheel(execution.runtime_wheel)
        configuration = self.input.model_dump(mode="json")
        configuration["execution"].pop("resume")
        identity = {
            "configuration": configuration,
            "manifest_sha256": self.source_hash,
            "runtime_sha256": wheel_hash,
            "output": str(out_dir),
        }
        config_hash = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        receipt = run / "run.json"
        if receipt.exists():
            if not execution.resume:
                raise FileExistsError("Run exists; use execution.resume to observe it")
            record = json.loads(receipt.read_text())
            if record["config_sha256"] != config_hash:
                raise ValueError("Configuration, manifest or runtime changed; use a new run ID")
        else:
            record = {"config_sha256": config_hash, "identity": identity, "candidates": {}}
            save_record(receipt, record)
        ledger = BudgetLedger(execution.campaign_dir / "budget.sqlite3")
        exported = 0
        skipped = Counter()
        for index, candidate in enumerate(self.candidates[: self.options.max_candidates]):
            if exported >= self.options.target:
                break
            key = f"{execution.run_id}-{index:04d}"
            result = self._candidate(candidate, key, run, record, receipt, ledger, wheel_hash)
            if result["status"] != "promoted":
                skipped[result.get("failure_type") or result["status"]] += 1
                self.event("generation", "failed", result.get("reason", result["status"]))
                continue
            source = certified_export(run / key, result)
            destination = out_dir / source.name
            payload_hash = task_payload_hash(source)
            if destination.exists():
                if task_payload_hash(destination) != payload_hash:
                    raise ValueError(f"Export conflicts with an existing task: {destination}")
            else:
                out_dir.mkdir(parents=True, exist_ok=True)
                staging = out_dir / ("." + key)
                if staging.exists():
                    shutil.rmtree(staging)
                shutil.copytree(source, staging)
                staging.rename(destination)
            record["candidates"][key]["export"] = {
                "path": str(destination),
                "payload_sha256": payload_hash,
            }
            save_record(receipt, record)
            exported += 1
            self.event(
                "export",
                "completed",
                destination.name,
                exported=exported,
                construction_certified=exported,
                accepted=0,
            )
        record["state"] = "completed"
        save_record(receipt, record)
        return PipelineResult(
            candidates=len(record["candidates"]),
            emitted=exported,
            skipped=sum(skipped.values()),
            out_dir=out_dir,
            skip_reasons=dict(skipped),
        )

    def _candidate(self, candidate, key, run, record, receipt, ledger, wheel_hash) -> dict:
        entry = record["candidates"].setdefault(key, {"state": "planned"})
        local = run / key
        if entry["state"] == "downloaded":
            self._check_download(local, entry)
            return json.loads((local / "result.json").read_text())
        execution = self.input.execution
        worker_record = json.loads(execution.worker_receipt.read_text())
        if (
            worker_record["state"] != "running"
            or Path(worker_record["ledger"]).resolve() != ledger.path.resolve()
        ):
            raise ValueError("ProgramGen requires a running worker in the same campaign")
        if entry.get("worker_id", worker_record["worker_id"]) != worker_record["worker_id"]:
            raise ValueError("Resume the original worker; never redispatch an uncertain candidate")
        deadline = datetime.fromisoformat(worker_record["started_at"]) + timedelta(
            seconds=worker_record["spec"]["timeout_sec"]
        )
        remaining = int((deadline - datetime.now(UTC)).total_seconds()) - 30
        if remaining < 60:
            raise ValueError("Worker window expired; reconcile it before dispatching")
        timeout = min(execution.timeout_sec, remaining)
        worker = connect_worker(worker_record["spec"]["provider"], worker_record["worker_id"])
        operation = "programgen:" + key
        remote = "/work/generation/" + key
        remote_output = "/evidence/programgen/" + key
        if entry["state"] == "planned":
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise ValueError("Set ANTHROPIC_API_KEY in the controller environment")
            if self.options.artifact_bucket:
                from repo2rlenv.execution.bucket_transfer import private_bucket_api

                private_bucket_api(self.options.artifact_bucket)
            self.event("runtime", "started", f"Prepare {candidate.mode}: {candidate.repo}")
            prepare_docker(worker)
            install_runtime(worker, execution.runtime_wheel, run / "runtime")
            image = self._prepare_tools(
                worker, run, reverse=candidate.mode == "reverse", python=runtime_python(wheel_hash)
            )
            job = CandidateJob(
                **candidate.model_dump(),
                candidate_id=key,
                org=self.input.output.org,
                rates=self.options.rates,
                model_budget_usd=self.options.model_budget_usd,
                agent_timeout_seconds=self.options.agent_timeout_seconds,
                capability_workers=self.options.capability_workers,
                effort=self.options.effort,
                prompt_cache=self.options.prompt_cache,
                stream=self.options.stream,
                output_token_ceiling=self.options.output_token_ceiling,
                tool_image=image,
            )
            request = run / (key + "-request.json")
            save_record(request, job.model_dump(mode="json"))
            worker.exec(["mkdir", "-p", remote], timeout=30).checked("Job directory")
            worker.upload(request, remote + "/request.json")
            remaining = int((deadline - datetime.now(UTC)).total_seconds()) - 30
            if remaining < 60:
                raise ValueError("Runtime setup exhausted the worker window before dispatch")
            timeout = min(execution.timeout_sec, remaining)
            # If a process dies between reservation and dispatch, retain that hold
            # for explicit reconciliation rather than assigning a fresh allowance.
            ledger.reserve(operation, job.model_budget_usd, f"ProgramGen {candidate.repo}")
            entry.update(state="dispatched", worker_id=worker.id)
            save_record(receipt, record)
            try:
                launch_job(
                    worker,
                    remote,
                    [
                        runtime_python(wheel_hash),
                        "-m",
                        "repo2rlenv.pipelines.recipes.programgen.job",
                        remote + "/request.json",
                    ],
                    timeout_sec=timeout,
                    python=runtime_python(wheel_hash),
                    env={"ANTHROPIC_API_KEY": api_key},
                )
            except BaseException:
                ledger.mark_uncertain(operation, "Dispatch response lost; observe original job")
                raise
        self.event("generation", "started", f"{candidate.mode}: {candidate.repo}")
        status = observe_job(worker, remote, timeout_sec=timeout + 10)
        save_record(run / (key + "-job.json"), status)
        # Failed candidates still have useful evidence and known model spend.
        result_path = run / (key + "-result.json")
        try:
            worker.download(remote_output + "/result.json", result_path)
        except Exception:
            ledger.mark_uncertain(operation, "No result; recover the child ledger before retry")
            worker.download(remote + "/stderr.txt", run / (key + ".stderr"))
            raise
        result = json.loads(result_path.read_text())
        if result["candidate_id"] != key:
            raise ValueError("Worker returned another candidate's result")
        child = result["budget"]
        if child["reserved_usd"] != "0.000000":
            ledger.mark_uncertain(operation, f"Child has uncertain requests: {result_path}")
        else:
            ledger.settle(operation, child["accounted_usd"], evidence=str(result_path.resolve()))
        worker.exec(
            ["tar", "-czf", remote + "/evidence.tar.gz", "-C", "/evidence/programgen", key],
            timeout=120,
        ).checked("Archive candidate evidence")
        archive = run / (key + ".tar.gz")
        if self.options.artifact_bucket:
            from repo2rlenv.execution.bucket_transfer import download_via_bucket

            transfer = download_via_bucket(
                worker,
                remote + "/evidence.tar.gz",
                archive,
                bucket=self.options.artifact_bucket,
                python=runtime_python(wheel_hash),
            )
            save_record(run / (key + "-transfer.json"), transfer)
        else:
            worker.download(remote + "/evidence.tar.gz", archive)
        if local.exists():
            # Only a previous completed extraction can exist, never merge trees.
            if (local / "result.json").read_bytes() != result_path.read_bytes():
                raise ValueError("Downloaded candidate result changed")
        else:
            unpack_evidence(archive, run, root_name=key)
        if (local / "result.json").read_bytes() != result_path.read_bytes():
            raise ValueError("Archived result differs from its separately downloaded receipt")
        entry.update(state="downloaded", evidence_hash=self._evidence_hash(local))
        save_record(receipt, record)
        return result

    @staticmethod
    def _evidence_hash(path: Path) -> str:
        hashes = {}
        for file in sorted(path.rglob("*")):
            if file.is_symlink():
                raise ValueError("Evidence must not contain links")
            if file.is_file():
                hashes[file.relative_to(path).as_posix()] = hashlib.sha256(
                    file.read_bytes()
                ).hexdigest()
        return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()

    def _check_download(self, path: Path, entry: dict) -> None:
        if self._evidence_hash(path) != entry["evidence_hash"]:
            raise ValueError("Downloaded evidence changed; restore the original archive")

    def _prepare_tools(self, worker, run: Path, *, reverse: bool, python: str) -> str | None:
        image = None
        if self.options.tool_backend == "docker":
            inspect = ["docker", "image", "inspect", "ubuntu:24.04", "--format", "{{.Id}}"]
            result = worker.exec(inspect, timeout=30)
            cached = result.returncode == 0
            if not cached:
                pull = worker.exec(["docker", "pull", "ubuntu:24.04"], timeout=180)
                save_record(
                    run / "author-image-pull.json",
                    {
                        "returncode": pull.returncode,
                        "stdout": pull.stdout,
                        "stderr": pull.stderr,
                    },
                )
                pull.checked("Author tool image; see author-image-pull.json")
                result = worker.exec(inspect, timeout=30)
            result.checked("Inspect author tool image")
            image = result.stdout.strip()
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
                raise ValueError("Author tool image inspection returned no immutable image ID")
            save_record(run / "author-image.json", {"image": image, "cached": cached})
        if reverse:
            dependencies = worker.exec(
                ["uv", "pip", "install", "--python", python, "pytest==9.1.1"],
                timeout=180,
            )
            (run / "author-dependencies.log").write_text(
                dependencies.stdout + dependencies.stderr, encoding="utf-8"
            )
            dependencies.checked("Reverse author test dependencies")
            dockerfile = Path(str(files(__package__).joinpath("images/Dockerfile")))
            worker.upload(dockerfile, "/work/programgen-toolchain/Dockerfile")
            build = worker.exec(
                [
                    "docker",
                    "build",
                    "-t",
                    "programgen-toolchain:local",
                    "/work/programgen-toolchain",
                ],
                timeout=1200,
            )
            (run / "toolchain-build.log").write_text(build.stdout + build.stderr, encoding="utf-8")
            build.checked("Reference toolchain image")
        return image
