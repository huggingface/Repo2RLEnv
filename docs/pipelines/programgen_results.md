---
title: "ProgramGen reproduction results"
description: "Construction yield, sampled quality findings and measured costs from the December 2026 reproduction."
---

Measured **2026-12-10**, at **13:33:08 UTC**, with later validation costs recorded below. The [101-task dataset](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen) is published as experimental research artifacts, not a quality-accepted training set. Read the [pipeline](programgen.md) and [RFC](../rfcs/0036-programgen-reconstruction.md) for its implementation and contracts.

## What was reproduced

The owned generator produced **101 construction-certified Harbor bundles**: **100 forward** library tasks and **1 reverse** native-program task. Original exports and their certificates are retained byte for byte. Separate reviewed copies carry advisory labels bound to the original bundle. All 101 passed the final Harbor configuration, certificate, payload-hash and review-identity audit.

The input pool came from the pinned upstream candidate manifest plus curated small CPU repositories. The forward exports are Python libraries. The reverse pilot targets `jqlang/jq`; it is an assisted checkpoint recovery, with every revision and failed attempt retained. This sample does not reproduce the paper's language distribution, training run, or benchmark scores.

Authors used `claude-haiku-5-5` for forward generation and `claude-sonnet-5-5` for reverse generation. Independent blind pilots used `openai/gpt-6-sol`. Execution ran on Daytona Linux x86_64 workers, up to 14 forward workers concurrently. Modal remained an implemented option, but its account spend limit prevented this campaign from validating it.

## Published artifacts

The [Hub dataset](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen)
contains complete task folders, a mode-preserving `tasks.tar.gz`, a pinned Harbor
registry, per-task evidence, source notices and measured costs. Its uniform labels
are **100 `needs_repair` and 1 `unverified`**.

Publication copies change only `task.toml` metadata: review labels and bundle
identity, shared source metadata for the early pilot, and jq's inherited training
recommendation. Other files retain their original bytes and modes. Each portable
`evidence/<task_id>/construction.json` includes the exact original TOML and hashes
needed to reconstruct the certified payload. These annotated copies are not
claimed to have new construction certificates. Raw model requests and complete
agent traces remain private. The separately tested private-verifier Blinker
revision is outside this 101-task release.

Publication verification compared **12,036 remote file identities**, downloaded
the archive, checked all 101 bundle identities and reconstructed each original
construction payload. The [pinned manifest](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen/resolve/37ee1b45a48ccee52c92d3377bd550e8491da400/manifest.json)
records the release. Use `tasks.tar.gz` to preserve executable file modes.

## Construction and quality are different

| Check | Evidence and limit |
|---|---|
| Construction | Full per-export certificate, original-reference execution, negative controls, and exact downloaded payload hashes. This is not independent acceptance. |
| Forward baseline | The unchanged Blinker bundle returned native Harbor oracle reward 1 and nop reward 0. |
| Blind forward solving | Four unchanged bundles were attempted independently; see the table below. |
| Reward integrity | One native Harbor attack on Blinker replaced the grading interpreter and obtained reward 1 without implementing the library. The same shared-runtime design remains in these 100 original forward exports; see the later runtime controls below. |
| Reverse reference | The latest jq revision retained 421 active tests across eight categories and passed the full construction gate. The prior 399-test revision is separate evidence. |
| Independent acceptance | **0 tasks.** Forward tasks are `needs_repair`; reverse has native baseline and blind-rollout evidence but needs broader independent review. |

| Blind forward task | Reward | Model cost | Review finding |
|---|---:|---:|---|
| MarkupSafe | 1.000 | $0.148127 | Successful solve; shared verifier blocker still applies. |
| Blinker | 0.960 | $0.143846 | The specification omitted required pickling identity behavior. |
| cachetools | 0.788 | $0.266125 | Tests require custom timer attribute forwarding that the instruction omits. Other failures also need attribution. |
| h11 | 0.500 | $0.245099 | Compact rendering cut behavioral descriptions mid-sentence; the remaining failures include solver errors. |

These are convenience samples, not a model leaderboard or collection pass rate. A lower solve score does not by itself show that a task is good or bad. No verifier or instruction was edited to make these particular solver runs pass.

The unchanged jq reverse bundle also completed native Harbor: nop reward **0**, then a blind solve reward **0.3824** (**161/421 tests**, **$0.149522** in model usage). Both trials had no exceptions. Its trace archive was recovered from the private bucket after the upload acknowledgement timed out, verified by content hash, and its model ledger reconciled. That is one solver sample, not independent acceptance.

Reverse mode retains the upstream placeholder `solution/compile.sh`, not a cleanroom `solution/solve.sh`. Its positive control runs the original executable as a privileged verifier input. Do not report that as an ordinary Harbor oracle solve.

## Measured economics

| Scope | Recorded amount |
|---|---:|
| Settled model usage, including failed attempts and sampled reviews | $17.61 |
| Conservative cloud resource-time estimate | $28.72 |
| Total accounted at this snapshot | **$46.34** |
| Unresolved usage and contingencies held separately | **$100.00** |
| Accounted / construction export at this snapshot | $0.459 |
| Cost per independently accepted task | Not available: none accepted. |

Cloud figures use create-to-deletion or confirmed-absence observations, rounded up with a 25% margin; they are not provider invoices. Four workers had already disappeared from the original provider organization when cleanup was reconciled; their observation times give conservative lifetime upper bounds. The $500 campaign cap includes the pilot. Parent allowances for interrupted requests remain reserved until reconciled. Storage and billing contingencies are also held; reserves are not charges. No campaign workers remain active. Interactive assistant usage is excluded.

For **99 successful forward attempts with ordinary run receipts**, mean author cost was **$0.088**, median **$0.087**, and median generation time **6.4 minutes**. These figures exclude failed attempts, cloud setup, transfers, and independent review. They are not all-in task prices. The first itsdangerous pilot is excluded from that timing/cost sample, but included in collection and campaign totals.

## Yield and failures

The common registry contains **149 finished forward execution receipts**, of which **99 produced local exports**. The first itsdangerous pilot is outside that registry. These are attempt counts: retries and setup-only failures must not be presented as distinct-candidate yield. The reverse history includes **11 finished execution or explicit repair receipts**, not that many distinct repositories.

There were also **154 setup-only run records** with no candidate dispatched. The initial image-pull failure did not retain enough diagnostics to establish its root cause. Later runs kept pull output, reused image IDs, and stopped after repeated infrastructure failures. A large candidate list therefore does not imply a high generation rejection rate.

Other failures included missing dependencies or unsuitable reference builds, insufficient surviving tests/categories, documentation rejected by leakage checks, interrupted provider responses, and archives containing links. Rejected artifacts and unresolved usage remain available for diagnosis; none count as accepted tasks.

## Changes prompted by the pilot

- Preserve full forward behavioral prose instead of the inherited 90/55-word truncation. Long documents retain the existing `hard` label.
- Pass the actual category minimum to every reverse test prompt, including custom templates and context retries.
- Repair documentation alone when all other gates pass. If tests are regenerated, record a new revision and run full certification again.
- Make reverse sidecar images portable, start the restricted oracle supervisor with the required user, and retain startup diagnostics.
- Retain complete private request bodies for new runtimes, with hashes and no authentication headers. Earlier evidence has request hashes and traces, not reconstructed payloads.
- Preserve original certificates when applying shared review labels, including the early unlabeled pilot.

## Private verifier follow-up

New Python forward tasks use a separate Harbor verifier. Only a bounded source
archive crosses from the learner; the verifier keeps its own interpreter and
trusted grading code. Package installation and tests run as an unprivileged user.
The implementation preserves the original tests, command and graded denominator.

A separately adapted copy of the original Blinker task passed native Harbor on
Daytona, without trial exceptions:

| Control | Reward |
|---|---:|
| Original reference solution | 1 |
| Empty submission | 0 |
| Replace the learner's grading interpreter, without implementing the library | 0 |

The adaptation kept the original instruction and tests. Its payload has a new
identity and does not reuse the original construction certificate. The original
101 exports remain unchanged. Earlier failed adaptation attempts are retained:
one found a worker-local verifier image tag, and another exposed a login-shell
PATH reset that bypassed the editable-install environment. Both were fixed and
the full control set rerun.

A fresh Blinker generation through the ordinary CLI also completed full
certification with the private runtime: **25/25 tests on both reference runs**,
**0 reward for the empty submission**, and matching downloaded payload and
certificate hashes. It used Sonnet with one capability writer and **$0.219929**
in model usage. This is a new revision of an existing repository task, not a
102nd distinct environment, and its quality label remains `unverified`.

After the follow-up controls and fresh-generation attempts, the campaign ledger
records **$46.89 accounted**, **$100 held**, and **$353.11 remaining** under the
$500 cap. All campaign workers are stopped. The same cloud-estimate and billing
caveats above apply; this follow-up does not change the original snapshot's
per-export cost calculation.

These controls close the demonstrated learner-runtime attack. They do not prove
resistance to code that forges pytest results inside the test process, or resolve
instruction omissions found in the blind pilots. Existing tasks still need
migration, fresh certification and independent review before trusted RL use.
