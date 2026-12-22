"""Audit binary Harbor controls against the tasks currently on disk."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

from repo2rlenv.quality.loop.artifacts import parse_task


def _trials(job: Path) -> dict[str, list[tuple[Path, dict]]]:
    if not job.is_dir():
        raise ValueError(f"Expected a Harbor job directory at {job}")
    by_task = defaultdict(list)
    for result in sorted(job.glob("*/result.json")):
        try:
            trial = json.loads(result.read_text(encoding="utf-8"))
            name = trial["task_name"]
            if not isinstance(name, str) or not name:
                raise ValueError("Missing task name")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot identify the trial in {result}") from exc
        by_task[name].append((result, trial))
    return by_task


def _problem(result: Path, trial: dict, checksum: str, agent: str, expected: int) -> str | None:
    try:
        if trial["config"]["agent"]["name"] != agent:
            return "wrong_agent"
        if trial.get("task_checksum") != checksum:
            return "checksum_mismatch"
        if not trial.get("finished_at"):
            return "unfinished"
        if trial.get("exception_info") is not None or any(
            step.get("exception_info") is not None for step in trial.get("step_results") or []
        ):
            return "execution_error"
        exit_code = result.parent / "agent/exit-code.txt"
        if exit_code.exists() and int(exit_code.read_text()) != 0:
            return "execution_error"
        reward = trial["verifier_result"]["rewards"]["reward"]
        if type(reward) not in (int, float) or not math.isfinite(reward):
            return "invalid_result"
        if reward != expected:
            return "unexpected_reward"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return "invalid_result"
    return None


def control_report(dataset: Path, oracle: Path, nop: Path) -> dict:
    """Require all attempts in each supplied job to pass the binary control."""
    controls = [("oracle", _trials(oracle), 1), ("nop", _trials(nop), 0)]
    tasks = []
    seen = set()
    for config in sorted(dataset.rglob("task.toml")):
        task = parse_task(config.parent)
        if task.name in seen:
            raise ValueError(f"Duplicate task name in dataset: {task.name}")
        seen.add(task.name)
        checksum = task.checksum
        row = {"task": task.name, "checksum": checksum, "reason": None}
        for agent, trials, expected in controls:
            if task.name not in trials:
                row["reason"] = f"{agent}_missing"
                break
            for result, trial in trials[task.name]:
                problem = _problem(result, trial, checksum, agent, expected)
                if problem:
                    row["reason"] = f"{agent}_{problem}"
                    row["trial"] = result.parent.name
                    break
            if row["reason"]:
                break
        tasks.append(row)
    if not tasks:
        raise ValueError(f"No task.toml files under {dataset}")
    return {
        "total": len(tasks),
        "failed": sum(t["reason"] is not None for t in tasks),
        "tasks": tasks,
    }
