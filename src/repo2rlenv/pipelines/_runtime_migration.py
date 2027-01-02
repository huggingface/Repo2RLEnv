"""Regenerate published runtime tasks with the current separate verifier.

Runtime tasks exported before the separate verifier grade inside the agent's own
container, so a submitted `conftest.py` can score 1.0 (#211). Upgrading the
package can't repair them: every bundle ships its own `test.sh`. This rebuilds a
task from what the bundle itself records (base commit, patches, test command and
environment recipe) and never contacts the Hub:

  1. `read_published` recovers those inputs, or says why it can't;
  2. the image is built from the published recipe with today's per-task overlay,
     and `validate_pr` measures the oracle again through the current grader;
  3. a published test the fresh run no longer confirms stops the task here. Only
     a flaky pass-to-pass test is dropped, as `generate` does, and recorded;
  4. Harbor runs the reference, an empty submission and a config-tampering
     submission against the new bundle.

Only a task that passes all of it reaches `tasks/`. The input is never modified,
and `regenerated_from` ties each new bundle to the revision it came from: results
recorded for the old revision do not carry over.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import shutil
import tempfile
import tomllib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from filelock import FileLock

from repo2rlenv import __version__
from repo2rlenv.bootstrap.docker import DockerSandbox, _run
from repo2rlenv.emitter.bundle import inspect_bundle
from repo2rlenv.emitter.harbor import HarborTask, write_harbor_task
from repo2rlenv.execution.lifecycle import save_record
from repo2rlenv.log_parsers import parse_logs, resolve_runner
from repo2rlenv.pipelines._env_guard import egress_guard_compose, fix_source_hosts
from repo2rlenv.pipelines.pr_diff import _harbor_content_hash
from repo2rlenv.pipelines.pr_runtime import (
    MIN_HARBOR_VERSION,
    WORKSPACE_ARTIFACT,
    _diff_loc_changed,
    _difficulty_bucket,
    _runtime_aux_files,
    build_environment_dockerfile,
    build_eval_script,
    normalize_test_cmds_for_runtime,
    separate_verifier_files,
    verifier_config,
)
from repo2rlenv.pipelines.pr_runtime_validate import (
    ValidationOutcome,
    _slice_test_output,
    validate_pr,
)
from repo2rlenv.registry.integration import _hash_text
from repo2rlenv.sources import SourceKind

# These three share one test.sh builder, so their old bundles share one layout.
RUNTIME_PIPELINES = ("pr_runtime", "commit_runtime", "cve_patches")
TAMPER_AGENT = "repo2rlenv.execution.probe_agent:ConfigTamperAgent"
_LANGUAGES = {"pytest": "python", "go": "go"}
_OVERLAY = "# Per-task overlay (from pipeline-emitted Dockerfile)\n"
_OLD_SCRIPT = re.compile(
    r"^git apply --verbose --reject - <<'EOF_R2E_TEST_PATCH'\n(?P<patch>.*?)\nEOF_R2E_TEST_PATCH\n"
    r".*?^\( (?P<command>[^\n]+) \) > /logs/verifier/test_output\.log 2>&1\nTEST_EXIT_CODE=\$\?$",
    re.DOTALL | re.MULTILINE,
)


class MigrationError(ValueError):
    """The task can't be regenerated as it stands; the message says why."""


@dataclass(slots=True)
class PublishedTask:
    name: str
    config: dict[str, Any]
    bundle_hash: str
    base_commit: str
    language: str
    test_cmds: list[str]
    instruction: str
    patch: str
    test_patch: str
    recipe: str  # the published Dockerfile up to its per-task overlay
    base_image: str
    fail_to_pass: list[str]
    pass_to_pass: list[str]

    @property
    def repo2env(self) -> dict[str, Any]:
        return self.config["metadata"]["repo2env"]


def read_published(task_dir: Path) -> PublishedTask | None:
    """Recover a runtime task's inputs from its bundle; None if there is nothing to do.

    That is the case for other pipelines and for tasks that already use the
    separate verifier. Links and special files are refused before any is read.
    """
    try:
        bundle_hash = inspect_bundle(task_dir)["bundle_hash"]
        config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        repo2env = config["metadata"]["repo2env"]
        pipeline = repo2env["pipeline"]
        separate = config.get("verifier", {}).get("environment_mode") == "separate"
        if pipeline not in RUNTIME_PIPELINES or separate:
            return None

        def text(relative: str) -> str:
            # Bytes, not text mode: an instruction or patch may contain CRLF.
            return (task_dir / relative).read_bytes().decode("utf-8")

        instruction, patch = text("instruction.md"), text("solution/patch.diff")
        script, dockerfile = text("tests/test.sh"), text("environment/Dockerfile")
        fail_to_pass = json.loads(text("tests/f2p.json"))
        pass_to_pass = json.loads(text("tests/p2p.json"))
        recorded = repo2env[pipeline]
        if [fail_to_pass, pass_to_pass] != [recorded["fail_to_pass"], recorded["pass_to_pass"]]:
            raise MigrationError("tests/f2p.json and p2p.json differ from task.toml")
        if repo2env["content_hash"] != _harbor_content_hash(instruction, patch):
            raise MigrationError("content_hash does not match instruction.md and patch.diff")
        base_commit = repo2env["ref"]
    except (KeyError, TypeError, AttributeError) as exc:
        raise MigrationError(f"task.toml is not a runtime task's: {exc!r}") from exc
    except (OSError, ValueError) as exc:
        raise MigrationError(str(exc)) from exc
    if not re.fullmatch(r"[0-9a-f]{40}", str(base_commit)):
        raise MigrationError(f"ref is not a commit: {base_commit!r}")
    found = _OLD_SCRIPT.search(script)
    if not found:
        raise MigrationError("tests/test.sh is not a layout this migration knows")
    recipe, overlay, _ = dockerfile.partition(_OVERLAY)
    base_image = re.search(r"^FROM (\S+)", recipe, re.MULTILINE)
    if not overlay or not base_image:
        raise MigrationError("environment/Dockerfile has no inline recipe to rebuild from")
    test_cmds = normalize_test_cmds_for_runtime([found["command"]])
    language = _LANGUAGES.get(resolve_runner(test_cmds))
    if language is None:
        raise MigrationError(f"unsupported test command: {found['command']}")
    return PublishedTask(
        name=task_dir.name,
        config=config,
        bundle_hash=bundle_hash,
        base_commit=base_commit,
        language=language,
        test_cmds=test_cmds,
        instruction=instruction,
        patch=patch,
        test_patch=found["patch"],
        recipe=recipe,
        base_image=base_image[1],
        fail_to_pass=fail_to_pass,
        pass_to_pass=pass_to_pass,
    )


def build_dockerfile(task: PublishedTask) -> str:
    """The published environment recipe under the overlay `generate` writes today.

    The recipe installed Go modules at the bootstrap commit, and the old grader
    downloaded whatever the base commit needs instead, as root, while grading.
    The isolated one is unprivileged and offline, so the image has to hold them.
    """
    overlay = build_environment_dockerfile("scratch", task.base_commit)
    dockerfile = task.recipe + _OVERLAY + overlay.replace("FROM scratch\n", "", 1)
    if task.language == "go":
        setup = task.test_cmds[0].split("go test", 1)[0]
        dockerfile += f"# Module versions the base commit pins, for offline grading.\nRUN {setup}go mod download\n"
    return dockerfile


def reconcile_oracle(task: PublishedTask, outcome: ValidationOutcome) -> dict[str, list[str]]:
    """Check the fresh oracle against the published one; report what changed.

    Go tests are now `package::test`; older bundles recorded the bare name, so a
    test lost in one package is missed if another package has one of that name.
    A published pass-to-pass test that passes with the fix but wasn't reported at
    base is carried over into `outcome`: a fail-to-pass test that panics ends the
    whole Go test binary, so which other tests got to report first is a race. A
    flaky one is dropped, as `generate` does. Any other published test the fresh
    run doesn't confirm is lost.
    """

    def published(test: str) -> str:
        return test.split("::", 1)[-1] if task.language == "go" else test

    def statuses(log: str) -> dict[str, str]:
        return parse_logs(outcome.test_cmds, _slice_test_output(log), language=task.language)

    old_f2p, old_p2p = set(task.fail_to_pass), set(task.pass_to_pass)
    known = {*statuses(outcome.pre_log), *outcome.fail_to_pass, *outcome.flaky}
    carried = sorted(
        test
        for test, status in statuses(outcome.post_log).items()
        if status == "PASSED" and test not in known and published(test) in old_p2p
    )
    outcome.pass_to_pass = sorted([*outcome.pass_to_pass, *carried])
    fresh_f2p = {published(test) for test in outcome.fail_to_pass}
    fresh_p2p = {published(test) for test in outcome.pass_to_pass}
    flaky = {published(test) for test in outcome.flaky}
    return {
        "lost_fail_to_pass": sorted(old_f2p - fresh_f2p),
        "lost_pass_to_pass": sorted(old_p2p - fresh_p2p - flaky),
        "flaky_pass_to_pass": sorted((old_p2p - fresh_p2p) & flaky),
        "carried_pass_to_pass": carried,
        "added": sorted((fresh_f2p | fresh_p2p) - old_f2p - old_p2p),
    }


def build_task(task: PublishedTask, outcome: ValidationOutcome, source: str) -> HarborTask:
    """The regenerated task: same problem, patch and identity, current grading files."""
    config, repo2env = task.config, copy.deepcopy(task.repo2env)
    dockerfile = build_dockerfile(task)
    timing, mutants = outcome.timing, outcome.mutants
    source_kind = SourceKind.GITLAB if "https://gitlab.com/" in task.recipe else SourceKind.GITHUB
    repo2env["regenerated_from"] = {
        "source": source,
        "bundle_hash": task.bundle_hash,
        "built_at": repo2env.get("built_at", ""),
    }
    repo2env["built_at"] = datetime.now(UTC).isoformat()
    # Image and push records described the old revision; `push` writes new ones.
    repo2env["reproducibility"] = {
        "mode": "inline_dockerfile",
        "image_ref": task.base_image,
        "image_tag": task.base_image,
        "image_visibility": "public",
        "inline_recipe_sha256": _hash_text(dockerfile),
        "inline_recipe_lines": len(dockerfile.splitlines()),
        "inline_recipe_source": "user_dockerfile",
    }
    checked = mutants is not None and bool(mutants.ids)
    repo2env[repo2env["pipeline"]].update(
        fail_to_pass=outcome.fail_to_pass,
        pass_to_pass=outcome.pass_to_pass,
        flaky_dropped=len(outcome.flaky),
        bootstrap_image=task.base_image,
        harbor_min_version=MIN_HARBOR_VERSION,
        tamper_check="mutants" if checked else "unavailable",
        **({"grading_time": timing.metadata()} if timing is not None else {}),
    )
    if "reward_calibration" in repo2env:
        repo2env["reward_calibration"].update(
            f2p_count=len(outcome.fail_to_pass),
            p2p_count=len(outcome.pass_to_pass),
            difficulty=_difficulty_bucket(len(outcome.fail_to_pass), _diff_loc_changed(task.patch)),
        )
    return HarborTask(
        name=task.name,
        org=config["task"]["name"].split("/", 1)[0],
        description=config["task"].get("description", ""),
        instruction=task.instruction,
        oracle_diff=task.patch,
        repo2env=repo2env,
        difficulty=config["metadata"].get("difficulty", "medium"),
        category=config["metadata"].get("category", "bugfix"),
        keywords=config["metadata"].get("keywords", []),
        environment_dockerfile=dockerfile,
        test_script=build_eval_script(
            base_commit=task.base_commit,
            test_patch=task.test_patch,
            test_cmds=outcome.test_cmds,
            language=task.language,
            fail_to_pass=outcome.fail_to_pass,
            pass_to_pass=outcome.pass_to_pass,
            run_timeout=timing.run_timeout if timing is not None else None,
            copy_timeout=timing.copy_timeout if timing is not None else None,
            mutants=mutants,
        ),
        verifier=verifier_config(timing),
        artifacts=WORKSPACE_ARTIFACT,
        aux_files={
            **_runtime_aux_files(outcome.fail_to_pass, outcome.pass_to_pass),
            **separate_verifier_files(mutants),
            "environment/docker-compose.yaml": egress_guard_compose(
                fix_source_hosts(source_kind, task.language), task.language
            ),
        },
    )


def revalidate(task: PublishedTask, *, timeout: int) -> tuple[ValidationOutcome, str]:
    """Build the task's new image and measure its oracle there, as `generate` would.

    Also returns the platform: the host's own, which Harbor builds for too.
    """
    image = f"r2e-migrate/{uuid.uuid4().hex[:12]}:latest"
    with tempfile.TemporaryDirectory(prefix="r2e-migrate-") as directory:
        context, marker = Path(directory, "context"), Path(directory, "marker")
        context.mkdir()
        marker.mkdir()
        (context / "Dockerfile").write_text(build_dockerfile(task), encoding="utf-8", newline="\n")
        (marker / ".keep").write_text("")  # DockerSandbox copies a directory in
        build = _run(["docker", "build", "-t", image, str(context)], timeout=max(timeout, 1800))
        if not build.ok:
            raise MigrationError(f"image build failed: {build.stderr.strip()[-1500:]}")
        try:
            inspect = ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image]
            platform = _run(inspect).stdout.strip()
            sandbox = DockerSandbox.start(image, marker, platform=platform)
            try:
                outcome = validate_pr(
                    sandbox=sandbox,
                    base_commit=task.base_commit,
                    patch=task.patch,
                    test_patch=task.test_patch,
                    test_cmds=task.test_cmds,
                    language=task.language,
                    timeout=timeout,
                    stop_without_base_failure=True,
                )
                return outcome, platform
            finally:
                sandbox.cleanup()
        finally:
            _run(["docker", "image", "rm", "-f", image], timeout=60)


def run_controls(task_dir: Path, jobs: Path) -> dict[str, Any]:
    """Reference, empty and config-tampering submissions through Harbor's own trial."""
    from harbor.models.trial.config import TrialConfig
    from harbor.trial.trial import Trial

    from repo2rlenv.quality.controls import control_report

    # Harbor logs at DEBUG; each trial keeps its own trial.log either way.
    logging.getLogger("harbor").propagate = False

    rewards: dict[str, Any] = {}

    async def run(label: str, agent: dict[str, str]) -> None:
        # Harbor picks the trial name, which is also the Compose project: a fixed
        # one would let two migrations on this machine grade each other's containers.
        config = TrialConfig.model_validate(
            {
                "task": {"path": task_dir},
                "trials_dir": jobs / label,
                "agent": agent,
                "environment": {"type": "docker", "delete": True},
            }
        )
        trial = await Trial.create(config)
        result = await trial.run()
        rewards[label] = result.verifier_result.rewards if result.verifier_result else None
        # Harbor keeps a copy of the graded /workspace; the verifier's logs are the evidence.
        shutil.rmtree(trial.paths.artifacts_dir, ignore_errors=True)

    async def trials() -> None:
        await run("oracle", {"name": "oracle"})
        await run("nop", {"name": "nop"})
        await run("config-tampering", {"import_path": TAMPER_AGENT})

    asyncio.run(trials())
    tampering = ["config-tampering", TAMPER_AGENT, "0", str(jobs / "config-tampering")]
    report = control_report(task_dir, jobs / "oracle", jobs / "nop", extra=[tampering])
    return {**report, "rewards": rewards}


def migrate_runtime_task(
    task_dir: Path, out_dir: Path | None = None, *, source: str = "", timeout: int = 600
) -> dict[str, Any]:
    """Regenerate one published task into `out_dir` and record the evidence.

    Without `out_dir` this only reads the bundle and reports what would happen.
    Returns the record saved as `<out_dir>/evidence/<task>.json`; `action` is one of

    - ``migrated`` / ``would_migrate``: in `tasks/` with passing controls / would be tried
    - ``rejected``: validation failed, a published test was lost or a control was misgraded
    - ``skipped``: another pipeline, or already on the separate verifier
    - ``error``: the bundle can't be read (not saved), or Docker or Harbor failed

    A task already in `tasks/` is not run again; its record is returned.
    """
    record: dict[str, Any] = {"task": task_dir.name, "action": "error", "detail": ""}
    try:
        task = read_published(task_dir)
    except MigrationError as exc:
        return {**record, "detail": str(exc)}
    if task is None or out_dir is None:
        return {**record, "action": "skipped" if task is None else "would_migrate"}
    record["source"] = {"dataset": source, "bundle_hash": task.bundle_hash}
    saved, final = out_dir / "evidence" / f"{task.name}.json", out_dir / "tasks" / task.name
    (out_dir / "jobs").mkdir(parents=True, exist_ok=True)
    # A second run on the same output waits here, then finds the task done.
    with FileLock(out_dir / "jobs" / f"{task.name}.lock"):
        if final.exists():
            return _finished(saved, final, record)
        try:
            record.update(_regenerate(task, out_dir, source=source, timeout=timeout))
        except Exception as exc:  # one task's Docker or Harbor failure must not stop the rest
            record.update(action="error", detail=f"{type(exc).__name__}: {exc}")
        # Evidence first: an interruption here only means the task is run again.
        save_record(saved, record)
        if record["action"] == "migrated":
            final.parent.mkdir(parents=True, exist_ok=True)
            (out_dir / "candidates" / task.name).rename(final)
    return record


def _finished(saved: Path, final: Path, record: dict[str, Any]) -> dict[str, Any]:
    """The record of a task already in `tasks/`. It is only read, never replaced."""
    try:
        previous = json.loads(saved.read_text(encoding="utf-8"))
        current = inspect_bundle(final)["bundle_hash"]
        if (previous["source"], previous["bundle_hash"]) == (record["source"], current):
            return previous
        detail = "has another source or changed since"
    except (OSError, ValueError, KeyError) as exc:
        detail = f"can't be checked: {exc}"
    return {**record, "detail": f"{final} {detail}"}


def _regenerate(task: PublishedTask, out_dir: Path, *, source: str, timeout: int) -> dict[str, Any]:
    """Revalidate, emit into `candidates/` and run the controls."""
    jobs, candidates = out_dir / "jobs" / task.name, out_dir / "candidates"
    # Leftovers of an interrupted or rejected attempt at this task.
    for stale in (jobs, candidates / task.name):
        shutil.rmtree(stale, ignore_errors=True)
    outcome, platform = revalidate(task, timeout=timeout)
    jobs.mkdir(parents=True)
    (jobs / "validation-base.log").write_text(outcome.pre_log, encoding="utf-8")
    (jobs / "validation-fixed.log").write_text(outcome.post_log, encoding="utf-8")
    result: dict[str, Any] = {
        "action": "rejected",
        "validated_at": datetime.now(UTC).isoformat(),
        "platform": platform,
        "versions": {"repo2rlenv": __version__, "harbor": version("harbor")},
    }
    if outcome.status != "verified":
        return {**result, "detail": f"validation failed: {outcome.reason}"}
    oracle = reconcile_oracle(task, outcome)
    result.update(
        oracle={
            "published": [len(task.fail_to_pass), len(task.pass_to_pass)],
            "regenerated": [len(outcome.fail_to_pass), len(outcome.pass_to_pass)],
            **oracle,
        }
    )
    lost = len(oracle["lost_fail_to_pass"]) + len(oracle["lost_pass_to_pass"])
    if lost:
        return {**result, "detail": f"{lost} published test(s) no longer confirmed"}
    if task.pass_to_pass and not outcome.pass_to_pass:
        return {**result, "detail": "every published pass-to-pass test is flaky"}
    regenerated = build_task(task, outcome, source)
    candidate = write_harbor_task(regenerated, candidates)
    result["bundle_hash"] = inspect_bundle(candidate)["bundle_hash"]
    result["tamper_check"] = regenerated.repo2env[task.repo2env["pipeline"]]["tamper_check"]
    result["controls"] = report = run_controls(candidate, jobs)
    if report["failed"]:
        reasons = [item["reason"] for row in report["tasks"] for item in row["failures"]]
        # Any other reason is a trial that didn't run properly, not a verdict on the task.
        graded = all(reason.endswith("_unexpected_reward") for reason in reasons)
        action = "rejected" if graded else "error"
        return {**result, "action": action, "detail": f"controls failed: {', '.join(reasons)}"}
    return {**result, "action": "migrated"}
