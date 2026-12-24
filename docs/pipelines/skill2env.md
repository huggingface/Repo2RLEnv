---
title: "Skill2Env"
description: "Turn a reviewed agent skill into a Harbor terminal task with local fixtures, hidden tests, a reference solution and a private behavioral rubric."
---

**Start with a skill folder.** The `terminal_synth` recipe `skill2env` reads
`SKILL.md` and selected references. It asks a model to turn one workflow into
a concrete job that a terminal agent can complete offline.

One debugging skill became a payment ledger that drops valid events. The agent
gets a JSONL snapshot, a Python importer and a report with the wrong total.
Hidden tests replay events and check whether two providers can use the same ID
without losing a payment. A private rubric guides review of the agent's work.
See the [100-task results](skill2env_results.md) for more examples, yield and costs.

## Try a published task

Browse [100 Skill2Env tasks](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env)
or download the archive to preserve executable permissions. You can run the
published tasks without installing the generator or calling an author model.

```bash
hf download FineEnvs/repo2rlenv-skill2env tasks.tar.gz --repo-type dataset \
  --revision e352b67174e48ad215408373b491a2d0754ecb66 --local-dir ./dataset
tar -xzf ./dataset/tasks.tar.gz -C ./dataset
```

With Harbor and Daytona credentials configured, run one reference solution.
This step starts a paid remote sandbox.

```bash
harbor run --path ./dataset/tasks/skill2env-007c59c7ef49101b --agent oracle --env daytona
```

Keep the solution and tests out of the learner's input. All 100 tasks passed
the untouched and reference checks. They remain `unverified` pending review of
grader isolation, coverage and difficulty.

## From skill to task

```mermaid
flowchart TD
    A["SKILL.md and reviewed references"] --> B["Read text, deduplicate and hash"]
    B --> C["P1 · Identify offline workflows and verification plans"]
    C -->|No feasible workflow| X["Record the skip"]
    C --> D["Choose the first workflow and sample its task form"]
    D --> E["P2 · Write fixtures, request, verifier, rubric and solution"]
    E --> F["Check paths, test names, weights and rubric structure"]
    F -->|Valid| G["Write a temporary Harbor bundle"]
    G --> H["Run the untouched workspace in a fresh sandbox"]
    H --> I["Run the reference solution in another fresh sandbox"]
    I -->|Scores 0 and 1 plus complete test reports| J["Export the task and record its hash"]
    I -->|Failed control or incomplete report| R["Return the failure and previous draft"]
    F -->|Invalid| R
    R -->|Repairs remain| E
    R -->|Repairs exhausted| X
```

Only P1 and P2 call the author model in the default configuration. Both use
`llm.provider` and `llm.model`. The controller samples the task form, validates
the response and writes the Harbor files. All executable checks run remotely.

## Run one task

To generate a new task, [install from a checkout](../installation.mdx#from-a-checkout)
and follow the
[remote execution setup](../guides/remote-execution.mdx). The example needs
Daytona and OpenAI credentials. Starting a worker and calling the author model
cost money. The campaign ledger reserves funds before dispatch.

1. Put reviewed skills under `workspace/skills/`, each in a folder with a
   `SKILL.md`. A single skill folder also works. Confirm you can send the
   documents to the model provider. Keep private data and secrets out.
2. Check [the example configuration](https://github.com/huggingface/Repo2RLEnv/blob/main/examples/owned-skill2env.yaml).
   It requests one export from up to three candidates. Set the runtime wheel
   path to the file printed by `uv build`.
3. Run the following from the repository root. Use a new worker name for
   each new worker and update the receipt path in the configuration.

```bash
uv run repo2rlenv pipelines describe terminal_synth --recipe skill2env
uv build --wheel
uv run repo2rlenv campaign init workspace/campaign --budget-usd 10
uv run repo2rlenv workers start --campaign workspace/campaign --provider daytona \
  --name skill2env-worker --reserve-usd 3 --timeout-sec 3600
uv run repo2rlenv generate --config examples/owned-skill2env.yaml
uv run repo2rlenv workers stop workspace/campaign/workers/skill2env-worker.json
uv run repo2rlenv campaign status workspace/campaign
```

Stop the worker even if generation fails. [Worker cleanup and cost reconciliation](../guides/remote-execution.mdx)
explain how to handle interrupted runs. `--resume` requires the same configuration,
selected content, runtime wheel and run identity. A changed input needs a new run.
Set `REPO2RLENV_USAGE=0` to disable usage reporting. The example requests private
output. Model calls still send the selected input documents to the author provider.

### Select skills

By default the loader sorts paths, reads `SKILL.md` files, skips exact duplicates
and takes the first `max_candidates` unique entries. Set `source.include` to
choose specific folders or entry files relative to `source.path`.

```yaml
source:
  kind: skills
  path: workspace/skills
  include:
    - shipment-reconciliation
    - release-notes/SKILL.md
```

Each entry may contain up to 64 KiB of text. The loader includes up to eight
adjacent `references/*.md` documents within 24 KiB combined. It ignores scripts
and binaries. It rejects links in selected paths, invalid text and several
common credential patterns. Review the inputs yourself as well.

When using [NVIDIA SkillHub](https://github.com/NVlabs/Skill2Env/tree/a99ad513b438021ed384c60b0a6bdf650afe0a2a/SkillHub),
point `source.path` at `SkillHub` to use its `skillhub_source_licenses.csv`.
The recipe records a declared source license or `NOASSERTION`. The source
license does not grant blanket redistribution rights over the results.

## What the model sees

| Stage | Input | Output |
|---|---|---|
| P1 · Plan | Skill text, selected references and the sampler vocabulary | Ranked workflows with concrete assets, complications, an expert approach, a verification plan and candidate task forms |
| Sample | The top workflow's candidate combinations and a seed derived from the input digest and `options.seed` | Task type, primary verification method, complexity, requester role, tone and expertise |
| P2 · Create | The workflow, source documents, sampled preferences and shared terminal contract | A structured draft with a plain-language request, initial files, hidden pytest tests, reference shell script and three rubric sections |
| P2 · Repair | The previous draft and validation or execution evidence | A replacement draft, up to `max_repairs` times per skill (default 2) |

See [exact prompts and request assembly](prompts/skill2env.md). With
`review_drafts: true`, the optional [draft review](evidence_review.md) adds a
model call. Private campaign receipts contain source text and model responses.
Keep these files outside the learner environment and the public dataset.

## How reward works

An export requires a fresh no-op score of **0** and a fresh oracle score of **1**.
The deterministic grader awards 1 only when pytest succeeds and every declared
test runs and passes. The weights file documents the test inventory. There is
no partial credit. Both controls must have complete test reports. The no-op
must show a failing test, with no collection errors, skips or timeouts.

| File | Who sees it | Purpose |
|---|---|---|
| `instruction.md` | Learner | Observable requirements |
| `environment/` | Learner | Fixed Python 3.12 base and synthetic UTF-8 fixtures under `/workspace` |
| `tests/test_outputs.py` and `tests/test.sh` | Verifier | Hidden checks and grading entry point |
| `tests/fixture_sha256.json` | Verifier | Optional hashes of initial files, computed from their actual bytes when the tests request them |
| `tests/rubric.md` | Reviewer | Must-do outcomes, must-avoid shortcuts and best practices for a trajectory |
| `solution/solve.sh` | Oracle | Reference procedure starting from the original fixtures |
| `task.toml` | Harbor | Network policy, requested task form, source fingerprint, upstream revision and bundle hash |

The rubric is advisory. No model decides the reward. Passing both controls
establishes that the reference works and doing nothing fails. Review fairness,
shortcut resistance and difficulty separately before training.

## Relationship to NVIDIA's implementation

The [paper](https://arxiv.org/abs/2612.31936) and
[upstream code](https://github.com/NVlabs/Skill2Env/tree/a99ad513b438021ed384c60b0a6bdf650afe0a2a)
describe skill-driven task creation and training. This adaptation retains the
sampler, planning criteria, private rubric and executable controls. It uses one
workflow per skill, a fixed toolchain, metered structured model responses and
a bounded repair loop. It neither mounts a Codex login nor runs input scripts.
The reproduction covers environment generation only. For the design decisions,
see [RFC 0037](../rfcs/0037-skill2env.md).
