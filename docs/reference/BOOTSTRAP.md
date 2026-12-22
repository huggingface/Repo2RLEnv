---
title: "Environment Bootstrap"
navTitle: "Bootstrap"
---

## What is bootstrapping?

This page covers the shared native repository bootstrap. Tasksmith has its own
[profile-driven remote bootstrap](../pipelines/tasksmith.md#how-it-works);
[trajectory generation](../pipelines/trajectory_to_env.md) builds images directly.

Choose the build environment independently from the environment that will run a task.

| Starting point | Where the build runs | What you supply |
|---|---|---|
| Discover a setup with an agent | Docker on the current host | `--llm provider/model` |
| Use a known Dockerfile | Docker on the current host | `--dockerfile ./Dockerfile` |
| Build and publish remotely | [HF Jobs](#build-on-hugging-face-jobs) | `--provider hf-jobs --dockerfile ./Dockerfile` |

A standalone HF build needs Git and a Hub login. Native candidate validation
still needs a Docker host. Modal and Daytona remain the interactive worker
backends for Tasksmith, research recipes and quality trials.

To turn a GitHub repo into a verifiable RL task, you need a **Docker image where that repo builds cleanly and its test suite runs**. That image is what the synthesized tasks check out into, apply patches against, and verify with `pytest` / `go test` / `cargo test` / etc.

Different repos have wildly different setup needs:

- Python projects use uv / poetry / pip / conda + system libs (`gcc`, `libpq`, ...)
- JS/TS projects use pnpm / yarn / npm / bun, sometimes inside monorepos
- Go projects use modules + occasional build tags + CGO toolchains
- Rust projects pin specific toolchain versions
- Java projects use Maven or Gradle + a specific JDK
- C/C++ projects use CMake / Make / Bazel / Meson + system deps

If you don’t have a Dockerfile, the build agent can discover a setup and
commit it to an image. If you already have a trusted recipe, pass it directly.
Both paths cache the result for later generations.

You only need bootstrap for pipelines that actually run code (`pr_runtime`, `commit_runtime`, `cve_patches`, `code_instruct`, `equivalence_tests`). The text-only `pr_diff` pipeline skips it entirely.

### Supported languages

The bootstrap agent has built-in presets for these languages. Base images, install hints, sanity checks and known pitfalls go into its system prompt automatically:

| Language | Base image | Detected from |
|---|---|---|
| Python | `python:3.12-slim` | `pyproject.toml`, `setup.py`, `setup.cfg`, `requirements.txt` |
| Node / TypeScript | `node:22-slim` | `package.json`, `tsconfig.json`, `pnpm-lock.yaml`, `yarn.lock` |
| Go | `golang:1.23` | `go.mod` |
| Rust | `rust:1-slim` | `Cargo.toml` |
| Java / Kotlin / Scala | `eclipse-temurin:21-jdk` | `pom.xml`, `build.gradle`, `build.gradle.kts` |
| C / C++ | `ubuntu:24.04` | `CMakeLists.txt`, `configure.ac`, `Makefile`, `meson.build` |

Other languages still work; they just don't get language-specific hints. The agent falls back to a generic Ubuntu base image and works things out from `README.md` and the repo files.

Override the auto-detected language with `--language <name>` or `--base-image <image>` if you need a specific toolchain (e.g. Python 3.11 instead of 3.12, or a CUDA-enabled base).

### Pipeline ↔ language compatibility

Some pipelines work on any language (they operate on diffs, PRs, commits); others are restricted to Python because they parse Python AST or emit pytest verifiers.

| Pipeline | Languages |
|---|---|
| `pr_diff`, `pr_runtime`, `commit_runtime`, `cve_patches` | any |
| `code_instruct`, `equivalence_tests` | Python only |

The CLI runs a pre-flight check: if you point a Python-only pipeline at a non-Python repo, generation aborts before bootstrap even starts so you don't burn 5+ minutes finding out. Pass `--force-language` to skip the check and carry on anyway. The pipeline will probably emit zero tasks, but that's your call.

## Build on Hugging Face Jobs

Use this when you have a **trusted Dockerfile and trusted source**. A build can
execute repository code and access a push credential scoped to the destination
container repo. Review the Dockerfile, its dependencies and the selected ref
before submitting a Job. Avoid commands that print secrets or copy them into layers.

1. Enable [Container Repos](https://huggingface.co/docs/hub/containers) on the
   account that owns the images. Sign in with `hf auth login` or set `HF_TOKEN`.
   The account needs Jobs billing, private bucket access and container write access.
   Repo2RLEnv checks the cached HF login before `HF_TOKEN` by default.
   Confirm the active account before submitting a paid build.
2. Choose the repository and ref. The Dockerfile is read from the controller.
   Its build context comes from the selected commit. For example, a simple
   public Python project with `pyproject.toml` might use this `Dockerfile`.
   Replace `my-org/my-repo` with the same public repository used in `--repo`.

```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
COPY . .
RUN git init -q && git remote add origin https://github.com/my-org/my-repo.git
RUN python -m pip install -e . pytest
```

3. Run the build. Omit `--smoke-command` to skip the second Job.

```bash
repo2rlenv bootstrap --provider hf-jobs \
  --repo my-org/my-repo --ref main --dockerfile ./Dockerfile \
  --hf-namespace my-org --hf-flavor cpu-basic --max-seconds 1800 \
  --smoke-command 'python -m pytest -q'
```

```mermaid
flowchart LR
    A[Git commit and Dockerfile] --> B[Temporary private HF bucket]
    B --> C[HF Job builds with Kaniko]
    C --> D[HF Container Repo]
    D --> E[Resolve OCI digest]
    E --> F{Smoke command?}
    F -->|Yes| G[Fresh HF Job using digest]
    G -->|Pass| H[Cache image reference]
    F -->|No| H
```

The SDK starts a [build Job](https://huggingface.co/docs/hub/containers#build-an-image-in-a-job)
using a pinned Kaniko image. The default destination is a private
`cr.hf.co/<namespace>/r2e-bootstrap-<owner>-<repo>` container. To reuse a
different **existing** container, set `--image-registry cr.hf.co/my-org/images`.
A public target requires both an explicit target and `--access public`.

**What leaves the controller.** The private bucket receives a compressed Git
archive with the supplied Dockerfile. Untracked files, working-tree edits,
Git history and common local credential files are excluded. Review tracked
content before building. A `.dockerignore` controls image build inputs and
doesn't filter the archive upload. The controller requests bucket deletion
after the build, including on failure. If cleanup fails, check the reported bucket.
The Job gets a read-only context and container-scoped write access. The controller
keeps the Hub token. The smoke Job gets neither mount. Job commands are visible
to the account, so keep credentials out of them.

**Cost and recovery.** The signed-in account pays by default. `--hf-namespace`
selects the billing account and temporary bucket owner. The build and optional
smoke Job share `--max-seconds` from staging onward. Each runs once on the same
hardware flavor. Jobs and storage are billed separately from LLM usage and
the campaign ledger. See [HF Jobs](https://huggingface.co/docs/hub/jobs).

A cache hit rechecks the registry digest. Changing the commit, Dockerfile
contents, flavor, destination, namespace or smoke command selects a different
cache entry. Each launch writes an `hf-*.json` receipt under the cache slot.
A timeout or interruption requests cancellation. If submission or cancellation
is uncertain, check the Job in the billing account before using `--force`.
A failed smoke job leaves its uploaded image for inspection. A build without
a smoke command is recorded as untested.

### Reuse a build during generation

On the Docker host used for native validation, sign in to pull private images
and supply the same bootstrap options and cache directory. The smoke command
is independent of the pipeline’s test commands. Supply test commands through
the pipeline configuration when the Dockerfile provides no test metadata.

```bash
hf auth token | docker login cr.hf.co -u oauth2 --password-stdin
repo2rlenv generate --repo my-org/my-repo --pipeline pr_runtime \
  --bootstrap-opt provider=hf-jobs --bootstrap-opt user_dockerfile=./Dockerfile \
  --bootstrap-opt hf_namespace=my-org --bootstrap-opt hf_flavor=cpu-basic \
  --bootstrap-opt 'smoke_command=python -m pytest -q' \
  --pipeline-opt 'test_cmds=["python -m pytest -q"]' --out ./tasks
```

For PR and commit tasks, validation and task builds fetch historical base commits.
The example initializes Git in `/workspace` and sets a public origin for those
fetches. The uploaded archive has no `.git` directory. For private sources,
arrange access to the required commits separately. Never embed a token in the image.
Include the compiler and test tools needed by the pipeline.
Pipelines that use a model to write tasks still need their own `--llm`.

## Choosing an LLM

Choose a model route supported by LiteLLM that can follow the bootstrap's action
format and diagnose build logs. Start with one repository and inspect its commands,
failures and recorded usage before scaling. A larger model is not guaranteed to
finish faster or cost less; the repository's dependency requirements matter too.

The `--llm` flag accepts a LiteLLM-format string. Some examples:

| Provider | `--llm` value |
|---|---|
| Anthropic | `anthropic/<model-name>` |
| OpenAI | `openai/<model-name>` |
| Hugging Face Inference Providers | `huggingface/<repo>:<provider>` (e.g. `huggingface/<org>/<model>:together`) |
| Self-hosted vLLM / Ollama / any OpenAI-compatible server | `hosted_vllm/<model>` or `openai/<model>` with `--llm-endpoint http://host:8000/v1` (no API key needed) |

Other LiteLLM providers may work when their authentication and response contract
fit this agent. Verify a small bootstrap before relying on a new route.

### API keys

Set the provider's default environment variable; the CLI picks it up automatically.

| Provider | Env var |
|---|---|
| Anthropic | `ANTHROPIC_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |
| Hugging Face | `HF_TOKEN` |
| Self-hosted (`--llm-endpoint`) | None. The provider-default key is never sent to a custom endpoint. If your server enforces one: `HOSTED_VLLM_API_KEY` for `hosted_vllm/`, or `--llm-key-env VAR` for any route |
| Other | override via `--llm-key-env` or YAML config; otherwise LiteLLM's own per-provider lookup applies (Bedrock, Vertex, OpenRouter, …) |

### Cost guardrail

Every bootstrap run is bounded by `max_llm_spend_usd` (default `$5.0`). When the running cost reaches the cap, the agent loop aborts cleanly. Set it lower for tighter control:

```bash
repo2rlenv generate ... --bootstrap-opt max_llm_spend_usd=1.0
```

> Self-hosted models are not in LiteLLM's price table, so their calls count as `$0` and the cap never trips. `max_iterations` / `max_seconds` remain the bounds there.

### Provider fallback

When the primary LLM returns a 5xx, rate-limit, network, or timeout error, the agent loop automatically retries with `--llm-fallback`. 4xx errors (wrong model id, auth) are NOT retried, because those are config bugs you want to see immediately.

```bash
repo2rlenv generate \
  --repo <owner>/<repo> --pipeline pr_runtime \
  --llm "anthropic/<sonnet-model>" \
  --llm-fallback "openai/<gpt-model>" \
  --out ./datasets/<name>
```

Fallback chains are capped at 3 levels deep so misconfigured loops don't run forever.

## CLI cheatsheet: switching LLMs

The `--llm` flag drives both the bootstrap phase and any LLM-synthesized pipeline steps. Pick whichever model fits your repo and budget:

```bash
# Code-focused open model via Hugging Face Inference Providers
repo2rlenv generate \
  --repo <owner>/<repo> \
  --pipeline pr_runtime --pipeline-opt limit=10 \
  --llm "huggingface/<org>/<model>:<provider>" \
  --out ./datasets/<name>

# Claude Sonnet (general-purpose)
repo2rlenv generate \
  --repo <owner>/<repo> \
  --pipeline pr_runtime --pipeline-opt limit=10 \
  --llm "anthropic/<sonnet-model>" \
  --out ./datasets/<name>

# Claude Opus / frontier OpenAI for hard apps; raise the cost cap
repo2rlenv generate \
  --repo <owner>/<repo> \
  --pipeline pr_runtime --pipeline-opt limit=10 \
  --llm "anthropic/<opus-model>" \
  --bootstrap-opt max_llm_spend_usd=3.0 \
  --out ./datasets/<name>

# Self-hosted vLLM or Ollama (OpenAI-compatible endpoint) — no API key needed
vllm serve Qwen/Qwen3.5-4B --port 8000          # or: ollama serve
repo2rlenv generate \
  --repo <owner>/<repo> \
  --pipeline pr_runtime --pipeline-opt limit=10 \
  --llm "hosted_vllm/Qwen/Qwen3.5-4B" \
  --llm-endpoint http://localhost:8000/v1 \
  --out ./datasets/<name>
```

### Bootstrap-only (no synthesis)

To build and cache the image without running a pipeline:

```bash
repo2rlenv bootstrap \
  --repo <owner>/<repo> \
  --ref main \
  --llm "anthropic/<sonnet-model>" \
  --max-iterations 25 \
  --max-spend-usd 2.0 \
  --out ./workspace/bootstrap/<repo>/
```

For Docker builds, to publish the image during bootstrap, add `--image-registry cr.hf.co/my-org/my-images`. Create the [container repo](./REGISTRY_AUTH.md) first. Private source repositories require private containers. Otherwise, keep the build local and let `push` publish it alongside the dataset.

### Forcing a cache miss

A previously-cached image is reused on later runs. To force the agent to re-run from scratch (e.g. after a base-image upgrade):

```bash
repo2rlenv generate ... --force-bootstrap
```

### Self-supplied Dockerfile (bypass the agent)

For tightly-controlled environments, skip the LLM iteration entirely and build a Dockerfile you wrote:

```bash
repo2rlenv generate \
  --repo <owner>/<repo> \
  --pipeline pr_runtime \
  --bootstrap-opt user_dockerfile=./my-Dockerfile \
  --out ./datasets/<name>
```

The agent loop is skipped; we just build your Dockerfile, commit the result, and use it as the bootstrap image.

## How bootstrap works internally

Bootstrap is a separate phase, run **once per `(repo, commit)` and cached**. Inline iteration inside the per-task synthesis loop would be wasteful and slow.

```mermaid
flowchart TD
    subgraph "Phase 1: Bootstrap (once per repo+ref, cached)"
        A[Repo URL + ref] --> B[Read CI files,<br/>README, setup.py,<br/>package.json, ...]
        B --> C[LLM agent: propose a<br/>shell command]
        C --> D[Run inside Docker sandbox]
        D --> E{Build + tests<br/>collect cleanly?}
        E -- no --> F[Read stderr,<br/>propose next command]
        F --> C
        E -- yes --> G[docker commit →<br/>pin image_digest]
        G --> H[Cache result.json +<br/>transcript + Dockerfile]
    end

    subgraph "Phase 2: Synthesis (per task, reuses Phase 1)"
        H --> K[For each candidate PR/commit]
        K --> L[Fork from bootstrap image]
        L --> M[git checkout base commit]
        M --> N[Apply patch, run tests]
        N --> O[Capture fail-to-pass]
        O --> P[Emit Harbor task<br/>with bootstrap image_digest]
    end
```

You pay the LLM agent cost **once** per `(repo, commit)`; every later task generated from that repo reuses the cached image for free.

The agent is implemented as a ReAct-style Thought / Action / Input loop with tools for shell execution, file reading, and a structured `SAVE_SETUP` call that ends the session by recording the rebuild + test commands the rest of the system uses. Per-language hints (Python / Node / Go / Rust / Java / C-C++) get injected into the agent's system prompt so it doesn't have to rediscover ecosystem conventions on every run.

## Cache strategy

Bootstrap is expensive (multi-minute, real LLM cost). Reuse aggressively.

The cache key is `(repo, commit, base_image, languages_hint)`. Anything that would produce a different image goes into the key; iteration limits and budget caps don't (they bound the build, not the result).

A successful bootstrap writes to `./workspace/bootstrap/<owner>__<name>/<short_commit>/`:

```
./workspace/bootstrap/<owner>__<name>/<short_commit>/
├── result.json            # image_digest, image_tag, rebuild_cmds, test_cmds, ...
├── transcript.jsonl       # full agent transcript (for debugging)
└── (Dockerfile generated from the transcript, for reproducibility)
```

Subsequent calls against the same `(repo, commit)` hit this cache and skip the agent entirely. If you push the image to a registry via `--image-registry`, the cache directory is enough for collaborators to pull and reuse it, so they don't need to re-run bootstrap.

## When bootstrap fires

There are two invocation patterns:

1. **Implicit (the default).** `repo2rlenv generate` notices the pipeline needs a sandbox image and triggers `ensure_bootstrap()` itself. Subsequent runs hit the cache and skip the agent. This is the path the CLI examples above use.

2. **Explicit.** Call `repo2rlenv bootstrap ...` to pre-warm an image without running synthesis, or to debug a repeatedly-failing build. The cached image is then picked up by any later `generate` call against the same repo+ref.

Use the explicit form when:
- Debugging a build that fails repeatedly (full transcript at `./workspace/bootstrap/<repo>/<sha>/transcript.jsonl`)
- Pre-warming an image for many subsequent generation runs
- Sharing a working image with collaborators (push the env dir + image_digest)

## Configuring bootstrap

The bootstrap phase is driven by `BootstrapSpec`. The fields you'll touch most often:

| Field | What it does |
|---|---|
| `enabled` | Toggle the whole phase. Set to `False` if you supply a pre-built image elsewhere. |
| `provider` | `docker` (default) or `hf-jobs` with `user_dockerfile`. |
| `hf_namespace` | Account that pays for Jobs and owns temporary buckets. Defaults to the signed-in user. |
| `hf_flavor` | Hardware for both Jobs. Defaults to `cpu-basic`. |
| `smoke_command` | Optional shell command for a separate HF Job using the published digest. |
| `max_iterations` | Cap on agent turns (default 20, raise for large repos). |
| `max_seconds` | Wall-clock cap (default 1800s). |
| `commit_timeout_sec` | Timeout for `docker commit` of the finished container (default 600s). Raise it when a multi-GB image times out while being written. |
| `max_llm_spend_usd` | Hard cost cap (default $5.0). Loop aborts cleanly when crossed. |
| `base_image` | Override the auto-detected Docker base image. |
| `user_dockerfile` | Path to a Dockerfile that bypasses the agent entirely. |
| `cache_dir` | Where to store cached results (default `./workspace/bootstrap/`). |
| `image_registry` | If set, push the built image here so collaborators can pull it. |
| `languages_hint` | Override language auto-detection (e.g. `["python", "rust"]`). |

You can set any of these on the CLI via `--bootstrap-opt key=value` (repeatable) or in YAML config:

```bash
# Point at a different cache directory (e.g. reuse a teammate's pre-built images)
repo2rlenv generate ... \
  --bootstrap-opt cache_dir=./workspace/bootstrap-shared \
  --bootstrap-opt max_iterations=30 \
  --bootstrap-opt max_seconds=2400
```

The flag accepts any field on `BootstrapSpec`. Booleans, numbers, and JSON values are coerced automatically.

## What ships in each generated task

Every task built by a sandbox-required pipeline carries the bootstrap provenance in its `task.toml`:

```toml
[metadata.repo2env.bootstrap]
image_digest = "ghcr.io/<your-org>/<repo>-r2e/bootstrap@sha256:..."
bootstrap_commit = "a1b2c3d..."
llm = "anthropic/<model-name>"
iterations = 3
build_time_sec = 247
```

That's enough for a consumer to rebuild the environment from scratch. The agent's full transcript is stored in the cache directory, and the reconstructed Dockerfile lives alongside the image digest.

## Edge cases to know about

### Bootstrap fails after `max_iterations`

The agent couldn't make the repo build within budget. You'll see `BootstrapError` with the last few lines of stderr and a pointer to the transcript. Common next steps:

- Raise `max_iterations` / `max_llm_spend_usd` and retry.
- Use a stronger LLM (see [Choosing an LLM](#choosing-an-llm)).
- Hand the agent a working Dockerfile via `--bootstrap-opt user_dockerfile=./my-Dockerfile`.

### Repo requires docker-compose (Postgres / Redis / a web service)

Bootstrap currently produces a single image. Multi-container apps need a docker-compose setup, which isn't supported yet. For now, supply a `user_dockerfile` that includes the auxiliary services, or pin to a Harbor backend that supports compose (e.g. Daytona).

### Repo requires GPU at build time

For HF Jobs, select a GPU flavor with `--hf-flavor` and check its price before launching. Choosing a GPU for a later Harbor trial does not change the bootstrap hardware.

### PR introduces a new dependency

`pr_runtime` resets source to each PR's base commit, but it keeps the dependencies
installed in the bootstrap image. It does **not** automatically reinstall them
for that revision or fetch a new dependency introduced by the gold patch. Older
PRs can therefore fail validation even when their fix is valid.

Use a bootstrap image with dependencies and a toolchain compatible with the
candidate, and verify the gold patch, unchanged base and regression tests in the
emitted task. `--force-bootstrap` refreshes the bootstrap at the selected repository
ref; it does not create a separate dependency environment for every historical PR.
Per-candidate dependency installation is tracked in
[#253](https://github.com/huggingface/Repo2RLEnv/issues/253).

### Stale cached image

A bootstrap from months ago may use outdated base images. Re-run with `--force-bootstrap` to regenerate.

### Cost overrun

The `max_llm_spend_usd` cap aborts the agent loop the moment the running total crosses the threshold. No quiet runaway costs.

## Architecture-mode pointers (for contributors)

- The bootstrap agent + sandbox primitives live under `src/repo2rlenv/bootstrap/`. Entry point: `ensure_bootstrap(repo, spec, llm)`.
- The agent loop is a ReAct-style Thought / Action / Input parser; tools are `BASH`, `READ_FILE`, `LIST_DIR`, `SAVE_SETUP`, `GIVE_UP`.
- Per-language hints live in `bootstrap/presets.py` and get injected into the agent's system prompt. That's where to add new languages or fix common mistakes the agent makes for a given ecosystem.
- See [`CONTRIBUTING.md`](https://github.com/huggingface/Repo2RLEnv/blob/main/CONTRIBUTING.md) for how to add tests + the lint/format flow.

## See also

- [SPEC.md](./SPEC.md): input/output contract
- [pipelines/](../pipelines/index.mdx): per-pipeline docs
- [SWE-bench-Live paper](https://arxiv.org/abs/2505.23419): broader context for live, automated dataset curation
