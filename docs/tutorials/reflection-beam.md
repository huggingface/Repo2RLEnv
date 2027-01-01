---
title: "How Reflection trained Beam on its own codebase"
navTitle: "Case study · Reflection Beam"
description: "Reflection used Repo2RLEnv to turn Mirror CLI history into 127 Harbor tasks. Inspect a real verifier and see why only 53 tasks went into RL training."
tutorial:
  kind: case-study
  author:
    name: "Adithya"
    url: "https://huggingface.co/AdithyaSK"
  published: "2027-01-01"
---

A few animated dots on a welcome screen made a useful training problem.
When a user opened a selection menu in Mirror CLI, the dots kept drawing
over the choices. Reflection had already fixed the bug. Could an agent running
Beam fix it from the same starting point?

[Reflection](https://reflection.ai/blog/customize-beam-codebase) turned that
question into a reinforcement learning experiment. The team trained Beam 1.0
on **53 changes** from its own repository. On 14 newer changes, the share of
successful attempts rose from **31.3% to 56.3%**. To understand what that
gain means, start with the tests for those dots.

## How a Git commit became a Harbor task

In its [training report](https://reflection.ai/blog/customize-beam-codebase),
Reflection credits Repo2RLEnv with separating each change into a reference
patch and tests. Its own scripts built Docker images with Mirror's dependencies
and ran the tests before and after applying the patch. The team used
Reflection's API to draft instructions, then checked that each request
covered the tested behavior without giving away the fix.

Open the [selector task](https://huggingface.co/datasets/reflection/swe-mirror-gym/tree/9c46d53d7c71af17ce9941bea7a2063bf076fb8c/tasks/mirror-cli-02477759f5be).
The agent gets the starting workspace and a short description of the visual
bug. The [Harbor task](../concepts/tasks.mdx) keeps the reference patch and
the grading tests outside that workspace.

| Tracked behavior | Starting code | Reference fix |
|---|---:|---:|
| Selector checks passing | 0 of 16 | 16 of 16 |
| Regression checks passing | 582 of 582 | 582 of 582 |
| Reward | 0 | 1 |

The starting code already passed **97% of the 598 tracked checks**. If the
reward were just the fraction of green tests, an agent could score nearly
perfectly by doing nothing. The [runtime verifier](../concepts/rewards.mdx#graded-test-execution)
multiplies the fraction of newly fixed tests (fail-to-pass) by the fraction
of existing tests preserved (pass-to-pass). For the untouched checkout,
that gives `(0 / 16) × (582 / 582) = 0`.
[See the recorded results for this task](https://huggingface.co/datasets/reflection/swe-mirror-gym/blob/9c46d53d7c71af17ce9941bea7a2063bf076fb8c/tasks/mirror-cli-02477759f5be/environment/rebuild-validation.json).

## What did Reflection use from Repo2RLEnv?

We compared the SHA-256 hashes in the [published validation records](https://huggingface.co/datasets/reflection/swe-mirror-gym/blob/9c46d53d7c71af17ce9941bea7a2063bf076fb8c/rebuild-validation.json)
with Repo2RLEnv at commit `db619e1e`. All 127 tasks match both our
[verifier](https://github.com/huggingface/Repo2RLEnv/blob/db619e1e71e76462203389209b365783a133791a/src/repo2rlenv/pipelines/_pr_runtime_verifier.py)
and [grading helpers](https://github.com/huggingface/Repo2RLEnv/blob/db619e1e71e76462203389209b365783a133791a/src/repo2rlenv/pipelines/_grader_tools.py).

Reflection hasn't specified which generator command it ran. For a similar
workflow on Git history, start with [`commit_runtime`](../pipelines/commit_runtime.md).
It shares this grading approach with [`pr_runtime`](../pipelines/pr_runtime.md).

### Check the published results yourself

Run this Python snippet to count how often the original fix solves a task
and how often the starting code earns any credit. It reads a pinned release
of [SWE Mirror Gym](https://huggingface.co/datasets/reflection/swe-mirror-gym)
without running Docker or calling a model.

```python
import json
from urllib.request import urlopen

dataset = "https://huggingface.co/datasets/reflection/swe-mirror-gym"
revision = "9c46d53d7c71af17ce9941bea7a2063bf076fb8c"
with urlopen(f"{dataset}/resolve/{revision}/rebuild-validation.json", timeout=30) as f:
    tasks = json.load(f)

print("Tasks:", len(tasks))
print("Reference fixes solved:", sum(t["oracle"]["resolved"] for t in tasks))
print("Unchanged solved:", sum(t["nop"]["resolved"] for t in tasks))
for t in tasks:
    if t["nop"]["reward"] > 0:
        print(t["task"], t["nop"]["reward"])
```

All 127 reference fixes solved their tasks. None of the unchanged workspaces
did. One task, `mirror-cli-32f124c05aff`, earned **0.066667** because one of
its 15 fail-to-pass checks already passed. When reporting a solve rate,
count the `resolved` flag. A positive reward can mean partial progress.

## Why did only 53 of 127 tasks go into training?

Reflection started with 169 candidate changes. Of those, 127 passed its
environment and instruction checks, a **75.1% generation yield**. The team
then asked a different question. Could any of three coding models solve
each task at least once?

```mermaid
flowchart TD
  A["169 candidates"] --> B["127 Harbor tasks"]
  B --> C["67 solved"]
  B --> D["60 unsolved"]
  C --> E["53 train"]
  C --> F["14 held out"]
```

Beam, DeepSeek and Sonnet each had eight attempts per task. The team kept
the 60 tasks with no successes in the public dataset. It sorted the other
67 by the date of the original change and reserved the newest 14 for
evaluation. If you reproduce the split, use the
[frozen task IDs](https://github.com/radixark/miles/blob/main/examples/experimental/beam_swe/data/mirror-split.json).
The Hugging Face catalogue puts **all 127** in its `test` split.
[The Miles recipe explains the selection and split](https://github.com/radixark/miles/blob/main/examples/experimental/beam_swe/mirror/README.md).

## How much did Beam improve?

Reflection froze Beam's base weights and trained small LoRA adapters.
OpenEnv ran the agents' commands and graded their work. Miles coordinated
the attempts and model updates. For each task, Group Relative Policy
Optimization (GRPO) compared eight attempts. When all eight succeeded
or all eight failed, the group gave the trainer no preference between
attempts. Reflection trained on groups with mixed outcomes.
[Read the training recipe](https://github.com/radixark/miles/tree/main/examples/experimental/beam_swe).

Here is [Reflection's comparison at LoRA checkpoint 34](https://reflection.ai/blog/customize-beam-codebase).
Both evaluations allowed eight attempts on each of the same 14 held-out tasks.

| Metric | Base Beam | With LoRA |
|---|---:|---:|
| Share of 112 attempts that passed (mean@8) | 31.3% | 56.3% |
| Tasks solved at least once (pass@8) | 8 of 14 | 13 of 14 |

The **25 percentage point** gain measures performance on newer changes in
one repository, after screening for tasks at least one model could solve.
It tells us little about the 60 unsolved tasks. The
[Miles maintainers](https://github.com/radixark/miles/blob/main/examples/experimental/beam_swe/mirror/README.md)
report a separate comparison at update 95. They haven't repeated training
with the cleaned public images. The Python example checks the published
validation records. It doesn't rerun the containers or reproduce training.

## How to start with your own codebase

Pick a bug your team can describe in one sentence. Before training, check
three things.

1. **Can the verifier detect the bug?** Run the unchanged checkout and the
   reference fix. Count newly passing tests separately from regressions.
2. **Can the agent retrieve the answer?** Inspect a successful trace.
   In a [separate experiment on mypy](https://reflection.ai/blog/customize-beam-codebase),
   Beam found fixes in Git history and newer package releases. Strip Git
   history from the workspace, install dependencies before the trial and
   restrict network access.
3. **What will the score represent?** Set aside newer changes before tuning.
   Keep a record of tasks you excluded and why. If you want an estimate
   across your whole backlog, include difficult tasks in the evaluation.

If your team works through pull requests, follow
[Build an evaluation suite for your codebase with Tasksmith](evaluate-your-codebase.md)
to turn one merged PR into a task and inspect the first agent trace.
