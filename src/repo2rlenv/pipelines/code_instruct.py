"""OSS-Instruct-style coding tasks, anchored to a target repo + verified by execution.

For each emitted task:

  1. Sample a seed snippet from the target repo (Python file, 30-200 LOC)
  2. Ask the LLM for [Problem Description], [Test], [Solution] in one call
  3. Verify in the bootstrap container:
     - With ONLY the test file in place: `pytest <test_file>` must FAIL
       (otherwise the test doesn't actually exercise the oracle — trivial)
     - With BOTH the test and oracle: `pytest <test_file>` must PASS
       (otherwise the LLM's oracle is wrong)
  4. Emit Harbor task whose gold patch adds `task_module.py` (the oracle)
     and `test_<task_id>.py` (the verifier) at the repo root

Different from Magicoder's OSS-Instruct:
  - Seeds come from one specific repo (verified-solvable in THAT env)
  - Each task has an executable pytest verifier (not just text)
  - The oracle has to actually pass the test in the repo's Docker env

----------------------------------------------------------------------------
Acknowledgment
----------------------------------------------------------------------------
Inspired by:

  Magicoder: Empowering Code Generation with OSS-Instruct
  (Wei et al., ICML '24, arXiv:2312.02120)
  https://github.com/ise-uiuc/magicoder        (MIT)

The seed-snippet → LLM-instruction recipe is adapted from their
`data_synthesis/` pipeline. Section parsing and decontamination
heuristics follow their patterns but are reimplemented against
the Python stdlib (see _oss_instruct.py).

Released under Apache-2.0 along with the rest of Repo2RLEnv.
----------------------------------------------------------------------------
"""

from __future__ import annotations

import hashlib
import logging
import random
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from repo2rlenv.auth import resolve_repo_token
from repo2rlenv.bootstrap.runner import _shallow_clone_at_ref
from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint
from repo2rlenv.emitter.harbor import HarborTask, write_harbor_task
from repo2rlenv.llm import complete
from repo2rlenv.pipelines._eval_script import (
    SUBMISSION_ARTIFACT,
    build_single_file_eval_script,
    run_python_tests,
    single_file_verifier_files,
    validate_single_file_mutants,
)
from repo2rlenv.pipelines._grading_time import GradingTime, fit_runs, measure
from repo2rlenv.pipelines._mutants import Mutants
from repo2rlenv.pipelines._oss_instruct import (
    PROMPT_SYSTEM,
    PROMPT_USER_TEMPLATE,
    ParsedTask,
    Seed,
    check_repo_anchoring,
    check_symbol_collision,
    check_test_strength,
    detect_repo_package,
    has_benchmark_overlap,
    list_repo_top_level_symbols,
    list_source_files,
    parse_task_response,
    references_task_module,
    sample_seed,
    task_fingerprints,
)
from repo2rlenv.pipelines.base import PipelineResult
from repo2rlenv.pipelines.pr_runtime import (
    MIN_HARBOR_VERSION,
    ensure_system_python,
    verifier_config,
)
from repo2rlenv.sources import blob_reference_url
from repo2rlenv.spec.input import GenerationInput, PipelineName
from repo2rlenv.spec.options import CodeInstructOptions
from repo2rlenv.usage.client import generation

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _VerifyOutcome:
    accepted: bool = False
    reason: str = ""
    pre_log: str = ""
    post_log: str = ""
    # Test IDs the reference passed: the verifier requires exactly these.
    expected: list[str] = field(default_factory=list)
    timing: GradingTime | None = None
    mutants: Mutants | None = None


def new_file_hunk(content: str, path: str) -> str:
    """One `git apply`-compatible hunk that creates a NEW file at repo root.

    Standard `diff --git` + `new file mode` + index + `--- /dev/null` +
    `+++ b/<path>` headers, a single `@@ -0,0 +1,N @@` block, and `+`-prefixed
    body lines. Emits the `\\ No newline at end of file` marker when needed.
    """
    lines = content.splitlines()
    n = len(lines)
    header = (
        f"diff --git a/{path} b/{path}\n"
        f"new file mode 100644\n"
        f"index 0000000..0000001\n"
        f"--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{n} @@\n"
    )
    body = "".join(f"+{ln}\n" for ln in lines)
    if not content.endswith("\n"):
        body += "\\ No newline at end of file\n"
    return header + body


def make_solution_diff(*, task_module_code: str) -> str:
    """Gold patch: creates ONLY `task_module.py`.

    The grading test ships separately under `tests/` (Harbor mounts it at
    /tests for *every* agent) and is copied into /workspace by the verifier.
    Packing the test into the gold patch would land it via `solution/` only,
    which Harbor stages exclusively for the OracleAgent — so every other agent
    would run pytest against a missing file (exit 4 → reward 0). See issue #54.
    """
    return new_file_hunk(task_module_code, "task_module.py")


def build_code_instruct_dockerfile(bootstrap_image: str) -> str:
    """Per-task Dockerfile: FROM bootstrap + defensive git install. HEAD state.

    Unlike pr_runtime, code_instruct adds NEW files at
    test time (no patching needed at build time). The gold solution/patch.diff
    lands only `task_module.py`; the grading test ships under tests/ (mounted
    at /tests for every agent) and tests/test.sh copies it into /workspace
    before running pytest. See issue #54.
    """
    return (
        f"# Auto-generated by Repo2RLEnv code_instruct\n"
        f"FROM {bootstrap_image}\n"
        f"WORKDIR /workspace\n"
        f"RUN command -v git >/dev/null 2>&1 || \\\n"
        f"    (apt-get update && apt-get install -y --no-install-recommends git \\\n"
        f"     && rm -rf /var/lib/apt/lists/*) || \\\n"
        f"    apk add --no-cache git || true\n"
        f"RUN git config --global --add safe.directory /workspace\n" + ensure_system_python()
        # The separate verifier's grading steps run on the image's own python3.
    )


class CodeInstructPipeline:
    """Repo-anchored OSS-Instruct with executable verifiers."""

    name: ClassVar[PipelineName] = PipelineName.CODE_INSTRUCT
    requires_bootstrap: ClassVar[bool] = True
    experimental: ClassVar[bool] = True
    supported_languages: ClassVar[frozenset[LanguageHint] | None] = frozenset({LanguageHint.PYTHON})

    def __init__(
        self,
        input: GenerationInput,
        options: CodeInstructOptions,
        bootstrap: BootstrapResult | None = None,
    ):
        if bootstrap is None:
            raise RuntimeError(
                "code_instruct requires a BootstrapResult (set requires_bootstrap=True "
                "and let cmd_generate trigger it, or pass one explicitly)"
            )
        if input.llm is None:
            raise ValueError("code_instruct requires --llm (provider/model)")
        self.input = input
        self.options = options
        self.bootstrap = bootstrap
        self._progress_cb = None
        self._llm_cost_usd = 0.0

    def set_progress_callback(self, cb) -> None:
        self._progress_cb = cb

    def _emit_progress(self, name: str, outcome: str, reason: str = "") -> None:
        if self._progress_cb is not None:
            try:
                self._progress_cb(name=name, outcome=outcome, reason=reason)
            except Exception as exc:
                logger.debug("progress callback failed: %s", exc)

    # ----- run loop -----------------------------------------------------------

    @generation
    def run(self, out_dir: Path) -> PipelineResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        token = resolve_repo_token(self.input.repo, self.input.auth)
        if self.input.repo.access == "private" and not token:
            raise RuntimeError(
                "private repo specified but no GitHub token resolved. "
                "Run `gh auth login` or set GITHUB_TOKEN."
            )

        owner, name = self.input.repo.owner_name
        owner_name = f"{owner}/{name}"
        rng = random.Random(self.options.seed) if self.options.seed is not None else random.Random()

        skip_reasons: dict[str, int] = {}
        emitted = 0
        candidates_seen = 0
        sandbox = None

        with tempfile.TemporaryDirectory(prefix="r2e-code-instruct-") as tmp:
            clone_dir = Path(tmp) / "repo"
            try:
                _shallow_clone_at_ref(
                    self.input.repo.url, self.input.repo.ref, token, clone_dir, depth=1
                )
            except Exception as exc:
                raise RuntimeError(f"failed to clone {self.input.repo.url}: {exc}") from exc

            source_files = list_source_files(
                clone_dir,
                file_glob=self.options.file_glob,
                exclude_glob=self.options.exclude_glob,
            )
            logger.info("code_instruct: %d candidate source files", len(source_files))

            # Repo-anchoring context: which Python package should the LLM import,
            # and which top-level symbols already exist in it (collision guard).
            pkg_name = detect_repo_package(clone_dir, name)
            if pkg_name is None:
                logger.warning(
                    "code_instruct: could not detect Python package for %s — "
                    "repo-anchoring gate will be skipped",
                    owner_name,
                )
                repo_symbols: set[str] = set()
            else:
                logger.info("code_instruct: target package `%s`", pkg_name)
                repo_symbols = list_repo_top_level_symbols(clone_dir, pkg_name)
                logger.info(
                    "code_instruct: %d top-level symbols in `%s` (collision guard)",
                    len(repo_symbols),
                    pkg_name,
                )
            seen_fingerprints: set[str] = set()

            try:
                if not self.options.skip_validation:
                    sandbox = self._start_sandbox()

                while emitted < self.options.limit:
                    if candidates_seen >= self.options.limit * 5:
                        # Avoid spinning forever on a repo that resists synthesis
                        logger.info(
                            "code_instruct: candidate budget exhausted (seen=%d, emitted=%d)",
                            candidates_seen,
                            emitted,
                        )
                        break
                    candidates_seen += 1
                    seed = sample_seed(
                        source_files,
                        clone_dir,
                        rng=rng,
                        min_loc=self.options.seed_min_loc,
                        max_loc=self.options.seed_max_loc,
                    )
                    if seed is None:
                        skip_reasons["no_seed"] = skip_reasons.get("no_seed", 0) + 1
                        continue
                    label = f"{owner_name}:{seed.relative_path}#{seed.start_line}-{seed.end_line}"

                    # Retry the LLM call up to N times per seed. If any attempt
                    # produces a candidate that passes all gates, we advance.
                    parsed = None
                    last_skip_reason = ""
                    for attempt in range(max(1, self.options.max_attempts_per_seed)):
                        candidate = self._llm_synthesize(seed, pkg_name=pkg_name)
                        if candidate is None:
                            last_skip_reason = "llm_parse_failed"
                            continue
                        # Decontamination
                        if not self.options.skip_decontamination:
                            joined = candidate.problem + "\n" + candidate.solution_code
                            if has_benchmark_overlap(joined):
                                last_skip_reason = "benchmark_overlap"
                                continue
                        # Syntactic: test must reference task_module
                        if not references_task_module(candidate.test_code):
                            last_skip_reason = "test_does_not_use_task_module"
                            continue
                        # Repo-anchoring gate (skip if we couldn't detect the package)
                        if pkg_name is not None:
                            ok, reason = check_repo_anchoring(candidate.solution_code, pkg_name)
                            if not ok:
                                last_skip_reason = reason
                                continue
                            ok, reason = check_symbol_collision(
                                candidate.solution_code, repo_symbols
                            )
                            if not ok:
                                last_skip_reason = reason
                                continue
                        # Test-strength gate
                        ok, reason = check_test_strength(candidate.test_code, candidate.problem)
                        if not ok:
                            last_skip_reason = reason
                            continue
                        # Dedup against already-emitted tasks in this run.
                        # ANY overlap of fingerprints (problem-head OR
                        # symbol-set) counts as a duplicate.
                        fps = task_fingerprints(candidate.problem, candidate.solution_code)
                        if fps & seen_fingerprints:
                            last_skip_reason = "duplicate_task"
                            continue
                        # All gates passed
                        parsed = candidate
                        parsed_fps = fps
                        logger.debug("seed %s accepted on attempt %d", label, attempt + 1)
                        break

                    if parsed is None:
                        skip_reasons[last_skip_reason] = skip_reasons.get(last_skip_reason, 0) + 1
                        self._emit_progress(label, "skip", last_skip_reason)
                        continue

                    # Sandbox verification
                    test_filename = self._task_test_filename(seed, parsed)
                    expected: list[str] = []
                    timing = None
                    mutants = None
                    if not self.options.skip_validation:
                        outcome = self._verify_task(sandbox, parsed, test_filename=test_filename)
                        if not outcome.accepted:
                            skip_reasons[outcome.reason] = skip_reasons.get(outcome.reason, 0) + 1
                            self._emit_progress(label, "skip", outcome.reason)
                            continue
                        expected = outcome.expected
                        timing = outcome.timing
                        mutants = outcome.mutants

                    # Emit
                    task = self._build_task(
                        seed,
                        parsed,
                        test_filename=test_filename,
                        expected=expected,
                        timing=timing,
                        mutants=mutants,
                    )
                    write_harbor_task(task, out_dir)
                    seen_fingerprints.update(parsed_fps)
                    emitted += 1
                    logger.info("emitted task %s (seed=%s)", task.name, seed.relative_path)
                    self._emit_progress(task.name, "emit")
            finally:
                if sandbox is not None:
                    sandbox.cleanup()
                shutil.rmtree(clone_dir, ignore_errors=True)

        return PipelineResult(
            candidates=candidates_seen,
            emitted=emitted,
            skipped=sum(skip_reasons.values()),
            out_dir=out_dir,
            skip_reasons=skip_reasons,
        )

    # ----- LLM ---------------------------------------------------------------

    def _llm_synthesize(self, seed: Seed, *, pkg_name: str | None) -> ParsedTask | None:
        # If we couldn't detect the target package, we still fall back to a
        # library-agnostic prompt so single-file / plain-repo cases don't
        # bring the pipeline to a halt. The anchoring gate is skipped in
        # that path (see run()).
        effective_pkg = pkg_name or "the target library"
        system = PROMPT_SYSTEM.format(pkg_name=effective_pkg)
        user = PROMPT_USER_TEMPLATE.format(
            pkg_name=effective_pkg,
            path=seed.relative_path,
            start=seed.start_line,
            end=seed.end_line,
            snippet=seed.text,
        )
        try:
            resp = complete(
                self.input.llm,
                system=system,
                user=user,
                max_tokens=self.options.max_llm_tokens,
                temperature=self.options.llm_temperature,
            )
        except Exception as exc:
            logger.warning("code_instruct LLM call failed: %s", exc)
            return None
        self._llm_cost_usd += resp.cost_usd
        return parse_task_response(resp.content)

    # ----- sandbox -----------------------------------------------------------

    def _start_sandbox(self):
        from repo2rlenv.bootstrap.docker import DockerSandbox

        marker = Path(tempfile.mkdtemp(prefix="r2e-code-instruct-"))
        (marker / ".keep").write_text("")
        return DockerSandbox.start(
            base_image=self.bootstrap.image_tag,
            repo_dir=marker,
            platform=self.input.bootstrap.platform,
        )

    def _verify_task(self, sandbox, parsed: ParsedTask, *, test_filename: str) -> _VerifyOutcome:
        """Two-stage verification, run exactly the way the task is graded.

        Stage A: the test alone, no `task_module.py` → must NOT pass.
        Stage B: the test plus the oracle module → must pass (every test passed,
                 none skipped, pytest exit 0), the separate verifier's verdict.
        Both run through the grader launcher as the unprivileged user; the test
        IDs stage B passed become the task's expected list.
        """
        common = {
            "test_filename": test_filename,
            "timeout": self.options.validation_timeout_sec,
            "remove": ("task_module.py", "task_module.pyc"),
        }
        a = run_python_tests(sandbox, files={test_filename: parsed.test_code}, **common)
        if self.options.require_test_fails_without_oracle and a.passed:
            return _VerifyOutcome(
                accepted=False, reason="test_passes_without_oracle", pre_log=a.log
            )
        oracle = {"task_module.py": parsed.solution_code}
        b = run_python_tests(sandbox, files={**oracle, test_filename: parsed.test_code}, **common)
        if self.options.require_test_passes_with_oracle and not b.passed:
            return _VerifyOutcome(
                accepted=False,
                reason="oracle_does_not_satisfy_test",
                pre_log=a.log,
                post_log=b.log,
            )
        mutants = validate_single_file_mutants(
            sandbox,
            test_code=parsed.test_code,
            passing_files=oracle,
            reference=b,
            pre=a,
            seed=test_filename,
            **common,
        )
        timing = measure([run.sample for run in (a, b) if run.sample is not None])
        timing, checked = fit_runs(timing, mutants is not None)
        mutants = mutants if checked else None
        if timing is not None and timing.over_cap:
            return _VerifyOutcome(
                accepted=False, reason="verifier_timeout_over_cap", pre_log=a.log, post_log=b.log
            )
        return _VerifyOutcome(
            accepted=True,
            pre_log=a.log,
            post_log=b.log,
            expected=sorted(b.statuses),
            timing=timing,
            mutants=mutants,
        )

    # ----- task builder -------------------------------------------------------

    def _task_test_filename(self, seed: Seed, parsed: ParsedTask) -> str:
        """Content-derived filename — pytest discovers it by `test_*.py` glob."""
        h = hashlib.sha256()
        h.update(seed.relative_path.encode())
        h.update(b"\0")
        h.update(str(seed.start_line).encode())
        h.update(b"\0")
        h.update(parsed.problem.encode())
        return f"test_r2e_{h.hexdigest()[:10]}.py"

    def _build_task(
        self,
        seed: Seed,
        parsed: ParsedTask,
        *,
        test_filename: str,
        expected: list[str] | None = None,
        timing: GradingTime | None = None,
        mutants: Mutants | None = None,
    ) -> HarborTask:
        owner, name = self.input.repo.owner_name
        h = hashlib.sha256()
        h.update(seed.relative_path.encode())
        h.update(b"\0")
        h.update(str(seed.start_line).encode())
        h.update(b"\0")
        h.update(parsed.problem.encode())
        task_id = f"{owner}__{name}-cinst-{h.hexdigest()[:8]}"

        # Gold patch lands ONLY task_module.py. The grading test ships under
        # tests/ (mounted at /tests for every agent) so non-oracle agents can
        # run it too — see issue #54.
        gold_diff = make_solution_diff(task_module_code=parsed.solution_code)

        # The verifier copies the test out of /tests into /workspace, then runs
        # it specifically (NOT the bootstrap's recorded test_cmds — those are
        # for the original suite).
        eval_script = build_single_file_eval_script(
            test_filename,
            language=self.bootstrap.language.value,
            run_timeout=timing.run_timeout if timing is not None else None,
            mutants=mutants,
            copy_timeout=timing.copy_timeout if timing is not None else None,
        )
        image_ref = (
            self.bootstrap.image_digest
            if self.bootstrap.pushed_to_registry
            else self.bootstrap.image_tag
        )
        dockerfile = build_code_instruct_dockerfile(image_ref)

        reference = blob_reference_url(
            self.input.repo.source_kind,
            owner,
            name,
            self.input.repo.ref,
            seed.relative_path,
            seed.start_line,
            seed.end_line,
        )

        repo2env = {
            "pipeline": "code_instruct",
            "pipeline_version": "0.6.2",
            "repo": f"{owner}/{name}",
            "ref": self.input.repo.ref,
            # Omitted, not None, for a local checkout: TOML has no null and
            # tomli_w rejects it outright.
            **({"reference": reference} if reference is not None else {}),
            "source_access": self.input.repo.access,
            "built_at": datetime.now(UTC).isoformat(),
            "synthesis_llm": self.input.llm.qualified_name,
            "reward_kinds": ["test_execution"],
            "harbor_min_version": MIN_HARBOR_VERSION,
            **({"grading_time": timing.metadata()} if timing is not None else {}),
            "tamper_check": "mutants" if mutants is not None and mutants.ids else "unavailable",
            "code_instruct": {
                "seed_path": seed.relative_path,
                "seed_start_line": seed.start_line,
                "seed_end_line": seed.end_line,
                "test_filename": test_filename,
                "bootstrap_image": self.bootstrap.image_digest,
                "llm_cost_usd": round(self._llm_cost_usd, 6),
            },
        }

        # Append the filename contract to the agent-visible instruction.
        # The LLM's problem statement never mentions `task_module.py` — models
        # write the correct logic to naturally-named files (ranged_float.py,
        # fetcher.py, etc.) and pytest collection fails with
        # `ModuleNotFoundError: No module named 'task_module'`. Empirically
        # this was ~all of the 40% non-solve rate on iter1.
        agent_instruction = (
            parsed.problem
            + "\n\n---\n"
            + "**Delivery contract**: write your implementation to "
            + "`/workspace/task_module.py`. Do not modify any existing files "
            + "in the repository. The grading test imports directly from "
            + "`task_module` (i.e. `from task_module import ...`), so the "
            + "file MUST be at that exact path and MUST expose the symbols "
            + "the problem statement names."
        )
        return HarborTask(
            name=task_id,
            org=self.input.output.org,
            description=parsed.problem.split("\n", 1)[0][:120],
            instruction=agent_instruction,
            oracle_diff=gold_diff,
            repo2env=repo2env,
            difficulty="medium",
            category="feature",
            keywords=[name, "code_instruct"],
            environment_dockerfile=dockerfile,
            test_script=eval_script,
            verifier=verifier_config(timing),
            artifacts=SUBMISSION_ARTIFACT,
            aux_files=single_file_verifier_files(
                test_filename, parsed.test_code, expected or [], mutants=mutants
            ),
        )
