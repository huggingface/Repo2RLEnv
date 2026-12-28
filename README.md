<h1 align="center">
  <picture>
    <source srcset="./assets/banner.png">
    <img width="100%" src="https://raw.githubusercontent.com/huggingface/Repo2RLEnv/main/assets/banner.png" alt="Repo2RLEnv — Build RL environments for coding agents">
  </picture>
</h1>

<p align="center">
  <a href="https://pypi.org/project/repo2rlenv/"><img alt="PyPI" src="https://img.shields.io/pypi/v/repo2rlenv?color=blue"></a>
  <a href="https://pypi.org/project/repo2rlenv/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/repo2rlenv"></a>
  <a href="https://github.com/huggingface/Repo2RLEnv/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/huggingface/Repo2RLEnv/actions/workflows/ci.yml/badge.svg"></a>
</p>

<p align="center">
  <a href="#quickstart"><strong>Quickstart</strong></a> ·
  <a href="#what-you-can-build">Pipelines</a> ·
  <a href="#datasets">Datasets</a> ·
  <a href="#for-coding-agents">Agents</a> ·
  <a href="https://huggingface.github.io/Repo2RLEnv/">Docs</a>
</p>

**Repo2RLEnv** generates RL environments in the [Harbor task format](https://github.com/harbor-framework/harbor)
for training and evaluating coding agents.

Start with a repository, an agent trajectory, a skill, a terminal recording,
a seed problem or an existing task. Each environment includes a goal, a starting
workspace, a reference solution and a verifier that scores the agent’s work.

**Example from Hugging Face TRL** · [Instruction](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith/blob/main/tasks/tasksmith-03a6a091b12f/instruction.md) · [Tests](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith/tree/main/tasks/tasksmith-03a6a091b12f/tests) · [Files](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith/tree/main/tasks/tasksmith-03a6a091b12f)

## Quickstart

This example builds an RL environment from [Click #3941](https://github.com/pallets/click/pull/3941) using
**Python 3.12+**, Git and the [GitHub CLI](https://cli.github.com/).
You can generate it without Docker or a model key. The date range selects the PR’s merge day.

> [Usage reporting](https://huggingface.github.io/Repo2RLEnv/guides/usage-stats/) is on by default.
> Set `REPO2RLENV_USAGE=0` before running the CLI or Python API to opt out.

```bash
pip install repo2rlenv
gh auth login

repo2rlenv generate \
  --repo pallets/click \
  --pipeline pr_diff \
  --pipeline-opt since=2026-12-25 \
  --pipeline-opt until=2026-12-25 \
  --out ./tasks

repo2rlenv validate ./tasks --oracle
repo2rlenv tasks list ./tasks
```

Look for `tasks/pallets__click-3941/`. Its status should be `unverified`.
`validate --oracle` checks the task files, including the reference solution,
without running the environment.

### Inside an RL environment

**“Remove the unused private stream helpers.”** Harbor gives the agent that
request and the pre-merge checkout. When the agent finishes, `pr_diff` compares
its patch with the merged change and asks a model to judge correctness.

<p align="center">
  <picture>
    <source srcset="./assets/readme/workspace.svg">
    <img width="352" src="https://raw.githubusercontent.com/huggingface/Repo2RLEnv/main/assets/readme/workspace.svg" alt="Agent side — instruction.md supplies the request and environment/Dockerfile builds the starting checkout">
  </picture>
  <picture>
    <source srcset="./assets/readme/grading.svg">
    <img width="352" src="https://raw.githubusercontent.com/huggingface/Repo2RLEnv/main/assets/readme/grading.svg" alt="Private during the attempt — solution/solve.sh applies the reference patch and tests/test.sh grades the change">
  </picture>
</p>

Open `task.toml` for the source revision, timeouts and [evaluation label](https://huggingface.github.io/Repo2RLEnv/pipelines/task_evaluation_labels/).

<details>
<summary><strong>Run the reference patch and an empty patch in Harbor</strong> · Docker and a model key</summary>

Start Docker and set `ANTHROPIC_API_KEY` in your shell. The `pr_diff` judge can
incur model charges. Only run trusted tasks with verifier credentials.

```bash
pip install 'repo2rlenv[harbor]'
harbor run -p ./tasks -a oracle --env docker \
  --ve ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY"
harbor run -p ./tasks -a nop --env docker \
  --ve ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY"
```

The reference patch (`oracle`) should earn a high score. An empty patch (`nop`)
scores zero without a model call. A patch that needs a judge stays **ungraded**
if the judge is unavailable.

[Grading rules](https://huggingface.github.io/Repo2RLEnv/pipelines/pr_diff/) ·
[Run a coding agent](https://huggingface.github.io/Repo2RLEnv/guides/run-with-harbor/)

</details>

## What you can build

| Input | Which pipeline fits? |
| --- | --- |
| Repository | [SWE-smith](https://huggingface.github.io/Repo2RLEnv/pipelines/repo_mutate/) introduces a bug to fix. [ProgramGen](https://huggingface.github.io/Repo2RLEnv/pipelines/programgen/) asks agents to rebuild programs. |
| Agent session | [`trajectory_to_env`](https://huggingface.github.io/Repo2RLEnv/pipelines/trajectory_to_env/) extracts tasks from Claude Code, Codex or Pi logs. |
| Agent skill | [Skill2Env](https://huggingface.github.io/Repo2RLEnv/pipelines/skill2env/) builds an offline environment from a `SKILL.md` folder. |
| Terminal recording | [TerminalWorld](https://huggingface.github.io/Repo2RLEnv/pipelines/terminalworld/) recreates a terminal workflow and checks the resulting state. |
| Seed problem | [FrontierSmith](https://huggingface.github.io/Repo2RLEnv/pipelines/frontiersmith/) generates optimization challenges. |
| Existing task | [SETA Evol](https://huggingface.github.io/Repo2RLEnv/pipelines/task_evolve/) creates a variation with new instructions and tests. |
| Function or API | [`code_instruct`](https://huggingface.github.io/Repo2RLEnv/pipelines/code_instruct/) writes an exercise. [`equivalence_tests`](https://huggingface.github.io/Repo2RLEnv/pipelines/equivalence_tests/) checks behavior against a reference. |
| Merged PR | [`pr_diff`](https://huggingface.github.io/Repo2RLEnv/pipelines/pr_diff/) compares patches. [`pr_runtime`](https://huggingface.github.io/Repo2RLEnv/pipelines/pr_runtime/) runs tests. [Tasksmith](#tasksmith) designs private tests. |
| Git history | [`commit_runtime`](https://huggingface.github.io/Repo2RLEnv/pipelines/commit_runtime/) and [`cve_patches`](https://huggingface.github.io/Repo2RLEnv/pipelines/cve_patches/) replay fixes with regression tests. |

<details>
<summary><strong>Explore the 18 implemented research recipes</strong></summary>

- **Introduce or recover a change** ·
  [SWE-smith](https://huggingface.github.io/Repo2RLEnv/pipelines/repo_mutate/),
  [SWE-gen](https://huggingface.github.io/Repo2RLEnv/pipelines/pr_to_env/),
  [SWE-Next](https://huggingface.github.io/Repo2RLEnv/pipelines/swe_next/),
  [R2E-Gym](https://huggingface.github.io/Repo2RLEnv/pipelines/r2e_gym/)
- **Implement functions, features or programs** ·
  [R2E](https://huggingface.github.io/Repo2RLEnv/pipelines/r2e/),
  [SWE-Flow](https://huggingface.github.io/Repo2RLEnv/pipelines/repo_reconstruct/),
  [CodeMidas](https://huggingface.github.io/Repo2RLEnv/pipelines/codemidas/),
  [ProgramGen](https://huggingface.github.io/Repo2RLEnv/pipelines/programgen/)
- **Work in a terminal** ·
  [Skill2Env](https://huggingface.github.io/Repo2RLEnv/pipelines/skill2env/),
  [CLI-Gym](https://huggingface.github.io/Repo2RLEnv/pipelines/env_repair/),
  [Endless Terminals](https://huggingface.github.io/Repo2RLEnv/pipelines/endless_terminals/),
  [TerminalWorld](https://huggingface.github.io/Repo2RLEnv/pipelines/terminalworld/),
  [TMax](https://huggingface.github.io/Repo2RLEnv/pipelines/tmax/)
- **Generate or vary tasks** ·
  [SETA Seed2Synth](https://huggingface.github.io/Repo2RLEnv/pipelines/terminal_synth/),
  [SETA Evol](https://huggingface.github.io/Repo2RLEnv/pipelines/task_evolve/),
  [DataArc](https://huggingface.github.io/Repo2RLEnv/pipelines/dataarc/)
- **Reason or optimize** ·
  [SCALER](https://huggingface.github.io/Repo2RLEnv/pipelines/scaler/),
  [FrontierSmith](https://huggingface.github.io/Repo2RLEnv/pipelines/frontiersmith/)

The [implementations](https://huggingface.github.io/Repo2RLEnv/pipelines/owned_recipes/)
live in this repository. Each guide covers the inputs, algorithm, prompts and upstream credit.

</details>

Native pipelines that execute code use local Docker. Tasksmith and research
recipes use [Modal or Daytona](https://huggingface.github.io/Repo2RLEnv/guides/remote-execution/).
GPU trials use Modal. [Compare requirements →](https://huggingface.github.io/Repo2RLEnv/choose-a-pipeline/)

## Tasksmith

For merged Python PRs with gaps in test coverage,
[Tasksmith](https://huggingface.github.io/Repo2RLEnv/pipelines/tasksmith/)
uses Pi or OpenCode to investigate the change and write private tests.
LangGraph coordinates the build and review. When a check exposes a defect,
Tasksmith can save a fix as a new revision and rerun the affected checks.

<picture>
  <source srcset="./assets/readme/tasksmith.svg">
  <img width="100%" src="https://raw.githubusercontent.com/huggingface/Repo2RLEnv/main/assets/readme/tasksmith.svg" alt="Tasksmith pins a PR, builds the workspace, writes a task and checks it. A defect starts a new revision. The outcome retains its evidence.">
</picture>

[One PR](https://huggingface.github.io/Repo2RLEnv/pipelines/tasksmith/#run-one-pr) ·
[Evaluation suite](https://huggingface.github.io/Repo2RLEnv/tutorials/evaluate-your-codebase/) ·
[Batch runs](https://huggingface.github.io/Repo2RLEnv/pipelines/tasksmith_parallel_campaigns/)

### Check task quality

The [quality loop](https://huggingface.github.io/Repo2RLEnv/pipelines/quality_loop/)
checks that the starting code fails and the reference passes. It tries a wrong
patch and a valid alternative, then reviews a blind agent run.
The optional [evidence reviewer](https://huggingface.github.io/Repo2RLEnv/pipelines/evidence_review/)
quotes the files or trace behind each finding.

Each revision gets one of four labels — `unverified`, `verified`, `needs_repair` or `blocked`.

> **A verified task can still be hard.** In the [HF ML campaign](https://huggingface.github.io/Repo2RLEnv/pipelines/tasksmith/#results),
> all **50** tasks passed the recorded checks. Sonnet fully solved **19** in a blind rollout.

## Datasets

| Dataset | Validation |
| --- | --- |
| [HF_ML_Tasksmith](https://huggingface.co/datasets/FineEnvs/HF_ML_Tasksmith) · 50 | Verified tasks from Accelerate, Diffusers, PEFT, Transformers and TRL. |
| [Skill2Env](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env) · 100 | Baseline and reference checks passed. Independent review is pending. |
| [ProgramGen](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen) · 101 | Experimental. Check the [repair and review labels](https://huggingface.github.io/Repo2RLEnv/pipelines/programgen_results/) before use. |

[FineEnvs collection](https://huggingface.co/collections/FineEnvs/repo2rlenv-verifiable-rl-environments) ·
[Harbor Visualizer](https://huggingface.co/spaces/HuggingFaceH4/harbor-visualiser) ·
[Release inventory](https://huggingface.github.io/Repo2RLEnv/pipelines/releases/) ·
[Yield and cost per task](https://huggingface.github.io/Repo2RLEnv/pipelines/economics/)

<details>
<summary><strong>Download the 50 Tasksmith environments</strong></summary>

```bash
hf download FineEnvs/HF_ML_Tasksmith \
  tasks.tar.gz --repo-type dataset \
  --local-dir ./hf-ml-tasksmith
cd ./hf-ml-tasksmith
tar -xzf tasks.tar.gz
repo2rlenv tasks list ./tasks
```

Published datasets keep the verifier version they shipped with. See the
[release inventory](https://huggingface.github.io/Repo2RLEnv/pipelines/releases/) for specific revisions.

</details>

## Build and publish images

**Docker builds locally by default.** For a paid remote build, choose
[HF Jobs](https://huggingface.github.io/Repo2RLEnv/reference/BOOTSTRAP/#build-on-hugging-face-jobs)
with `--provider hf-jobs`. It publishes a private image by default.

**HF Containers is the default registry.** When you [publish native environments](https://huggingface.github.io/Repo2RLEnv/guides/publishing/#container-images)
with `repo2rlenv push`, local bootstrap images go to `cr.hf.co/<owner>/<dataset>`.
Each environment pins its image by digest. The Click quickstart uses a public
base image, so it needs no image upload.

<details>
<summary><strong>Set up the registry, publish a dataset or build remotely</strong></summary>

Enable [HF Container Repos](https://huggingface.co/docs/hub/containers) and
[sign in](https://huggingface.github.io/Repo2RLEnv/reference/REGISTRY_AUTH/)
with write access to the dataset and container repository.

```bash
hf auth login
repo2rlenv push ./tasks \
  my-org/my-dataset --private
```

For local images, this creates or reuses `cr.hf.co/my-org/my-dataset`.
Use `--image-registry` to choose another registry or `--inline-dockerfile`
to publish a rebuild recipe. Tasksmith and research recipes use the
[release workflow](https://huggingface.github.io/Repo2RLEnv/guides/publishing/#choose-a-command)
with bundled build files.

**Optional paid build.** HF Jobs requires billing and private bucket access.
Review the source and Dockerfile before submitting a job.

```bash
repo2rlenv bootstrap \
  --provider hf-jobs \
  --repo my-org/my-repo \
  --dockerfile ./Dockerfile
```

</details>

## For coding agents

Discover pipelines, inspect one recipe and list generated tasks as JSON.

```bash
repo2rlenv pipelines list --json
repo2rlenv pipelines describe \
  repo_mutate --recipe swe_smith \
  --json
repo2rlenv tasks list ./tasks --json
```

- **Choose a recipe** from `recipes` where `implemented` is `true`. The catalog includes planned work.
- **Parse progress** with `generate --json` for research recipes only. For native
  pipelines, run `generate` first, then read `tasks list --json`.
- **Select tasks** using `status`, `reason_codes` and `evidence`. Check the saved evidence before training.

### Repository map

- **Read** [`llms.txt`](https://huggingface.github.io/Repo2RLEnv/llms.txt), the [CLI](https://huggingface.github.io/Repo2RLEnv/reference/cli/),
  [input and output formats](https://huggingface.github.io/Repo2RLEnv/reference/SPEC/) and [exact prompts](https://huggingface.github.io/Repo2RLEnv/pipelines/prompt_reference/).
- **Trace** [generation](https://github.com/huggingface/Repo2RLEnv/tree/main/src/repo2rlenv/pipelines/) →
  [Harbor export](https://github.com/huggingface/Repo2RLEnv/tree/main/src/repo2rlenv/emitter/) →
  [quality checks](https://github.com/huggingface/Repo2RLEnv/tree/main/src/repo2rlenv/quality/).
- **Test changes** using the [repository guide](https://github.com/huggingface/Repo2RLEnv/blob/main/CLAUDE.md) and [tests](https://github.com/huggingface/Repo2RLEnv/tree/main/tests/).

## Contributing

[Documentation](https://huggingface.github.io/Repo2RLEnv/) follows `main`.
[Install from a checkout](https://huggingface.github.io/Repo2RLEnv/installation/#from-a-checkout)
for changes since the [latest release](https://huggingface.github.io/Repo2RLEnv/release_notes/HISTORY/).

Read [CONTRIBUTING.md](https://github.com/huggingface/Repo2RLEnv/blob/main/CONTRIBUTING.md) before opening a PR.
For a new pipeline,
[open an issue](https://github.com/huggingface/Repo2RLEnv/issues/new/choose) and
follow the [pipeline guide](https://huggingface.github.io/Repo2RLEnv/contributing/ADDING_A_PIPELINE/) to draft an [RFC](https://huggingface.github.io/Repo2RLEnv/rfcs/).
[Report security issues privately](https://github.com/huggingface/Repo2RLEnv/blob/main/SECURITY.md).

For slides, videos and demos, the [artwork gallery](assets/) includes the
editable banner, transparent wordmark, diagrams and layered PSD.

## License and credits

Repo2RLEnv's own code is [Apache-2.0](https://github.com/huggingface/Repo2RLEnv/blob/main/LICENSE).
[Bundled adaptations](https://github.com/huggingface/Repo2RLEnv/blob/main/THIRD_PARTY_NOTICES.md)
retain their licenses, so the distribution is `Apache-2.0 AND MIT`.
Generated tasks and source repositories retain their own terms.
