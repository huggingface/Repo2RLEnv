"""One pinned ProgramGen candidate, executed inside a provisioned cloud worker.

This is a worker entry point, not a public local-generation command. The parent
campaign reserves the full child allowance before uploading this request.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution.lifecycle import save_record
from repo2rlenv.pipelines.recipes.programgen.tool_isolation import IMAGE_ENV
from repo2rlenv.pipelines.recipes.programgen.transport import MessagesRates, MeteredMessages
from repo2rlenv.spec.programgen_options import CandidateJob


def effective_config(job: CandidateJob, work: Path):
    from repo2rlenv.pipelines.recipes.programgen.engine.config import load_create_config
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.policy import (
        require_production_policy,
    )

    preset = Path(
        str(
            files("repo2rlenv.pipelines.recipes.programgen").joinpath("presets", f"{job.mode}.toml")
        )
    )
    config = load_create_config(
        repo=job.repo,
        ref=job.commit,
        mode=job.mode,
        binary=job.binary,
        config_path=preset,
        output=work / "tasks",
        output_format="harbor",
    )
    config = replace(
        config,
        state_dir=work / "state",
        publish_rejected=False,
        export_org=job.org,
        export_license=job.license,
        agent=replace(
            config.agent,
            provider="plugin:repo2rlenv",
            model=job.rates.model,
            api_base_url="https://api.anthropic.com/v1",
            api_key=None,
            auth_token_env="ANTHROPIC_API_KEY",
            timeout_seconds=job.agent_timeout_seconds,
            effort=job.effort,
            prompt_cache=job.prompt_cache,
            stream=job.stream,
        ),
        forward_docs=replace(config.forward_docs, capability_workers=job.capability_workers),
    )
    require_production_policy(config)
    return config


def run_job(job: CandidateJob) -> dict:
    if os.environ.get("REPO2RLENV_REMOTE_WORKER") != "1":
        raise RuntimeError("Dispatch this worker entry point through the cloud recipe controller")
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise RuntimeError("Run ProgramGen inside its Linux x86_64 cloud worker")
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import register_agent_provider
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _execute_tool
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import containment_status
    from repo2rlenv.pipelines.recipes.programgen.engine.production import create_certified_task
    from repo2rlenv.pipelines.recipes.programgen.provider import BudgetedAgentProvider

    work = Path("/work/programgen") / job.candidate_id
    evidence = Path("/evidence/programgen") / job.candidate_id
    # A stopped process needs explicit reconciliation, never a fresh allowance.
    evidence.mkdir(parents=True, exist_ok=False)
    work.mkdir(parents=True, exist_ok=False)
    ledger = BudgetLedger(evidence / "model-budget.sqlite3", limit_usd=job.model_budget_usd)
    meter = MeteredMessages(ledger, evidence / "requests", MessagesRates(**job.rates.model_dump()))
    save_record(evidence / "request.json", job.model_dump(mode="json"))
    register_agent_provider("plugin:repo2rlenv", BudgetedAgentProvider(meter))
    result = {"candidate_id": job.candidate_id, "status": "failed", "task_quality": "unverified"}
    try:
        os.environ["PROGRAMGEN_DIRECT_MAX_TOKENS_CEILING"] = str(job.output_token_ceiling)
        if job.tool_image is None:
            os.environ.pop(IMAGE_ENV, None)
        else:
            os.environ[IMAGE_ENV] = job.tool_image
        containment_status.cache_clear()
        ready, reason = containment_status()
        if not ready:
            raise RuntimeError(reason)
        probe = work / "tool-probe"
        probe.mkdir()
        for name, payload in (
            ("Write", {"file_path": "probe.txt", "content": "programgen-tool-ready"}),
            ("Read", {"file_path": "probe.txt"}),
            ("Bash", {"command": "printf programgen-shell-ready"}),
        ):
            output, failed = _execute_tool(
                name,
                payload,
                root=probe,
                allowed_roots=(probe,),
                read_paths=None,
                timeout_seconds=30,
            )
            if failed:
                raise RuntimeError(f"Author tool preflight failed for {name}: {output[:1000]}")
        if job.mode == "reverse":
            output, failed = _execute_tool(
                "Bash",
                {"command": "python3 -m pytest --version"},
                root=probe,
                allowed_roots=(probe,),
                read_paths=None,
                timeout_seconds=30,
            )
            if failed:
                raise RuntimeError("Reverse author requires pytest in its isolated Python runtime")
        shutil.rmtree(probe)
        save_record(
            evidence / "tool-preflight.json",
            {
                "passed": True,
                "backend": "docker" if job.tool_image else "bubblewrap",
                "image": job.tool_image,
                "tools": ["Write", "Read", "Bash"],
            },
        )
        config = effective_config(job, work)
        result["generation"] = create_certified_task(config)
        result["status"] = result["generation"]["status"]
        if result["status"] == "promoted":
            source = Path(result["generation"]["task_dir"]).resolve()
            source.relative_to(work.resolve())
            destination = evidence / "export" / source.name
            shutil.copytree(source, destination, symlinks=True)
            result["export"] = "export/" + source.name
        result["task_quality"] = "certified" if result["status"] == "promoted" else "unverified"
    except Exception as exc:
        result.update(
            status="failed",
            task_quality="unverified",
            failure_type=type(exc).__name__,
            reason=str(exc)[:2000],
        )
    finally:
        result["budget"] = ledger.status()
        save_record(evidence / "result.json", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    args = parser.parse_args()
    job = CandidateJob.model_validate_json(args.request.read_text())
    return 0 if run_job(job)["status"] == "promoted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
