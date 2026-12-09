---
title: "ProgramGen"
description: "Reconstruct a library from its specification or a native program from observable behavior."
---

**In development.** The owned generator and metered worker entry point are ported;
CLI registration and the 100-task reproduction are pending. Cloud isolation and
live generation are being piloted; there are no accepted tasks yet.
See [RFC 0036](../rfcs/0036-programgen-reconstruction.md) for the contracts and
acceptance criteria.

ProgramGen starts from a working repository and creates an implementation task.
It has two distinct modes:

| Mode | What the agent receives | What it must build | How it is graded |
|---|---|---|---|
| Forward | Behavioral specification and implementation-free workspace | The library's tested interfaces | Hidden tests from the original repository |
| Reverse | Usage documentation and a reference query client | A native program with matching behavior | Hidden behavioral tests, checked against the reference |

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

## Where the prompts happen

| Stage | Model sees | Requested output | Execution check |
|---|---|---|---|
| Setup repair, only after a failed deterministic build | Build recipe and failure logs | Bounded repair to installation or test execution | Rebuild and remeasure |
| Forward capability outline | Repository structure and measured test/interface evidence | Groups of behaviors the task must describe | Required interfaces remain covered |
| Forward specification draft | Relevant implementation and interface evidence | Human-readable behavior without implementation details | Document/schema checks |
| Forward critic and repair | Draft and tested-interface evidence | Missing or ambiguous requirements, then a targeted revision | Coverage of direct and core indirect APIs |
| Reverse tests and usage | Buildable reference, repository evidence and observed behavior | Usage contract and diverse hidden tests | Repeated reference runs and dummy-program rejection |
| Component repair | Failed artifact and concrete validation evidence | A bounded correction | Rerun affected checks on the final bundle |
| Blind rollout | Only the task's public files | A solver implementation | Frozen verifier; no LLM reward |

The canonical prompts live with the owned implementation:
[forward specification and critic](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/modes/forward/docs.py),
[setup repair](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/modes/forward/env_agent.py),
and [reverse test authoring](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/engine/resources/prompts/programbench-agent-first-v1.txt).
Generation does not edit a task simply because a particular solver fails it.

## Runtime requirements

Use a Linux x86_64 cloud worker with Docker and tested author-tool isolation.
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

## Reproduction scope and credit

The target is 100 newly generated Harbor environments across both modes, with
per-mode yield and cost measurements. The mode split and unit costs will be chosen
from the pilot. No results or cost-per-task estimates are available yet.

Each candidate receives a reserved model allowance from the campaign ledger.
Each API request then reserves its maximum exposure within that allowance and
settles from reported usage. Interrupted responses keep their reservation until
reconciled. Cloud costs have separate reservations, including failed setup.

This reproduces environment construction from
[ProgramGen](https://arxiv.org/abs/2612.03336), not its model training results.
The [released code](https://github.com/LegoX/ProgramGen) is Apache-2.0. Its
[license and provenance](https://github.com/huggingface/Repo2RLEnv/blob/main/src/repo2rlenv/pipelines/recipes/programgen/provenance.md)
are retained in the repository. Input repositories and exported assets keep their
own licensing records.
