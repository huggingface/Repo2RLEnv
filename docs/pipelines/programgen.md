---
title: "ProgramGen"
description: "Reconstruct a library from its specification or a native program from observable behavior."
---

**Experimental.** The owned generator is available through the shared CLI.
The reproduction produced **101 construction-certified Harbor tasks**:
100 forward libraries and one reverse native program. Five independent blind
rollouts provide sampled evidence; **none of the collection is quality-accepted**.
The original forward exports retain the upstream shared runtime; a native Harbor
attack earned reward 1 by replacing its grading interpreter. New Python forward
exports use a fresh private verifier, described below. The original collection
keeps its `needs_repair` labels until adapted revisions pass their own review.
Download the [101-task dataset](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen)
from the [Repo2RLEnv collection](https://huggingface.co/collections/FineEnvs/repo2rlenv-verifiable-rl-environments-6aa82300d7494c050f50508d).
Read the [results, findings and costs](programgen_results.md).

See [RFC 0036](../rfcs/0036-programgen-reconstruction.md) for the contracts and
acceptance criteria.

ProgramGen starts from a working repository and creates an implementation task.
It has two distinct modes:

| Mode | What the agent receives | What it must build | How it is graded |
|---|---|---|---|
| Forward | Behavioral specification and implementation-free workspace | The library's tested interfaces | Hidden tests from the original repository |
| Reverse | Usage documentation and a reference query client | A native program with matching behavior | Hidden behavioral tests, checked against the reference |

Reverse mode retains the upstream placeholder `solution/compile.sh`; it does not
provide a cleanroom reference solution for Harbor's `oracle` agent. Its positive
construction control uses the original executable as a privileged verifier input.
That checks the tests and grading runtime, not whether an independent agent can
reconstruct the program. Native Harbor execution and blind rollouts are separate
validation steps.

```mermaid
flowchart LR
    A[Pinned repository] --> B[Build and measure]
    B --> F[Forward: specification and skeleton]
    B --> R[Reverse: reference service and tests]
    F --> H[Harbor bundle]
    R --> H
    H --> C[Offline reference and negative controls]
    C --> Q[Quality review and sampled rollout]
```

## Run a candidate manifest

Start with [the example configuration](https://github.com/huggingface/Repo2RLEnv/blob/main/examples/owned-programgen.yaml)
and [pinned candidates](https://github.com/huggingface/Repo2RLEnv/blob/main/examples/programgen-candidates.jsonl).
Each JSONL row supplies `repo`, a full `commit`, `mode`, `license`, and optionally
`binary` for a reverse build target. One revision per repository and mode avoids
counting near-duplicate versions as different environments.

```bash
uv build --wheel
repo2rlenv campaign init workspace/programgen --budget-usd 25
repo2rlenv workers start --campaign workspace/programgen --provider daytona \
  --name programgen-worker --cpus 4 --memory-mb 8192 \
  --reserve-usd 5 --timeout-sec 10800
repo2rlenv generate --config examples/owned-programgen.yaml
repo2rlenv workers stop workspace/programgen/workers/programgen-worker.json
```

Set `DAYTONA_API_KEY` and `ANTHROPIC_API_KEY` in your environment. The example
uses the direct Anthropic Messages author and an explicit rate card; check those
prices before running. `--provider modal` selects the other worker backend, whose
account and kernel still need to pass the same capability checks.

`target` bounds exported tasks, `max_candidates` bounds attempts and
`model_budget_usd` caps model spend per candidate. Request reservations conservatively cover the model's
whole context window, so two simultaneous capability writers can require more
headroom than their eventual usage. For small pilot allowances, set
`capability_workers: 1`; this serializes documentation sections without changing
quality gates. Repair counts and quality thresholds retain the upstream
production presets. Candidates run sequentially
within one worker; independent manifest shards can run on separate workers and
share the same atomic campaign ledger. Each shard needs a unique `run_id`.
Keep several candidates on each worker to reuse the installed runtime and author
image. The controller records the immutable image ID and writes failed pull output
to `author-image-pull.json`. A setup failure stops that run before model dispatch;
campaign schedulers should stop after repeated infrastructure failures rather than
consume the remaining candidate list.

For slow provider downloads, set `pipeline.options.artifact_bucket` to an existing
private Hub bucket, such as `your-name/programgen-artifacts`. The optional relay
uploads archives under SHA-256 keys and verifies their size and hash before the
usual bounded extraction and certificate checks. It requires a Hub token with
bucket access. Only the separate upload process receives that token; author tools
and learner containers do not. Buckets are never created or made public by the
pipeline. Account for storage separately and remove retained artifacts when the
campaign's retention period ends. Omitting the option uses the provider's file API.

To reconnect after a lost response, set `execution.resume: true` and rerun the
same configuration. The controller observes the original job; it refuses changes
to the candidate manifest, runtime wheel or output path. A terminated worker with
no downloaded result requires reconciliation, not an automatic paid retry.
Stop the worker after collecting results; generation does not terminate a shared
worker automatically.

## Where the prompts happen

| Stage | Model sees | Requested output | Execution check |
|---|---|---|---|
| Setup repair, only after a failed deterministic build | Build recipe and failure logs | Bounded repair to installation or test execution | Rebuild and remeasure |
| Forward capability outline | Repository structure and measured test/interface evidence | Groups of behaviors the task must describe | Required interfaces remain covered |
| Forward specification draft | Relevant implementation and interface evidence | Human-readable behavior without implementation details | Document/schema checks |
| Forward critic and repair | Draft and tested-interface evidence | Missing or ambiguous requirements, then a targeted revision | Coverage of direct and core indirect APIs |
| Reverse tests and usage | Buildable reference, repository evidence and observed behavior | Usage contract and diverse hidden tests | Repeated reference runs and dummy-program rejection |
| Reverse documentation repair | Pinned usage files and the specific documentation failure | Corrected usage docs and manifest; reuse the validated executable and tests | The same quality gate, then full certification; at most one repair in the production preset |
| Blind rollout | Only the task's public files | A solver implementation | Frozen verifier; no LLM reward |

The canonical prompts live with the owned implementation:
[complete prompt reference and assembly](prompts/programgen.md),
[forward specification and critic](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/modes/forward/docs.py),
[setup repair](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/modes/forward/env_agent.py),
and [reverse test authoring](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/resources/prompts/programbench-agent-first-v1.txt).
Generation does not edit a task simply because a particular solver fails it.
Documentation repair runs only when all other construction checks pass. Previous
docs and traces remain in the evidence; exhausting the repair allowance rejects
the candidate rather than relaxing the requirements.
Reverse test authoring receives the configured minimum number of surviving
behavior categories on every prompt path, including custom templates and context
retries. The production preset requires eight; each declared category must map
to active branch tests. Renaming duplicate behavior does not add coverage.
Forward drafting receives a word allowance, but the final renderer preserves
complete behavioral prose. A document exceeding the cap is tagged `hard` instead
of cutting requirements mid-sentence. Earlier campaign exports that used the
upstream compact renderer need separate review for missing semantics.

## Runtime requirements

Use a Linux x86_64 cloud worker with Docker and tested author-tool isolation.
Run the controller on Linux or macOS: the retained upstream certificates bind
POSIX permission bits, which NTFS cannot preserve. Windows discovery still works;
generation and certificate review reject that unsupported filesystem before paid work.
The upstream profile uses bubblewrap, including a private `/proc` mount. An
explicit Docker tool profile is available for kernels that cannot support this
nested mount: each tool gets a separate container with no external network,
no Linux capabilities, a read-only runtime and only the selected task directories.
It receives no model credentials or Docker socket. There is no automatic fallback
to an unisolated process. This profile is a documented adaptation of upstream.

Reverse mode also requires Compose and working Landlock ABI 3+ inside the
reference container. Dependency installation may use the network; solving must
not. Reverse queries are limited to the private reference service.

The preflight runs through the shared remote-worker interface and reports
readiness for each mode separately. A provider exposing Docker is not sufficient
proof that it supports the reference isolation. It fails closed when those checks
fail and never substitutes local Docker.

The worker also exercises actual Read, Write and Bash calls before dispatching
a model request. A failed tool runtime stops generation rather than spending
model turns repeatedly asking the author to recover infrastructure.
Reverse mode installs and checks `pytest` in the isolated author runtime as well
as the reference image. Set `effort: low` for supported adaptive-thinking models
when reasoning exhausts the response budget before any tests are written.
`output_token_ceiling` bounds automatic response-budget growth (default 32,768);
it does not increase the candidate's dollar allowance. Model defaults are retained
when `effort` is omitted.
The native Messages adapter enables automatic five-minute prompt caching;
`prompt_cache: false` disables it. Receipts account for cache writes and reads
separately using the configured rate card. Fully received malformed responses
retain their measured cost and can use bounded protocol recovery; interrupted
responses retain their reservation and stop further model dispatch. Set
`stream: false` to request complete JSON responses from the start when a provider
returns malformed event streams. This is an explicit transport choice; it never
retries an earlier attempt whose cost is still uncertain.

## Reproduction scope and credit

The December 2026 campaign exceeded its 100-task construction target with
100 forward exports and one reverse jq export, all generated on Daytona.
The [results report](programgen_results.md) records the mode split, attempt
denominators, sampled blind rollouts and economics. This curated CPU sample does
not reproduce the paper's language distribution, model training or benchmark
scores. Modal account limits prevented a live validation of that provider.

Cloud charges are tracked separately. Where invoices are unavailable, campaign
reports identify conservative resource-time estimates, with an additional billing
reserve; they must not present those estimates as provider-confirmed charges.

Exports carry the uniform `[metadata.repo2env.evaluation]` label. Reverse and new
Python forward exports start as `unverified`. Non-Python forward exports retain
the upstream shared verifier and are labeled `needs_repair`.
Earlier certified bundles remain unchanged;
their campaign review records the same blocker. ProgramGen certification is preserved alongside the task and checked
against the exact downloaded bytes. Shared review supports ProgramGen's additional
workspace and evidence folders without moving or rewriting them. Its review hash
includes every artifact, including the retained construction evidence; it is
separate from ProgramGen's original payload hash. Updating an advisory evaluation
label preserves the review identity but changes the physical `task.toml` bytes,
so retain the original certified export when creating a labeled copy.
Reverse exports inline their toolchain and build sidecars through Compose. The jq
pilot passed strict certification and fresh native Harbor replay: nop reward 0,
then a blind solve passed 161/421 tests. Its positive construction control uses
the privileged reference executable, not an ordinary Harbor oracle solution.
The forward Blinker replay returned oracle reward 1 and nop reward 0 on a fresh
Daytona worker and the original certified bundle, without rewriting its verifier.

Each candidate receives a reserved model allowance from the campaign ledger.
Each API request then reserves its maximum exposure within that allowance and
settles from reported usage. Interrupted responses keep their reservation until
reconciled. Cloud costs have separate reservations, including failed setup.

## Python forward grading

```mermaid
flowchart LR
    A[Learner container] -->|Source archive only| B[Fresh verifier container]
    B --> C[Restore trusted test configuration and hidden tests]
    C --> D[Unprivileged package installation and test execution]
    D --> E[Stop all test processes]
    E --> F[Trusted grader writes reward]
```

The learner's interpreter, installed packages, processes and git metadata do not
cross into grading. Archive extraction rejects links, traversal, duplicate paths
and oversized submissions. The verifier restores the image's pytest/build
configuration and the original hidden tests. Package setup runs in a disposable
virtual environment as UID 20001 through the shared grading launcher; the trusted
grader runs afterward with the image's isolated Python interpreter.

This owned adaptation keeps the original test command and measured reward
denominator. Its runtime ID is `repo2rlenv.programgen.forward-private.v1`.
Certification checks the exact shipped helpers and replays source transfer into
a fresh container. Harbor reuses the portable `environment/` recipe; the upstream
`tests/Dockerfile` referenced a worker-local image and is omitted from new exports.

This boundary addresses learner-container tampering. It does **not** establish
resistance to code that manipulates the test framework from inside the test
process, or prove that the instruction describes every tested behavior. Those
remain independent acceptance checks. Changing an old export invalidates its
construction certificate; retain the original and certify the new revision.

This reproduces environment construction from
[ProgramGen](https://arxiv.org/abs/2612.03336), not its model training results.
The [released code](https://github.com/LegoX/ProgramGen) is Apache-2.0. Its
[license and provenance](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/provenance.md)
are retained in the repository. Input repositories and exported assets keep their
own licensing records.
