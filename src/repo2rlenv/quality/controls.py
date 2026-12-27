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
        config = trial["config"]["agent"]
        if (config.get("import_path") or config.get("name")) != agent:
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


def _targets(targets: list[list[str]], extra_labels: set[str]) -> dict[str, dict[str, str]]:
    by_label: dict[str, dict[str, str]] = defaultdict(dict)
    for label, task, checksum in targets:
        if label not in extra_labels:
            raise ValueError(
                f"Target label {label!r} is not an additional --control; oracle and nop apply to every task"
            )
        if task in by_label[label]:
            raise ValueError(f"Duplicate target for control {label!r}: {task}")
        by_label[label][task] = checksum
    return by_label


def control_report(
    dataset: Path,
    oracle: Path,
    nop: Path,
    *,
    extra: list[list[str]] | None = None,
    targets: list[list[str]] | None = None,
) -> dict:
    """Require all attempts in each supplied job to pass the binary control.

    An additional control applies to every task unless ``targets`` names the tasks
    (with their current checksums) it applies to.
    """
    controls = {"oracle": ("oracle", _trials(oracle), 1), "nop": ("nop", _trials(nop), 0)}
    for label, agent, reward, job in extra or []:
        if not label.strip() or label in controls or not agent.strip() or reward not in {"0", "1"}:
            raise ValueError(
                "Use a unique control label, agent, binary reward (0 or 1) and job directory"
            )
        controls[label] = (agent, _trials(Path(job)), int(reward))
    targeted = _targets(targets or [], set(controls) - {"oracle", "nop"})
    tasks = []
    seen = set()
    for config in sorted(dataset.rglob("task.toml")):
        task = parse_task(config.parent)
        if task.name in seen:
            raise ValueError(f"Duplicate task name in dataset: {task.name}")
        seen.add(task.name)
        checksum = task.checksum
        row = {"task": task.name, "checksum": checksum, "reason": None}
        failures = []
        applied = [
            label for label in controls if label not in targeted or task.name in targeted[label]
        ]
        for label in applied:
            agent, trials, expected = controls[label]
            if task.name not in trials:
                failures.append({"reason": f"{label}_missing"})
                continue
            for result, trial in trials[task.name]:
                problem = _problem(result, trial, checksum, agent, expected)
                if problem:
                    failure = {"reason": f"{label}_{problem}", "trial": result.parent.name}
                    if extra and problem == "unexpected_reward":
                        failure.update(
                            expected=expected, actual=trial["verifier_result"]["rewards"]["reward"]
                        )
                    failures.append(failure)
        if failures:
            row.update(failures[0])
        if extra:
            row["controls"] = applied
            row["failures"] = failures
        tasks.append(row)
    if not tasks:
        raise ValueError(f"No task.toml files under {dataset}")
    checksums = {task["task"]: task["checksum"] for task in tasks}
    for label, wanted in targeted.items():
        for name, checksum in wanted.items():
            if name not in checksums:
                raise ValueError(f"Control {label!r} targets an unknown task: {name}")
            if checksum != checksums[name]:
                raise ValueError(
                    f"Control {label!r} targets {name} at checksum {checksum}, "
                    f"but the dataset has {checksums[name]}"
                )
    return {
        "total": len(tasks),
        "failed": sum(t["reason"] is not None for t in tasks),
        "tasks": tasks,
    }
