"""Write Harbor-compliant task directories.

The minimal (text-only) path emits:
  task.toml + instruction.md + solution/patch.diff
No environment/, no tests/. Reward kind = "diff_similarity".

When a pipeline supplies `task.environment_dockerfile` + `task.test_script`
(pr_diff with emit_harbor_env=True, and all _runtime pipelines), the writer
also emits environment/Dockerfile + tests/test.sh and seeds the
[metadata.repo2env.reproducibility] subtable.

A task with `steps` is a Harbor multi-step task: one `[[steps]]` entry per
step in task.toml, and steps/<name>/ holding that step's instruction.md,
tests/ and solution/. The steps share one environment, so each step's oracle
patch applies on top of the earlier steps' patches.

----------------------------------------------------------------------------
Acknowledgment
----------------------------------------------------------------------------
The output FORMAT (task.toml schema, directory layout, /logs/verifier/reward.txt
contract, [metadata] tables) is defined by:

  Harbor Framework (Laude Institute / Terminal-Bench creators)
  https://github.com/harbor-framework/harbor    (Apache-2.0)
  https://www.harborframework.com/docs/tasks

We emit Harbor's format directly so any Harbor-compatible runtime, agent
harness, or downstream framework (OpenReward, SkyRL via Harbor, etc.) can
consume our datasets unchanged. We do NOT depend on the `harbor` Python
package — we generate the file format from scratch. The format itself is a
spec (data layout); using it does not require a license grant. Repo2RLEnv-
specific provenance lives inside Harbor's free-form `[metadata]` table under
the namespaced subtable `[metadata.repo2env]`.

Released under Apache-2.0.
----------------------------------------------------------------------------
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from repo2rlenv.spec.step_names import is_portable_step_name, step_name_key


@dataclass(slots=True)
class HarborStep:
    """One step of a multi-step task, written to steps/<name>/."""

    name: str
    instruction: str
    oracle_diff: str
    test_script: str | None = None
    # Extra files under steps/<name>/ (relative path -> content), e.g.
    # {"tests/f2p.json": ...}. Harbor exposes the step's tests/ at /tests.
    aux_files: dict[str, str] = field(default_factory=dict)
    # Harbor stops the trial after this step when its reward is below this.
    min_reward: float | None = None
    agent_timeout_sec: float = 1800.0
    verifier_timeout_sec: float = 300.0


@dataclass(slots=True)
class HarborTask:
    name: str
    org: str
    description: str
    instruction: str
    oracle_diff: str
    repo2env: dict[str, Any]
    difficulty: str = "medium"
    category: str = "bugfix"
    keywords: list[str] = field(default_factory=list)
    # Optional — only set for sandbox-required pipelines (e.g. pr_runtime).
    # Lite tasks (pr_diff) leave these as None; Harbor falls back to its own
    # default env / test runner for those.
    environment_dockerfile: str | None = None
    test_script: str | None = None
    # Extra files written under the task dir (relative path -> content), e.g.
    # {"tests/verifier.py": ..., "tests/f2p.json": ...}. Harbor exposes tests/
    # at /tests in the container so test.sh can read them.
    aux_files: dict[str, str] = field(default_factory=dict)
    # Extra `[verifier]` keys, e.g. {"environment_mode": "separate"}, and the
    # agent-container paths Harbor copies into that separate verifier.
    verifier: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    # Multi-step tasks only. With steps, the task-level instruction and
    # oracle_diff must be empty: each step carries its own. A task-level
    # test_script is Harbor's fallback for steps that ship no tests/.
    steps: list[HarborStep] = field(default_factory=list)
    # "mean" or "final"; Harbor defaults to "mean" for multi-step tasks.
    multi_step_reward_strategy: str | None = None


def _content_hash(task: HarborTask) -> str:
    h = hashlib.sha256()
    parts = [(s.instruction, s.oracle_diff) for s in task.steps] or [
        (task.instruction, task.oracle_diff)
    ]
    for index, (instruction, oracle_diff) in enumerate(parts):
        if index:
            h.update(b"\0\0")
        h.update(instruction.encode("utf-8"))
        h.update(b"\0")
        h.update(oracle_diff.encode("utf-8"))
    return f"sha256:{h.hexdigest()}"


def _check_steps(task: HarborTask) -> None:
    if task.instruction or task.oracle_diff:
        raise ValueError("a multi-step task carries its instruction and oracle_diff per step")
    if task.multi_step_reward_strategy not in (None, "mean", "final"):
        raise ValueError(
            f"multi_step_reward_strategy must be 'mean' or 'final', "
            f"got {task.multi_step_reward_strategy!r}"
        )
    seen: set[str] = set()
    for step in task.steps:
        if not is_portable_step_name(step.name):
            raise ValueError(f"step name is not a portable name: {step.name!r}")
        if step_name_key(step.name) in seen:
            raise ValueError(f"duplicate step name: {step.name!r}")
        seen.add(step_name_key(step.name))


def _write_asset(path: Path, text: str) -> None:
    # Bundle validation expects a stable file mode even with a private umask.
    # Write LF explicitly so tasks emitted on Windows work inside Linux containers.
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o644)


def _write_solution(sol_dir: Path, oracle_diff: str) -> None:
    sol_dir.mkdir(parents=True, exist_ok=True)
    # patch.diff is the canonical SWE-bench-style oracle (what trainers
    # consume). solve.sh is the shim Harbor's oracle agent runs inside the
    # container: Harbor uploads the solution dir to /solution, so the patch
    # sits next to the script.
    _write_asset(sol_dir / "patch.diff", oracle_diff)
    (sol_dir / "solve.sh").write_text(
        "#!/bin/bash\n"
        "set -euxo pipefail\n"
        "cd /workspace\n"
        "git config --global --add safe.directory /workspace\n"
        'PATCH="$(dirname "$0")/patch.diff"\n'
        'git apply --verbose --reject "$PATCH"\n',
        encoding="utf-8",
        newline="\n",
    )
    (sol_dir / "solve.sh").chmod(0o755)


def _write_test_script(tests_dir: Path, test_script: str) -> None:
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test.sh").write_text(test_script, encoding="utf-8", newline="\n")
    # mark executable; harbor expects test.sh to be runnable
    (tests_dir / "test.sh").chmod(0o755)


def _resolve_aux_target(root: Path, rel_path: str) -> Path:
    # Defensive: keep aux files strictly inside the task or step dir.
    candidate = Path(rel_path)
    if not rel_path or candidate.is_absolute() or candidate.anchor or candidate.drive:
        raise ValueError(f"aux_file path escapes task dir: {rel_path!r}")
    root_resolved = root.resolve()
    target = (root / candidate).resolve()
    if target == root_resolved or not target.is_relative_to(root_resolved):
        raise ValueError(f"aux_file path escapes task dir: {rel_path!r}")
    return target


def _validate_aux_files(root: Path, aux_files: dict[str, str]) -> None:
    for rel_path in aux_files:
        _resolve_aux_target(root, rel_path)


def _write_aux_files(root: Path, aux_files: dict[str, str]) -> None:
    for rel_path, content in aux_files.items():
        target = _resolve_aux_target(root, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_asset(target, content)


def _step_entry(step: HarborStep) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": step.name,
        "agent": {"timeout_sec": step.agent_timeout_sec},
        "verifier": {"timeout_sec": step.verifier_timeout_sec},
    }
    if step.min_reward is not None:
        entry["min_reward"] = step.min_reward
    return entry


def write_harbor_task(task: HarborTask, dest_dir: Path) -> Path:
    """Materialize the task directory at dest_dir/<task.name>. Returns the path."""
    task_path = dest_dir / task.name
    if task.steps:
        _check_steps(task)
        for step in task.steps:
            _validate_aux_files(task_path / "steps" / step.name, step.aux_files)
    _validate_aux_files(task_path, task.aux_files)
    task_path.mkdir(parents=True, exist_ok=True)

    # task.toml
    repo2env = dict(task.repo2env)
    # v0.2.0: introduces [metadata.repo2env.reproducibility] subtable; the bump
    # is additive — old readers ignore the new subtable, new readers see it.
    repo2env.setdefault("spec_version", "0.2.0")
    repo2env.setdefault("content_hash", _content_hash(task))
    from repo2rlenv.emitter.evaluation import generated_evaluation

    repo2env["evaluation"] = generated_evaluation()
    # Default reward kinds — sandbox-required tasks override with
    # test_execution as the primary signal
    if task.test_script is not None or any(step.test_script is not None for step in task.steps):
        repo2env.setdefault("reward_kinds", ["test_execution", "diff_similarity"])
    else:
        repo2env.setdefault("reward_kinds", ["diff_similarity"])

    # For sandbox-required tasks (those that emit environment/Dockerfile),
    # seed [metadata.repo2env.reproducibility] with mode=local_only and the
    # un-pullable local image ref. `repo2rlenv push` rewrites this in-place
    # to mode=registry / inline_dockerfile after the push step.
    if task.environment_dockerfile is not None and "reproducibility" not in repo2env:
        bootstrap_image = ""
        # Derive from the Dockerfile's first FROM line so we don't need the
        # caller to plumb it separately. Matches the same anchor used by
        # `registry.integration._FROM_LINE_RE`.
        m = re.search(
            r"^(\s*FROM\s+)(\S+)", task.environment_dockerfile, re.IGNORECASE | re.MULTILINE
        )
        if m:
            bootstrap_image = m.group(2).strip()
        repo2env["reproducibility"] = {
            "mode": "local_only",
            "image_ref": bootstrap_image or "local/r2e-bootstrap:unknown",
            "image_tag": bootstrap_image or "local/r2e-bootstrap:unknown",
            "image_visibility": "private",
        }

    # Harbor's task.toml requires `task.name` in `<org>/<name>` format —
    # validated at load-time by harbor.models.task.config.PackageInfo. We
    # keep the filesystem-safe slug (with `__` for path safety) as the
    # directory name, but emit the schema-required `org/slug` form in
    # task.toml so harbor accepts the task.
    qualified_name = f"{task.org}/{task.name}"
    payload: dict[str, Any] = {
        "version": "1.0",
        "task": {
            "name": qualified_name,
            "description": task.description,
        },
        "metadata": {
            "difficulty": task.difficulty,
            "category": task.category,
            "keywords": task.keywords,
            "repo2env": repo2env,
        },
        "agent": {"timeout_sec": 1800.0},
        "verifier": {"timeout_sec": 300.0, **task.verifier},
    }
    if task.artifacts:
        payload["artifacts"] = [dict(artifact) for artifact in task.artifacts]
    if task.steps:
        # Multi-step tasks use Harbor task schema 1.1.
        payload["version"] = "1.1"
        if task.multi_step_reward_strategy is not None:
            payload["multi_step_reward_strategy"] = task.multi_step_reward_strategy
        payload["steps"] = [_step_entry(step) for step in task.steps]
    manifest = task_path / "task.toml"
    manifest.write_bytes(tomli_w.dumps(payload).encode("utf-8"))
    manifest.chmod(0o644)

    if task.steps:
        for step in task.steps:
            step_dir = task_path / "steps" / step.name
            step_dir.mkdir(parents=True, exist_ok=True)
            _write_asset(step_dir / "instruction.md", step.instruction)
            _write_solution(step_dir / "solution", step.oracle_diff)
            if step.test_script is not None:
                _write_test_script(step_dir / "tests", step.test_script)
            _write_aux_files(step_dir, step.aux_files)
    else:
        _write_asset(task_path / "instruction.md", task.instruction)
        _write_solution(task_path / "solution", task.oracle_diff)

    # Optional environment/Dockerfile + tests/test.sh — written only for
    # sandbox-required tasks (pr_runtime, future commit_runtime, etc.).
    if task.environment_dockerfile is not None:
        env_dir = task_path / "environment"
        env_dir.mkdir(exist_ok=True)
        _write_asset(env_dir / "Dockerfile", task.environment_dockerfile)
    if task.test_script is not None:
        _write_test_script(task_path / "tests", task.test_script)

    # Auxiliary task files (relative paths under the task dir). Harbor mounts
    # the task's tests/ dir into the container at /tests, so a pipeline can
    # ship e.g. tests/verifier.py + tests/f2p.json + tests/p2p.json as plain,
    # inspectable artifacts and have test.sh read them — instead of baking
    # everything as base64 blobs inside test.sh.
    _write_aux_files(task_path, task.aux_files)

    return task_path
