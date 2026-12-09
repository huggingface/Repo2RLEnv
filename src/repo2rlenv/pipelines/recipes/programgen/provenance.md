# ProgramGen provenance

- Paper: [ProgramGen: Scalable Environment Construction for Long-Horizon Coding Agents](https://arxiv.org/abs/2612.03336).
- Authors: Conghao Xiong and collaborators; see the paper for the full author list.
- Code: [LegoX/ProgramGen](https://github.com/LegoX/ProgramGen).
- Reviewed revision: `4b766f9110b5439a882946492c8f2d72f7bb0451`.
- Code license: Apache-2.0, copyright 2026 ProgramGen contributors.
- The complete upstream license is retained in `UPSTREAM_LICENSE`.

The capability checks are adapted from `src/diagnostics.py` and
`src/execution/sandbox.py`. Repo2RLEnv dispatches them through its cloud worker
contract, checks actual Landlock file denial, and records forward and reverse
readiness separately. No upstream package is installed at runtime.

This is an environment-generation reproduction in progress. Model training and
the paper's benchmark scores are outside its scope. Candidate repositories and
generated task artifacts retain their own license and provenance records;
Apache-2.0 on the generator does not relicense them.
