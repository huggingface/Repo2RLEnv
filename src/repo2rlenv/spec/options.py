"""Per-pipeline options (the "kwargs" each pipeline accepts)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repo2rlenv.spec.programgen_options import ProgramGenOptions
from repo2rlenv.spec.recipe_options import (
    CodeMidasOptions,
    DataArcOptions,
    EnvironmentRepairOptions,
    FrontierSmithOptions,
    PRRecipeOptions,
    R2EGymOptions,
    R2EOptions,
    ReconstructionOptions,
    RecordingReconstructionOptions,
    ScalerOptions,
    SWENextOptions,
    SWESmithOptions,
    TaskEvolutionOptions,
    TerminalSynthesisOptions,
)


class _BaseOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PRChainOptions(_BaseOptions):
    checkout: Path
    numbers: list[int] = Field(min_length=2, max_length=6)


class PRRuntimeOptions(_BaseOptions):
    """Sandbox-verified PR mining: clones, applies diff, runs tests in bootstrap image.

    The pipeline runs each candidate PR's tests inside the bootstrap container
    twice — once with only `test_patch` applied (to capture which tests fail
    pre-fix), and once with both `test_patch` and the gold `patch` applied
    (to confirm which now pass). Tests that transition fail→pass become the
    `FAIL_TO_PASS` oracle; tests that pass both times become `PASS_TO_PASS`
    regression guards. See docs/pipelines/pr_runtime.md.
    """

    chain: PRChainOptions | None = None

    # --- Mining (mirrors PRDiffOptions where overlap exists) ---
    limit: int = 50
    since: date | None = None
    until: date | None = None
    state: Literal["merged"] = "merged"
    skip_drafts: bool = True
    require_linked_issue: bool = False  # `False` to preserve historical behaviour; see https://github.com/huggingface/Repo2RLEnv/pull/185
    languages: list[str] = ["python"]

    # --- Validation ---
    require_fail_to_pass: bool = True  # skip PRs whose F2P set is empty after validation
    min_fail_to_pass: int = 1
    validation_timeout_sec: int = 600  # per-PR cap on the two test runs
    skip_validation: bool = False  # emit candidates without F2P/P2P (debug / fast iteration)
    # Run each validation stage in a new container from a snapshot of the prepared
    # sandbox, so nothing one stage leaves behind reaches the next.
    fresh_validation_stages: bool = False
    # Largest source diff the grader rebuilds from the agent's tree; larger is
    # graded 0 (`submission_too_large`). None keeps the grader's 16 MiB. Raise
    # it for repositories that commit large generated files.
    max_submission_bytes: int | None = Field(default=None, ge=1)
    # Hidden tests that don't compile at the base commit call names only the gold
    # patch defines. "describe" (Go only) lists the minimum declarations they need
    # in the instruction, when they can be derived with certainty; "ignore" leaves
    # the instruction as it is. See docs/pipelines/pr_runtime.md.
    test_interface: Literal["ignore", "describe"] = "ignore"

    # --- Quality (SWE-bench Lite-style sampling) ---
    lite_filter: bool = False
    max_source_files_per_pr: int = 50  # PRs touching >N source files are excluded
    min_problem_statement_words: int = 0  # Lite ≈ 40

    # --- Structural filters (cheap, applied before validation) ---
    require_new_test_funcs: bool = True  # test_patch must add ≥1 new test func/class
    skip_ci_only: bool = True  # auto-skip when source patch is 100% under .github/

    # --- Tests ---
    # Replace the test commands the bootstrap agent recorded, for a suite that
    # needs flags the agent would not guess (build tags, a module directory).
    test_cmds: list[str] = []

    # --- Resume (`generate --resume`) ---
    # Skip candidates the journal beside the output directory (<out>.journal.json)
    # already settled with the same settings. Errors are always retried;
    # retry_skipped also retries skips, e.g. no_fail_to_pass on a flaky repository.
    resume: bool = False
    retry_skipped: bool = False


class PRDiffOptions(_BaseOptions):
    """SWE-RL-style PR mining with a Harbor-runnable diff-similarity verifier.

    Each emitted task includes an environment/Dockerfile (python:3.12-slim +
    git + the repo checked out at base_commit + the oracle diff baked in)
    and a tests/test.sh that captures the agent's edits via `git diff` and
    scores them against the oracle using SWE-RL-style sequence similarity
    (mirrors `repo2rlenv.reward.calculate_diff_similarity_reward`). The
    Dockerfile is intentionally minimal — no LLM bootstrap — so cells stay
    cheap.
    """

    limit: int = 50
    since: date | None = None
    until: date | None = None
    state: Literal["merged", "all"] = "merged"
    context_window_loc: int = 200
    diff_format: Literal["unified", "search_replace"] = "unified"
    max_files_per_pr: int = 5
    skip_drafts: bool = True
    # Emit environment/Dockerfile + tests/test.sh so the task is a fully
    # Harbor-runnable env. Default on. Set False to fall back to the
    # v0.8.1 text-only output (just instruction.md + solution/patch.diff)
    # for training pipelines that compute the reward externally.
    emit_harbor_env: bool = True
    # Minimum number of +/- lines in the oracle diff to accept as a task.
    # Below this is too trivial to be a meaningful RL signal — typically
    # a one-character typo fix or a doc tweak.
    min_loc_changed: int = 3


class CommitRuntimeOptions(_BaseOptions):
    """Commit-level mining (R2E-Gym SWE-GEN style).

    Walks `git log` instead of `gh pr list`. Same validation harness as
    `pr_runtime` once we have a (patch, test_patch, base_commit) tuple.
    Commits are noisier than PRs — we filter aggressively at the file +
    message level before running the (expensive) validation harness.
    """

    # --- Mining ---
    limit: int = 50
    since: date | None = None
    until: date | None = None
    branch: str = "HEAD"
    clone_depth: int = 200  # deeper than bootstrap's depth=1 so git log can walk

    # --- Filters (cheap, applied before validation) ---
    skip_merge_commits: bool = True
    min_message_words: int = 5  # drop "wip", "fmt", "typo" etc.
    max_source_files_per_commit: int = 10
    exclude_authors: list[str] = []  # e.g. ["dependabot[bot]@users.noreply.github.com"]
    require_new_test_funcs: bool = True  # test_patch must add ≥1 new test func
    skip_ci_only: bool = True

    # --- Validation (mirrors PRRuntimeOptions) ---
    require_fail_to_pass: bool = True
    min_fail_to_pass: int = 1
    validation_timeout_sec: int = 600
    skip_validation: bool = False
    # Replace the test commands the bootstrap agent recorded, for a suite that
    # needs flags the agent would not guess (build tags, a module directory).
    test_cmds: list[str] = []
    # Largest source diff the grader rebuilds from the agent's tree; larger is
    # graded 0 (`submission_too_large`). None keeps the grader's 16 MiB.
    max_submission_bytes: int | None = Field(default=None, ge=1)
    # Cap PASS_TO_PASS regression set: whole-suite P2P (100s of tests) inflates
    # flakiness + runtime. Keep a bounded, still-meaningful guard. 0 = no cap.
    max_pass_to_pass: int = 50

    # --- Resume (`generate --resume`) ---
    # Skip candidates the journal beside the output directory (<out>.journal.json)
    # already settled with the same settings. Errors are always retried;
    # retry_skipped also retries skips, e.g. no_fail_to_pass on a flaky repository.
    resume: bool = False
    retry_skipped: bool = False

    # --- Instruction synthesis ---
    # Default ON: rewrite the commit/issue into a clean, leak-free, symptom-
    # focused problem statement. Raw commit messages either leak the solution
    # (changelog bullets) or are too thin (title-only) — both hurt solvability.
    synthesize_with_llm: bool = True
    # Low floor: with synthesis ON the LLM expands terse commits, so we only
    # need *some* signal. 20 starved terse-commit repos (Rust crates, many Go);
    # 8 keeps near-empty/title-only out while letting synthesis do the rest.
    min_problem_statement_words: int = 8
    llm_temperature: float = 0.3
    max_llm_tokens: int = 1024


class CodeInstructOptions(_BaseOptions):
    """Magicoder-OSS-Instruct-style, anchored to a target repo + verified by execution.

    Samples a seed snippet from the repo, asks the LLM for a self-contained
    coding task (problem statement + pytest test + oracle solution), then
    verifies in the bootstrap container: the test must FAIL on HEAD and PASS
    once the oracle solution is applied. Failures are skipped.

    See docs/pipelines/code_instruct.md.
    """

    # --- Sampling ---
    limit: int = 50
    seed_min_loc: int = 30
    seed_max_loc: int = 200
    file_glob: str = "**/*.py"
    exclude_glob: list[str] = [
        "tests/**",
        "test_**",
        "**/test_*.py",
        "**/*_test.py",
        "docs/**",
        "examples/**",
        "**/__init__.py",
    ]
    seed: int | None = None
    # Repo-anchoring, symbol-collision, and test-strength gates reject a lot
    # of the LLM's first drafts; give it a few tries per seed before moving on.
    max_attempts_per_seed: int = 3

    # --- LLM ---
    llm_temperature: float = 0.7
    max_llm_tokens: int = 2048

    # --- Verification ---
    require_test_fails_without_oracle: bool = True
    require_test_passes_with_oracle: bool = True
    validation_timeout_sec: int = 180
    skip_validation: bool = False

    # --- Decontamination ---
    skip_decontamination: bool = False


class CVEPatchesOptions(_BaseOptions):
    """Map OSV vulnerability records to fixing commits in the target repo.

    For each vuln returned by OSV's `/v1/query`, find a `references[]` URL
    pointing at `github.com/<owner>/<repo>/commit/<sha>`, fetch that
    commit's diff, split into source/test patches, and emit a Harbor task
    whose verifier mirrors `commit_runtime` (F2P/P2P validation when a
    test_patch is present; emission-only otherwise).

    See docs/pipelines/cve_patches.md.
    """

    # --- OSV discovery ---
    osv_ecosystem: str | None = None  # "PyPI" / "npm" / "crates.io" / ... (None ⇒ auto-guess)
    osv_package: str | None = None  # package name (None ⇒ use repo name)
    min_severity: Literal["low", "medium", "moderate", "high", "critical"] = "low"

    # --- Output cap ---
    limit: int = 50

    # --- Validation (mirrors PRRuntimeOptions) ---
    # Default ON: CVE fixes rarely ship a regression test, so an LLM synthesizes
    # a PoC test that must FAIL on the pre-fix code and PASS on the post-fix code
    # (real F2P oracle). Without this, no-test CVEs emit a 0-reward dead env.
    synthesize_poc_test: bool = True
    poc_agent: bool = True  # agentic synth (shell in the sandbox) vs one-shot prompt
    poc_agent_max_spend_usd: float = 1.5  # per-CVE budget for the agentic synthesizer
    poc_max_attempts: int = 2  # one-shot mode: retry a bad PoC generation this many times
    require_fail_to_pass: bool = True  # with PoC synthesis we demand a real oracle
    min_fail_to_pass: int = 1
    max_pass_to_pass: int = 50  # cap regression set (bounds flaky-reward + runtime)
    validation_timeout_sec: int = 600
    skip_validation: bool = False
    llm_temperature: float = 0.3
    max_llm_tokens: int = 4096  # PoC test files can be long; raise via --pipeline-opt if needed

    # --- Structural filters ---
    require_new_test_funcs: bool = False  # security commits often DON'T add new tests
    max_source_files_per_fix: int = 50


class EquivalenceTestsOptions(_BaseOptions):
    """R2E-style function-level equivalence-test synthesis.

    Extracts module-level Python functions from the target repo, asks the
    LLM to write a pytest test that calls both `<name>` (candidate, stubbed
    in env) and `reference_<name>` (frozen oracle) with crafted inputs and
    asserts outputs match. Verifies in-sandbox: the test must FAIL when
    `<name>` is stubbed and PASS when `<name>` is the original.

    See docs/pipelines/equivalence_tests.md.
    """

    # --- Discovery ---
    limit: int = 50
    min_loc: int = 5  # min lines in function body
    max_loc: int = 60  # max lines in function body
    file_glob: str = "**/*.py"
    exclude_glob: list[str] = [
        "tests/**",
        "test_**",
        "**/test_*.py",
        "**/*_test.py",
        "**/conftest.py",
        "docs/**",
        "examples/**",
        "**/__init__.py",
        "**/setup.py",
    ]
    seed: int | None = None
    # Now that the run loop actually retries (v0.8.7), a higher default is safe.
    # Empirically pre-v0.8.7 pipeline had ~3% Stage-B pass on click's 32 candidates;
    # bumping attempts pushes yield to the same range as code_instruct (60–90%).
    max_attempts_per_function: int = 3

    # --- LLM ---
    llm_temperature: float = 0.5  # lower than code_instruct — we want stable tests
    max_llm_tokens: int = 1500

    # --- Verification ---
    require_test_fails_with_stub: bool = True
    require_test_passes_with_oracle: bool = True
    validation_timeout_sec: int = 90
    skip_validation: bool = False


class TrajectoryOptions(_BaseOptions):
    """Agent trajectories -> verified tasks, one task family at a time.

    Families: repair (a failing check the agent fixed; no LLM), build and extend (LLM-written
    hidden tests, calibrated with mutants), qa (questions answered from HF dataset files).

    See docs/pipelines/trajectory_to_env.md.
    """

    families: list[Literal["repair", "build", "extend", "qa"]] = ["repair"]
    limit: int | None = None  # only the first N trajectories
    jobs: int = 4  # trajectories processed in parallel
    scan: bool = True  # atif-scan gate (passes everything through when atif-scan isn't installed)
    propose_only: bool = False  # only make the LLM calls (filling the cache), no Docker
    platform: str = "linux/amd64"  # image platform; "native" builds for the host (faster locally)
    # Reasoning models count their thinking against this: too small a budget ends in an empty answer.
    max_llm_tokens: int = 32000
    reasoning_effort: Literal["low", "medium", "high"] | None = None  # sent only when set
    llm_cache_dir: Path = Path("workspace/cache/trajectory_to_env/llm")  # reruns replay from here
    container_memory: str = "4g"  # memory cap for every trial container
    # LLM spend cap for the run, in USD; 0 or None is unlimited. `generate --max-spend-usd` sets it.
    max_llm_spend_usd: float | None = 5.0

    @field_validator("families", mode="before")
    @classmethod
    def split_families(cls, value):
        return value.split(",") if isinstance(value, str) else value

    @field_validator("max_llm_spend_usd")
    @classmethod
    def zero_is_unlimited(cls, value):
        return value if value else None


OPTIONS_REGISTRY: dict[str, type[BaseModel]] = {
    "pr_runtime": PRRuntimeOptions,
    "pr_diff": PRDiffOptions,
    "commit_runtime": CommitRuntimeOptions,
    "code_instruct": CodeInstructOptions,
    "equivalence_tests": EquivalenceTestsOptions,
    "cve_patches": CVEPatchesOptions,
    "repo_mutate": SWESmithOptions,
    "repo_reconstruct": ReconstructionOptions,
    "pr_to_env": PRRecipeOptions,
    "terminal_synth": TerminalSynthesisOptions,
    "terminal_reconstruct": RecordingReconstructionOptions,
    "env_repair": EnvironmentRepairOptions,
    "task_evolve": TaskEvolutionOptions,
    "trajectory_to_env": TrajectoryOptions,
}


RECIPE_OPTIONS_REGISTRY: dict[str, type[BaseModel]] = {
    "programgen": ProgramGenOptions,
    "frontiersmith": FrontierSmithOptions,
    "codemidas": CodeMidasOptions,
    "scaler": ScalerOptions,
    "r2e": R2EOptions,
    "dataarc": DataArcOptions,
    "swe_next": SWENextOptions,
    "r2e_gym": R2EGymOptions,
}


def parse_options(pipeline_name: str, raw: dict, *, recipe: str = "native") -> BaseModel:
    cls = RECIPE_OPTIONS_REGISTRY.get(recipe) or OPTIONS_REGISTRY.get(pipeline_name)
    if cls is None:
        raise ValueError(
            f"pipeline {pipeline_name!r} has no Options registered "
            f"(known: {sorted(OPTIONS_REGISTRY)})"
        )
    return cls.model_validate(raw)
