"""Render public cost and dataset tables from a portable, sanitized summary."""

from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path

import economics as accounting
from frontmatter import with_title

ROOT = Path(__file__).resolve().parents[2]


def unit(row: dict, key: str) -> str:
    value = row.get(key)
    return "n/a" if value is None else f"${Decimal(str(value)) / row['sample_exports']:.2f}"


def native_tables(history: dict) -> tuple[list[str], list[str]]:
    """Keep historical inventory and partial costs outside modern quality totals."""
    rows = history["pipelines"]
    if len({row["pipeline"] for row in rows}) != len(rows):
        raise ValueError("Duplicate native pipeline inventory")
    releases = [
        "## Native pipelines",
        "",
        f"**{sum(row['tasks'] for row in rows):,} task entries across {len(rows)} earlier datasets.** Recovered from cached Hub manifests and local publication stagings on **{history['reviewed_on']}**. These are historical snapshots, not a fresh Hub recount. Older revisions and duplicate stagings are excluded; cross-pipeline content is not deduplicated.",
        "",
        "| Pipeline | Tasks | Recovered validation evidence | Dataset and evidence |",
        "|---|---:|---|---|",
    ]
    economics = [
        "## Native pipeline measurements",
        "",
        "These May–July 2026 runs have less complete accounting. **Recorded synthesis cost excludes bootstrap, compute and solver evaluation**; it is not comparable to the total generation costs above. n/a means unavailable. See [historical results](native_results.md) for the evidence and sample boundaries.",
        "",
        "| Pipeline | Retained tasks | Measured generation yield | Recorded synthesis / task | Scope |",
        "|---|---:|---:|---:|---|",
    ]
    for row in rows:
        if row["tasks"] <= 0 or sum(row["repo_distribution"].values()) != row["tasks"]:
            raise ValueError("Native repository counts disagree with inventory")
        if any(key not in history["sources"] for key in row["sources"]):
            raise ValueError("Missing native evidence source")
        attempted = row["attempted_candidates"]
        if attempted is not None and attempted < row["tasks"]:
            raise ValueError("Invalid native generation denominator")
        yield_text = (
            f"{row['tasks']}/{attempted} ({100 * row['tasks'] / attempted:.1f}%)"
            if attempted
            else "n/a"
        )
        name = f"[{row['pipeline']}]({row['guide']})"
        evidence = (
            f"[Manifest]({row['manifest_url']})"
            if row["manifest_url"]
            else "[Local evidence](native_results.md#evidence-and-reproduction)"
        )
        releases.append(
            f"| {name} | {row['tasks']} | {row['validation_summary']} | "
            f"[Dataset](https://huggingface.co/datasets/{row['repo_id']}) · {evidence} |"
        )
        value = row["recorded_synthesis_usd"]
        cost = "n/a" if value is None else f"${Decimal(value) / row['tasks']:.3f}"
        if row["pipeline"] == "equivalence_tests" and value is not None:
            cost = "≥ " + cost
        economics.append(
            f"| {name} | {row['tasks']} | {yield_text} | {cost} | {row['cost_scope']} |"
        )
    releases += [
        "",
        "These tasks have **historical evidence scopes**, not retrospectively assigned `verified` labels. In particular, the earlier 52-task commit-runtime gate does not validate the later 100-task dataset. [Read the native results and solver samples](native_results.md).",
        "",
    ]
    economics += [
        "",
        "Code-instruct's complete generation log records 136 candidates, correcting the earlier 132-candidate claim. Equivalence-test logs contain at least 200 candidates, including zero-output runs, but several runs lack a final summary; its overall yield is unavailable. Its $0.025/task figure is only a lower bound from productive-run counters.",
        "",
    ]
    return releases, economics


def codemidas_tables(row: dict) -> tuple[list[str], list[str]]:
    """Keep the local, reviewed cohort out of published and generation-only totals."""
    n = row["curated_tasks"]
    if (
        row["review_passed"] + row["review_defects"] + row["review_unresolved"]
        != row["generated_tasks"]
        or sum(row["repositories"].values()) != n
        or sum(row["quality_counts"].values()) != n
        or sum(row["curricula"].values()) != n
        or not 0
        < n
        <= row["review_passed"]
        <= row["generated_tasks"]
        <= row["attempted_candidates"]
        or Decimal(row["accounted_usd"])
        != Decimal(row["api_usd"]) + Decimal(row["compute_estimate_usd"])
    ):
        raise ValueError("CodeMidas campaign counts or cost scopes disagree")
    releases = [
        "## Local collections awaiting publication",
        "",
        f"[CodeMidas](codemidas.md) has **{n} staged Harbor tasks**, separate from the published totals above. The {row['measured_on']} campaign generated {row['generated_tasks']} exports; {row['review_passed']} passed ordinary solver review, {row['review_defects']} had demonstrated verifier/instruction defects and {row['review_unresolved']} remained unresolved.",
        "",
        f"The curated collection has **{row['baseline_failures']} baseline failures and {row['oracle_passes']} oracle passes**, plus four reviewed Luna attempts and four Sol screens per task. All {n} retain **blocked** labels because adversarial checks could not run. No full-method acceptance is claimed. See the [release notes and audit](../release_notes/codemidas.md) and [source/difficulty breakdown](codemidas.md#measured-local-campaign).",
        "",
    ]
    costs = [
        "## CodeMidas generation and evaluation",
        "",
        f"Measured **{row['measured_on']}** using GPT-6 Luna/Sol and Daytona. This whole-campaign sample includes historical pilots, failed construction, independent review, rollouts and compute. It is **not comparable to generation-only prices** above; interactive assistant usage is excluded.",
        "",
        "| Measure | Result |",
        "|---|---:|",
        f"| Construction yield | {row['generated_tasks']}/{row['attempted_candidates']} ({100 * row['generated_tasks'] / row['attempted_candidates']:.1f}%) |",
        f"| Ordinary review yield | {row['review_passed']}/{row['generated_tasks']} ({100 * row['review_passed'] / row['generated_tasks']:.1f}%) |",
        f"| Recorded API usage | ${Decimal(row['api_usd']):.2f} |",
        f"| Conservative compute estimate | ${Decimal(row['compute_estimate_usd']):.2f} |",
        f"| Combined accounted | ${Decimal(row['accounted_usd']):.2f} |",
        f"| Unknown API billing reserved | ${Decimal(row['unresolved_usd']):.2f} |",
        f"| Accounted per export | ${Decimal(row['accounted_usd']) / row['generated_tasks']:.2f} |",
        f"| Accounted per reviewed task | ${Decimal(row['accounted_usd']) / row['review_passed']:.2f} |",
        f"| Accounted per curated task | ${Decimal(row['accounted_usd']) / n:.2f} |",
        "",
        "Compute is an estimate, not an invoice. The construction denominator includes two candidates stopped after the goal was met. The 100 curated tasks remain adversarial-blocked; there is no cost per fully accepted task. See [stage costs and limitations](codemidas.md#measured-economics).",
        "",
    ]
    return releases, costs


def frontiersmith_tables(row: dict) -> tuple[list[str], list[str]]:
    """Report local construction evidence without inflating published/verified totals."""
    n = row["selected_tasks"]
    model = Decimal(row["model_usd"])
    compute = Decimal(row["estimated_compute_usd"])
    total = Decimal(row["total_usd"])
    attempted = row["candidate_attempts"]
    exported = row["initial_exports"]
    if (
        not 0 < n <= exported <= attempted
        or n != len(row["tasks"])
        or len({task["task"] for task in row["tasks"]}) != n
        or total != model + compute
        or row["full_quality_verified"] != 0
        or any(task["quality_status"] != "unverified" for task in row["tasks"])
    ):
        raise ValueError("FrontierSmith counts, labels or costs disagree")
    rollouts = sum(task["rollout_status"] == "completed" for task in row["tasks"])
    if row.get("measurement_kind") == "pilot_and_expansion":
        if not row["all_workers_terminated"]:
            raise ValueError("The final campaign report still has live workers")
        unknown = Decimal(row["reserved_usd"])
        releases = [
            f"[FrontierSmith](frontiersmith.md#measured-100-task-collection) has **{n} local construction-checked Harbor tasks** across {len(row['families'])} problem families, measured {row['measured_on']}. All retain `unverified` labels; {rollouts}/{n} final bundles have a completed blind OpenAI rollout. These artifacts have not been published and are excluded from the totals above.",
            "",
        ]
        costs = [
            "## FrontierSmith optimization synthesis",
            "",
            f"Measured **{row['measured_on']}** with OpenAI `{row['model']}` and Daytona CPU workers. {attempted} candidate attempts across {row['distinct_seeds']} distinct seeds produced {exported} initial exports; {n} were selected after construction and collection review. Initial export yield was **{100 * exported / attempted:.1f}%**; final selection was **{100 * n / attempted:.1f}%**.",
            "",
            "| Cost component | Whole collection | Per selected task |",
            "|---|---:|---:|",
            f"| Recorded API usage | ${model:.2f} | ${model / n:.3f} |",
            f"| Estimated compute | ${compute:.2f} | ${compute / n:.3f} |",
            f"| Accounted combined | ${total:.2f} | ${total / n:.3f} |",
            f"| Unknown API charges reserved separately | ${unknown:.2f} | ${unknown / n:.3f} |",
            "",
            "| Measurement scope | Attempts | Initial exports | Selected | Combined cost |",
            "|---|---:|---:|---:|---:|",
        ]
        for phase in row["campaigns"]:
            costs.append(
                f"| {phase['name']} | {phase['candidate_attempts']} | {phase['initial_exports']} | {phase['selected_tasks']} | ${Decimal(phase['total_usd']):.2f} |"
            )
        stage_names = {
            "seed_authoring": "Original seed descriptions",
            "formulation_and_review": "Task formulation and review",
            "baseline_and_sampled_programs": "Baseline and sampled programs",
            "semantic_diversity_review": "Sample algorithm diversity review",
            "infrastructure_and_bounded_repair": "Test infrastructure and bounded repair",
            "blind_rollouts": "Blind agent rollouts",
            "collection_contract_review": "Finished-task contract review",
            "collection_diversity_review": "Collection diversity review",
            "post_construction_repair": "Post-construction generator repair",
            "other_development_calls": "Other development calls",
        }
        costs.extend(
            [
                "",
                "| Model-call stage | Recorded API cost |",
                "|---|---:|",
                *[
                    f"| {stage_names.get(stage, stage)} | ${Decimal(amount):.2f} |"
                    for stage, amount in row["model_costs_by_stage"].items()
                ],
            ]
        )
        costs.extend(
            [
                "",
                f"Costs include original seed authoring, failed candidates, bounded repair, construction trials, collection reviews and sample rollouts. The ten-task development pilot used evolving checks; the expansion used the recorded fixed recipe. This is a measured assisted campaign, not a guarantee of future yield. {rollouts}/{n} selected bundles have blind rollout evidence; full quality acceptance remains pending.",
                "",
                "Interactive assistant usage is excluded. Model costs use recorded usage and the configured rate table. Compute uses worker lifecycle duration and the [Daytona resource rates](https://www.daytona.io/pricing), with no free-tier deduction; neither amount is an invoice reconciliation. All workers were terminated. Lost API responses retain their conservative reservations rather than being counted as free or silently retried. See the [collection audit](frontiersmith.md#measured-100-task-collection) and [machine-readable results](../data/frontiersmith-campaign.json).",
                "",
            ]
        )
        return releases, costs
    releases = [
        f"[FrontierSmith](frontiersmith.md#measured-local-pilot) has **{n} local construction-checked Harbor tasks** from its {row['measured_on']} pilot. All retain `unverified` labels; {rollouts} final-bundle blind OpenAI rollout was completed. A further candidate is retained as `needs_repair`. These artifacts have not been published and are excluded from the totals above.",
        "",
    ]
    costs = [
        "## FrontierSmith development pilot",
        "",
        f"Measured **{row['measured_on']}** with OpenAI `{row['model']}` and Daytona CPU workers. {attempted} candidate attempts across {row['distinct_seeds']} original seeds produced {exported} initial exports; {n} passed final construction checks and one was retained for repair. Initial export yield was **{100 * exported / attempted:.1f}%**; final selection was **{100 * n / attempted:.1f}%**. The checks evolved during development, so this is not an unattended production-yield estimate.",
        "",
        "| Cost component | Whole pilot | Per selected task |",
        "|---|---:|---:|",
        f"| Recorded API usage | ${model:.2f} | ${model / n:.3f} |",
        f"| Estimated compute | ${compute:.2f} | ${compute / n:.3f} |",
        f"| Combined | ${total:.2f} | ${total / n:.3f} |",
        "",
        "Costs include failed candidates, formulation/infrastructure repair, feasibility recertification and two blind rollouts; only one rollout used a final bundle. Interactive assistant usage is excluded. Model costs use recorded usage and the configured rate table. Compute uses worker lifecycle duration and the [Daytona resource rates](https://www.daytona.io/pricing), with no free-tier deduction; neither amount is an invoice reconciliation. All workers were terminated and all reservations settled. Full quality validation and publication are outside this sample. See the [task scores and findings](frontiersmith.md#measured-local-pilot) and [machine-readable evidence summary](../data/frontiersmith-pilot.json).",
        "",
    ]
    return releases, costs


def programgen_release(row: dict | None) -> list[str]:
    if row is None:
        return []
    count = row["published_tasks"]
    labels = row["quality_counts"]
    if (
        sum(labels.values()) != count
        or sum(row["mode_counts"].values()) != count
        or labels.get("verified", 0) != 0
    ):
        raise ValueError("ProgramGen release counts disagree")
    url = "https://huggingface.co/datasets/" + row["repo_id"]
    return [
        "## ProgramGen: December 2026",
        "",
        f"**{count} additional Harbor tasks: {row['mode_counts']['forward']} forward Python libraries and {row['mode_counts']['reverse']} reverse jq task.** Published {row['published_on']} as experimental construction artifacts: **{labels['needs_repair']} `needs_repair`, {labels['unverified']} `unverified`, and none independently accepted**.",
        "",
        f"[Download the dataset]({url}) or read its [pinned manifest]({url}/resolve/{row['artifact_commit']}/manifest.json). The release includes complete task folders, a mode-preserving archive, a pinned registry, portable evidence and license notices. All task identities and original construction payloads were checked after downloading the published archive.",
        "",
        "Publication changes only task metadata and retains each original configuration alongside its certificate. Forward tasks retain a shared-runtime reward-forging defect; jq needs broader independent review. The new private-verifier implementation does not retroactively repair these artifacts. See [results, limitations and costs](programgen_results.md).",
        "",
    ]


def skill2env_release(row: dict | None) -> list[str]:
    if row is None:
        return []
    count = row["published_tasks"]
    if count <= 0 or row["quality_counts"] != {"unverified": count}:
        raise ValueError("Skill2Env release counts disagree")
    url = "https://huggingface.co/datasets/" + row["repo_id"]
    return [
        "## Skill2Env, December 2026",
        "",
        f"Published [**{count} Harbor tasks**]({url}) on {row['published_on']}. "
        "Every untouched task scored 0 and every reference solution scored 1. "
        "All remain `unverified` pending independent quality review.",
        "",
        f"We checked {row['remote_file_identities_checked']:,} remote file identities and verified "
        "the downloaded bundles against the original control evidence. "
        f"[Manifest]({url}/resolve/{row['artifact_commit']}/manifest.json) · "
        f"[Registry]({url}/resolve/{row['registry_commit']}/registry.json) · "
        "[Run a task](skill2env.md#try-a-published-task) · [Results and costs](skill2env_results.md)",
        "",
    ]


def render(data: dict, frontiersmith: dict, audit: dict) -> dict[str, str]:
    rows = data["pipelines"]
    by_name = {row["recipe"]: row for row in rows}
    if len(by_name) != len(rows):
        raise ValueError("Duplicate pipeline measurement")
    native_releases, native_economics = native_tables(data["native_history"])
    local_releases, local_economics = codemidas_tables(data["codemidas_campaign"])
    if frontiersmith is not None:
        pilot_releases, pilot_economics = frontiersmith_tables(frontiersmith)
        local_releases.extend(pilot_releases)
        local_economics.extend(pilot_economics)
    labels_total = {}
    for row in rows:
        if sum(row["quality_counts"].values()) != row["published_tasks"]:
            raise ValueError("Evaluation labels disagree with dataset count")
        for key, count in row["quality_counts"].items():
            labels_total[key] = labels_total.get(key, 0) + count
        if row.get("generation_usd") is not None and Decimal(row["generation_usd"]) != Decimal(
            row["model_usd"]
        ) + Decimal(row["compute_usd"]):
            raise ValueError("Generation total disagrees with model and compute costs")
    releases = [
        "# Published Harbor datasets",
        "",
        "Published results cover native pipelines, Tasksmith and research recipes. Each cohort retains its own measurement date and validation scope. Local collections are reported separately and are not included in published totals.",
        "",
        f"Browse every dataset in the [Repo2RLEnv collection](https://huggingface.co/collections/{data['collection']}) on the Hugging Face Hub.",
        "",
        *native_releases,
        "## Tasksmith and research recipes",
        "",
        f"**September 2026 cohort: {sum(r['published_tasks'] for r in rows):,} tasks across {len(rows)} datasets.** Each dataset contains complete Harbor task directories, archives and a registry pinned to its artifact revision.",
        "",
        "| Pipeline | Tasks | Evaluation labels | Dataset and pinned manifest |",
        "|---|---:|---|---|",
    ]
    for row in rows:
        name = f"[{row['recipe']}]({row['guide']})"
        labels = "; ".join(f"{v} {k.replace('_', ' ')}" for k, v in row["quality_counts"].items())
        url = "https://huggingface.co/datasets/" + row["repo_id"]
        releases.append(
            f"| {name} | {row['published_tasks']} | {labels} | [Dataset]({url}) · "
            f"[Manifest]({url}/resolve/{row['artifact_commit']}/manifest.json) |"
        )
    releases += [
        "",
        *programgen_release(data.get("programgen_release")),
        *skill2env_release(data.get("skill2env_release")),
        *local_releases,
        "## What the labels establish",
        "",
        f"The September Tasksmith and research-recipe cohort contains **{labels_total['verified']:,} verified, {labels_total['needs_repair']:,} needing repair and {labels_total['unverified']:,} unverified** tasks. These totals exclude the historical native inventories and the December ProgramGen and Skill2Env datasets above. Tasksmith's verified cohort came from an assisted campaign; this does not claim unattended conversion. Two SWE-flow instruction issues and three TerminalWorld verifier gaps remain explicitly diagnosed. Each dataset manifest supplies task-level labels, diagnostics and evidence scope.",
        "",
        "Publication checks for those 15 datasets compared 214,097 file identities and parsed every selected task with Harbor. This establishes artifact integrity and format, not semantic quality of every task. See [evaluation labels](task_evaluation_labels.md), [yield and cost](economics.md), and [how to publish](dataset_release.md).",
        "",
    ]
    releases += [
        "## Using older datasets",
        "",
        "The tables above describe the linked dataset revisions and their historical",
        "checks. Updating Repo2RLEnv does not change those artifacts.",
        "",
        "- Older PR-diff tasks need the oracle-isolation migration and fresh controls",
        "  before republishing; tracked in [#155](https://github.com/huggingface/Repo2RLEnv/issues/155).",
        "- Older native runtime datasets need regeneration and fresh validation for",
        "  reward-forgery fixes; tracked in [#211](https://github.com/huggingface/Repo2RLEnv/issues/211).",
        "  [`migrate runtime`](../reference/cli.mdx#migrate) does both on a local copy.",
        "- New Go and Rust runtime tasks block the standard package registries",
        "  ([#257](https://github.com/huggingface/Repo2RLEnv/pull/257)). Older images",
        "  and task configurations still need their network controls checked.",
        "",
        "### Known limitations of the 100-task PR runtime dataset",
        "",
        "These reports concern the [published task folders](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-runtime/tree/abade24929575ad10549108f51c681c96b32a667/tasks). The counts may overlap.",
        "",
        "| Finding | What to check before using the tasks |",
        "|---|---|",
        "| [15 reference patches lost full credit](https://github.com/huggingface/Repo2RLEnv/issues/322) | Pin test dependencies and replay both controls in fresh environments. |",
        "| [23 instructions were flagged](https://github.com/huggingface/Repo2RLEnv/issues/354) | Compare each request with its issue and the behavior its tests enforce. |",
        "| [A Go task rewards a different change](https://github.com/huggingface/Repo2RLEnv/issues/353) | In `gorilla__mux-732`, changing error handling earned full credit for an optimization request. [Check alternative solutions](../guides/run-with-harbor.mdx#audit-completed-jobs) before accepting a verifier. |",
        "",
        "**Check the files before a rerun.** In all 100 tasks, the",
        "[published manifest](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-runtime/blob/abade24929575ad10549108f51c681c96b32a667/manifest.json)",
        "has stale SHA-256 values for `environment/Dockerfile` and `tests/verifier.py`.",
        "The other four entries per task match. The task files themselves are identical",
        "to the [July task files](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-runtime/tree/6f3480c8f888f999c766d10c5b85b00f3647f491/tasks).",
        "All 100 result rows match the [May manifest](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-runtime/blob/358269ae384bea248ef3fef5bea75762d95575ca/manifest.json).",
        "Those rows do not establish that the July files passed the same controls.",
        "",
        "`pull --verify` rejects this revision. Each Dockerfile matches the digest in its own",
        "`task.toml`, but the dataset manifest is stale and omits `environment/docker-compose.yaml`.",
        "Rerun the oracle and no-op controls on the final tasks before recording new hashes.",
        "",
        "For a new evaluation, retain the dataset revision, task hashes, runtime version",
        "and fresh control results. Publish solver outcomes separately from quality labels.",
        "The [publishing guide](../guides/publishing.mdx) explains how to preserve bundle identity.",
        "",
    ]
    return {
        "economics.md": accounting.overview(
            data, audit, frontiersmith, local_economics, native_economics
        ),
        "experiment_accounting.md": accounting.detail(data, audit, frontiersmith),
        "releases.md": with_title("\n".join(releases), nav_title="Published datasets"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    data = json.loads((ROOT / "docs/data/pipelines.json").read_text())
    campaign = ROOT / "docs/data/frontiersmith-campaign.json"
    frontiersmith = json.loads(
        (campaign if campaign.exists() else ROOT / "docs/data/frontiersmith-pilot.json").read_text()
    )
    audit = json.loads((ROOT / "docs/data/experiment-economics.json").read_text())
    for name, text in render(data, frontiersmith, audit).items():
        path = ROOT / "docs/pipelines" / name
        if args.check:
            if not path.exists() or path.read_text() != text:
                raise ValueError(f"{path.name} differs; run python docs/_tools/generate_metrics.py")
        else:
            path.write_text(text)
    print("Public metrics tables checked" if args.check else "Public metrics tables updated")


if __name__ == "__main__":
    main()
