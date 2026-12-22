# Contributing to Repo2RLEnv

Thanks for your interest in contributing. This is a small research project; the bar for changes is "does it improve the synthesis path or make tasks more verifiable?" — not "does it match an exact roadmap." Small PRs are welcome; large refactors should start with an issue first.

## Quick start (dev environment)

```bash
# Clone + enter
git clone https://github.com/huggingface/Repo2RLEnv.git
cd Repo2RLEnv

# uv handles Python + venv + deps in one step
uv sync --group dev          # installs runtime + dev deps (pytest, ruff)

# Sanity check
uv run pytest -q             # all green; a few live-network tests skip by default
uv run ruff check .          # should report "All checks passed!"
uv run ruff format --check . # should report "N files already formatted"
uv run repo2rlenv --version  # matches pyproject.toml's version
```

Python **3.12 / 3.13 / 3.14** are all supported and CI tests against each. The minimum is `requires-python = ">=3.12"`.

External tools you'll want installed:
- **`gh` CLI** (`brew install gh` then `gh auth login`) — the canonical GitHub auth path for both `pr_diff` and `pr_runtime`
- **Docker** — required for any `_runtime` pipeline + the bootstrap phase. Lite pipelines (`pr_diff`) work without it.
- An **LLM provider key** in your environment — `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, etc. (any [LiteLLM](https://docs.litellm.ai/docs/providers)-supported provider). Bootstrap needs this; pure `pr_diff` runs don't.

## Issues

Open one **before** starting non-trivial work. Useful issues include:

- A repro: exact command, repo + ref, what you saw vs. what you expected, the last ~30 lines of stderr
- For pipeline ideas: which paper / repo it's inspired by, what oracle it produces, whether it needs a sandbox
- For bugs: a failing test case (or "I tried but couldn't repro" — that's still useful)

Triage labels we use: `pipeline`, `bootstrap`, `bug`, `ui`, `docs`, `infra`. Don't worry about labelling — we'll handle it.

## Pull requests

### Branching

- Cut feature branches from `main`: `feat/<short-slug>` for features, `fix/<short-slug>` for bug fixes, `docs/<short-slug>` for docs-only changes.
- Rebase on `main` before opening the PR; merges should be fast-forward or squash. The merge button on GitHub is configured for squash by default.

### Title + description

- PR title under 70 characters, present-tense, no period: `pr_runtime: filter docs-only test_patches`, not `pr_runtime - filtering docs-only test_patches.`.
- Description has three sections: **Summary** (1-3 bullets), **Test plan** (bulleted checklist of what you ran), and **Out of scope** (anything you deferred).
- If the PR fixes an issue, end the body with `Closes #N`. GitHub will auto-close on merge.

### Commit message conventions

We don't enforce Conventional Commits, but:

- Subject line under ~70 characters, imperative mood ("add foo" not "added foo" or "adds foo")
- Body explains **why**, not what (the diff already shows what)
- No `Co-Authored-By: Claude` trailer or other AI-assistant attribution — the user-side commits land under your own name
- Reference issues in the body, not the subject: `Closes #42` on its own line is fine

Example:

```
pr_runtime: skip CI-only PRs

PRs whose source patch is 100% under .github/ produce non-test
training data — no behavioral change to verify. New
`ci_only_patch` skip reason in PRRuntimeOptions.skip_ci_only
(default True).

Closes #N
```

### What CI checks on every PR

- **lint** — `uv run ruff check .` + `uv run ruff format --check .`
- **test** — `uv run pytest -q` against Python 3.12, 3.13, 3.14 (matrix)
- **Windows** — base-only wheel CLI smoke checks and real process-lock contention on Python 3.12, 3.13, 3.14; the same gate runs before publication. Full controller portability remains separate work.
- **build** — `uv build` produces sdist + wheel, smoke-installs the wheel, checks `repo2rlenv --version`

A green CI is the floor for merge — green plus at least one approving review is the ceiling.

### Code style

- **Ruff handles formatting**: 100-char line length, double quotes, modern Python idioms (`X | None` not `Optional[X]`, `list[str]` not `List[str]`, etc.). `ruff format .` fixes everything; CI rejects unformatted code.
- **Ruff handles linting**: rule set is `E,W,F,I,B,UP,SIM,RUF`. Real bugs (`F821`, `F841`, `B904`, `B017`) block CI; stylistic preferences are configured in `[tool.ruff.lint]` under `pyproject.toml`.
- **Type hints**: use them on public functions + dataclasses. Internal helpers can skip them when obvious. We don't run mypy in CI (yet); ruff catches most of what mypy would catch for our shape of code.
- **Imports**: stdlib → third-party → first-party, alphabetized within groups. Ruff's `I` rules auto-sort.
- **`from __future__ import annotations`**: at the top of every module. Lets us use modern type-hint syntax even on the runtime path.

### Dependencies

- **Use `uv add <pkg>`** to add a runtime dep, **`uv add --dev <pkg>`** for dev-only. Never hand-edit `pyproject.toml`'s `dependencies` array — it desyncs from `uv.lock`.
- Prefer stdlib when reasonable. We're a research repo, not a kitchen-sink framework; every dep is a future supply-chain risk and an install-time slowdown.
- If you add a transitive subdependency that's load-bearing for our public API (e.g. exposing a Pydantic v3 type), pin a minimum version in `pyproject.toml` so consumers don't break on older installs.

For security fixes, update the affected packages with `uv lock --upgrade-package
<name>` and raise direct dependency minimums when necessary. The `[tool.uv]`
constraints protect the repository lock from vulnerable transitive versions;
they are not part of wheel metadata. Consumers with existing environments should
upgrade affected transitive packages too, or install into a fresh environment.

Before merging a dependency update, run the all-extras tests and audit the lock:

```bash
uv sync --all-extras --group dev --frozen
uv run --all-extras --frozen pytest -q
uv export --all-extras --group dev --frozen --no-emit-project --no-hashes \
  --output-file /tmp/repo2rlenv-audit.txt
uvx pip-audit --disable-pip --no-deps -r /tmp/repo2rlenv-audit.txt
(cd src/repo2rlenv/tasksmith/author/runtimes && npm audit --package-lock-only)
(cd website && npm audit --package-lock-only)
```

The npm manifests use security overrides where an upstream pin prevents a patched
transitive dependency: `toml` for OpenCode's Effect dependency and `minimatch`
for Pi's glob matching. The docs preview uses `sirv-cli` to avoid the affected
`serve-handler` dependency chain. Zod is also overridden in the website and
OpenCode plugin to address [GHSA-mrhx-c7xc-m3w5](https://github.com/advisories/GHSA-mrhx-c7xc-m3w5);
updating the runtime's direct Zod dependency alone leaves the plugin's nested
copy vulnerable. Pi's scoped overrides select Undici 8.12.2 and
[node-semver 7.8.6](https://github.com/advisories/GHSA-rfgr-cjwv-66j6).
The website overrides [parse5](https://github.com/advisories/GHSA-wp8c-jm64-5g84)
until its Markdown dependencies support the patched major version.
Keep the Fumadocs core and base UI alias on matching versions.
The Tasksmith extra requires LangGraph SDK 0.4.17 and LangSmith 0.18.2 or
later within their declared ranges. Both use MeteorJSON, removing the
[affected orjson dependency](https://github.com/advisories/GHSA-x24x-6cph-g679).
LiteLLM 1.108.3 supports filelock 4.x. The direct `filelock>=4.3.3,<5`
dependency keeps the patched locking library in both the repository lock and
published wheel metadata; the earlier uv-only override is no longer needed.
The Harbor extra also requires `semver>=3.1.3,<4` for its build-metadata ReDoS fix,
including ordinary pip installations. The runtime-wide `cross-spawn` override
selects 7.1.1 for the Windows command/argument injection fixes
([GHSA-w3gc-668g-rf8f](https://github.com/advisories/GHSA-w3gc-668g-rf8f)).
Remove an override when the parent supports a patched version.
OpenCode's plugin pins Effect 4.0.0-beta.83; its scoped override selects
4.0.0-beta.103 to fix cookie attribute injection
([GHSA-chp3-j5qr-2vfr](https://github.com/advisories/GHSA-chp3-j5qr-2vfr)).
Run the site build/link checks and real Pi/OpenCode mock-server
tests after updating these locks. Pi 1.4 replaces the old runtime's nested
shrinkwrap, allowing the repository lock to select patched dependencies.

The tested lock selects LiteLLM 1.113.4, OpenAI 3.68.0 and Hugging Face
Hub 2.7.0. LiteLLM 1.110.2 is the minimum. Its
[released dependency metadata](https://pypi.org/pypi/litellm/1.110.2/json)
supports both OpenAI <4 and Hub <3. Upgrade the clients together after checking
provider calls, tool arguments, usage accounting and Hub transfers. Do not
silently downgrade LiteLLM or select a development release to satisfy a major
SDK update. Broader bounds on upstream `main` do not establish compatibility for
a released wheel. `tests/test_sdk_contracts.py`
exercises the installed SDKs against loopback HTTP: provider requests, usage,
Responses tool arguments, authentication errors and revision-pinned Hub downloads.
Run it alongside the all-extras suite when updating these clients.

Pi's scoped minimatch override selects 11.0.10 for wildcard, escaping and matcher-cache
fixes. Pi 1.5.2 enables argument
coercion in its SDK; our adapter uses `prepareArguments` with a non-coercing
`@earendil-works/pi-schema` validator before the bridge runs a tool. Keep the
malformed-argument rejection tests when upgrading Pi or its schema package.

Dependabot checks Actions, Python, coding-agent runtimes and website dependencies weekly.
Every update still needs review and passing CI. Keep Actions pinned to full
commit SHAs with a version comment, and disable dependency caches in publishing
jobs. Audit results cover known advisories; they are not a guarantee of safety.

### Tests

- **Every code change keeps the suite green.** `uv run pytest -q` is the canonical command; if you add code, you usually add tests.
- **Unit tests live next to the module they test**: `tests/test_<module>.py`. They use `pytest`'s fixture model; we don't use any custom test runner.
- **E2E tests** (against real GitHub repos) live in `tests/test_e2e_*.py`. They're skipped automatically when `gh` isn't authenticated or the test repo isn't accessible — so they don't break CI for contributors without those credentials.
- Use **specific exception types** in `pytest.raises(...)` — `pytest.raises(ValidationError)`, not `pytest.raises(Exception)`. Ruff flags the latter (`B017`).
- When testing a pipeline, prefer **fixture-based** input over mocking — load a recorded PR diff from a file rather than constructing one programmatically. Easier to read, easier to maintain.

The separate-verifier CI job runs adversarial submissions in Docker on the Linux
runner and exercises real Harbor artifact transfer with oracle, no-op, forged
pytest-hook and in-process report-forgery submissions. To repeat just the Harbor
checks on a cloud provider:

```bash
R2E_HARBOR_TESTS=1 R2E_HARBOR_PROVIDER=modal \
  uv run --all-extras --frozen pytest tests/test_separate_verifier_harbor.py -q
```

Use `daytona` instead of `modal` for Daytona. These opt-in checks require provider
credentials and incur sandbox charges; they make no model calls. Each trial uses
one CPU, 1 GiB of RAM and fresh agent/verifier environments, deleted after use.
Images are built remotely. Use `docker` to run locally when appropriate.

## Usage reporting and privacy

Repo2RLEnv reports aggregate usage by default from 0.9.9. Set `REPO2RLENV_USAGE=0`
for development runs. CI and pytest suppress reports. Use `repo2rlenv usage --json`
to inspect the settings without sending data. See [usage and privacy](docs/guides/usage-stats.mdx).

When changing reporting, keep these boundaries in place.

- Measure once at the controller. Workers, candidate loops, graders, imports and help
  must stay silent. A network failure must never change outputs, rewards or exit codes.
- Allow only fixed categories in [the shared schema](src/repo2rlenv/usage/schema.py).
  Never send user IDs, project names, paths, prompts, raw errors, credentials or exact counts.
  Keep counters aggregated and avoid tracking people across runs.
- Document new fields and exclusions in the same PR. Test the disabled path, payload,
  malformed requests and storage with synthetic data. Run
  `uv run --all-extras pytest tests/test_usage.py tests/test_usage_service.py`.
- Review the [Space deployment guide](packages/usage/README.md) before a schema change.
  Keep old clients compatible and update both Spaces before shipping new values.
  Only FineEnvs admins should have access to the dashboard and bucket.

## Adding a new pipeline

That's a structured task with its own walkthrough — see [**`docs/contributing/ADDING_A_PIPELINE.md`**](./docs/contributing/ADDING_A_PIPELINE.md). It covers the enum + Options + Pipeline class + tests + doc page, with template snippets and conventions taken from `pr_diff` / `pr_runtime`.

## Releases

Releases are tag-driven and handled by `.github/workflows/release.yml`.
Check the package release against the usage schema before tagging. Unknown versions
are grouped under `other`. Verify the opt-out from the installed wheel.

1. Bump `version` in `pyproject.toml` (default: a patch increment, e.g. `0.9.2` → `0.9.3`; use a minor or major bump only when explicitly requested), run `uv lock` to update the lock's project version, and update the release notes. The `__version__` and `repo2rlenv --version` output read from package metadata, so no separate version constant needs editing.
2. Commit + push to `main`. CI confirms tests still pass.
3. Tag: `git tag v0.9.3 && git push origin v0.9.3`.
4. Create a GitHub Release pointing at the tag: `gh release create v0.9.3 --generate-notes` (or use the web UI).
5. The `Release` workflow auto-fires on publication, runs the test matrix one more time against the tag, builds sdist + wheel, publishes to PyPI via `PYPI_API_TOKEN`, and attaches the dist files to the GitHub Release.

If the publish step fails (auth, network, etc.), you can re-trigger it manually via `gh workflow run Release --ref v0.9.3 -f tag=v0.9.3` without needing to retag. PyPI's `skip-existing: true` flag means a partial-success rerun won't double-publish.

## Acknowledging external work

We've taken inspiration from a constellation of repository-mining and RL-environment projects — SWE-RL, SWE-bench, SWE-bench-Live, SWE-smith, RepoLaunch, Magicoder, R2E, PatchSeeker. If your contribution draws code or algorithms from any external work:

- Add an **Acknowledgment block** at the top of the relevant `.py` file. See `src/repo2rlenv/bootstrap/__init__.py` or `src/repo2rlenv/reward.py` for the format.
- Be explicit about: source repo URL, license of that repo, paper citation if relevant, and our license posture (independent reimplementation, no code copied → Apache-2.0 still applies; vs. derivative work → upstream license terms might).
- We don't vendor external code unless its license is compatible with Apache-2.0 *and* the alternative (reimplementing) is genuinely too costly.

## License

By contributing, you agree that your contributions are licensed under Apache-2.0 (matching the project's [LICENSE](./LICENSE)).

## Where to ask

- **Bug or feature**: open an issue at https://github.com/huggingface/Repo2RLEnv/issues
- **Quick question**: same place — open an issue with the `question` label
- **Security report**: email adithyaskolavi@huggingface.co directly. Don't open a public issue for unfixed security bugs.
