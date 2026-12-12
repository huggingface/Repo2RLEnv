# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Pure prompt rendering; no model transport or execution side effects."""

from __future__ import annotations

from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.models import RepoRef


def build_gold_prompt(ref: RepoRef, repo_path: Path, manifest_path: Path) -> str:
    return f"""You are helping Program-Gen construct a ProgramBench-style task.

Repository: https://github.com/{ref.owner}/{ref.name}
Commit: {ref.commit}
Local checkout: {repo_path}

Goal:
1. Analyze the repository and identify the best standalone CLI executable target.
2. Write or revise a reproducible build script that builds the gold executable.
3. The final executable must be copied to /out/executable by that script.
4. Write a JSON manifest at {manifest_path}.

Keep this stage short. Do not run exhaustive tests or long builds. Inspect only
the files needed to identify the build target, then write the manifest. For Rust
or Go projects, prefer the standard release build command unless repository
metadata clearly says otherwise.

Manifest schema:
{{
  "binary_name": "...",
  "target": "...",
  "build_commands": ["..."],
  "system_packages": ["..."],
  "runtime_dependencies": ["..."],
  "expected_output_path": "/out/executable",
  "notes": "..."
}}

Manifest rules:
- ``build_commands`` execute with the repository already copied to and selected
  as ``/src``. Use paths relative to that directory (or ``/src`` explicitly);
  never use ``/repo`` or the host checkout path.
- Every ``system_packages`` item must be one bare Ubuntu/Debian package name,
  for example ``golang-go`` or ``libssl-dev``. Do not include version
  constraints, comparison operators, alternatives, comments, or explanatory
  prose in that array. Put explanations in ``notes`` instead.
- ``binary_name`` must be a basename, and ``expected_output_path`` must stay
  under ``/out``. The build command must actually create that output.

Do not modify source code except temporary build files outside the repo checkout.
Prefer Ubuntu 22.04-compatible commands.
"""


def _render_tests_prompt_template(
    template: str,
    *,
    ref: RepoRef,
    repo_path: Path,
    manifest_path: Path,
    min_tests: int,
    iteration: int,
    gold_executable: Path | None,
    gold_hint: str,
    artifact_root: str,
    raw_test_target: int,
    previous_attempt_feedback: str,
    gold_probe_summary: str,
) -> str:
    values = {
        "owner": ref.owner,
        "name": ref.name,
        "repo": f"{ref.owner}/{ref.name}",
        "repo_full_name": f"{ref.owner}/{ref.name}",
        "repo_path": str(repo_path),
        "manifest_path": str(manifest_path),
        "artifact_workspace": str(manifest_path.parent),
        "min_tests": str(min_tests),
        "iteration": str(iteration),
        "gold_executable": str(gold_executable or ""),
        "gold_hint": gold_hint,
        "gold_probe_summary": gold_probe_summary,
        "artifact_root": artifact_root,
        "raw_test_target": str(raw_test_target),
        "previous_attempt_feedback": previous_attempt_feedback,
    }
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", value)
    if gold_probe_summary and "{gold_probe_summary}" not in template:
        rendered = rendered.rstrip() + "\n\n" + gold_probe_summary
    if previous_attempt_feedback and "{previous_attempt_feedback}" not in template:
        rendered = rendered.rstrip() + "\n\n" + previous_attempt_feedback
    return rendered


def _feedback_is_prompt_too_long(feedback: str | None) -> bool:
    lowered = str(feedback or "").lower()
    return "prompt is too long" in lowered or ("context" in lowered and "too long" in lowered)


def _compact_tests_prompt(
    *,
    ref: RepoRef,
    repo_path: Path,
    manifest_path: Path,
    min_tests: int,
    iteration: int,
    gold_executable: Path | None,
    gold_hint: str,
    artifact_root: str,
    raw_test_target: int,
    previous_attempt_feedback: str,
    gold_probe_summary: str,
) -> str:
    artifact_workspace = manifest_path.parent
    return f"""Program-Gen compact retry prompt.

The previous agent request exceeded the model/context limit before test artifacts were produced.
Do not repeat broad discovery. Keep this attempt narrow, write artifacts early, and stop once adoptable.

Repository: {ref.owner}/{ref.name}
Repo checkout: {repo_path}
Artifact root: {artifact_root}
Artifact workspace for this attempt: {artifact_workspace}
Manifest path to write: {manifest_path}
Generation iteration: {iteration}
Minimum active test target before adoption: {min_tests}
Preferred raw strong test target before pruning: {raw_test_target}
{gold_hint}{gold_probe_summary}{previous_attempt_feedback}
Required first actions:
1. At most two tiny probes: list top-level files and run the gold executable with --help/--version using short timeouts.
2. Immediately write {artifact_workspace}/generation_plan.json and {artifact_workspace}/generate_tests.py.
3. Run generate_tests.py to create branch archives, tests.json, and the manifest at {manifest_path} before reading more source.

Hard constraints:
- Tests must be black-box. Invoke only CANDIDATE_EXECUTABLE or ../../executable from eval/tests. Do not import project internals.
- Do not create wrappers, alternate launchers, replacement executables, or mutate build/provided, build/provided/runtime, runtime/site-packages, or the executable.
- Branch archives must contain eval/run.sh, eval/tests/test_*.py, and fixtures only. Never archive eval/executable.
- eval/run.sh must run: python3 -m pytest eval/tests -q --junitxml=eval/results.xml
Test identity contract:
Generate the catalog from actual pytest collection/JUnit results, not guessed names.
Prefer a full id such as eval.tests.test_cli.TestCLI.test_help[param.value].
The class field is the real Python class name, never the module name; omit it for module-level tests.
Keep file/class/test consistent with id and preserve the entire parameter suffix.
A missing or ambiguous ID is a catalog error: repair the mapping, not the test assertions.

- tests.json may be a flat list, but each active item must include branch, file, and test. Use file paths like eval/tests/test_cli.py.
- Every active test needs strong observable assertions: exact stdout/stderr fragments, parseable output, file contents, side effects, return code plus content, or structured errors.
- Discard weak tests: exit-code-only, empty-output-only, file-exists-only, broad substring-only, no assertions, source internals, flaky/network/live-service behavior, or tests that pass trivial dummies.
- Use short timeouts for all subprocess probes.
- If bare, --help, and --version all fail with the same startup/import-time traceback before argument parsing, do not pad crash variants. Write a small diagnostic set, set known_limitations to include behavior_surface_exhausted, and finish below target.

Generation loop:
1. Generate help/version/error/stdin/file/config/basic behavior tests first.
2. Run against the gold executable and remove or fix deterministic gold failures.
3. Spot-check trivial dummy behavior and discard dummy-passing tests.
4. Add only high-signal categories until at least {min_tests} active tests remain, or behavior_surface_exhausted is genuinely reached.

Manifest schema:
{{
  "tests_json": "/absolute/path/to/tests.json",
  "branches_dir": "/absolute/path/to/branches",
  "generated_tests": ["branch/test_id"],
  "harvested_tests": ["branch/test_id"],
  "ignored_tests": ["branch/test_id"],
  "flagged_tests": [{{"id": "branch/test_id", "reason": "..."}}],
  "discarded_tests": [{{"id": "branch/test_id", "reason": "gold-fail|dummy-pass|weak-assertion|flaky"}}],
  "coverage_categories": ["help", "errors", "file_io", "config"],
  "test_generation_source": "claude-code-sdk",
  "training_eligible": true,
  "fixture_manifest": {{"included": ["..."], "missing": ["..."]}},
  "coverage": {{"status": "estimated", "percent": null}},
  "validation_expectation": "each branch must gold-pass and dummy-fail before adoption",
  "known_limitations": "..."
}}
"""


def _format_previous_attempt_feedback(feedback: str | None) -> str:
    text = str(feedback or "").strip()
    if not text:
        return ""
    return (
        "\nPrevious attempt feedback from Program-Gen validation:\n"
        f"{text}\n"
        "Treat this as authoritative feedback from the real validator. "
        "The next attempt must avoid the rejected patterns above.\n"
    )


def _format_gold_probe_summary(summary: str | None) -> str:
    text = str(summary or "").strip()
    if not text:
        return ""
    return (
        "\nAuthoritative Program-Gen local gold preprobe (from the validation host):\n"
        f"{text}\n"
        "If direct probing conflicts with this summary because of missing Python packages, "
        "different system tools, or another local environment issue, do not mark behavior_surface_exhausted from that environment failure. "
        "For historical logs, the equivalent diagnostic rule is: do not mark behavior_surface_exhausted from the pod-only failure. "
        "Use this local preprobe, repository docs/source, and generated artifacts; Program-Gen validation will prune any incorrect tests.\n"
    )


def generate_tests_prompt(
    ref: RepoRef,
    repo_path: Path,
    manifest_path: Path,
    *,
    min_tests: int = 50,
    min_coverage_categories: int = 4,
    iteration: int = 1,
    gold_executable: Path | None = None,
    artifact_root: str | None = None,
    prompt_template: str | None = None,
    previous_attempt_feedback: str | None = None,
    gold_probe_summary: str | None = None,
) -> str:
    artifact_root = artifact_root or "production"
    artifact_workspace = manifest_path.parent
    raw_test_target = max(min_tests + 20, int(min_tests * 1.4))
    coverage_contract = (
        "Configured acceptance requirement (takes precedence over generic examples below):\n"
        f"At least {min_coverage_categories} distinct behavior categories must retain active "
        "tests after gold validation and dummy pruning. List those categories in the "
        "manifest coverage_categories. Give each branch in tests.json an explicit "
        "category or coverage_category matching its manifest label, and use separate "
        "branches for distinct behaviors. A category with no surviving tests does not "
        "count. Cover real behavior supported by the pinned executable; do not pad the "
        "count with aliases, renamed duplicates, or arbitrary splits of one behavior. "
        "If the behavior surface cannot support this requirement, explain that in "
        "known_limitations.\n\n"
    )
    gold_probe_hint = _format_gold_probe_summary(gold_probe_summary)
    gold_hint = (
        f"\nGold executable for probing is already built at: {gold_executable}\n"
        "Use that exact path directly when you need gold behavior. Do not create "
        "a wrapper, replacement executable, module launcher, or alternate runtime "
        "to make gold checks pass. Do not modify, rename, remove, chmod, reinstall, "
        "or pip-install around the built artifact/runtime directories such as "
        "build/provided, build/provided/runtime, runtime/site-packages, or the "
        "executable itself. If the direct executable fails, treat that as the "
        "authoritative Program-Gen validation environment and adjust or discard "
        "tests instead of changing the runtime. If bare, --help, and --version "
        "all fail with the same startup/import-time traceback before argument "
        "parsing, do not pad the suite with many variants of that single crash. "
        "Write at most a small diagnostic set, mark behavior_surface_exhausted "
        "in known_limitations, and let the attempt fall below the target instead "
        "of manufacturing redundant crash tests. Do not search outside "
        "the repository checkout or run broad filesystem scans such as find /.\n"
        if gold_executable is not None
        else ""
    )
    use_compact_retry_prompt = _feedback_is_prompt_too_long(previous_attempt_feedback)
    previous_attempt_feedback = _format_previous_attempt_feedback(previous_attempt_feedback)
    if use_compact_retry_prompt:
        return coverage_contract + _compact_tests_prompt(
            ref=ref,
            repo_path=repo_path,
            manifest_path=manifest_path,
            min_tests=min_tests,
            iteration=iteration,
            gold_executable=gold_executable,
            gold_hint=gold_hint,
            artifact_root=artifact_root,
            raw_test_target=raw_test_target,
            previous_attempt_feedback=previous_attempt_feedback,
            gold_probe_summary=gold_probe_hint,
        )
    if prompt_template:
        return coverage_contract + _render_tests_prompt_template(
            prompt_template,
            ref=ref,
            repo_path=repo_path,
            manifest_path=manifest_path,
            min_tests=min_tests,
            iteration=iteration,
            gold_executable=gold_executable,
            gold_hint=gold_hint,
            artifact_root=artifact_root,
            raw_test_target=raw_test_target,
            previous_attempt_feedback=previous_attempt_feedback,
            gold_probe_summary=gold_probe_hint,
        )
    return (
        coverage_contract
        + f"""You generate high-quality behavioral tests for ProgramGen. Repository screening
has already finished; this stage creates or strengthens tests for an already-built
ProgramBench task.

Use the checkout, built gold/reference executable, task metadata, existing weak or
failed tests as diagnostic material, documentation, fixtures and public behavior
examples. Follow the agent-first quality process: iterate on generation,
validation and repair, use strong assertions and dummy controls, and cover a broad
range of observable behavior.

Requirements:
1. Inspect usage documentation, --help/--version output, observable CLI behavior
   and the causes of existing test failures.
2. Build a behavior matrix covering help/version, invalid arguments, command/flag
   combinations, stdin/stdout/stderr, file I/O, configuration and environment
   variables, boundaries, formatting, overwrite/dry-run/quiet/verbose side effects,
   and realistic fixture-backed scenarios.
3. Group behavior into ProgramBench branch archives. Each archive must contain
   eval/run.sh, eval/tests/test_*.py and any required fixtures.
4. tests.json must accurately list active tests. Branch names must match archive
   filenames.
5. Invoke the candidate only through CANDIDATE_EXECUTABLE or ./executable at the
   workspace root. Do not import implementation modules or assert internal details.
   Use this path pattern in pytest files:
   EXECUTABLE = os.environ.get("CANDIDATE_EXECUTABLE") or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "executable"))
   Do not put the executable in eval/, archive eval/executable, or use
   os.path.dirname(os.path.dirname(__file__)) / "executable" in tests.
6. Use strong assertions on content, errors, return codes, files, parsed results
   and side effects. Reject exit-code-only checks, short substrings, permissive
   alternatives, missing assertions and swallowed exceptions.
7. Generate more raw tests than the target: gold validation, dummy controls and
   assertion lint will remove weak cases.
8. Validate tests against the gold executable. Repair or discard gold failures.
9. Run representative dummy controls. Repair or discard tests that a trivial
   dummy passes.
10. Use the allowed repair iterations; do not give up after an initial shortfall.
11. Once enough active tests and behavior categories pass, write the final
    manifest and stop.
12. If the actual behavior surface cannot support the target, explain the exact
    gap in known_limitations instead of padding the suite with weak tests.
13. Bound every Bash/gold probe with a short timeout, normally 5-10 seconds.
    Do not leave interactive commands without stdin/timeout limits. Bound large
    output with head, a subprocess timeout or a small sample. Do not read or copy
    the agent runtime's internal background-output cache.
14. Active tests must not depend on external networks, live APIs, remote search
    results or changing service state. For network CLIs, use reproducible offline
    help/error, local validation, fixture and timeout/failure behavior. Any live
    exploration must also be bounded and must not become an active test.

Do not run Harbor evaluation or repair downstream model submissions. Generate
and validate only the ProgramBench test data. Keep every artifact below
{artifact_root} in the current checkout.

Generate high-quality ProgramBench-style behavioral tests for {ref.owner}/{ref.name}.

Read documentation, source code, existing tests, and the gold executable behavior
available in this checkout. Create pytest tests that invoke a candidate
executable and assert only externally observable behavior: stdout, stderr, exit
code, file outputs, config parsing, stdin handling, metadata, parseable output
formats, and error messages. You may inspect source and native tests only to
discover behavior and coverage targets; generated assertions must remain
black-box and reproducible from the gold executable, help output, usage docs,
and fixtures.

This is agent-first training-data generation. You must not read, import,
approximate, or match official ProgramBench test blobs, branch IDs, branch
counts, ignored-test counts, or test counts. Official tests are not generation
inputs. Do not import or depend on official ProgramBench benchmark tests.

Generation iteration: {iteration}
Minimum active test target before adoption: {min_tests}
{gold_hint}{gold_probe_hint}{previous_attempt_feedback}
Mandatory ordering for speed and resumability:
- Your first tool calls may only be tiny discovery: list the workspace, run
  --help/--version, and optionally read at most the README usage section.
- After at most 3 discovery/probing tool calls, your next file-writing action
  must create {artifact_workspace}/generation_plan.json and {artifact_workspace}/generate_tests.py.
- This attempt's artifact workspace is {artifact_workspace}. All generated
  tests.json files, branch source directories, branch .tar.gz archives, and the
  final manifest for this attempt must stay inside that directory. Do not write
  tests.json or branches/ into the parent tests directory.
- The generation script must immediately create branch source directories,
  eval/run.sh files, pytest files, tests.json, branch .tar.gz archives, and the
  manifest at {manifest_path}. Start with help/version/error/stdin/file/basic
  behavior categories, then revise and expand.
- Do not read source files, existing test suites, or large docs before the
  generation script exists. Use those only after an adoptable first draft has
  been written.
- Prefer generating {raw_test_target} raw tests in
  the first script run so dummy pruning can still leave at least {min_tests}
  active tests.

Follow this loop inside the workspace:
1. discover_behavior_manifest: enumerate documented flags, modes, input/output
   formats, fixtures, existing behavioral tests, and gold probing commands.
2. generate_initial_tests: create ProgramBench branch archives and tests.json.
3. revise_flagged_tests: run against the gold executable, remove or fix tests
   that fail gold, are flaky, pass a dummy binary, or have weak assertions.
4. expand_coverage_tests: add tests for uncovered command/path categories until
   the minimum active test target is met or the behavior surface is exhausted.
5. stop_when_target_met: once you can account for at least {min_tests}
   gold-passing, dummy-failing active tests across enough categories, write the
   final manifest and stop. Do not keep repairing every raw test; move weak,
   flaky, gold-failing, or dummy-passing extras to ignored_tests or
   discarded_tests.

Artifact checkpoint and phase budget:
- Every Bash/gold probing command must be bounded with a short timeout, typically 5-10 seconds.
  Never run an interactive command without explicit stdin and timeout. Limit large output with head/tail or Python subprocess capture,
  and do not read or persist Claude internal background task output caches.
- Active tests must not depend on external network access, live APIs, remote search results, or real-time service state.
  For network-oriented CLIs, only test offline-reproducible behavior such as help/error paths, local input validation,
  local fixtures, and bounded timeout/failure handling. One-off live probes must be timeout/output-limited and must not become active tests.
- Use at most 3 discovery/probing tool calls before writing the initial generation script.
- Do not cat globbed fixture sets or large fixtures; read README/help and at
  most 3 small representative fixtures unless a validation failure requires
  more.
- Before any deep expansion, write a small local generation script under
  {artifact_workspace} that creates branch source directories, eval/run.sh
  files, pytest files, tests.json, branch .tar.gz archives, and the manifest.
- Run that script to produce adoptable ProgramBench artifacts early, then update
  the same artifacts after each category.
- After the initial script run, use at most 2 validation/edit cycles. If some
  raw tests still gold-fail, dummy-pass, or need long investigation after those
  cycles, mark them ignored or discarded and finalize instead of continuing to
  debug.
- If an individual test is observationally indistinguishable from a trivial
  dummy executable, discard it instead of repeatedly trying to rescue it. Once
  at least {min_tests} active tests remain across enough categories, stop and
  write the final manifest rather than chasing every rejected raw test.
- Do not run exhaustive dummy sweeps inside the agent. Spot-check representative
  dummy failures, write strong content assertions, and let Program-Gen validation
  do the final pruning.
- Do not leave only unpacked branch source directories for the final turn.
- For a 50-test target, prefer roughly 5 category branches with 10 or more
  active pytest cases each over many tiny branches.
- The minimum target is the post-validation active test count, not the raw
  number of pytest functions you wrote. A test is active only if it passes the
  gold executable and fails every trivial dummy executable: exit0-empty,
  exit1-empty, cat-stdin, echo-argv, canned-help-version, constant-ok,
  constant-json-object, and constant-json-array.
- Do not count or catalog helper-only assertions such as exits-zero,
  no-stderr, stdout-empty for invalid input, or broad substring checks unless
  they are bundled into the same test as an exact output/content/error
  assertion that trivial dummies cannot satisfy. If unsure, write at least
  {raw_test_target} raw strong tests so at least
  {min_tests} survive pruning.

Create multiple branch archives grouped by behavior category:
- place tests under eval/tests/ and provide eval/run.sh;
- eval/run.sh must invoke pytest with --junitxml=eval/results.xml so Program-Gen
  validation can map pytest cases back to tests.json. A good default is:
  python3 -m pytest eval/tests -q --junitxml=eval/results.xml;
- tests must resolve the candidate from CANDIDATE_EXECUTABLE first, then fall
  back to the workspace-root ./executable path from eval/tests via ../../executable;
- never create, copy, or archive eval/executable; branch archives must contain
  tests and fixtures, not a bundled candidate binary;
- use real small fixtures when the CLI consumes files, preserving a samples/ or
  fixtures/ directory in the archive;
- assert observable side effects such as output file existence, file size,
  parseable formats, metadata, stdout/stderr text, return code, overwrite
  behavior, invalid arguments, mutually exclusive flags, verbosity, and boundary
  values;
- avoid source-level internals and weak assertions such as exit-code-only
  checks, no-assertion tests, trivially true assertions, short substring
  matches, and disjunctive assertions.

Harvest existing repository tests only when they are behavioral CLI tests or can
be rewritten as black-box executable tests. Source-level unit tests, internal
API assertions, snapshots of implementation details, and overly broad developer
tests may be used as clues, but must be marked ignored rather than copied.

continuously measure line coverage of the current test suite when practical;
otherwise track command/path coverage explicitly. Iterate: run the current tests
against the gold executable, add tests for uncovered documented flags,
subcommands, input formats, output formats, filesystem effects, and error
paths, then revise every flagged test. At the end, discard any test that fails
the gold executable deterministically, passes a dummy binary, is flaky, or trips
weak-assertion patterns.

For image-processing CLIs such as caesium-clt, cover at least these categories
when supported by docs/gold probing: help/version, required argument groups,
invalid quality/max-size/min-savings, invalid format, PNG/JPEG/WebP/TIFF/GIF
conversion, lossless/quality/max-size modes, width/height/long-edge/short-edge
and no-upscale behavior, recursive directory traversal, keep-structure,
same-folder-as-input, suffix, overwrite policies, dry-run, quiet/verbose,
metadata preservation/stripping, threading, multiple files, mixed invalid files,
and non-image files.

Prefer 4-10 category branches and at least {min_tests} active high-signal tests
for medium CLIs. Do not submit a single help/version smoke suite.
Write ProgramBench-native compatible branch archives, tests.json, and a JSON
manifest at {manifest_path}.

The final branches_dir must contain one .tar.gz archive per active branch.
Each archive must include eval/run.sh and eval/tests/test_*.py. The final
tests.json branch names must exactly match those archive basenames, and the
manifest must point to the absolute tests_json and branches_dir paths.

Test identity contract:
Generate the catalog from actual pytest collection/JUnit results, not guessed names.
Prefer a full id such as eval.tests.test_cli.TestCLI.test_help[param.value].
The class field is the real Python class name, never the module name; omit it for module-level tests.
Keep file/class/test consistent with id and preserve the entire parameter suffix.
A missing or ambiguous ID is a catalog error: repair the mapping, not the test assertions.

If you write tests.json as a flat catalog, every active item must include
"branch", "file", and "test" fields, with optional "class" and "category".
Use file paths like "eval/tests/test_cli.py". An "id" field alone is not
sufficient for adoption. If you use pytest parametrization, list every active
parameterized case explicitly in tests.json with the full pytest/JUnit id, for
example "eval.tests.test_cli.test_behavior[case-name]".

Manifest schema:
{{
  "tests_json": "/absolute/path/to/tests.json",
  "branches_dir": "/absolute/path/to/branches",
  "generated_tests": ["branch/test_id"],
  "harvested_tests": ["branch/test_id"],
  "ignored_tests": ["branch/test_id"],
  "flagged_tests": [{{"id": "branch/test_id", "reason": "..."}}],
  "discarded_tests": [{{"id": "branch/test_id", "reason": "gold-fail|dummy-pass|weak-assertion|flaky"}}],
  "coverage_categories": ["help", "errors", "file_io", "format_conversion"],
  "test_generation_source": "claude-code-sdk",
  "training_eligible": true,
  "fixture_manifest": {{"included": ["..."], "missing": ["..."]}},
  "coverage": {{"status": "estimated", "percent": null}},
  "validation_expectation": "each branch must gold-pass and dummy-fail before adoption",
  "known_limitations": "..."
}}

Every test must invoke only the candidate executable via CANDIDATE_EXECUTABLE
or the workspace-root ./executable. Do not use eval/executable. Do not bundle
an executable in branch archives. Do not assert source-level internals.
"""
    )


def clean_docs_prompt(ref: RepoRef, repo_path: Path, manifest_path: Path) -> str:
    return f"""Extract cleanroom usage documentation for {ref.owner}/{ref.name}.

Input repository: {repo_path}

Produce docs suitable for a ProgramBench inference environment. Keep usage,
flags, subcommands, input/output formats, examples, and necessary non-source assets.
Remove implementation details, source snippets, internal architecture notes, and
developer contribution material.

Keep this stage short. Copy or summarize only usage docs and necessary small
assets; do not perform broad repository-wide rewrites.
Read the repository's actual usage documentation before writing. Do not substitute
remembered behavior of another version. Use paths relative to the current working
directory when exploring, and record the exact files you read in included.source.
If a tool fails, inspect its error and use Read on a known documentation file.
Report an incomplete or unsafe extraction honestly; never assert leak_scan_pass
merely to pass a gate.

Write clean docs/assets and a JSON manifest at {manifest_path}.
Put documents in {manifest_path.parent / "clean"} and assets in
{manifest_path.parent / "assets"}. These must be separate directories, not their
parent or the input repository. Exclude the manifest itself from both outputs.

Manifest schema:
{{
  "docs_dir": "/absolute/path/to/clean/docs",
  "assets_dir": "/absolute/path/to/assets",
  "included": [{{"source": "...", "output": "..."}}],
  "excluded": [{{"path": "...", "reason": "..."}}],
  "assets": {{"included": ["..."], "excluded": [{{"path": "...", "reason": "..."}}]}},
  "leak_scan_pass": true
}}
"""
