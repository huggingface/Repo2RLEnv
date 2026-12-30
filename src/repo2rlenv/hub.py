"""HF Hub push/pull for Repo2RLEnv datasets.

Generates a Harbor-compatible registry.json at the dataset root pointing at
the HF dataset's git URL + commit SHA, plus a friendly README dataset card.
Anyone can then `harbor download <task> --registry-url <hf-resolve-url>` to
pull tasks; this is verified to round-trip through `harbor`'s standard
git-clone path.

----------------------------------------------------------------------------
Acknowledgment
----------------------------------------------------------------------------
The `registry.json` format used here is Harbor's legacy registry format,
documented at:

  Harbor Framework (Laude Institute / Terminal-Bench creators)
  https://github.com/harbor-framework/harbor    (Apache-2.0)

We chose this format because (a) Harbor's existing `download` CLI parses it
out of the box (we tested), (b) HF Hub datasets are git repos, so an HF
dataset can serve registry.json AND host the task git references — closing
the loop with zero Harbor patches. We do NOT depend on the harbor Python
package; this module uses only `huggingface_hub` and stdlib JSON.

Released under Apache-2.0.
----------------------------------------------------------------------------
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo2rlenv.auth import resolve_hf_token
from repo2rlenv.manifest import ManifestCheck, check_manifest
from repo2rlenv.spec.input import AuthSpec

logger = logging.getLogger(__name__)


# Harbor Visualiser Space — the public viewer that renders each pushed dataset's
# task spec in the browser. Override with `R2E_VISUALISER_URL` env var to point
# at a fork / dev deployment.
VISUALISER_BASE_URL = os.environ.get(
    "R2E_VISUALISER_URL",
    "https://huggingface.co/spaces/HuggingFaceH4/harbor-visualiser",
)


@dataclass(slots=True)
class PushResult:
    repo_id: str
    commit_sha: str
    registry_url: str
    task_count: int


@dataclass(slots=True)
class PullResult:
    repo_id: str
    local_dir: Path
    task_count: int
    snapshot_path: Path  # actual on-disk location after snapshot_download
    manifest_check: ManifestCheck | None = None  # Hub pulls only


def _build_manifest(tasks_dir: Path, *, repo_id: str, pipeline: str) -> str:
    """Per-task composition manifest from the staged task.toml files.

    One row per task: repo, PR URL, base commit, language hint, reward kinds,
    difficulty + F2P/P2P counts (when stamped). Lets a consumer machine-check
    the benchmark composition without downloading every task. Does NOT include
    oracle/build status — that's a validation-time artifact a launch harness
    can augment.
    """
    import tomllib

    rows = []
    for td in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
        toml_path = td / "task.toml"
        if not toml_path.is_file():
            continue
        try:
            r2e = tomllib.loads(toml_path.read_text(encoding="utf-8"))["metadata"]["repo2env"]
        except (KeyError, ValueError, OSError):
            continue
        sub = r2e.get(r2e.get("pipeline", ""), {})
        cal = r2e.get("reward_calibration", {})
        rows.append(
            {
                "task_id": td.name,
                "repo": r2e.get("repo"),
                "ref": r2e.get("ref"),
                "reference": r2e.get("reference") or sub.get("pr_url"),
                "reward_kinds": r2e.get("reward_kinds"),
                "f2p_count": cal.get("f2p_count"),
                "p2p_count": cal.get("p2p_count"),
                "loc_changed": cal.get("loc_changed"),
                "difficulty": cal.get("difficulty"),
            }
        )
    manifest = {
        "dataset": repo_id,
        "pipeline": pipeline,
        "task_count": len(rows),
        "spec": "harbor task + [metadata.repo2env]",
        "note": (
            "Per-task composition record. oracle/build status is a "
            "validation-time artifact and is not included here."
        ),
        "tasks": rows,
    }
    return json.dumps(manifest, indent=2)


def _build_registry_json(
    repo_id: str,
    commit_sha: str,
    dataset_name: str,
    description: str,
    task_dirs: list[str],
) -> list[dict[str, Any]]:
    """Harbor's legacy registry.json format — list of DatasetSpec rows."""
    git_url = f"https://huggingface.co/datasets/{repo_id}"
    return [
        {
            "name": dataset_name,
            "version": "1.0",
            "description": description,
            "tasks": [
                {
                    "name": Path(task).name,
                    "git_url": git_url,
                    "git_commit_id": commit_sha,
                    "path": f"tasks/{Path(task).name}",
                }
                for task in task_dirs
            ],
        }
    ]


def _reward_doc_for(pipeline: str) -> str:
    """Per-pipeline reward documentation for the dataset card.

    Each pipeline scores differently — don't describe one pipeline's reward
    on another's card (e.g. pr_runtime is test-execution F2P/P2P, NOT the
    pr_diff LLM-as-judge).
    """
    if pipeline in ("pr_runtime", "commit_runtime", "cve_patches"):
        return (
            "The reward is **test-execution (graded F2P/P2P)**. After your patch is "
            "applied, `tests/test.sh` runs the suite and a baked verifier scores "
            "`reward = f2p_rate × p2p_rate` to `/logs/verifier/reward.txt` (a dense "
            "training signal), and writes the strict SWE-bench `resolved` bool plus a "
            "breakdown to `/logs/verifier/reward-details.json`:\n\n"
            "```json\n"
            '{"reward": 1.0, "resolved": true, "f2p_passed": 3, "f2p_total": 3,\n'
            ' "p2p_passed": 595, "p2p_total": 595, "regressions": [], "parse_status": "ok"}\n'
            "```\n\n"
            "`resolved` requires **all** FAIL_TO_PASS to pass AND **all** PASS_TO_PASS "
            "to be maintained. No API key is needed — grading is purely test-based."
        )
    if pipeline == "pr_diff":
        return (
            "The reward is a **6-component diff-similarity** score "
            "(format / size / file-targeting / region-overlap / changes-only "
            "similarity / LLM-judge). The `--ve ANTHROPIC_API_KEY=...` verifier-env "
            "pass enables the LLM-judge component (or `--ve R2E_JUDGE_ENDPOINT=...` "
            "plus `--ve R2E_JUDGE_MODEL=...` to use a self-hosted judge); without "
            "either, the current verifier marks the run `ungraded`, writes no reward "
            "file (Harbor reports `VERIFIER_FAILED`, so RL consumers drop it) and "
            "keeps `diagnostic_similarity` for inspection. Older task bundles may still "
            "renormalize weights; inspect their embedded verifier. Full breakdown in "
            "`/logs/verifier/reward-details.json`."
        )
    return (
        "The reward function ships inside the task (`tests/test.sh` + verifier); "
        "the breakdown is written to `/logs/verifier/reward-details.json` at run time."
    )


def _composition_block(summary: dict[str, Any] | None) -> str:
    """Render the composition + validation section from an enriched manifest.

    Returns "" when no validated manifest is available (so the card stays
    accurate for plain pushes that never ran an oracle gate).
    """
    if not summary:
        return ""
    val = summary.get("validation", {}) or {}
    dist = summary.get("repo_distribution", {}) or {}
    n = summary.get("task_count")
    tracked = val.get("tracked_resolved")
    command = val.get("command_resolved")
    eval_grade = val.get("eval_grade")

    lines = ["## Validation & composition", ""]
    if tracked is not None:
        lines += [
            f"Every task is **oracle-validated**: the gold patch was applied under "
            f"`harbor run -a oracle --env docker` (harbor `{val.get('harbor_version', '?')}`) "
            f"and scored. Per-task build status, oracle reward, exit code, parser status, "
            f"runtime, and artifact checksums live in "
            f"[`manifest.json`](./manifest.json).",
            "",
            "Two resolution signals are recorded per task:",
            "",
            f"- **`resolved`** — SWE-bench *tracked* resolution (all FAIL_TO_PASS + "
            f"PASS_TO_PASS pass). The gold patch satisfies it for **{tracked}/{n}** tasks "
            f"(the oracle invariant). Use this for SWE-bench-style scoring and training.",
            f"- **`command_resolved`** — stricter: tracked-resolved **and** the selected "
            f"test command had zero failures outside the F2P/P2P sets **and** exit code 0. "
            f"**{command}/{n}** tasks qualify. The gap is tasks whose whole-file test "
            f"command pulls in pre-existing/flaky failures unrelated to the PR; they remain "
            f"valid for training but are flagged out of strict eval.",
        ]
        if eval_grade is not None:
            lines += [
                f"- **`eval_grade`** — `command_resolved` **and** `p2p_count > 0` (has a "
                f"regression guard). **{eval_grade}/{n}** tasks. **For benchmark-grade "
                f"evaluation, filter to `eval_grade == true`.**",
            ]
        lines += [""]
    if dist:
        lines += [
            "### Repo distribution",
            "",
            "The set is **not balanced** — aggregate scores are influenced most by the "
            "top repos. Report per-repo metrics and consider a balanced eval subset.",
            "",
            "| Repo | Tasks |",
            "|---|---|",
        ]
        lines += [f"| [`{r}`](https://github.com/{r}) | {c} |" for r, c in dist.items()]
        lines += ["", ""]
    return "\n".join(lines)


def _build_dataset_card(
    repo_id: str,
    dataset_name: str,
    task_count: int,
    repo_source: str,
    pipeline: str,
    visibility: str,
    source_repos: list[str] | None = None,
    has_environment: bool = False,
    manifest_summary: dict[str, Any] | None = None,
) -> str:
    """Render the HF Hub dataset card (README.md) for a published dataset.

    ``source_repos`` lets multi-repo datasets (e.g. a single ``pr_diff`` push
    that spans 25 repos) render a proper "Source repos" list; if absent, the
    single ``repo_source`` fallback is rendered. ``has_environment`` toggles
    the harbor-run section between a runnable-env recipe and the text-only
    fallback. ``manifest_summary`` (when the dataset carries an enriched,
    oracle-validated manifest) renders a composition + validation section
    with the per-repo task distribution and tracked/command resolution counts.
    """
    visualiser_link = f"{VISUALISER_BASE_URL}?dataset={repo_id}"

    composition_block = _composition_block(manifest_summary)

    if source_repos and len(source_repos) > 1:
        repo_lines = "\n".join(f"  - [`{r}`](https://github.com/{r})" for r in source_repos)
        source_block = f"- **Source repos** ({len(source_repos)}):\n{repo_lines}"
    elif repo_source:
        source_block = f"- **Source repo**: [`{repo_source}`](https://github.com/{repo_source})"
    else:
        source_block = "- **Source repo**: _(not stamped in metadata)_"

    if has_environment:
        run_section = f"""## Run with Harbor

Each task ships a `environment/Dockerfile` and `tests/test.sh`, so you can
score patches end-to-end:

```bash
# Pull the dataset locally
repo2rlenv pull {repo_id} /tmp/{dataset_name}

# Confirm structural soundness — oracle adapter applies the gold patch
# and must score reward = 1.000
harbor run -p /tmp/{dataset_name} -a oracle --env docker

# Score an agent (claude-code + Sonnet 4.6)
harbor run \\
  -p /tmp/{dataset_name} \\
  -a claude-code -m anthropic/claude-sonnet-4-6 \\
  --ak max_budget_usd=2.00 \\
  --ae ANTHROPIC_API_KEY=$ANTHROPIC_API_KEY \\
  --env docker
```
{_reward_doc_for(pipeline)}"""
    else:
        run_section = f"""## Use with Harbor

```bash
harbor download {dataset_name} \\
  --registry-url https://huggingface.co/datasets/{repo_id}/resolve/main/registry.json
```"""

    return f"""---
license: apache-2.0
language:
  - en
size_categories:
  - n<1K
tags:
  - reinforcement-learning
  - code
  - llm
  - swe-rl
  - harbor
  - repo2rlenv
  - {pipeline}
---

[![View tasks in Harbor Visualiser](https://img.shields.io/badge/🤗%20Harbor%20Visualiser-View%20tasks-FFD21F?style=for-the-badge)]({visualiser_link})

# {dataset_name}

Generated by [**Repo2RLEnv**](https://github.com/huggingface/Repo2RLEnv) — turning real GitHub repositories into verifiable RL environments.

> 💡 **Browse this dataset in your browser** — click the badge above or open
> [`{VISUALISER_BASE_URL.removeprefix("https://huggingface.co/spaces/")}`]({visualiser_link})
> to inspect every task's spec, instruction, oracle patch, test script, and Dockerfile.

{source_block}
- **Pipeline**: [`{pipeline}`](https://github.com/huggingface/Repo2RLEnv/blob/main/docs/pipelines/{pipeline}.md)
- **Tasks**: {task_count}
- **Visibility**: {visibility}
- **Spec**: Harbor task format with the `[metadata.repo2env]` extension

## How it was generated

Each task in this dataset was produced by the [`{pipeline}` pipeline](https://github.com/huggingface/Repo2RLEnv/blob/main/docs/pipelines/{pipeline}.md). The pipeline mines real merged pull requests / commits from the source repo(s), applies quality filters, strips information-leakage from the instruction text, and emits a [Harbor](https://github.com/harbor-framework/harbor)-shaped task directory with the gold patch as the oracle.

Reproduce locally:

```bash
pip install repo2rlenv
repo2rlenv generate \\
  --repo <owner>/<repo> \\
  --pipeline {pipeline} \\
  --pipeline-opt limit=10 \\
  --out ./datasets/my-{pipeline}
```

See the [pipeline docs](https://github.com/huggingface/Repo2RLEnv/blob/main/docs/pipelines/{pipeline}.md) for the full option list + reward design.

{run_section}
{composition_block}
## Reward signal

The reward function is part of the task itself (`tests/test.sh` + the
verifier code baked into the image). The full per-task breakdown is
written to `/logs/verifier/reward-details.json` at run time — useful for slicing
training data by component.

See the [pipeline doc]({f"https://github.com/huggingface/Repo2RLEnv/blob/main/docs/pipelines/{pipeline}.md"}#multi-component-reward) for the component-by-component design.

## Layout

```
tasks/
└── <task-id>/
    ├── task.toml          # Harbor task with [metadata.repo2env]
    ├── instruction.md     # natural-language prompt
    ├── solution/
    │   ├── patch.diff     # oracle (gold) diff
    │   └── solve.sh       # oracle adapter applies patch.diff
    ├── environment/
    │   └── Dockerfile     # builds the task's container
    └── tests/
        └── test.sh        # verifier — writes /logs/verifier/reward.txt
```

## License

Apache-2.0 — same as Repo2RLEnv itself. The original PR contents remain
under their respective source-repo licenses; this dataset redistributes
public commits under fair-use for ML research / training-data purposes.
"""


def _check_transfer_path(path: Path, *, file: bool = False) -> None:
    if path.is_symlink() or path.is_junction():
        raise RuntimeError(f"Refusing a symlink or junction in a dataset transfer: {path.name!r}")
    if file and path.exists() and not path.is_file():
        raise RuntimeError(f"Expected a regular dataset file: {path.name!r}")


def _check_transfer_tasks(tasks: list[Path]) -> None:
    from repo2rlenv.emitter.bundle import checked_task_files

    for task in tasks:
        try:
            checked_task_files(task)
        except ValueError as exc:
            raise RuntimeError(f"Cannot transfer task {task.name!r}: {exc}") from exc


def _prepare_destination(local_dir: Path, *, force: bool) -> None:
    _check_transfer_path(local_dir)
    if force:
        target = local_dir.resolve()
        if (
            target in (Path.home().resolve(), Path.cwd(), *Path.cwd().parents)
            or (target / ".git").exists()
        ):
            raise RuntimeError("Use a dedicated dataset directory for --force")
    local_dir.mkdir(parents=True, exist_ok=True)


def _check_download(source: Path, local_dir: Path, tasks: list[Path]) -> None:
    """Check every selected task before replacing any part of the local copy."""
    _check_transfer_tasks(tasks)
    for task in tasks:
        if task.name.lower() in {
            ".git",
            ".r2e_snapshot",
            ".r2e_staging",
            "registry.json",
            "readme.md",
        }:
            raise RuntimeError(f"Reserved dataset path: {task.name!r}")
        _check_transfer_path(local_dir / task.name)
    for name in ("registry.json", "README.md"):
        _check_transfer_path(source / name, file=True)
        if (source / name).exists():
            target = local_dir / name
            _check_transfer_path(target, file=True)
            if target.is_file() and target.stat().st_nlink > 1:
                raise RuntimeError(f"Refusing to overwrite hard-linked {name}")


def _remove_scratch_path(path: Path) -> None:
    """Remove a scratch directory, file, or symlink if present."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _read_task_metadata(task_toml: Path) -> dict[str, Any]:
    """Extract `[metadata.repo2env]` from a task.toml. Empty dict on parse failure."""
    import tomllib

    try:
        data = tomllib.loads(task_toml.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.debug("could not parse %s: %s", task_toml, exc)
        return {}
    return data.get("metadata", {}).get("repo2env", {}) or {}


def _read_manifest(path: Path) -> tuple[bytes, Any]:
    """A manifest.json as (raw bytes, parsed). The latter is None if absent or not JSON."""
    try:
        raw = path.read_bytes()
        return raw, json.loads(raw)
    except (OSError, ValueError):
        return b"", None


def _require_matching_manifest(manifest: Any, task_dirs: list[Path], *, cause: str) -> None:
    """Refuse to publish validation results next to files they don't describe."""
    check = check_manifest(manifest, {task.name: task for task in task_dirs})
    if check.problems:
        raise RuntimeError(
            f"manifest.json has validation results, but {cause}: {check.summary()}. "
            "Validate these files again and update manifest.json, or remove it to "
            "publish without validation results."
        )
    if check.unchecked:
        logger.warning(
            "manifest.json has validation results but no checksums for %d task(s); "
            "cannot tell whether those files changed since validation",
            len(check.unchecked),
        )


def push_to_hub(
    local_dataset_dir: Path,
    repo_id: str,
    auth: AuthSpec,
    *,
    private: bool = False,
    pipeline: str | None = None,
    repo_source: str | None = None,
    description: str = "",
    commit_message: str | None = None,
    # NEW (v0.8.2.post3): image-distribution controls
    image_registry: str | None = None,
    inline_dockerfile: bool = False,
    require_registry: bool = False,
    skip_image_push: bool = False,
    image_visibility: str = "inherit",
    on_message=None,
) -> PushResult:
    """Push a dataset directory to HF Hub. Returns the resulting registry URL.

    `pipeline` and `repo_source` are read out of the first task's
    `[metadata.repo2env]` subtable automatically. Callers can override
    (e.g. for legacy datasets missing that metadata) but normally don't
    need to — this keeps the dataset card accurate regardless of how
    `push_to_hub` is invoked.

    Local bootstrap images go to the dataset's matching HF Container Repo.
    Pass an explicit OCI target, or inline_dockerfile=True for a recipe.
    """
    from huggingface_hub import HfApi

    from repo2rlenv.registry.huggingface import container_id
    from repo2rlenv.registry.integration import (
        _list_task_dirs,
        hub_image_target,
        prepare_dataset_for_push,
        publishable_image_refs,
    )

    # Even an empty remote dataset can reveal the project name.
    _check_transfer_path(local_dataset_dir / "tasks")
    _check_transfer_path(local_dataset_dir / "manifest.json", file=True)
    source_tasks = _list_task_dirs(local_dataset_dir)
    _check_transfer_tasks(source_tasks)
    publishable_image_refs(source_tasks)
    # A manifest with a `validation` block (stamped after an oracle gate) is
    # published as is. Check it before creating a repo or pushing an image.
    # Keep these bytes: publishing images can take minutes, and the file may change.
    manifest_bytes, enriched = _read_manifest(local_dataset_dir / "manifest.json")
    if not isinstance(enriched, dict) or "validation" not in enriched:
        enriched = None
    if enriched is not None:
        _require_matching_manifest(
            enriched, source_tasks, cause="it does not match the tasks in this directory"
        )
    token = resolve_hf_token(auth)
    if not token:
        raise RuntimeError("no HF token resolved. Run `huggingface-cli login` or set HF_TOKEN.")

    api = HfApi(token=token)
    created = api.create_repo(repo_id, repo_type="dataset", private=private, exist_ok=True)
    use_default = not image_registry
    if not inline_dockerfile:
        dataset = repo_id if "/" in repo_id else created.repo_id
        image_registry = hub_image_target(local_dataset_dir, dataset, image_registry)
    if not inline_dockerfile and container_id(image_registry):
        # exist_ok does not change an existing dataset's visibility.
        actual = api.dataset_info(dataset).private
        if not isinstance(actual, bool) or (private and not actual):
            raise RuntimeError("Cannot confirm the requested HF dataset visibility")
        private = actual

    # Image distribution: prepare the local dataset (in-place rewrite) BEFORE
    # we stage + upload. After this call, environment/Dockerfile + task.toml
    # are pointing at the canonical (registry-digest OR inline-recipe) form.
    hf_owner = repo_id.split("/", 1)[0]
    prepare = prepare_dataset_for_push(
        local_dataset_dir,
        hf_owner=hf_owner,
        hf_token=token,
        create_container=use_default,
        image_registry=image_registry,
        inline_dockerfile=inline_dockerfile,
        require_registry=require_registry,
        skip_image_push=skip_image_push,
        image_visibility=image_visibility,  # type: ignore[arg-type]
        dataset_is_private=private,
        pushed_by=hf_owner,
        on_message=on_message,
    )
    logger.info(
        "image distribution: mode=%s tasks_rewritten=%d",
        prepare.mode,
        prepare.tasks_rewritten,
    )

    # Layout we expect locally: <root>/<task-id>/...
    # We'll re-stage it as <root>/tasks/<task-id>/...
    staging = local_dataset_dir / ".r2e_staging"
    _remove_scratch_path(staging)
    staging.mkdir()
    try:
        tasks_dir = staging / "tasks"
        tasks_dir.mkdir()

        task_names = []
        first_metadata: dict[str, Any] = {}
        source_repos: set[str] = set()
        has_environment = False
        staged_sources = _list_task_dirs(local_dataset_dir)
        _check_transfer_tasks(staged_sources)
        for child in staged_sources:
            toml_path = child / "task.toml"
            meta = _read_task_metadata(toml_path)
            if not first_metadata:
                first_metadata = meta
            if r := meta.get("repo"):
                source_repos.add(r)
            if (child / "environment" / "Dockerfile").exists():
                has_environment = True
            target = tasks_dir / child.name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(child, target)
            task_names.append(child.name)

        if not task_names:
            raise RuntimeError(f"no Harbor tasks found in {local_dataset_dir}")

        # Pull authoritative values from the first task's [metadata.repo2env].
        # Caller-supplied overrides win (back-compat for legacy callers).
        if not pipeline:
            pipeline = first_metadata.get("pipeline", "pr_diff")
        if not repo_source:
            repo_source = first_metadata.get("repo", "")

        # Write manifest.json — a machine-checkable per-task composition record
        # (repo, PR, base commit, F2P/P2P counts, difficulty, reward kind). Built
        # from the staged task.toml files so every published dataset carries it.
        # Top-level file → survives the tasks/** clean-sync on re-push.
        #
        # Exception: an *enriched* manifest is preserved verbatim. `push` can't run
        # an oracle, so it must not clobber validation provenance. Nor may it attach
        # those results to changed files: image preparation rewrites Dockerfiles,
        # so the staged copies are checked again.
        manifest_summary: dict[str, Any] | None = None
        if enriched is not None:
            _require_matching_manifest(
                enriched,
                _list_task_dirs(tasks_dir),
                cause="preparing the container images changed validated files",
            )
            (staging / "manifest.json").write_bytes(manifest_bytes)
            logger.info("preserving enriched manifest.json (has validation block)")
            manifest_summary = {
                "task_count": enriched.get("task_count"),
                "validation": enriched.get("validation", {}),
                "repo_distribution": enriched.get("repo_distribution", {}),
            }
        else:
            (staging / "manifest.json").write_text(
                _build_manifest(tasks_dir, repo_id=repo_id, pipeline=pipeline or "pr_diff"),
                encoding="utf-8",
            )

        # Write README.md (dataset card)
        dataset_name = repo_id.split("/")[-1]
        (staging / "README.md").write_text(
            _build_dataset_card(
                repo_id=repo_id,
                dataset_name=dataset_name,
                task_count=len(task_names),
                repo_source=repo_source,
                pipeline=pipeline,
                visibility="private" if private else "public",
                source_repos=sorted(source_repos),
                has_environment=has_environment,
                manifest_summary=manifest_summary,
            ),
            encoding="utf-8",
        )

        # First upload — without registry.json (we need the commit SHA first)
        logger.info("uploading %d tasks to %s", len(task_names), repo_id)
        op = api.upload_folder(
            folder_path=str(staging),
            repo_id=repo_id,
            repo_type="dataset",
            commit_message=commit_message or f"Repo2RLEnv: add {len(task_names)} tasks",
            # Clean-sync the task tree: prune remote tasks/<id> dirs that aren't in
            # this push, so removing a task locally (e.g. dropping a low-quality
            # one) actually removes it from the Hub. Without this, re-pushes only
            # add/update and stale tasks linger. Scoped to tasks/** so it never
            # touches README.md / registry.json.
            delete_patterns=["tasks/**"],
        )
        commit_sha = (
            op.oid
            if hasattr(op, "oid")
            else api.list_repo_commits(repo_id, repo_type="dataset")[0].commit_id
        )

        # Now write registry.json that pins the commit SHA we just got
        registry = _build_registry_json(
            repo_id=repo_id,
            commit_sha=commit_sha,
            dataset_name=dataset_name,
            description=description or f"Repo2RLEnv {pipeline} from {repo_source}",
            task_dirs=task_names,
        )
        registry_path = staging / "registry.json"
        registry_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")

        api.upload_file(
            path_or_fileobj=str(registry_path),
            path_in_repo="registry.json",
            repo_id=repo_id,
            repo_type="dataset",
            commit_message="Add registry.json pinned to previous commit",
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    registry_url = f"https://huggingface.co/datasets/{repo_id}/resolve/main/registry.json"
    return PushResult(
        repo_id=repo_id,
        commit_sha=commit_sha,
        registry_url=registry_url,
        task_count=len(task_names),
    )


def pull_from_hub(
    repo_id: str,
    local_dir: Path,
    auth: AuthSpec | None = None,
    *,
    task: str | None = None,
    force: bool = False,
    revision: str | None = None,
    verify: bool = False,
) -> PullResult:
    """Pull a Repo2RLEnv-published dataset from HF Hub into a local directory.

    Reverses `push_to_hub`: the staged Hub layout has `tasks/<task-id>/...`,
    and we flatten that back to `<local_dir>/<task-id>/...` so the result is
    immediately consumable by `repo2rlenv validate` and `harbor run --path`.

    Args:
        repo_id: HF dataset id, e.g. "<your-org>/click-r2e".
        local_dir: where to materialize the flattened tasks.
        auth: optional AuthSpec; falls back to env-resolved HF token.
        task: if set, fetch only that single task subdir (faster, smaller).
        force: replace everything in `local_dir`. The old copy is deleted only
            after the download, and any verification, has succeeded.
        revision: specific git ref on the Hub dataset (tag / branch / commit).
            None ⇒ default branch / latest commit.
        verify: raise unless every pulled task has recorded checksums that match.
            Files without a recorded checksum are not checked. The result is
            reported in `manifest_check` either way.

    Returns a PullResult with the count of task directories materialized.
    """
    from huggingface_hub import snapshot_download

    auth = auth or AuthSpec()
    token = resolve_hf_token(auth)
    # token is optional for public datasets; pass-through if present

    _prepare_destination(local_dir, force=force)

    allow_patterns = None
    if task:
        # Match the task subdir + the manifest/registry/README so a single-task pull
        # still produces a coherent dataset directory.
        allow_patterns = [
            f"tasks/{task}/**",
            "manifest.json",
            "registry.json",
            "README.md",
        ]

    snapshot_dir = local_dir / ".r2e_snapshot"
    _remove_scratch_path(snapshot_dir)

    snapshot: Path | None = None
    try:
        snapshot = Path(
            snapshot_download(
                repo_id=repo_id,
                repo_type="dataset",
                token=token,
                local_dir=str(snapshot_dir),
                allow_patterns=allow_patterns,
                revision=revision,
            )
        )

        # Flatten staged `tasks/<id>/` → `<local_dir>/<id>/`
        _check_transfer_path(snapshot)
        _check_transfer_path(snapshot / "manifest.json", file=True)
        staged_tasks = snapshot / "tasks"
        _check_transfer_path(staged_tasks)
        if not staged_tasks.exists():
            raise RuntimeError(
                f"{repo_id} doesn't look like a Repo2RLEnv dataset "
                f"(no `tasks/` subdir under {snapshot})"
            )

        pulled = [
            child
            for child in sorted(staged_tasks.iterdir())
            if child.is_dir() and (child / "task.toml").exists()
        ]
        _check_download(snapshot, local_dir, pulled)
        # The manifest comes from the same snapshot, so it is the one published
        # with these files, whatever revision was asked for.
        manifest_check = check_manifest(
            _read_manifest(snapshot / "manifest.json")[1],
            {child.name: child for child in pulled},
            complete=task is None,
        )
        if verify and pulled and manifest_check.status != "verified":
            raise RuntimeError(
                "manifest checksums could not be verified: "
                + (
                    manifest_check.summary()
                    or f"none recorded for {len(manifest_check.unchecked)} task(s)"
                )
            )

        if force and pulled:
            for old in local_dir.iterdir():
                if old != snapshot_dir:
                    _remove_scratch_path(old)

        task_count = 0
        for child in pulled:
            target = local_dir / child.name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(child, target)
            task_count += 1

        # Also surface the registry.json + README.md at the dataset root so the
        # local layout matches what `push_to_hub` originally staged.
        for top in ("registry.json", "README.md"):
            src = snapshot / top
            if src.exists():
                shutil.copyfile(src, local_dir / top)
    finally:
        if snapshot is not None and snapshot != snapshot_dir:
            shutil.rmtree(snapshot, ignore_errors=True)
        shutil.rmtree(snapshot_dir, ignore_errors=True)

    if task_count == 0:
        raise RuntimeError(
            f"no Harbor tasks materialized from {repo_id} into {local_dir}"
            + (f" (filter: task={task!r})" if task else "")
        )

    return PullResult(
        repo_id=repo_id,
        local_dir=local_dir,
        task_count=task_count,
        snapshot_path=local_dir,
        manifest_check=manifest_check,
    )


def _flatten_to_task_layout(source: Path, local_dir: Path, *, force: bool = False) -> int:
    """Materialize a directory of Harbor task dirs into `local_dir`.

    Accepts two layouts at `source`:
      - `<source>/tasks/<id>/task.toml` (HF-published / Harbor-published style)
      - `<source>/<id>/task.toml` (flat — common for git-cloned dataset repos)

    Copies each `<id>/` directory containing a `task.toml` into `local_dir`.
    Returns the number of tasks materialized.
    """
    import shutil

    candidates: list[Path] = []
    staged = source / "tasks"
    _check_transfer_path(source)
    _check_transfer_path(staged)
    roots = [staged] if staged.is_dir() else [source]
    for root in roots:
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if (child / "task.toml").exists():
                candidates.append(child)

    _check_download(source, local_dir, candidates)
    if force and candidates:
        for old in local_dir.iterdir():
            _remove_scratch_path(old)
    count = 0
    for child in candidates:
        target = local_dir / child.name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(child, target)
        count += 1

    # Surface top-level registry.json + README.md if present
    for top in ("registry.json", "README.md"):
        src = source / top
        if src.exists():
            shutil.copyfile(src, local_dir / top)

    return count


def pull_from_harbor(
    name: str,
    local_dir: Path,
    *,
    tag: str | None = None,
    registry_url: str | None = None,
    force: bool = False,
) -> PullResult:
    """Pull a Harbor-registry dataset by shelling out to `harbor datasets download`.

    Harbor handles its own auth, caching, registry resolution, version pinning
    via `<name>@<tag>`. We just orchestrate the download then flatten the
    result into our standard local-dir layout.

    Args:
        name: Harbor dataset name (without `harbor://` prefix).
        local_dir: where to materialize.
        tag: optional version tag (`@lite`, `@verified`, ...). None = registry default.
        registry_url: optional custom Harbor registry URL.
        force: re-download even if local_dir already exists.
    """
    import shutil
    import subprocess
    import tempfile

    if not shutil.which("harbor"):
        raise RuntimeError(
            "`harbor` CLI not found on PATH. "
            "Install with `uv tool install harbor` (or `pip install harbor`), "
            "then re-run."
        )

    _prepare_destination(local_dir, force=force)

    target = name + (f"@{tag}" if tag else "")

    with tempfile.TemporaryDirectory(prefix="r2e-harbor-pull-") as tmp:
        args = ["harbor", "datasets", "download", target, "-o", tmp]
        if registry_url:
            args += ["--registry-url", registry_url]
        logger.info("running: %s", " ".join(args))
        proc = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", timeout=600, check=False
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"harbor download failed (exit {proc.returncode}): "
                f"{proc.stderr.strip()[:400] or proc.stdout.strip()[:400]}"
            )

        # Harbor lays out tasks under tmp/. Walk and flatten.
        # The downloaded directory typically contains <name>/ or <name>/tasks/.
        downloaded = Path(tmp)
        # If there's exactly one subdirectory and it contains task.toml or tasks/,
        # recurse into it first; otherwise treat tmp as the dataset root.
        children = [c for c in downloaded.iterdir() if c.is_dir()]
        if len(children) == 1 and not (downloaded / "task.toml").exists():
            downloaded = children[0]

        task_count = _flatten_to_task_layout(downloaded, local_dir, force=force)

    if task_count == 0:
        raise RuntimeError(
            f"no Harbor tasks materialized for {target!r} into {local_dir}. "
            f"Either {name!r} isn't published, or the dataset uses a layout we don't recognize."
        )

    return PullResult(
        repo_id=target,
        local_dir=local_dir,
        task_count=task_count,
        snapshot_path=local_dir,
    )


def pull_from_github(
    owner_repo: str,
    local_dir: Path,
    *,
    ref: str | None = None,
    force: bool = False,
) -> PullResult:
    """Pull a dataset from a public/private GitHub repo via `git clone --depth 1`.

    The cloned repo must follow the Repo2RLEnv / Harbor task layout: either
    `<repo>/tasks/<id>/task.toml` (HF-style) or `<repo>/<id>/task.toml`
    (flat). We flatten to `<local_dir>/<id>/...` either way.

    Uses the same GitHub auth chain as `repo2rlenv generate` (gh CLI →
    $GITHUB_TOKEN → anonymous), so private repos work when you're `gh
    auth login`'d.

    Args:
        owner_repo: GitHub `owner/repo`.
        local_dir: where to materialize tasks.
        ref: optional branch / tag / commit SHA. None = default branch.
        force: re-clone even if local_dir already exists.
    """
    import shutil
    import subprocess
    import tempfile

    from repo2rlenv.auth import auth_clone_url, resolve_github_token
    from repo2rlenv.spec.input import AuthSpec, RepoSpec

    if not shutil.which("git"):
        raise RuntimeError("`git` not found on PATH; install git and retry.")

    parts = owner_repo.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError(f"owner_repo must be 'owner/repo', got {owner_repo!r}")

    repo_spec = RepoSpec(url=f"https://github.com/{owner_repo}", access="auto")
    token = resolve_github_token(repo_spec, AuthSpec())
    clone_url = auth_clone_url(repo_spec.url, token)

    _prepare_destination(local_dir, force=force)

    with tempfile.TemporaryDirectory(prefix="r2e-gh-pull-") as tmp:
        clone_dir = Path(tmp) / "clone"
        args = ["git", "clone", "--depth", "1"]
        if ref:
            args += ["--branch", ref]
        args += [clone_url, str(clone_dir)]
        logger.info("running: git clone --depth 1 [...] %s", owner_repo)
        proc = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", timeout=300, check=False
        )
        if proc.returncode != 0:
            stderr = proc.stderr.replace(token, "***") if token else proc.stderr
            raise RuntimeError(f"git clone failed (exit {proc.returncode}): {stderr.strip()[:400]}")

        task_count = _flatten_to_task_layout(clone_dir, local_dir, force=force)

    if task_count == 0:
        raise RuntimeError(
            f"no Harbor tasks materialized from gh://{owner_repo} into {local_dir}. "
            f"The repo doesn't appear to contain `task.toml` files in a recognized layout "
            f"(tried `tasks/<id>/` and `<id>/`)."
        )

    return PullResult(
        repo_id=f"gh://{owner_repo}" + (f"@{ref}" if ref else ""),
        local_dir=local_dir,
        task_count=task_count,
        snapshot_path=local_dir,
    )
