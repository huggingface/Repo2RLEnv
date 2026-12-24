---
title: "Skill2Env reproduction results"
description: "What passed, what failed and what it cost to generate 100 offline Harbor environments from agent skills."
---

On December 22, 2026, [Skill2Env](skill2env.md) tried **122 distinct skills** and
produced **100 Harbor tasks**, each from a different skill. Each untouched environment scored **0** and each
reference solution scored **1** in a fresh Harbor trial. Estimated cost was
**$18.40**, or **$0.184 per export**, including the pilot and failed attempts.

These are construction results. All tasks retain the `unverified` evaluation
label. Three blind examples informed a verifier review. The campaign covers
environment generation only. It cannot establish a solve rate for the collection
or reproduce NVIDIA's training and benchmark results.

## Published dataset

The [FineEnvs dataset](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env)
contains all 100 tasks, source notices and the control evidence for each task.
The [manifest](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env/resolve/e352b67174e48ad215408373b491a2d0754ecb66/manifest.json)
records the bundle hashes. The [Harbor registry](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env/resolve/b7c849d193e9d52eae2f9e73a03ba3155bc2d316/registry.json)
pins each task to the same dataset revision.

On December 24 we downloaded the archive anonymously and checked all 100
bundle hashes, Harbor checksums and executable entry points against the
publication records. [Run one published task](skill2env.md#try-a-published-task).

## Three examples

| Input skill | What the learner gets | What the hidden tests check |
|---|---|---|
| Systematic debugging | A payment ledger that undercounts events | Preserve legitimate collisions across providers and ignore duplicate replays |
| State machine | An editor that can publish an invalid draft | Reject stale responses after an edit and recover from failed publish attempts |
| North Star metric | Local product usage data and a request for a weekly SQL metric | Run the query against shifted dates and reordered records |

The planner requested **14 task types**. The most frequent were building to a
specification (29), repairing defects (11) and auditing or
reporting (10). These are planner preferences. A generated task's
difficulty still needs calibration.

### What a blind solver caught

We picked these three examples for inspection. GPT-6 Sol ran in a fresh
session with the learner's request and starting files. Each attempt had a
16-turn limit. The model had no access to the reference or private tests.
It also authored some tasks, so these are spot checks within one model family.

| Example | Original reward | Fresh attempt after correction | Finding |
|---|---:|---:|---|
| Payment ledger | 0 | 1 | Four tests passed. Adding an import above existing tests broke a byte-prefix check. The revised verifier compares the syntax trees of the preserved test functions. |
| Publishing workflow | 1 | Unchanged | The solver passed all five checks, including stale response handling. |
| Weekly SQL metric | 0 | 1 | Four tests passed. A valid description failed an undisclosed exact-label check. The revised request gives the classification options and the tests drop hidden prose length requirements. |

The selected set keeps 98 original bundles and two manually reviewed revisions.
Only the instructions, verifier and related metadata changed. Both revisions
passed new no-op and oracle trials with the original reference solutions.
Each blind rerun was a new attempt. No original score was overwritten.
The creator prompt now warns against these grading mistakes.

## Generation and repair

The controller read an offline shortlist from [NVIDIA SkillHub](https://github.com/NVlabs/Skill2Env/tree/a99ad513b438021ed384c60b0a6bdf650afe0a2a/SkillHub).
Each skill supplied one workflow. The 100 exported tasks trace to 34 source
repositories, with 83 MIT and 17 Apache-2.0 declarations in the
source inventory. The corpus and upstream generated environments stay outside
Repo2RLEnv.

| Measure | Count |
|---|---:|
| Candidate attempts including three pilot retries | 125 |
| Planning responses rejected by the schema | 3 |
| No feasible offline workflow | 4 |
| Draft or execution checks exhausted the repair allowance | 18 |
| Passed on the first draft | 69 |
| Passed after one repair | 28 |
| Passed after two repairs | 3 |

Yield was **82.0% per distinct skill** and **80.0% per attempt**. Unused
backup skills are outside both denominators. The three repeated inputs followed
an incompatible planner response schema in the first pilot.

In 11 trials the untouched workspace already passed. Those drafts failed
the construction check. Other drafts referenced a missing solution helper or
guessed a file checksum. The author now gets explicit instructions to create
the entire solution. For preservation checks the controller can write private
input digests directly from fixture bytes.

## Cost and time

| Author | Attempts | Exports | Calls | Input tokens | Output tokens | Model cost |
|---|---:|---:|---:|---:|---:|---:|
| `gpt-6-sol` | 92 | 88 | 211 | 1,469,107 | 866,265 | $11.49 |
| `gpt-5.4-mini` | 14 | 2 | 43 | 326,652 | 140,298 | $0.79 |
| `gpt-5.4` | 19 | 10 | 59 | 569,528 | 279,838 | $5.11 |

Planning used 125 calls ($3.17) and authoring with repairs used
188 calls ($14.21). Compute added $1.01. The campaign spanned
37 minutes from the first worker start to the final shutdown.
All 32 Daytona workers terminated, with up to 22 active at once.
Prompt revisions and skill selection changed across batches, so the rows
cannot establish a model ranking.

Five blind attempts and the two revision checks added
$0.28 across five separate workers. The estimated
campaign total including review was **$18.67**.

Model costs use recorded token usage and LiteLLM rate estimates. Compute uses
[Daytona resource rates](https://www.daytona.io/pricing) for two vCPUs, 4 GiB
of RAM and 10 GiB of disk per worker, rounding each lifecycle up to the next
minute and adding 25% with a one-cent minimum. The estimates exclude interactive
assistant time and a separate $10 billing reserve. Provider invoices can differ.

## Audit and reproduction

The audit matched the two Harbor checksums to each exported task, checked
both identities and rewards, replayed the seeded sampler and verified the
private rubric, declared source license and bundle hash. All 500 declared test
cases ran in the reference trials. Every no-op ran the full inventory with at
least one test failure. Missing results, skips and collection errors fail the check.

Harbor 0.28.0 ran the controls in separate offline containers. Within a trial,
the learner and grader shared the container. Review grading isolation, assertion
coverage, alternate correct solutions and difficulty before training.

To repeat a sample, use the [input and outcome ledger](https://github.com/huggingface/Repo2RLEnv/blob/main/docs/data/skill2env-inputs.csv)
and the [run guide](skill2env.md#run-one-task). Check out SkillHub at
`a99ad513b438021ed384c60b0a6bdf650afe0a2a`. Set `source.path` to its `SkillHub` directory,
copy the selected `skillhub_path` values into `source.include` and set
`options.seed` to `24`. Model output is stochastic. The current prompts include
the fixes learned during the pilot. The ledger records the original and
selected bundle hashes separately. Its repair count covers automatic generation
only. See [RFC 0037](../rfcs/0037-skill2env.md) for scope and tradeoffs.
