# Skill2Env

This recipe adapts NVIDIA's [Skill2Env](https://github.com/NVlabs/Skill2Env/tree/a99ad513b438021ed384c60b0a6bdf650afe0a2a)
at `a99ad513b438021ed384c60b0a6bdf650afe0a2a`.
Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
The retained work is distributed under the Apache License 2.0 in `UPSTREAM_LICENSE`.

- `axes.py` derives from `skill2env/axes.py`. It samples a typed planner pool
  using a reproducible RNG. The keyword-based fallback was removed.
- `planner.md` retains the workflow criteria from `skill2env/prompts.py`.
  The surrounding prompt, source contract and output schema are adapted.
- `creator.md` follows the workflow and three rubric sections in the upstream
  creator prompt. Repo2RLEnv authors structured files through its metered model
  client, uses a fixed CPU base and runs remote Harbor controls. It selects
  one workflow per skill. No upstream CLI, Codex login or research package is required.

The skill corpus and upstream generated tasks are not distributed with this code.
Input files retain their respective licenses. Review each source before sharing
it with a provider or redistributing any derived material.
