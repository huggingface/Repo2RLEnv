---
title: "RFC 0036: ProgramGen repository reconstruction"
navTitle: "0036 · ProgramGen"
---

**Status:** implemented, experimental; 101 original construction exports, independent acceptance pending

**Author:** adithya-s-k

**Created:** 2026-12-10

## Summary

Reproduce ProgramGen's two repository reconstruction modes as an owned
Repo2RLEnv recipe. Forward tasks ask an agent to rebuild a library from a
specification; reverse tasks ask it to implement a program whose behavior it can
query. Both produce standalone Harbor task directories with deterministic rewards.

## Motivation

Most existing recipes ask for a patch or a missing function. ProgramGen creates a
larger implementation problem with a measured behavioral contract. Its released
construction code lets us reproduce the build, documentation, test and isolation
stages instead of approximating them with a single generation prompt.

The counterargument is implementation size: the upstream engine is substantial.
We will port the required generation and verification code with explicit provenance,
reuse Repo2RLEnv's campaign/cloud interfaces, and keep the two modes in one recipe.
We will not install the research repository as a runtime dependency. New code must
justify departures from the pinned source; a similar task shape alone is not a
reproduction.

## Design

### Input and interface

The recipe ID is `programgen`, under `repo_reconstruct`. It accepts a
manifest of public repositories pinned to full commit hashes. Each record carries
repository identity, mode, source license and an optional reverse-mode binary
target. One `(repository, commit, mode, target)` identifies a candidate; repeated
attempts do not inflate the environment count.

The interface is `repo2rlenv generate --config programgen.yaml`, with
`pipeline.name: repo_reconstruct` and `pipeline.recipe: programgen` in the config.
Mode is selected per manifest row. Options include `target`, `max_candidates`,
author capability workers, the explicit provider rate card and a per-candidate
model allowance. Repair counts retain the upstream production defaults. Parallel
campaigns use separate workers and run IDs with one shared budget ledger. The execution specification supplies the cloud worker, campaign ledger,
runtime wheel and resume identity. Local sandbox execution is not part of this
campaign.

### Algorithm

```mermaid
flowchart TD
    I[Pinned repositories and license records] --> C[Cloud capability checks]
    C --> B[Build and measure the original repository]
    B -->|Forward| F[Trace tested APIs and create implementation-free skeleton]
    F --> D[Draft capability specifications]
    D --> R[Review coverage and repair missing contracts]
    B -->|Reverse| E[Build and isolate a supported native executable]
    E --> T[Generate behavioral tests and usage documentation]
    T --> A[Repeat reference checks and reject dummy solutions]
    R --> H[Assemble Harbor task]
    A --> H
    H --> V[Offline reference and negative controls]
    V --> L[Leakage audit and sampled blind rollout]
    L --> X[Retain task, quality labels and hash-bound evidence]
    B -->|Setup defect| P[Bounded setup repair]
    P --> B
    V -->|Repairable defect| Q[Repair only the failing component]
    Q --> H
    C -->|Unsupported| Z[Retain diagnosis; do not dispatch synthesis]
```

1. **Capability checks:** require Linux x86_64, a working Docker daemon and
   bubblewrap namespace isolation. Reverse also requires Docker Compose and
   Landlock ABI 3 or newer inside the restricted reference container. Test file
   denial, not just the reported kernel version. Do not disable isolation to
   accommodate an incompatible provider.
2. **Buildability:** try deterministic setup before an agent repair. Pin source,
   environment recipe, dependencies and test selection. Reuse a successful build
   only when its complete cache identity matches. Record rejected candidates and
   the resources spent on them.
3. **Forward construction:** measure original tests and Python coverage; extract
   directly tested and core indirect interfaces. Draft an overview and capability
   sections, review them against measured interfaces, and repair uncovered
   requirements. The solver receives an implementation-free workspace; the
   original source and tests remain private verification assets.
4. **Reverse construction:** build a supported Linux x86_64 native ELF. Author
   tests around observable arguments, stdin, stdout, stderr, exit codes and file
   effects. Check repeated reference runs and all upstream dummy controls. Export
   a separate reference service and query client, not a readable reference binary
   in the solver container.
5. **Construction validation:** parse the Harbor specification, build from the
   exported context, check reference behavior offline, and run negative controls.
   Verify final exported bytes, not an earlier intermediate directory.
6. **Rollout:** use a blind agent on a stratified sample of both modes. Record
   completion, reward, failure reason and possible shortcuts independently from
   construction acceptance. Solver failure alone is not a repair request.
7. **Retention:** preserve incomplete candidates and rejection evidence outside
   the public task. Count only distinct tasks meeting the stated construction
   gates toward the target; report independently reviewed and rollout-tested
   subsets separately.

### Output

Each task contains `task.toml`, `instruction.md`, `environment/` and `tests/test.sh`.
Forward includes a private `solution/solve.sh` reference path. Reverse retains
the upstream placeholder `solution/compile.sh` and the Compose reference service;
its positive construction control uses the original executable, not a cleanroom
Harbor oracle solution. Reproduction-specific metadata records mode,
source commit/license, upstream revision, prompt revision, measured test count,
coverage where available, reference score and construction status. Use the
repository's uniform quality labels; do not map upstream promotion automatically
to `verified`.

Task bundles must run without the generator checkout or its Python package.
Dependency caches and image manifests belong in the exported environment contract;
controller-local image tags are not sufficient for portability.

## Verification

Rewards come from hidden test execution. The scored test catalog is frozen before
the solver runs. Missing cases cannot improve the score; an incomplete run cannot
earn perfect reward. Preserve the upstream denominator and timeout/error handling,
and record its exact contract in each task's metadata.

The pinned forward configuration requires at least 20 measured tests, baseline
test pass rate of 0.90 and Python coverage of 0.50. Its final-image reference gate
is 0.90. These are **upstream construction thresholds**, not a claim that the gold
implementation always scores 1.0. Record raw pass/fail evidence; do not remove
failing tests merely to make the reference perfect. A stronger collection gate
must be identified as a reproduction difference.

Reverse requires at least 200 validated scored tests in at least eight behavioral
categories, repeated reference execution and eight dummy-program controls. A large
number of repeated parametrizations does not by itself establish broad behavior.

Our acceptance audit must additionally distinguish broken infrastructure from a
legitimate test failure, confirm verifier files cannot be overwritten by the
submission, and attempt reference-delegation and reward-file shortcuts. Generated
task quality is not established by a successful preflight.

The live forward pilot confirmed this distinction: native Harbor awarded reward
1 to a learner that replaced the grading interpreter without implementing the
library. A blind solver also exposed an omitted serialization requirement in the
instruction. These are acceptance blockers. Preserve the upstream reproduction
and its certificate, but require a separately labeled private-verifier adaptation
and repaired behavioral specification before recommending the collection for RL.
Recheck reference, empty, tampering and blind-solver controls against the adapted
bundle; the original certificate cannot certify changed files.

New Python forward exports use the owned
`repo2rlenv.programgen.forward-private.v1` runtime. Only a bounded regular-file
source archive crosses to a fresh verifier built from the portable environment
recipe. The verifier restores trusted configuration and hidden tests, runs package
setup and tests through the shared unprivileged launcher, stops test processes,
then computes the original graded reward with a trusted image interpreter.
Construction certification binds the helpers and replays this transfer. It does
not establish resistance to in-process test-framework forgery. Non-Python forward
exports retain the upstream runtime and the `needs_repair` label.

The independent h11 trial also exposed a renderer defect: word-based compaction
kept API signatures while cutting capability semantics to 90/55 words. The owned
renderer now preserves the complete prose and uses the existing `hard` pool tag
when it exceeds the document cap. This is an explicit reproduction difference;
earlier bundles and their trial evidence remain unchanged.

## Anti-contamination

Remove repository history, original implementation, packaged source distributions,
build caches containing reference source, hidden tests and diagnostic transcripts
from learner-visible assets. Keep construction credentials in the controller.
Build network access does not authorize solve-time access: the solver has no
Internet, and reverse-mode queries reach only the designated reference service.

The reverse service must expose behavior without exposing source or executable
bytes. Apply the upstream filesystem, process and request bounds and test the
boundary in the actual cloud runtime. The agent cannot satisfy the task by
delegating its submitted implementation to the query service during grading.

## LLM use and accounting

Model calls occur during failed-setup repair, specification drafting/review,
reverse test authoring and bounded component repair. Reward computation uses no
LLM. The upstream agent transport uses Anthropic Messages with tool calls;
OpenAI/HF endpoints require a tested adapter, not just a changed base URL.

Reserve cost before each request, including retries. Persist model, usage, cached
tokens, pricing basis, request identity and result. Retain uncertain reservations
when a response is lost. Cloud resources have separate reservations, TTLs and
cleanup receipts. Attribute failed candidate costs to collection economics.

The initial campaign has a $500 total cap, including the pilot. This is a budget,
not an estimate that 100 tasks are already affordable. The paper's Table 10 reports
substantial repeated-context token use and higher reverse-mode cost. Measure a
small pilot before selecting concurrency and expansion allocations. Never weaken
test/isolation gates to make a spending estimate work.

## Yield and suitability

Start with small CPU-only repositories from the upstream example manifest:
libraries with runnable tests for forward mode, and deterministic native CLIs for
reverse mode. GPU workloads, network services and interpreted reverse targets are
outside the first collection. Buildability filtering should precede paid synthesis.

Report attempted, buildable, constructed and accepted counts by mode, along with
unique repositories, languages and behavior families. Do not extrapolate a curated
pilot's yield to arbitrary GitHub repositories. Aim for 100 distinct environments
across both modes; the final split depends on measured costs and acceptance.

## Dependencies and licensing

Reuse `campaigns/budget.py`, remote worker lifecycle, content-bound task metadata
and Harbor execution machinery. System dependencies include Docker/Compose,
bubblewrap and language-specific compilers. No new Python dependencies are needed
for capability checks. Model SDK requirements will be justified by the selected
transport before being added to package extras.

ProgramGen is Apache-2.0 at the pinned revision. Retain its full license, copyright
and a source-to-port change record. Candidate repository licenses remain separate.
No released upstream tasks count as newly generated tasks in this campaign.

## Alternatives considered

- **Install upstream ProgramGen:** easy to start, but makes generation depend on a
  research repository the project does not own. Keep the required code in-tree.
- **Rewrite from the paper alone:** smaller initial patch, but risks silently
  replacing the measured-interface and isolation contracts. Prefer a traceable
  port of released behavior.
- **One generic reconstruction mode:** hides the different inputs, verifier and
  reference-service requirements. Share orchestration, preserve separate contracts.

## Rollout and open questions

1. Complete cloud preflight and a small two-mode pilot; inspect every pilot task.
2. Test owned code against upstream behavioral fixtures and the pipeline protocol.
3. Expand with bounded parallelism, cached builds and recorded failures.
4. Reach 100 construction-accepted tasks; run a stratified independent quality pilot.
5. Document measured yield, costs per accepted task, limitations and artifacts.
   Publication and training reproduction are separate from local generation.

The cloud probe must exercise private `/proc` mounting, not just namespace
creation. A basic bubblewrap check can pass while author tool execution fails.
Isolation startup failures must stop the author session before more paid turns.

The owned worker may explicitly select an immutable Docker tool image instead of
bubblewrap. This alternative must enforce private PID/network namespaces, a
read-only runtime, capability dropping and bounded task mounts, and must exclude
controller credentials and the Docker socket. Candidate environment variables are
passed inside the container, not to the host Docker client. Owned containers are
removed after tool exit or timeout. The full tool path is probed before model
dispatch. This is a declared runtime difference from the paper's released engine;
it does not alter construction prompts or verifier quality floors.

The [December reproduction results](../pipelines/programgen_results.md) record
100 forward exports and one reverse jq export, five blind rollouts and campaign
costs. Native Harbor replay exercised the reverse sidecars on a fresh Daytona
worker. A forward interpreter-tampering attack demonstrated a shared-runtime
verifier defect; all forward exports remain `needs_repair`. The reverse pilot
remains `unverified` pending broader review. This was a convenience sample,
not the proposed stratified collection-wide acceptance study.

The [101-task experimental dataset](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen)
is published in the FineEnvs Repo2RLEnv collection with those review labels.
Publication changes only task metadata and retains the original configuration
alongside each certificate so its payload identity can be reconstructed. Complete
Harbor folders, a mode-preserving archive and a pinned registry are provided.

The Python private-verifier adaptation applies to new generation; it does not
retroactively validate the retained collection. Still pending: per-task migration
and review, in-process forgery checks, broader reverse review, live Modal
compatibility and provider invoice reconciliation. Construction certification is
not independent acceptance.

## References and implementation

- [Paper](https://arxiv.org/abs/2612.03336), especially the construction method,
  cost table and appendix acceptance policy.
- [Pinned source](https://github.com/LegoX/ProgramGen/tree/4b766f9110b5439a882946492c8f2d72f7bb0451):
  `configs/`, `src/modes/`, `src/verification/`, `src/artifacts/` and `src/agent/`.
- [Guide](../pipelines/programgen.md) and
  [provenance](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/provenance.md).
- Current code: `src/repo2rlenv/pipelines/recipes/programgen/`: cloud probes,
  pinned `engine/` port, `job.py` worker request, provider adapter and per-request
  spending guard. The parent campaign must reserve a child's full model allowance
  before dispatch. Child receipts reconcile it; uncertain charges remain reserved.
- Tests: `tests/test_programgen.py` and `tests/programgen/`. They cover upstream
  artifact/verification contracts and owned budget boundaries using synthetic
  fixtures. Live model and local container calls are forbidden in these tests.
  No release or dataset yet.
