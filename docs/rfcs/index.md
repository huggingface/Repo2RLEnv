---
title: "Pipeline RFCs"
---

Design docs for new synthesis pipelines. One RFC per pipeline. Written **before** the code lands; kept in the repo after the pipeline ships as a permanent record of *why* the pipeline exists in the shape it does.

## Why RFCs

A pipeline is 100–300 LOC of code, but the decisions behind it (repo shape it fits, verification approach, contamination story, LLM use, yield expectations) are much harder to reconstruct from a merged diff months later. Every new pipeline in this repo has had non-obvious design choices (issue-fetch fallback in `commit_runtime`, PoC-agent for `cve_patches`, anti-contamination compose overlay, graded vs. binary reward). Those choices deserve a durable home separate from the implementation.

An RFC also front-loads the audit: writing the "how does contamination get in?" section forces you to think about it *before* you've shipped 100 published envs.

## When to write one

- **Always** for a new pipeline (new entry in `PipelineName`).
- **Optional** for meaningful reshapes of an existing pipeline (e.g. adding LLM synthesis to `commit_runtime` in v0.8.4, retrospectively RFC-worthy).
- **Skip** for polish / bug-fix work that fits in a PR description.

**Retrospective RFCs.** Pipelines that shipped before this process existed (RFCs 0001–0006) have RFCs written *after* their initial merge, as archival records. They're `status: implemented` from day one and their [Implementation](#lifecycle) sections link back to the initial PR, source file, doc page, and reference dataset. Retro RFCs are lighter on the "alternatives considered" front (memory decays) and heavier on cross-referencing the current authoritative doc (`docs/pipelines/<name>.md`) as the source of truth. Do not write retro RFCs for pipelines that have been withdrawn (`mutation_bugs`, `refactor_synthesis`). Git history is enough.

## Process

1. **Pick a candidate** from [`plans/candidate_pipelines.md`](https://github.com/huggingface/Repo2RLEnv/blob/main/plans/candidate_pipelines.md), or propose a new one.
2. **Copy [`TEMPLATE.md`](./TEMPLATE.md)** to `docs/rfcs/NNNN-<name>.md` (next unused 4-digit number, kebab-case name).
3. **Fill in every section:** write "n/a" if a section genuinely doesn't apply, don't just delete it. If you don't know an answer yet, mark it `TBD` and open it in "Open questions."
4. **PR the RFC alone** first: reviews want to look at the design without the implementation blur. RFCs at this stage should carry the label `rfc:draft` (add it via `gh pr edit --add-label rfc:draft`).
5. **Iterate on the RFC** based on review. Update the status header as it moves through the lifecycle (see below).
6. **Once accepted**, implement the pipeline in a follow-up PR that references the RFC number and follows [`docs/contributing/ADDING_A_PIPELINE.md`](../contributing/ADDING_A_PIPELINE.md).
7. **After merge**, update the RFC's status to `implemented`, add the merge commit + PR link, and link the reference dataset from the "Rollout" section.

## Lifecycle

RFCs have a `Status:` header line that moves through these states:

- `draft`: being written; not yet ready for design review.
- `review`: ready for feedback; PR open.
- `accepted`: design signed off; implementation can begin.
- `implemented`: code has landed on `main`. RFC is now archival.
- `withdrawn`: decided against. Kept for posterity; explain why in a final "Withdrawal" section.
- `superseded`: replaced by a later RFC (link both directions).

## Numbering

Sequential. `0001-<name>.md`, `0002-<name>.md`, …. Never reuse a number. If an RFC is withdrawn, the number is retired with it.

## Index

| # | Pipeline | Status | RFC | Reference dataset |
|---|---|---|---|---|
| 0001 | `pr_diff` | implemented (stable) | [0001-pr-diff.md](./0001-pr-diff.md) | [`repo2rlenv-pr-diff`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-diff) (181) |
| 0002 | `pr_runtime` | implemented (stable) | [0002-pr-runtime.md](./0002-pr-runtime.md) | [`repo2rlenv-pr-runtime`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-pr-runtime) (100) |
| 0003 | `commit_runtime` | implemented (stable) | [0003-commit-runtime.md](./0003-commit-runtime.md) | [`…commit-runtime`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-commit-runtime) (100) |
| 0004 | `code_instruct` | implemented (experimental) | [0004-code-instruct.md](./0004-code-instruct.md) | [`…code-instruct`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-code-instruct) (100) |
| 0005 | `equivalence_tests` | implemented (experimental) | [0005-equivalence-tests.md](./0005-equivalence-tests.md) | [`…equivalence-tests`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-equivalence-tests) (100) |
| 0006 | `cve_patches` | implemented (experimental) | [0006-cve-patches.md](./0006-cve-patches.md) | [`…cve-patches`](https://huggingface.co/datasets/FineEnvs/repo2rlenv-cve-patches) (19) |
| 0007 | `pr_to_env` | draft | [0007-pr-to-env.md](./0007-pr-to-env.md) | None |
| 0008 | `env_setup` | draft | [0008-env-setup.md](./0008-env-setup.md) | None |
| 0009 | `test_synthesis` | draft | [0009-test-synthesis.md](./0009-test-synthesis.md) | None |
| 0010 | `issue_runtime` | draft | [0010-issue-runtime.md](./0010-issue-runtime.md) | None |
| 0011 | owned recipe contract | implemented; experimental | [0011-owned-recipes.md](0011-owned-recipes.md) | [Release inventory](../pipelines/releases.md) |
| 0012 | `repo_mutate` / `swe_smith` | experimental; PR #109 | [0012-swe-smith-recipe.md](0012-swe-smith-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-swe-smith) |
| 0013 | `terminal_synth` / `seta_seed2synth` | experimental; PR #109 | [0013-seta-seed2synth-recipe.md](0013-seta-seed2synth-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-seta-seed2synth) |
| 0014 | `task_evolve` / `seta_evol` | experimental; PR #109 | [0014-seta-evol-recipe.md](0014-seta-evol-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-seta-evol) |
| 0015 | `pr_to_env` / `swe_gen` | experimental; PR #109 | [0015-swe-gen-recipe.md](0015-swe-gen-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-swe-gen) |
| 0016 | `repo_reconstruct` / `swe_flow` | experimental; PR #109 | [0016-swe-flow-recipe.md](0016-swe-flow-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-swe-flow) |
| 0017 | `equivalence_tests` / `r2e` | experimental; PR #109 | [0017-r2e-recipe.md](0017-r2e-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-r2e) |
| 0018 | `terminal_synth` / `tmax` | experimental; PR #109 | [0018-tmax-recipe.md](0018-tmax-recipe.md) | [55 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-tmax) |
| 0019 | `terminal_reconstruct` / `terminalworld` | experimental; PR #109 | [0019-terminalworld-recipe.md](0019-terminalworld-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-terminalworld) |
| 0020 | `terminal_synth` / `endless_terminals` | experimental; PR #109 | [0020-endless-terminals-recipe.md](0020-endless-terminals-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-endless-terminals) |
| 0021 | `env_repair` / `cli_gym` | experimental; PR #109 | [0021-cli-gym-recipe.md](0021-cli-gym-recipe.md) | [25 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-cli-gym) |
| 0022 | `terminal_synth` / `dataarc` | experimental; PR #109 | [0022-dataarc-terminal-recipe.md](0022-dataarc-terminal-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-dataarc) |
| 0023 | `pr_runtime` / `swe_next` | experimental; PR #109 | [0023-swe-next-recipe.md](0023-swe-next-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-swe-next) |
| 0024 | `commit_runtime` / `r2e_gym` | experimental; PR #109 | [0024-r2e-gym-recipe.md](0024-r2e-gym-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-r2e-gym) |
| 0025 | `cve_patches` / `sec_bench` | deferred | [0025-sec-bench-recipe.md](0025-sec-bench-recipe.md) | Excluded |
| 0026 | `reasoning_synth` / `scaler` | experimental; PR #109 | [0026-scaler-recipe.md](0026-scaler-recipe.md) | [100 tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-scaler) |
| 0027 | Harbor review and repair | implemented; experimental | [0027-harbor-quality-loop.md](0027-harbor-quality-loop.md) | n/a |
| 0028 | Tasksmith PR pilot | completed pilot; PR #109 | [0028-tasksmith-pr-pilot.md](0028-tasksmith-pr-pilot.md) | [HF ML Tasksmith: 50 tasks](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith) |
| 0029 | HF bootstrap and Tasksmith scale | recorded campaign; PR #109 | [0029-tasksmith-hf-scale.md](0029-tasksmith-hf-scale.md) | [HF ML Tasksmith: 50 tasks](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith) |
| 0030 | Campaign expansion and Harbor releases | implemented; experimental | [0030-campaign-expansion-and-release.md](0030-campaign-expansion-and-release.md) | [Release inventory](../pipelines/releases.md) |
| 0031 | `repo_reconstruct` / `codemidas` | implemented in 0.9.2; 100 local tasks | [0031-codemidas-recipe.md](0031-codemidas-recipe.md) | Local campaign; dataset unpublished |
| 0032 | `optimization_synth` / `frontiersmith` | implemented in 0.9.3; experimental | [0032-frontiersmith-recipe.md](0032-frontiersmith-recipe.md) | Local campaign; dataset unpublished |
| 0033 | Evidence-based quality review | implemented; experimental, opt-in | [0033-evidence-based-quality-review.md](0033-evidence-based-quality-review.md) | Bounded pilot; see RFC measurements |
| 0034 | `trajectory_to_env` | experimental implementation | [0034-trajectory-to-env.md](0034-trajectory-to-env.md) | Local smoke run; dataset unpublished |
| 0035 | `pr_runtime` per-candidate environments | draft | [0035-pr-runtime-per-candidate-environments.md](0035-pr-runtime-per-candidate-environments.md) | n/a |
| 0037 | Agent skills to terminal environments | experimental | [0037-skill2env.md](0037-skill2env.md) | [Skill2Env guide](../pipelines/skill2env.md) |
| 0036 | ProgramGen repository reconstruction | implemented; experimental forward/reverse recipe | [0036-programgen-reconstruction.md](0036-programgen-reconstruction.md) | [101 construction exports; quality blockers documented](../pipelines/programgen_results.md) |

<!-- Update this table whenever a new RFC lands or an RFC's status changes. -->

## Related

- [`plans/candidate_pipelines.md`](https://github.com/huggingface/Repo2RLEnv/blob/main/plans/candidate_pipelines.md): the backlog. Ranking + inspirations. RFCs are drawn from here (or a fresh proposal).
- [`docs/contributing/ADDING_A_PIPELINE.md`](../contributing/ADDING_A_PIPELINE.md): the implementation cookbook. RFC covers the *why*; the cookbook covers the *how*.
- [`docs/reference/RELATED_WORK.md`](../reference/RELATED_WORK.md): provenance table for shipped pipelines. Add an entry here when an RFC ships.
