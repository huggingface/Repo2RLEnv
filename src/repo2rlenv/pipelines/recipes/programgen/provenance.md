# ProgramGen provenance

- Paper: [ProgramGen: Scalable Environment Construction for Long-Horizon Coding Agents](https://arxiv.org/abs/2612.03336).
- Authors: Conghao Xiong and collaborators; see the paper for the full author list.
- Code: [LegoX/ProgramGen](https://github.com/LegoX/ProgramGen).
- Reviewed revision: `4b766f9110b5439a882946492c8f2d72f7bb0451`.
- Code license: Apache-2.0, copyright 2026 ProgramGen contributors.
- The complete upstream license is retained in `UPSTREAM_LICENSE`.

`engine/` is an in-tree port of the pinned upstream generator, including its
forward/reverse stages, prompts, isolation, artifact writers and certification
checks. `presets/` retains the two upstream production configurations.
`upstream_sources.json` records original source paths and SHA-256 hashes for the
ported files and contract tests. No upstream package is installed at runtime.

Repo2RLEnv adaptations:

- Imports and package-resource lookups use the owned namespace. Upstream CLI
  entry points are excluded; the public integration uses Repo2RLEnv's CLI.
- Formatting and equivalent lint fixes follow repository conventions. Public
  reexports and deferred imports are retained where they affect contracts.
- Every direct model request requires a bound `BudgetLedger`. Reservations precede
  dispatch; incomplete responses retain their allowance and stop further calls.
  The bounded upstream author loop uses this transport through a provider plugin.
- The worker request pins the repository SHA, keeps credentials outside task
  files, selects Harbor output and enforces the upstream production quality floor.
- Capability probes use Repo2RLEnv's remote-worker interface and test actual
  Landlock file denial. They report forward/reverse readiness separately.

The parity tests use synthetic fixtures and block live model/cloud calls.
Passing them does not establish end-to-end generation or reproduction results.
Provider/model selection and candidate selection differ from the paper and must
be included in campaign results; no training-score equivalence is claimed.

This is an environment-generation reproduction in progress. Model training and
the paper's benchmark scores are outside its scope. Candidate repositories and
generated task artifacts retain their own license and provenance records;
Apache-2.0 on the generator does not relicense them.
