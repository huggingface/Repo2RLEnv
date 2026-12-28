---
title: "Version history"
---

Released versions are listed below. The documentation follows current `main`;
install from a [checkout](../installation.mdx#from-a-checkout) to use unreleased changes.

## Unreleased

- **Pytest results.** Tasks mined from repositories with live logging (`log_cli`)
  or `-s` now keep their passed tests. Commands gain `-rfEp`, and a status printed on
  a line of its own is no longer read as a test named after the progress counter.
- **Runtime instructions.** `pr_runtime` and `commit_runtime` keep a description
  that follows the template's "Type of changes" section. Those tasks used to have
  only a title.
- **[Private repositories](../pipelines/pr_runtime.md#private-repositories).**
  `pr_runtime` and `commit_runtime` support offline tasks from trusted private
  bootstrap images. The generated task images stay local. Hub pushes and
  dataset releases reject them. Thanks to @omkarbhad
  ([#360](https://github.com/huggingface/Repo2RLEnv/pull/360)).
- **[Skill2Env](../pipelines/skill2env.md)** turns reviewed agent skills into offline
  terminal tasks with hidden tests, a reference solution and a behavioral rubric.
  [100 tasks are available on the Hub](https://huggingface.co/datasets/FineEnvs/repo2rlenv-skill2env).
  See the [results](../pipelines/skill2env_results.md) for validation scope, costs and failure modes.
- **Pytest grading.** A failing subtest now fails its parent even when pytest
  also prints `PASSED`. This applies during mining and to newly exported runtime
  verifiers. Thanks to @JYunth ([#376](https://github.com/huggingface/Repo2RLEnv/pull/376)).
- **Validation results on the Hub.** `push` stops when checksums in a validated
  `manifest.json` don't match the files being published. `pull` compares them
  after download, and `pull --verify` fails unless every task has checksums and
  they all match. Files without a checksum aren't checked. See
  [Validation results](../guides/publishing.mdx#validation-results).
- **Hub downloads.** `pull --force` keeps the old copy of a Hub dataset until the
  new one has been downloaded and checked.
- **Batch processing.** `validate` reports malformed `task` and `metadata` tables
  and continues checking the next task. Trajectory conversion skips JSONL values
  that aren't objects and counts them in `unparsed_lines`. Thanks to @Pybsama
  ([#374](https://github.com/huggingface/Repo2RLEnv/pull/374)) and @LeON-Nie-code
  ([#375](https://github.com/huggingface/Repo2RLEnv/pull/375)).
- **[PR-diff controls](../pipelines/pr_diff.md#quickstart).** Generated instructions
  omit hidden PR template comments. The verifier now compares edits against the
  same base revision. Thanks to @whoashish115
  ([#373](https://github.com/huggingface/Repo2RLEnv/pull/373)) and @davidcelekli
  ([#379](https://github.com/huggingface/Repo2RLEnv/pull/379)).
- **Offline quality checks.** `quality screen` groups saved Harbor attempts by
  solver and task revision. It reports costs and keeps ungraded runs separate.
  The mutation check now rejects changes that skip passing tests.
  Thanks to @aminsamir45 ([#382](https://github.com/huggingface/Repo2RLEnv/pull/382)),
  @anticipate218 ([#392](https://github.com/huggingface/Repo2RLEnv/pull/392))
  and @yuecao365 ([#384](https://github.com/huggingface/Repo2RLEnv/pull/384)) for `quality instruction-leaks`.
- **Trajectory replay.** Import `.jsonl.zst` sessions on Python 3.14, replay
  PowerShell recordings with Windows drive paths, and avoid treating missing
  snapshots as edits. Thanks to @DX39062 ([#391](https://github.com/huggingface/Repo2RLEnv/pull/391)),
  @shobhitagnihotri69 ([#387](https://github.com/huggingface/Repo2RLEnv/pull/387))
  and @LeON-Nie-code ([#386](https://github.com/huggingface/Repo2RLEnv/pull/386)).
- **Runtime grading.** Validation and grading use the same test runner.
  Deleted files no longer block pytest, and Go package selection preserves test
  binary arguments. Thanks to @JYunth ([#390](https://github.com/huggingface/Repo2RLEnv/pull/390)),
  @whoashish115 ([#385](https://github.com/huggingface/Repo2RLEnv/pull/385))
  and @Honorllq ([#396](https://github.com/huggingface/Repo2RLEnv/pull/396)).
- **Test results.** The parsers track Jest skips and todos by title and keep
  unittest and pytest results when tests print output.
  Thanks to @Advaita-G ([#389](https://github.com/huggingface/Repo2RLEnv/pull/389)),
  @loka0001 ([#394](https://github.com/huggingface/Repo2RLEnv/pull/394))
  and @hassaanch23 ([#395](https://github.com/huggingface/Repo2RLEnv/pull/395)).
- **Task portability.** GitHub tree URLs select the requested branch or tag.
  Windows exports use LF for Linux task scripts. Thanks to
  @Pybsama ([#383](https://github.com/huggingface/Repo2RLEnv/pull/383),
  [#393](https://github.com/huggingface/Repo2RLEnv/pull/393)),
  @Atharva-cell-ops ([#388](https://github.com/huggingface/Repo2RLEnv/pull/388))
  and @davidcelekli ([#381](https://github.com/huggingface/Repo2RLEnv/pull/381)) for handling spaces and quotes in diff paths.
- **Repository selection.** GitLab projects keep their full parent groups.
  SWE-gen resolves issue links against the source PR. Commit runtime includes
  both boundary dates as full UTC days. Thanks to @therajchhetri, @Pybsama and
  @whoashish115 ([#363](https://github.com/huggingface/Repo2RLEnv/pull/363),
  [#364](https://github.com/huggingface/Repo2RLEnv/pull/364),
  [#368](https://github.com/huggingface/Repo2RLEnv/pull/368)).
- **Runtime diagnostics.** Inspect [candidate outcomes](../pipelines/pr_runtime.md#candidate-results),
  [test alternative controls](../guides/run-with-harbor.mdx#audit-completed-jobs)
  and [locate the first failing step](../guides/run-with-harbor.mdx#locate-the-first-failure-of-each-requirement).
  Thanks to @aminsamir45 ([#365](https://github.com/huggingface/Repo2RLEnv/pull/365),
  [#366](https://github.com/huggingface/Repo2RLEnv/pull/366),
  [#367](https://github.com/huggingface/Repo2RLEnv/pull/367)).
- **[Instruction leaks](../reference/cli.mdx#quality-instruction-leaks).**
  `quality instruction-leaks` reports instructions that repeat the reference
  patch or name a hidden test. It works offline and doesn't change the tasks.
- **`pr_diff` region overlap.** `region_overlap` compares line numbers before the
  change, so lines added or removed elsewhere in a file no longer shift the match.
  Some rewards change, and scores from before and after are not comparable. Exported
  tasks keep their old verifier until you [migrate them](../reference/cli.mdx#migrate).
- **`pr_diff` file names and comment lines.** The verifier reads file names with
  spaces, accents or quotes, so editing the wrong one no longer counts as a match.
  Deleted lines that start with `-- `, such as SQL comments, now count towards the
  patch size. Rewards for ordinary patches are unchanged. Exported tasks need the
  same migration.
- **Django test files.** An app's `tests.py` now counts as a test file. PRs with no
  other tests were skipped as `no_test_patch`, and in the rest it stayed in the source patch.

## v0.10.0 — Hugging Face Jobs and Container Repos

[Released December 22, 2026](https://github.com/huggingface/Repo2RLEnv/releases/tag/v0.10.0).

- **Build on [Hugging Face Jobs](../reference/BOOTSTRAP.md#build-on-hugging-face-jobs).**
  Run `repo2rlenv bootstrap --provider hf-jobs --repo owner/repo --dockerfile ./Dockerfile`
  to build a trusted commit remotely and pin the published image by digest.
  Add `--smoke-command` to test it in a second paid Job. Native candidate validation still uses Docker.

- **Publish bootstrap images alongside datasets.** By default, `repo2rlenv push`
  uses the matching [HF Container Repo](../reference/REGISTRY_AUTH.md).
  Enable Container Repos and grant write access before publishing. To keep using
  GHCR, pass `--image-registry ghcr.io/my-org`. To ship a rebuild recipe, pass
  `--inline-dockerfile`. Existing datasets remain unchanged.
- **Resume interrupted runs.** Use `--resume` with `pr_runtime` or
  `commit_runtime` to reuse completed candidates. Edited tasks are backed
  up before regeneration ([#317](https://github.com/huggingface/Repo2RLEnv/pull/317)).
- **Recover more issue descriptions.** Runtime mining keeps reports after a
  checklist and follows closing links to the same project
  ([#355](https://github.com/huggingface/Repo2RLEnv/pull/355),
  [#358](https://github.com/huggingface/Repo2RLEnv/pull/358)).
- **Improve rebuilds and registry checks.** Inline recipes can pin Python
  dependencies from the validated environment. Registry probes now check the
  requested scope and match digests to the right repository
  ([#324](https://github.com/huggingface/Repo2RLEnv/pull/324),
  [#357](https://github.com/huggingface/Repo2RLEnv/pull/357)).

## v0.9.9: Multi-step tasks and usage reporting

Released December 22, 2026.

- **Usage reports are on by default.** Eligible CLI and Python operations send
  categorical reports to FineEnvs. Set `REPO2RLENV_USAGE=0` to opt out or use
  `repo2rlenv --no-telemetry COMMAND` once. Inspect the fields offline with
  `repo2rlenv usage`. See [usage and privacy](../guides/usage-stats.mdx).
- **Multi-step PR tasks.** Ordered tasks support two to six verified steps.
  Validation checks each step's assets and verifier isolation. Quality commands
  check completed Harbor controls and report mandatory test coverage across steps.
- **Grading and execution.** Harbor 0.28.0 retains offline execution boundaries.
  Graders protect logs and test configuration, including Nextest settings and
  Go module replacements. Rust workspace tests target the correct Cargo package.
- **Mining and compatibility.** PR templates no longer create false issue links.
  Passing baselines skip unnecessary work. GitLab filtering, test log parsing and
  UTF-8 handling for trajectory files improve.
- **Dependencies and docs.** The checkout pins Modal 1.7.0 and Daytona 0.231.0.
  Updated Tasksmith dependencies remove orjson from the lock. The site uses Fumadocs MDX 16.

## v0.9.8: ProgramGen and runtime hardening

Released December 12, 2026.

- **ProgramGen repository reconstruction.** The experimental
  [`repo_reconstruct / programgen`](../pipelines/programgen.md) recipe generates
  specification-to-library and native-program reconstruction tasks. It includes
  metered cloud generation, construction controls, a separate verifier for new
  Python forward tasks, canonical prompts and upstream Apache-2.0 attribution.
  The [published reproduction](https://huggingface.co/datasets/FineEnvs/repo2rlenv-programgen)
  contains **101 Harbor tasks: 100 `needs_repair`, 1 `unverified`, none independently
  quality-accepted**. The release publisher preserves license notices, declares
  binary and large-file storage, and handles tasks without oracle entry points.
  Thanks to @adithya-s-k for the integration
  ([#318](https://github.com/huggingface/Repo2RLEnv/pull/318)).
- **Runtime mining and bootstrap controls.** Override test commands, configure
  submission-size limits in both runtime pipelines and tune the image-commit
  timeout. Go tests in nested modules, quoted Git paths, linked-issue detection
  and Mocha failure parsing are handled more reliably. Thanks to @aminsamir45,
  @Azusa111 and @Pybsama
  ([#298](https://github.com/huggingface/Repo2RLEnv/pull/298), [#299](https://github.com/huggingface/Repo2RLEnv/pull/299), [#310](https://github.com/huggingface/Repo2RLEnv/pull/310), [#300](https://github.com/huggingface/Repo2RLEnv/pull/300), [#301](https://github.com/huggingface/Repo2RLEnv/pull/301), [#293](https://github.com/huggingface/Repo2RLEnv/pull/293), [#302](https://github.com/huggingface/Repo2RLEnv/pull/302), [#288](https://github.com/huggingface/Repo2RLEnv/pull/288)).
- **Task construction and grading.** Emit Harbor multi-step tasks, reject invalid
  metadata and auxiliary paths, optionally use a fresh container for each
  validation stage, and preserve access to trusted bootstrap virtualenvs and
  uv-managed interpreters. Configuration loading accepts uppercase extensions
  and rejects non-mapping roots. Thanks to @aminsamir45, @Pybsama, @rycerzes and
  @adithya-s-k
  ([#295](https://github.com/huggingface/Repo2RLEnv/pull/295), [#312](https://github.com/huggingface/Repo2RLEnv/pull/312), [#308](https://github.com/huggingface/Repo2RLEnv/pull/308), [#279](https://github.com/huggingface/Repo2RLEnv/pull/279), [#313](https://github.com/huggingface/Repo2RLEnv/pull/313), [#314](https://github.com/huggingface/Repo2RLEnv/pull/314), [#309](https://github.com/huggingface/Repo2RLEnv/pull/309)).
- **History, network and source handling.** Verify Git history cleanup before
  building task images, block Go and Rust registries during solve time, clear
  reused Hub scratch directories, decode invalid subprocess bytes safely and
  identify GitLab sources by hostname. Thanks to @PredictiveManish, @Pybsama and
  @adithya-s-k
  ([#278](https://github.com/huggingface/Repo2RLEnv/pull/278), [#257](https://github.com/huggingface/Repo2RLEnv/pull/257), [#290](https://github.com/huggingface/Repo2RLEnv/pull/290), [#289](https://github.com/huggingface/Repo2RLEnv/pull/289), [#292](https://github.com/huggingface/Repo2RLEnv/pull/292)).
- **Dependencies and documentation.** Test Harbor **0.27.0**, refresh Python and
  coding-runtime security floors, preserve strict Pi tool arguments, and update
  the documentation stack. Document boxd as a Harbor sandbox and the proposed
  per-candidate runtime design. Thanks to @dependabot, @adithya-s-k,
  @MichielMAnalytics and @rycerzes
  ([#286](https://github.com/huggingface/Repo2RLEnv/pull/286), [#305](https://github.com/huggingface/Repo2RLEnv/pull/305), [#306](https://github.com/huggingface/Repo2RLEnv/pull/306), [#283](https://github.com/huggingface/Repo2RLEnv/pull/283), [#260](https://github.com/huggingface/Repo2RLEnv/pull/260), [#307](https://github.com/huggingface/Repo2RLEnv/pull/307), [#282](https://github.com/huggingface/Repo2RLEnv/pull/282), [#281](https://github.com/huggingface/Repo2RLEnv/pull/281), [#277](https://github.com/huggingface/Repo2RLEnv/pull/277), [#280](https://github.com/huggingface/Repo2RLEnv/pull/280)).

Upgrade with `pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.8`,
adding the extras you use. For checkouts, run `uv sync --frozen` with your extras,
rebuild remote worker wheels and rerun `repo2rlenv tasksmith install-runtime`.
Daytona remains pinned to **0.231.0**. The lock records the tested dependency
combination; ordinary package installs resolve within the declared bounds.

Package updates do not repair existing task bundles. The original ProgramGen
exports remain labeled for repair or review; regenerate or migrate tasks and
rerun their controls before treating them as accepted training environments.
See [ProgramGen results](../pipelines/programgen_results.md) and
[dataset maintenance](../pipelines/releases.md#using-older-datasets).

## v0.9.7: Runtime reliability and clearer documentation

Released November 24, 2026.

- **More reliable runtime mining.** Go package build failures and Rust target
  compilation failures can supply scoped fail-to-pass evidence. Nested Jest
  suite names remain distinct. GitHub PR listing respects merge-date windows
  ([#251](https://github.com/huggingface/Repo2RLEnv/pull/251),
  [#269](https://github.com/huggingface/Repo2RLEnv/pull/269),
  [#264](https://github.com/huggingface/Repo2RLEnv/pull/264),
  [#259](https://github.com/huggingface/Repo2RLEnv/pull/259)).
- **Bounded validation and clearer failures.** Test launchers leave cleanup time
  inside the stage deadline; timed-out processes are stopped. Candidate failures
  are recorded without losing the rest of a PR batch, and invalid UTF-8 in Docker
  output no longer aborts decoding
  ([#265](https://github.com/huggingface/Repo2RLEnv/pull/265),
  [#266](https://github.com/huggingface/Repo2RLEnv/pull/266),
  [#267](https://github.com/huggingface/Repo2RLEnv/pull/267)).
- **Current runtime contracts.** Harbor 0.26.0 is tested with the offline and
  native adapters. The stable client lock uses LiteLLM 1.110.2, OpenAI 3.51.0
  and Hugging Face Hub 2.4.0. Daytona remains pinned to 0.231.0
  ([#244](https://github.com/huggingface/Repo2RLEnv/pull/244),
  [#272](https://github.com/huggingface/Repo2RLEnv/pull/272)).
- **PR-diff artifact repair.** The migration command refreshes stale grading
  assets as well as repairing the old oracle layout; image rebuilds, controls and
  republishing datasets remain separate work
  ([#252](https://github.com/huggingface/Repo2RLEnv/pull/252)).
- **Task-image and configuration fixes.** Runtime tasks drop bootstrap bytecode
  caches, and grading accepts unchanged base symlinks while checking their targets
  ([#254](https://github.com/huggingface/Repo2RLEnv/pull/254),
  [#258](https://github.com/huggingface/Repo2RLEnv/pull/258)).
- **Refreshed documentation.** Shorter onboarding, workflow-based navigation,
  updated pipeline diagrams and source-generated native and trajectory prompt
  references explain generation, verification and publishing
  ([#275](https://github.com/huggingface/Repo2RLEnv/pull/275)).
- Dependency and documentation-site updates include the external MDX runtime
  resolution fix ([#270](https://github.com/huggingface/Repo2RLEnv/pull/270)).

These changes do not update previously published task files or establish new
quality results. See [dataset maintenance](../pipelines/releases.md#using-older-datasets)
before reusing historical artifacts.

Upgrade with `pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.7`,
adding the extras you use. For checkouts, run `uv sync --frozen` with your extras,
rebuild remote worker wheels and rerun `repo2rlenv tasksmith install-runtime`.

## v0.9.6: Trajectory generation and isolated grading

Released November 11, 2026.

- Adds the experimental [`trajectory_to_env`](../pipelines/trajectory_to_env.md)
  pipeline: replay ATIF, Claude Code, Codex or Pi sessions into repair, build,
  extend and question-answering Harbor tasks. Generation checks reference
  solutions, rejects unsafe paths and preserves per-candidate failures without
  aborting the batch. Thanks to @younesbelkada for the original implementation
  ([#237](https://github.com/huggingface/Repo2RLEnv/pull/237)).
- Native pipelines grade a captured submission in a fresh verifier environment.
  Hidden tests and grading tools stay outside the agent environment; supported
  test suites also run contradictory assertions to detect forged passing results
  ([#232](https://github.com/huggingface/Repo2RLEnv/pull/232),
  [#234](https://github.com/huggingface/Repo2RLEnv/pull/234)).
- PR-diff runs with unavailable correctness evidence emit no reward file, keeping
  ungraded attempts distinguishable from genuine zero rewards
  ([#233](https://github.com/huggingface/Repo2RLEnv/pull/233)).
- Validates `--bootstrap-opt` values, including paths and JSON lists, before
  bootstrap uses them
  ([#246](https://github.com/huggingface/Repo2RLEnv/pull/246)).
- Removes unreachable fix-bearing Git objects from partial clones, preserves
  pytest fail-to-pass evidence when a module cannot be collected at base, and
  rejects SCALER string references that would otherwise be truncated
  ([#247](https://github.com/huggingface/Repo2RLEnv/pull/247),
  [#248](https://github.com/huggingface/Repo2RLEnv/pull/248),
  [#249](https://github.com/huggingface/Repo2RLEnv/pull/249)).
- Updates the stable SDK combination to LiteLLM **1.108.3**, OpenAI **3.42.1** and
  Hugging Face Hub **1.33.0**. The package now requires patched
  `filelock>=4.2.1,<5` directly, so new wheel installations no longer need the
  earlier uv-only override. Also updates Python dependencies, coding runtimes,
  docs tooling and pinned GitHub Actions.
- Patches OpenCode's transitive Effect dependency for cookie attribute injection
  (CVE-2026-115779), retaining the tested coding-agent versions
  ([#250](https://github.com/huggingface/Repo2RLEnv/pull/250)). Hub 2 remains
  deferred until stable LiteLLM compatibility is available.

The trajectory implementation passed 21 Docker generation and Harbor controls,
16 Modal controls. The combined release changes passed 2,696 local tests and all
25 Pi/OpenCode mock-server contracts. Python, coding-runtime and website audits
found no known vulnerabilities. These checks cover task
construction and known verifier attacks; broad task-quality evaluation and blind
model rollouts remain separate work. Generated tasks retain unverified quality
labels until evaluated. The verifier controls do not prove resistance to arbitrary
malicious code.

Upgrade with `pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.6`,
adding the extras your pipeline needs. Rebuild remote worker wheels and rerun
`repo2rlenv tasksmith install-runtime` for coding-runtime updates. Existing Hub
datasets are unchanged: regenerate tasks to adopt the new verifier layout and
rerun baseline, oracle and forgery controls before using them for training.

## v0.9.5: Verifier hardening and stable dependency updates

Released November 4, 2026.

This patch release strengthens grading and includes the dependency updates merged
since 0.9.4:

- PR-diff evaluations remain **ungraded** when the correctness judge is unavailable
  or disabled. Diagnostic similarity and the captured patch are retained for
  retries. Patch capture uses private Git configuration and an isolated index
  ([#221](https://github.com/huggingface/Repo2RLEnv/pull/221)).
- Runtime grading preserves failures across duplicate test records, rejects
  verifier process failures, and restores test files individually before applying
  hidden tests. An unparseable log cannot earn a passing reward when an F2P oracle
  exists; oracle checks also reject summaries containing test errors
  ([#220](https://github.com/huggingface/Repo2RLEnv/pull/220),
  [#221](https://github.com/huggingface/Repo2RLEnv/pull/221)).
- Pytest grading restores `conftest.py` and dedicated test configuration from the
  base revision. Changes to pytest settings in shared configuration leave the
  evaluation ungraded while preserving unrelated settings
  ([#212](https://github.com/huggingface/Repo2RLEnv/pull/212)).
- Harbor **0.25.0** support updates the offline and Modal adapters, including
  fractional CPU accounting
  ([#228](https://github.com/huggingface/Repo2RLEnv/pull/228)).
- The tested lock selects LiteLLM **1.106.6**, OpenAI **2.54.0** and Hugging Face Hub
  **1.33.0**. LiteLLM 1.106.6 is now the minimum; compromised version 1.107.0 remains
  excluded. Real SDK tests against local HTTP servers cover completions, Responses
  tool calls, usage accounting, authentication errors and pinned Hub downloads.
  OpenAI 3 and Hub 2 remain deferred until stable LiteLLM compatibility is available
  ([#229](https://github.com/huggingface/Repo2RLEnv/pull/229),
  [#230](https://github.com/huggingface/Repo2RLEnv/pull/230)).

Also updates Python dependencies, coding-agent runtimes, documentation tooling and
pinned GitHub Actions. Repository-only transitive constraints and overrides do not
propagate to downstream wheel installations; see
[dependency maintenance](https://github.com/huggingface/Repo2RLEnv/blob/main/CONTRIBUTING.md#dependencies).
In particular, LiteLLM's `filelock<4` bound makes ordinary installs select a
vulnerable filelock release. Use the
[documented security override](../installation.mdx#filelock-security-override)
or the locked checkout to install patched filelock 4.2.1 or later.

Upgrade to `repo2rlenv==0.9.5` using that installation guidance, adding the extras
your pipeline needs. Rebuild runtime wheels used by remote
workers, and rerun `repo2rlenv tasksmith install-runtime` for coding-agent updates.
Python 3.12–3.14 remain supported.

Existing datasets are unchanged. Regenerate affected tasks and rerun baseline and
oracle checks to adopt the verifier fixes. These safeguards do not provide full
isolation from malicious code running inside the grading container. The combined
pre-release suite passed 2,384 tests with four opt-in live tests skipped; SDK
contract checks used local servers, with no paid provider or sandbox validation.

## v0.9.4: Task quality review and runtime fixes

Released October 23, 2026.

Adds opt-in, evidence-backed task review with structured findings, bounded
reviewer evaluation and prompt optimization. Reviewers can examine task bundles
and rollout evidence; budgets and recorded evidence constrain evaluation and
repair. Review results do not automatically promote a task to accepted status.
See the [quality guide](../concepts/quality.mdx) and
[RFC 0033](../rfcs/0033-evidence-based-quality-review.md)
([#194](https://github.com/huggingface/Repo2RLEnv/pull/194)).

Runtime and portability fixes include:

- Harbor **0.24.0**, with corresponding offline Docker and metered Modal adapter
  changes. Both profiles reject SSH streaming; native Modal retains offline
  allocation and bounded budget accounting
  ([#207](https://github.com/huggingface/Repo2RLEnv/pull/207)).
- Bounded author-process cleanup on Windows and POSIX that preserves the original
  failure and removes temporary runner configuration. Native Windows CI exercises
  descendant cleanup on Python 3.12, 3.13 and 3.14
  ([#166](https://github.com/huggingface/Repo2RLEnv/pull/166)).
- Explicit executable intent in task manifests, so bundle identity and inspection
  work on Windows. The opt-in migration for older PR-diff tasks repairs oracle
  isolation using exclusive temporary files
  ([#158](https://github.com/huggingface/Repo2RLEnv/pull/158),
  [#157](https://github.com/huggingface/Repo2RLEnv/pull/157)).
- Test parsing and selection fixes for unittest/Django, cargo-nextest, Jest project
  names and `.mts` files, JSX/TSX/module-JavaScript tests, `py.test`, and Mocha's spec
  reporter. The linked-issue filter is enforced when explicitly requested, while
  preserving the previous default behavior
  ([#168](https://github.com/huggingface/Repo2RLEnv/pull/168),
  [#184](https://github.com/huggingface/Repo2RLEnv/pull/184),
  [#183](https://github.com/huggingface/Repo2RLEnv/pull/183),
  [#191](https://github.com/huggingface/Repo2RLEnv/pull/191),
  [#200](https://github.com/huggingface/Repo2RLEnv/pull/200),
  [#189](https://github.com/huggingface/Repo2RLEnv/pull/189),
  [#185](https://github.com/huggingface/Repo2RLEnv/pull/185)).

Security maintenance excludes LiteLLM 1.107.0 and updates Python dependencies,
coding-agent runtimes, nested Zod dependencies, documentation tooling and pinned
GitHub Actions. The OpenAI 3.x and Hugging Face Hub 2.x upgrades remain deferred
because the latest stable LiteLLM requires their previous major versions
([#202](https://github.com/huggingface/Repo2RLEnv/pull/202),
[#213](https://github.com/huggingface/Repo2RLEnv/pull/213)).

Upgrade with `pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.4`,
adding the extras your pipeline needs. Rebuild runtime wheels used by remote
workers, and rerun `repo2rlenv tasksmith install-runtime` to install the updated
coding-agent dependencies. Python 3.12–3.14 remain supported; full research
generation still requires Linux, macOS or WSL.

Existing generated datasets and acceptance labels are unchanged. To adopt parser
or verifier changes, regenerate affected tasks and rerun their baseline/oracle
checks before publishing a new dataset revision. Historical reports retain their
original package and Harbor versions. The combined pre-release suite passed
2,330 tests with four opt-in live tests skipped; no paid cloud validation was run
for this release.

## v0.9.3: FrontierSmith optimization synthesis

Released September 29, 2026.

Adds the experimental `optimization_synth / frontiersmith` recipe: original seed
problems become standalone Harbor optimization tasks with deterministic continuous
rewards. OpenAI authors and reviews formulations, independent solution samples,
and private test infrastructure; Daytona runs construction checks and optional
blind rollouts. Bounded repair and durable API receipts retain uncertain-call
reservations without blindly redispatching requests.

The local collection contains **100 tasks across 20 problem families**, selected
from 153 candidate attempts (65.4% yield). All passed construction checks; blind
rollouts completed with fully feasible solutions on 21 of 24 tested tasks, with
three command timeouts. All tasks remain `unverified`, stage `construction`;
sampled references are not proven optima. Accounted generation, review and compute
cost was $68.42, with $0.67 reserved for unresolved API responses. These are
estimates, not reconciled invoices. The task collection remains local and is not
included in the package or published to the Hub.

The [pipeline guide](../pipelines/frontiersmith.md) includes diagrams, prompt
contracts, costs and validation limits. [RFC 0032](../rfcs/0032-frontiersmith-recipe.md)
records the differences from FrontierSmith: this is a credited, independent
Python adaptation, not the withheld upstream orchestrator or a reproduction of
its training results. No upstream research package is required.

Also includes runtime fixes for Mocha spec-reporter parsing
([#162](https://github.com/huggingface/Repo2RLEnv/pull/162)) and validation of test
output written to stderr ([#164](https://github.com/huggingface/Repo2RLEnv/pull/164)),
plus the setup-uv workflow update
([#169](https://github.com/huggingface/Repo2RLEnv/pull/169)). Existing generated
datasets are unchanged; regenerate affected runtime tasks and rerun their
baseline/oracle checks to adopt the parser fixes.

Upgrade with `pip install --upgrade repo2rlenv==0.9.3`, adding the extras your
pipeline needs. Python 3.12–3.14 remain supported; use Linux, macOS or WSL for
research generation. The shared fixed-success-reward quality loop does not yet
provide full acceptance for continuous optimization tasks.

## v0.9.2: CodeMidas and runtime correctness

Released September 26, 2026.

Adds the experimental `codemidas` recipe under `repo_reconstruct`: reconstruct
existing functionality from pinned GitHub source or inline Stack v3 repository
rows, using Daytona execution and GPT-6 Luna/Sol authoring and review. Outputs are
standard Harbor tasks with deterministic verifiers. Includes source provenance,
bounded repairs, independent rollout review, difficulty screening, and portable
JSON release evidence. [RFC 0031](../rfcs/0031-codemidas-recipe.md) and the
[pipeline guide](../pipelines/codemidas.md) document the method and full prompts.

The 100-task local collection passed 400 oracle and 200 failing-baseline controls.
All tasks retain blocked labels because adversarial checks could not run; no
full-method acceptance is claimed. Sol solved 94 tasks at least once across four
attempts each. The collection remains unpublished. See the [dataset audit and
release notes](codemidas.md) for sources, difficulty, costs and limitations.

This release also includes fixes merged since 0.9.1:

- PR-diff tasks deliver the oracle and verifier through Harbor's private mounts,
  keeping reference artifacts out of learner images ([#145](https://github.com/huggingface/Repo2RLEnv/pull/145)).
  Diff normalization ignores Git extended headers and mode-only lines
  ([#137](https://github.com/huggingface/Repo2RLEnv/pull/137)); the judge supports
  OpenAI-compatible endpoints ([#135](https://github.com/huggingface/Repo2RLEnv/pull/135)).
- Runtime test parsing handles Go subtests, verbose Vitest, pytest-xdist output,
  and Rust should-panic/doctest results ([#127](https://github.com/huggingface/Repo2RLEnv/pull/127),
  [#143](https://github.com/huggingface/Repo2RLEnv/pull/143),
  [#151](https://github.com/huggingface/Repo2RLEnv/pull/151),
  [#139](https://github.com/huggingface/Repo2RLEnv/pull/139)).
- Source links and forge blocking respect the repository's source host
  ([#133](https://github.com/huggingface/Repo2RLEnv/pull/133),
  [#153](https://github.com/huggingface/Repo2RLEnv/pull/153)). Windows fixes cover
  ownership changes and CRLF patch application; TMax reads UTF-8 explicitly
  ([#136](https://github.com/huggingface/Repo2RLEnv/pull/136),
  [#141](https://github.com/huggingface/Repo2RLEnv/pull/141)).
- Dependency and workflow updates include the patched AnyIO minimum, coding-agent
  runtime updates and tighter GitHub Actions permissions
  ([#154](https://github.com/huggingface/Repo2RLEnv/pull/154),
  [#147](https://github.com/huggingface/Repo2RLEnv/pull/147),
  [#131](https://github.com/huggingface/Repo2RLEnv/pull/131),
  [#159](https://github.com/huggingface/Repo2RLEnv/pull/159)).

Upgrade with `pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.2`,
adding your required extras. Python 3.12–3.14 remain supported. Examples point to
the 0.9.2 runtime wheel. Existing generated datasets are not rewritten: to adopt
changed verifier, parser or image behavior, regenerate affected tasks and rerun
baseline/oracle checks before publishing a new dataset revision. Full native
Windows research-pipeline execution remains unsupported; use Linux, macOS or WSL.

## v0.9.1: Windows CLI startup and release checks

Released September 15, 2026.

Fixes the Windows CLI crash introduced in 0.9.0: even `--version` and `--help`
previously failed while importing the POSIX-only `fcntl` module. A shared
standard-library lock now uses `flock` on POSIX and byte-range locking on
Windows, preserving exclusive controller ownership and the blocking history
checkout lock. Thanks to KNambiarDJsc for the report and initial fix
([#128](https://github.com/huggingface/Repo2RLEnv/issues/128),
[#129](https://github.com/huggingface/Repo2RLEnv/pull/129)).

CI and publication now require fresh Windows wheel checks on Python 3.12–3.14:
CLI startup, recipe discovery, native UTF-8 task emission/static validation and
real process-lock contention. Full native Windows Tasksmith, research-recipe
and quality-controller execution remains unsupported; use Linux, macOS or WSL.
The remaining artifact-permission and process-cleanup work is tracked in
[#130](https://github.com/huggingface/Repo2RLEnv/issues/130).

This release also includes the Python, documentation/build-tool and Pi/OpenCode
runtime dependency updates merged after 0.9.0. Upgrade with
`pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.1`, including any
extras your pipeline needs. The Windows CLI/locking fix does not require changes
to existing generated datasets. Versioned examples use the 0.9.1 runtime wheel.

## v0.9.0: Tasksmith and owned generation recipes

Released September 15, 2026.

Tasksmith and 14 research-inspired generation recipes now ship alongside the
six native pipelines. Tasksmith uses LangGraph with Pi or OpenCode to investigate
a merged PR, bootstrap its repository, design a task and private verifier, and
run bounded review and repair. CPU execution supports Daytona and Modal; the
implemented GPU route uses Modal L4 GPUs. Tasksmith and the recipes remain
experimental; their current scope is documented in the [pipeline guide](../pipelines/index.mdx).

The owned recipes cover repository mutation, PR and commit mining, function
reconstruction, terminal synthesis, task evolution, environment repair and
reasoning instances. CLI discovery exposes each method's options and source
provenance. Campaigns record budgets, resumable work and execution evidence;
the shared quality loop reviews Harbor bundles and learner traces and writes
explicit evaluation labels. Generation alone does not establish task quality.

The README now provides a shorter quickstart and complete route table. Detailed
guides document stage diagrams, exact prompts, dataset validation scope and
measured yield and costs. Versioned examples point to the 0.9.0 runtime wheel.

Python 3.12–3.14 remain supported. To upgrade an existing environment, use
`pip install --upgrade --upgrade-strategy eager repo2rlenv==0.9.0`, adding any
extras your pipeline needs.

Dependency maintenance updates the locked HTTP clients and LiteLLM to patched
versions, with security minimums for direct dependencies and transitive lock
constraints. Existing pip environments should upgrade transitive dependencies
as well; uv constraints are not included in wheel metadata. Dependabot now tracks
the Python and coding-agent locks alongside GitHub Actions.

Native generation preserves parametrized pytest IDs containing spaces in both
test discovery and the copied runtime verifier. GitLab tasks use the source host
for clone URLs and commit references. Hub publishing accepts both flat datasets
and `tasks/<id>` layouts, and Windows generation uses portable paths and explicit
UTF-8 output.

`validate --deep` checks task assets and metadata without running a sandbox.
`--oracle` also checks reference-solution assets; named recipes can provide a
solve script without a patch. These checks do not establish oracle success or
task quality. Use Harbor execution and the quality workflow for that evidence.

Generated datasets retain the code they were emitted with. Updating the package
does not replace existing `tests/verifier.py` files or repair saved F2P/P2P lists.
For an affected dataset, recover complete test IDs from the original test results,
update the verifier, and rerun baseline and oracle checks before publishing a new
revision. Metadata-only reference corrections do not change rewards; clone-URL
corrections need a new image build. Preserve earlier dataset revisions and keep
validation claims tied to the revision actually tested.

`generate` and `bootstrap` now accept `--llm-endpoint` and `--llm-key-env`.
Keyless self-hosted providers can use LiteLLM's native credential handling.

Existing configurations with a custom `llm.endpoint` must explicitly name
`llm.api_key_env` to send a hosted provider's default key there. For example,
an authenticated OpenAI-compatible gateway that previously used `OPENAI_API_KEY`
implicitly now needs `--llm-key-env OPENAI_API_KEY` or
`llm.api_key_env: OPENAI_API_KEY`. The CLI warns when that default key is set
but withheld. An explicitly named, unset key variable now raises an error
instead of falling back to a different key. Default hosted endpoints are unchanged.

---

## v0.1.0: first release

`pr_diff` (originally `pr_mining_lite`) + HF Hub publish + diff-similarity
reward.

## v0.2: bootstrap

Merged into `main` (not separately released): bootstrap phase, Rich UI module,
cost tracking, content-addressed cache keyed on bootstrap options.

## v0.3.0: sandbox verification

`pr_runtime` (sandbox-verified PR mining) + auto-trigger bootstrap from
`generate` + structural quality filters + targeted test invocation + CI/CD
(ruff + matrix tests + release workflow).

## v0.4.0: polyglot + Harbor compliance

Polyglot log parsers (Go / Cargo / Jest) + Harbor end-to-end compliance fixes:
`task.name` format, `solve.sh` shim, `/logs/verifier/reward.txt`, PATH prelude
for non-Python toolchains, defensive git install.

## v0.5.0: commit-level mining

`pr_stream` (continuous PR mining with watermark state) + `commit_runtime`
(commit-level mining, SWE-GEN style). Both Harbor-verified.

`pr_stream` was **removed in v0.8.3** as scope-creep: `pr_runtime` handles the
same niche on its own.

## v0.6.0: first LLM-synthesized pipelines

`mutation_bugs` (procedural AST bug injection, inspired by SWE-smith) +
`code_instruct` (repo-anchored OSS-Instruct with executable verifiers, inspired
by Magicoder). Both Harbor-verified on `pallets/click` (mean reward 1.000).

## v0.7.0: function-level synthesis + CVEs

`equivalence_tests` (R2E-style function-level synthesis: extract a real
function, LLM writes an equivalence test against a `reference_<name>` oracle,
gold patch fills the candidate) + `cve_patches` (OSV-driven CVE → fix-commit
pipeline, reuses the `pr_runtime` validation harness). Both Harbor-verified.

## v0.8.0: refactor mining

`refactor_synthesis` (Python-native rename-refactor mining, dropping the
v1.0-planned JVM RefactoringMiner dependency; commit-message regex + diff
verification + multi-criteria structural+behavioral verifier). Harbor-verified
on `pallets/click` (mean reward 1.000).

## v0.8.3: pipeline audit

**Removed `mutation_bugs` + `refactor_synthesis`.** Both were binary-reward,
Python-only, and the lowest-signal pipelines in the set: synthetic AST bugs are
unrealistic, and renames are a near-no-op RL target. `pr_stream` removed in the
same pass.

Shared helpers (`make_unified_diff`, `build_binary_eval_script`) moved from
`mutation_bugs.py` into `pipelines/_eval_script.py`.

## v0.8.4: input sources + GitLab

Input-source abstraction (GitHub / GitLab / local, capability-gated) + GitLab MR
mining for `pr_diff` / `pr_runtime` (#62) + **`commit_runtime` promoted to
stable**.

`commit_runtime` gained LLM-synthesized leak-free instructions
(`synthesize_with_llm`, default on) + a `max_pass_to_pass` cap. Audit went
33% → 100% clean; Opus solves the sampled tasks (4/4 genuine). Reference
dataset: `…commit-runtime-test` (100 envs).

## Anti-contamination pass (PR #69)

Sandbox-verified tasks were gameable: an agent could fetch the published fix
(and the hidden tests) for the repo it was asked to fix. Now baked into the
emitter for **every** task via `pipelines/_env_guard.py`:

- **git-history scrub:** strip the repo to `base_commit`: remove `origin`,
  prune future refs/commits, gc.
- **egress guard:** `environment/docker-compose.yaml` blackholes PyPI + GitHub
  hosts so `pip download` / `git fetch` / web-fetch fail. Model API and agent
  install stay up.

Also in this pass:

- `cve_patches` ships a **graded F2P/P2P verifier** (was binary whole-suite,
  which scored the gold patch 0.0 on unrelated suite failures).
- A **leak-stripped instruction** for `cve_patches`.
- **Agentic PoC-test synthesis** (`_poc_agent.py`): an LLM with shell access in
  the vulnerable sandbox writes a regression test for no-test CVEs.
- `bootstrap` re-bootstraps when a cache hit points at an evicted image.

Reference dataset `…-cve-patches` (19 verified envs).

**The principle: the environment enforces, the prompt never asks.**

## v0.8.6: `code_instruct` self-improvement

The v0.6 prompt explicitly *forbade* using repo APIs, producing generic
Codeforces-lite tasks (baseline audit: mean repo-anchoring 1.4/5; zero of 20
tasks imported the target package).

Reoriented around genuine repo anchoring with four post-synthesis gates in
`_oss_instruct.py` (`check_repo_anchoring`, `check_symbol_collision`,
`check_test_strength`, `task_fingerprints`), plus `max_attempts_per_seed`
retries (default 1 → 3). Post-fix audit: RA = 4.95, TR = 4.95, zero scores ≤ 2.

Multi-agent validation (claude-code + Sonnet 4.6, codex + GPT-5.3-Codex,
openhands-sdk + Qwen3.6-35B via HF Router) surfaced a second bug: all three
models correctly implemented the requested logic but wrote to natural filenames
(`ranged_float.py`, `fetcher.py`), failing pytest `from task_module import ...`
collection with `ModuleNotFoundError`. Fix: append a `task_module.py`
delivery-contract paragraph to the emitted `instruction.md`. Solve rate
40% → 80% at fixed dataset size.

Reference dataset `…-code-instruct` (100 envs across 5 Python repos), the first
published dataset for this pipeline. `code_instruct` stays **experimental**
pending graded reward + polyglot support.

## v0.8.7: `equivalence_tests` self-improvement

The v0.7 pipeline had a full-source-in-instruction leak **and** a 97% Stage-B
failure rate on click. Root cause: extracted functions referenced repo-internal
types (`Argument`, `FC`) that don't exist in the standalone `task_module.py`, so
the import crashed before pytest reached the LLM's assertions.

Landed: leak-free instruction (`signature_only_source`), annotation-strip at
bake time (`strip_annotations`), scope-aware purity + self-containment filter in
the extractor (`_references_only_safe_names`), `is_module_importable` pre-flight,
recursion-safe rename (`rename_function_ast`), feedback-driven retry
(`max_attempts_per_function` default 1 → 3, documented but not previously
wired), test-strength gate (`check_equivalence_test_strength`), task dedup
(`_equivalence_fingerprint`), a sharper prompt, `.debug_skips` dumps, and
`all_tests_passed` moved to the shared `_eval_script.py`.

**Reference dataset deferred.** The 5-repo click/flask/requests/attrs/starlette
survey yielded only ~8 pure candidates combined. Framework-heavy repos are
structurally weak fits for equivalence testing. v0.8.7 is pipeline-hardening
only; the dataset ships once we survey utility-heavy libs (packaging,
itsdangerous, markupsafe, dateutil, …). `equivalence_tests` stays
**experimental**.

## v0.8.8: docs site

Version bump + docs site published, Google Search Console verification, README
pointed at the live site, `scripts/` untracked.

## In progress: `pr_to_env` (RFC 0007)

Designed, not yet on `main`. The **import-shape** sibling of `pr_runtime`:
consumes an explicit list of curated PR URLs rather than mining a repo's
history. One URL → one Harbor task, or fail closed with a per-URL reason. Same
task shape, same graded F2P/P2P verifier, same anti-contamination guards; the
reused machinery is imported verbatim from `pr_runtime.py`.

Ships with a 12-gate quality layer (M3) landing across milestones M1–M4; the
gate list lives in RFC 0007.

## Planned

- `env_setup` (RFC 0008): Repo2Run / SetupBench-style. The agent makes a bare
  repo's tests run green.
- `test_synthesis` (RFC 0009): SWE-Flow-style TDD.
- `issue_runtime` (RFC 0010).
- Graded rewards for the binary synthesis pipelines.
- LLM-judged QA gate.
