---
title: "RFC 0037 — Generate terminal tasks from agent skills"
navTitle: "0037 · Skill2Env"
---

**Status** · Experimental implementation for `terminal_synth / skill2env`.

## Motivation

A skill describes how someone performs a job. It can teach a useful workflow
without providing a starting filesystem, an explicit request or a measurable
finish condition. This recipe creates all three and records the behavior an
expert would look for when reviewing a trajectory.

## Decisions

1. **Give skills a source type.** The source is a reviewed directory of
   `SKILL.md` entries. An optional relative selection makes a small campaign
   repeatable. The loader reads bounded Markdown and retains source fingerprints
   and declared licenses. Source scripts stay outside the worker.
2. **Separate planning from task construction.** A planner ranks feasible
   workflows and proposes compatible task forms. The host samples among these
   with a reproducible seed. The creator writes the task and a rubric in one
   structured response. Keeping one workflow per skill favors distinct inputs.
3. **Reuse the terminal runner.** The shared runner already meters requests,
   records resumable attempts and dispatches fresh Harbor controls. The recipe
   supplies a stricter draft type with a private rubric and records its sampled
   preferences. Existing recipes retain their previous schema.
4. **Keep training reward executable.** Binary grading requires all tests.
   Qualitative best practices stay in `tests/rubric.md` for trajectory review.
   There is no implicit LLM reward. A no-op pass, a failed oracle or a missing
   control blocks export. Both reports must cover every declared test. An untouched
   workspace must fail at least one test with a normal pytest failure exit.
   Repairs use the recorded failure and prior draft.
5. **Keep discovery offline.** Importing or listing a recipe never fetches
   upstream code. The in-tree sampler and adapted planning criteria retain
   NVIDIA attribution and the Apache-2.0 license. Corpus files stay separate.

## Scope and limitations

The [original method](https://arxiv.org/abs/2612.31936) uses agent-driven
construction, can produce several variants and supports custom environments.
Our fixed base simplifies isolation and caching. It excludes tasks requiring
external services, specialized runtimes or arbitrary binary fixtures. A structured
author cannot explore a live terminal while drafting. Remote execution feedback
provides evidence only after materialization. We make no training or benchmark
replication claim.

A verifiable reference can coexist with weak or overspecific tests. Exported tasks
keep the `exported` quality label. For a larger campaign, report input selection,
model, rejected candidates, repair counts, control results and costs alongside
the task count. Review representative tasks independently before promotion.

## Validation and rollback

Exercise discovery without credentials, source boundaries, deterministic sampling,
schema failures, rubric privacy and hash integrity in unit tests. On remote
workers, verify independent no-op and reference trials against the same emitted
content. Existing exports stay runnable without the generator. Removing the recipe
from the implementation registry disables new generation without changing them.

See the [walkthrough](../pipelines/skill2env.md), [100-task results](../pipelines/skill2env_results.md),
[prompt reference](../pipelines/prompts/skill2env.md)
and [upstream provenance](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/skill2env/provenance.md).
