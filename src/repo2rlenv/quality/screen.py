"""Count blind solver outcomes in completed Harbor jobs without running anything."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from repo2rlenv.quality.controls import _trials
from repo2rlenv.quality.loop.artifacts import parse_task


def _solver(trial: dict, ignored: frozenset[str]) -> dict:
    try:
        agent = trial["config"]["agent"]
        kept = {k: v for k, v in (agent.get("kwargs") or {}).items() if k not in ignored}
        kwargs = json.dumps(kept, sort_keys=True, default=str)
        return {
            "agent": agent.get("import_path") or agent.get("name"),
            "model": agent.get("model_name"),
            "kwargs_sha256": hashlib.sha256(kwargs.encode()).hexdigest(),
        }
    except (KeyError, TypeError, AttributeError):
        return {"agent": None, "model": None, "kwargs_sha256": None}


def _outcome(result: Path, trial: dict, success: float) -> tuple[str, str | None]:
    try:
        if not trial.get("finished_at"):
            return "ungraded", "unfinished"
        steps = [step.get("exception_info") for step in trial.get("step_results") or []]
        error = next((e for e in [trial.get("exception_info"), *steps] if e is not None), None)
        if error is not None:
            return "ungraded", str(error.get("exception_type") or "unknown_exception")
        exit_code = result.parent / "agent/exit-code.txt"
        if exit_code.exists() and int(exit_code.read_text()) != 0:
            return "ungraded", "agent_exit_code"
        reward = trial["verifier_result"]["rewards"]["reward"]
        if trial.get("reward_valid") is False or type(reward) not in (int, float):
            return "ungraded", "invalid_result"
        if not math.isfinite(reward):
            return "ungraded", "invalid_result"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return "ungraded", "invalid_result"
    return ("solved" if reward >= success else "unsolved"), None


def _cost(trial: dict) -> float | None:
    """Follow Harbor's TrialResult.compute_token_cost_totals for saved trial JSON."""
    agent = trial.get("agent_result")
    if agent is not None:
        contexts = [agent]
    else:
        steps = trial.get("step_results")
        if not isinstance(steps, list):
            return None
        contexts = [step.get("agent_result") for step in steps if isinstance(step, dict)]

    total = None
    for context in contexts:
        cost = context.get("cost_usd") if isinstance(context, dict) else None
        if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
            total = (total or 0.0) + cost
    return total


def screen_report(
    dataset: Path,
    jobs: list[Path],
    *,
    success_reward: float = 1.0,
    ignore_kwargs: frozenset[str] = frozenset(),
) -> dict:
    """Group every attempt by task checksum and solver configuration, reporting raw counts.

    Agent kwargs named in ``ignore_kwargs`` (such as per-attempt config paths) don't split solver groups."""
    if not math.isfinite(success_reward):
        raise ValueError("The success reward must be a finite number")
    checksums = {}
    for config in sorted(dataset.rglob("task.toml")):
        task = parse_task(config.parent)
        if task.name in checksums:
            raise ValueError(f"Duplicate task name in dataset: {task.name}")
        checksums[task.name] = task.checksum
    if not checksums:
        raise ValueError(f"No task.toml files under {dataset}")
    if len({job.resolve() for job in jobs}) != len(jobs):
        raise ValueError("Supply each Harbor job directory once")

    groups: dict[tuple, dict] = {}
    seen = set()
    unmatched = 0
    for job in jobs:
        for name, trials in _trials(job).items():
            if name not in checksums:
                unmatched += len(trials)
                continue
            for result, trial in trials:
                trial_id = trial.get("id")
                if trial_id is not None and trial_id in seen:
                    raise ValueError(f"Trial {trial_id} appears more than once in {result}")
                seen.add(trial_id)
                solver = _solver(trial, ignore_kwargs)
                checksum = trial.get("task_checksum")
                key = (name, str(checksum), json.dumps(solver, sort_keys=True))
                group = groups.setdefault(
                    key,
                    {
                        "task": name,
                        "checksum": checksum,
                        "current": checksum == checksums[name],
                        "solver": solver,
                        "attempts": 0,
                        "solved": 0,
                        "unsolved": 0,
                        "ungraded": 0,
                        "ungraded_reasons": {},
                        "cost_usd": None,
                        "costed_attempts": 0,
                        "unsolved_trials": [],
                        "ungraded_trials": [],
                    },
                )
                outcome, reason = _outcome(result, trial, success_reward)
                group["attempts"] += 1
                group[outcome] += 1
                if outcome != "solved":
                    group[f"{outcome}_trials"].append(str(result.parent))
                if reason:
                    reasons = group["ungraded_reasons"]
                    reasons[reason] = reasons.get(reason, 0) + 1
                cost = _cost(trial)
                if cost is not None:
                    group["cost_usd"] = (group["cost_usd"] or 0.0) + cost
                    group["costed_attempts"] += 1

    rows = sorted(
        groups.values(),
        key=lambda g: (
            g["task"],
            not g["current"],
            json.dumps(g["solver"], sort_keys=True),
            str(g["checksum"]),
        ),
    )
    screened = {g["task"] for g in rows if g["current"]}
    costs = [g["cost_usd"] for g in rows if g["cost_usd"] is not None]
    return {
        "tasks": len(checksums),
        "ignored_kwargs": sorted(ignore_kwargs),
        "attempts": sum(g["attempts"] for g in rows),
        "solved": sum(g["solved"] for g in rows),
        "unsolved": sum(g["unsolved"] for g in rows),
        "ungraded": sum(g["ungraded"] for g in rows),
        "cost_usd": sum(costs) if costs else None,
        "costed_attempts": sum(g["costed_attempts"] for g in rows),
        "unscreened": sorted(set(checksums) - screened),
        "unmatched_trials": unmatched,
        "groups": rows,
    }
