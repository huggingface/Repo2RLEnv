"""Generate a shared-workspace Harbor task from an explicit PR stack."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, replace
from pathlib import Path

from repo2rlenv.emitter.harbor import HarborStep, write_harbor_task
from repo2rlenv.log_parsers import _detect_runner, parse_logs
from repo2rlenv.log_parsers.pytest_parser import _verbose_match
from repo2rlenv.pipelines._run_journal import export_candidates
from repo2rlenv.pipelines.base import PipelineResult
from repo2rlenv.pipelines.pr_chain import ChainRejected, ChainRound, iter_chain
from repo2rlenv.pipelines.pr_runtime import (
    PRRuntimePipeline,
    _diff_blocks,
    _files_in_patch,
    _targetable_test_files,
    normalize_test_cmds_for_runtime,
    targeted_test_cmds_for_pr,
)
from repo2rlenv.pipelines.pr_runtime_validate import (
    _EXIT_RE,
    _REBUILD_RE,
    _slice_test_output,
    validate_pr,
)
from repo2rlenv.spec.input import repo_slug


def _statuses(log, commands, language, *, reference):
    output = _slice_test_output(log)
    statuses = parse_logs(commands, output, language=language)
    if _detect_runner(commands) == "pytest":
        # A summary can repeat an ID, two verbose progress lines cannot.
        seen = set()
        for line in output.splitlines():
            match = _verbose_match(line.strip())
            if match and match[0] in statuses:
                if match[0] in seen:
                    raise ChainRejected("duplicate pytest ID")
                seen.add(match[0])
        counts = re.findall(r"collected (\d+) items?\b", output)
        if counts and sum(map(int, counts)) != len(statuses):
            raise ChainRejected("incomplete or ambiguous pytest manifest")
    if (
        _REBUILD_RE.findall(log) != ["ok"]
        or _EXIT_RE.findall(log) != (["0"] if reference else ["1"])
        or "R2E_END_TEST_OUTPUT" not in log
        or "R2E_START_TEST_OUTPUT" not in log
        or not statuses
        or set(statuses.values()) - ({"PASSED"} if reference else {"PASSED", "FAILED"})
    ):
        raise ChainRejected("inconclusive runtime control")
    return statuses


def _rejection(stage: str, number: int, exc: ChainRejected) -> dict:
    detail = str(exc)
    # Git failures can contain remote URLs and credential-bearing stderr.
    if " in checkout:" in detail:
        detail = "checkout command failed"
    reason = detail if re.fullmatch(r"[a-z][a-z0-9_]*", detail) else f"{stage}_failed"
    return {"stage": stage, "pr": number, "reason": reason, "detail": detail}


def _build_chain(
    pipeline: PRRuntimePipeline,
    rounds: list[ChainRound],
    sandbox,
    rejections: list[dict],
):
    base = rounds[0].pr.base_sha
    language = pipeline.bootstrap.language.value
    steps = []
    records = []
    earlier = set()
    previous = None
    try:
        for item in rounds:
            commands = targeted_test_cmds_for_pr(
                normalize_test_cmds_for_runtime(pipeline._test_cmds()),
                _targetable_test_files(item.cumulative_tests),
            )
            config = dict(
                sandbox=sandbox,
                base_commit=base,
                patch=item.solution,
                test_patch=item.cumulative_tests,
                test_cmds=commands,
                language=language,
                timeout=pipeline.options.validation_timeout_sec,
                fresh_stages=pipeline.options.fresh_validation_stages,
                max_submission_bytes=pipeline.options.max_submission_bytes,
            )
            outcome = validate_pr(**config, pre_patch=previous)
            if outcome.status != "verified" or outcome.flaky:
                raise ChainRejected(outcome.reason or "unverified prefix")
            resolved = outcome.test_cmds
            pre = _statuses(outcome.pre_log, resolved, language, reference=False)
            post = _statuses(outcome.post_log, resolved, language, reference=True)
            new = {key for key, status in pre.items() if status == "FAILED"}
            if set(pre) != set(post) or not earlier.issubset(post) or earlier & new:
                raise ChainRejected("missing or regressed test ID")
            if len(new) < max(1, pipeline.options.min_fail_to_pass):
                raise ChainRejected("insufficient new failures")
            dependent = []
            if item.omitted is not None:
                probe = validate_pr(**config, pre_patch=item.omitted)
                if probe.status != "verified" or probe.flaky or probe.test_cmds != resolved:
                    raise ChainRejected("inconclusive predecessor omission")
                omitted = _statuses(probe.pre_log, resolved, language, reference=False)
                if (
                    set(omitted) != set(post)
                    or _statuses(probe.post_log, resolved, language, reference=True) != post
                ):
                    raise ChainRejected("inconsistent omission manifest")
                dependent = sorted(key for key in new if omitted[key] == "FAILED")
                if not dependent:
                    raise ChainRejected("independent transition")
            task = pipeline._build_task(
                replace(item.pr, base_sha=base),
                item.patch,
                item.cumulative_tests,
                fail_to_pass=sorted(new),
                pass_to_pass=sorted(set(post) - new),
                validation_status="verified",
                timing=outcome.timing,
                mutants=outcome.mutants,
                test_cmds=resolved,
            )
            steps.append(
                HarborStep(
                    name=f"round-{len(steps) + 1}",
                    instruction=task.instruction,
                    oracle_diff=item.patch,
                    test_script=task.test_script,
                    aux_files={k: v for k, v in task.aux_files.items() if k.startswith("tests/")},
                    verifier_timeout_sec=task.verifier["timeout_sec"],
                )
            )
            records.append(
                {**task.repo2env["pr_runtime"], "merge": item.merge, "omission_failures": dependent}
            )
            earlier = set(post)
            previous = item.solution

    except ChainRejected as exc:
        rejections.append(_rejection("validation", item.pr.number, exc))
        if len(steps) < 2:
            raise
        pipeline._emit_progress(f"PR #{item.pr.number}", "skip", str(exc))
        rounds = rounds[: len(steps)]

    owner, repo = pipeline.input.repo.owner_name
    numbers = "-".join(str(item.pr.number) for item in rounds)
    environment = {k: v for k, v in task.aux_files.items() if k.startswith("environment/")}
    assets = [
        base,
        pipeline.bootstrap.image_digest,
        task.environment_dockerfile,
        environment,
        [asdict(step) for step in steps],
    ]
    digest = hashlib.sha256(json.dumps(assets, sort_keys=True).encode()).hexdigest()
    task.repo2env.pop("reward_calibration")
    task.repo2env["pr_runtime"] = {
        "base_commit": base,
        "harbor_min_version": records[0]["harbor_min_version"],
        "fail_to_pass": [test for record in records for test in record["fail_to_pass"]],
        "rounds": records,
        "chain_sha256": digest,
        "split_keys": [f"{owner}/{repo}#{item.pr.number}" for item in rounds],
    }
    return replace(
        task,
        name=f"{repo_slug(owner, repo)}-chain-pr{numbers}",
        description=f"{repo} PR chain",
        instruction="",
        oracle_diff="",
        test_script=None,
        aux_files=environment,
        steps=steps,
        multi_step_reward_strategy="final",
    )


def _validated_prefix(pipeline: PRRuntimePipeline, rejections: list[dict]):
    chain = pipeline.options.chain
    rounds = []
    try:
        candidates = iter_chain(
            chain.checkout,
            *pipeline.input.repo.owner_name,
            chain.numbers,
            token=pipeline._token,
        )
        previous_files = set()
        for item in candidates:
            test_files = set(_files_in_patch(item.own_tests))
            for block in _diff_blocks(item.own_tests):
                if previous_files.intersection(_files_in_patch(block)):
                    hunks = block.partition("\n@@ ")[2]
                    if not hunks or "\n-" in hunks:
                        raise ChainRejected("prior hidden test edited")
            previous_files.update(test_files)
            reason = (
                pipeline._pre_filter(item.pr)
                or pipeline._structural_quality_filter(item.patch, item.own_tests)
                or pipeline._lite_filter(item.pr, item.patch)
            )
            if reason:
                raise ChainRejected(reason)
            rounds.append(item)
    except ChainRejected as exc:
        rejections.append(_rejection("replay", chain.numbers[len(rounds)], exc))
        if len(rounds) < 2:
            raise
        pipeline._emit_progress(f"PR #{chain.numbers[len(rounds)]}", "skip", str(exc))
    sandbox = pipeline._start_validation_sandbox()
    try:
        return _build_chain(pipeline, rounds, sandbox, rejections)
    finally:
        sandbox.cleanup()


def run_chain(pipeline: PRRuntimePipeline, out_dir: Path) -> PipelineResult:
    chain = pipeline.options.chain
    if pipeline.options.skip_validation or pipeline.input.repo.source_kind != "github":
        raise ValueError("PR chains require GitHub and runtime validation")
    cid = "chain:" + "-".join(map(str, chain.numbers))
    rejections = []
    try:
        task = _validated_prefix(pipeline, rejections)
        write_harbor_task(task, out_dir)
    except ChainRejected as exc:
        entry = {"outcome": "skip", "rejections": rejections, "reason": rejections[-1]["reason"]}
        export_candidates(out_dir, "pr_runtime", {cid: entry})
        pipeline._emit_progress("chain", "skip", str(exc))
        return PipelineResult(
            candidates=1, emitted=0, skipped=1, out_dir=out_dir, skip_reasons={str(exc): 1}
        )
    except Exception as exc:
        # Keep the original failure visible without publishing raw command output.
        entry = {
            "outcome": "error",
            "reason": "chain_error",
            "detail": type(exc).__name__,
            "rejections": rejections,
        }
        export_candidates(out_dir, "pr_runtime", {cid: entry})
        raise
    entry = {
        "outcome": "emit",
        "task": task.name,
        "chain_sha256": task.repo2env["pr_runtime"]["chain_sha256"],
        "rounds": chain.numbers[: len(task.steps)],
        "rejections": rejections,
    }
    export_candidates(out_dir, "pr_runtime", {cid: entry})
    pipeline._emit_progress(task.name, "emit")
    return PipelineResult(candidates=1, emitted=1, skipped=0, out_dir=out_dir, skip_reasons={})
