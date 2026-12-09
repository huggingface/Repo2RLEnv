# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

# Forward output: a Harbor-format task directory
# (task.toml + instruction.md + environment/Dockerfile + tests/ + solution/)
# plus a Forward instance record.
import json
import shlex
import shutil
from dataclasses import asdict
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts import append_verifiable_task
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
    RUNTIME_CONTRACT,
    write_forward_runtime,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    StageState,
    publish_task_permissions,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    ForwardInstance,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import (
    EnvArtifacts,
    ReferenceArtifacts,
    SpecArtifacts,
    TestArtifacts,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    ARTIFACT_CONTRACT_VERSION,
    DOC_SUFFIXES,
    LICENSE_DOCUMENT_NAMES,
    RENDERER_SCHEMA_VERSION,
    RUST_TEST_SIDECAR_SUFFIX,
    canonical_repository_copy_ignore,
    closed_book_payload_paths,
    copy_preserved_repository_paths,
    is_source_path,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    PythonInstallContract,
    python_contract_runtime_shell,
)


def write_harbor_forward_task(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    reference: ReferenceArtifacts,
    tests: TestArtifacts,
    spec: SpecArtifacts,
    env: EnvArtifacts,
    quality: dict,
) -> Path:
    """Canonical forward Harbor renderer.

    Fresh production and replay exporters both terminate here. Historical
    conversion may reconstruct semantic inputs, but it must not patch the task
    tree after this function returns.
    """
    forward_dir = state.root / "forward"
    inference_dockerfile = forward_dir / "Dockerfile.inference"
    if not inference_dockerfile.is_file():
        raise FileNotFoundError(
            "forward output requires the dependency-provisioned "
            f"inference recipe: {inference_dockerfile}"
        )
    runtime_dockerfile = inference_dockerfile.read_text(encoding="utf-8")

    output_root = config.output
    task_dir = output_root / ref.instance_id
    if task_dir.exists():
        shutil.rmtree(task_dir)
    (task_dir / "environment").mkdir(parents=True, exist_ok=True)
    (task_dir / "tests").mkdir(parents=True, exist_ok=True)
    (task_dir / "solution").mkdir(parents=True, exist_ok=True)

    document = spec.document or ""
    repo_env = reference.repo_env
    manifest_command = tests.test_manifest.get("test_command")
    test_command = (
        [str(value) for value in manifest_command]
        if isinstance(manifest_command, list)
        else repo_env.test_command
        if repo_env
        else ["true"]
    )
    raw_python_install_contract = tests.test_manifest.get("python_install_contract")
    python_install_contract = (
        raw_python_install_contract if isinstance(raw_python_install_contract, dict) else {}
    )
    build_context_inputs = tuple(
        str(value)
        for value in python_install_contract.get("build_context_inputs", [])
        if isinstance(value, str) and value
    )

    # instruction = the reconstruction specification
    (task_dir / "instruction.md").write_text(document)

    # The document producer is the source of truth for a document-budget hard
    # pool, but replay/legacy callers can arrive with a quality report that was
    # assembled before that field existed.  Synchronize defensively at the
    # canonical output boundary so task.toml, quality_report.json, and the
    # verifiable list cannot disagree.
    quality_payload = _merge_pool_evidence(quality, spec)

    # task.toml (Harbor schema; closed-book => no internet)
    (task_dir / "task.toml").write_text(_task_toml(ref, reference, env, quality_payload))

    # Both consumer recipe names use the same dependency-provisioned,
    # closed-book environment.
    (task_dir / "environment" / "Dockerfile").write_text(runtime_dockerfile)
    (task_dir / "environment" / "Dockerfile.inference").write_text(runtime_dockerfile)
    write_forward_runtime(task_dir)
    _copy_if(forward_dir / "pre_cleanup.sh", task_dir / "environment" / "pre_cleanup.sh")
    _copy_if(forward_dir / "build_env.sh", task_dir / "environment" / "build_env.sh")
    _chmod_if(task_dir / "environment" / "build_env.sh")
    if reference.repo_path:
        _copytree_if(
            reference.repo_path,
            task_dir / "environment" / "repo",
            preserve_paths=build_context_inputs,
        )
        _copy_closed_workspace(
            reference.repo_path,
            task_dir / "workspace",
            remove_paths=closed_book_payload_paths(tests.test_manifest),
        )

    # tests: collected test_patch + eval Dockerfile + grader that runs the suite.
    # The runnable harness (test.sh + grader.py + tests.json + test_patch.diff) is
    # assembled by the shared helper the final-image gate also uses, so the gate
    # re-runs golden against the SAME harness the task ships.
    assemble_forward_tests_dir(
        task_dir / "tests",
        forward_dir=forward_dir,
        test_command=test_command,
        python_install_contract=python_install_contract,
        test_manifest=tests.test_manifest,
        language=repo_env.language,
    )
    _copy_if(forward_dir / "Dockerfile.eval", task_dir / "tests" / "Dockerfile")
    _copy_if(
        forward_dir / "python_install_contract.json",
        task_dir / "tests" / "python_install_contract.json",
    )

    # solution: golden reference (complete original repo) + reproducible self-check
    # that proves "original implementation + its own tests = pass" (the admission
    # quality gate). The task is closed-book.
    golden_patch = tests.test_manifest.get("golden_patch", "")
    (task_dir / "solution" / "golden.patch").write_text(golden_patch)
    # binary test fixtures (e.g. sample images) can't travel through a text patch
    binary_files = tests.test_manifest.get("test_binary_files", [])
    n_assets = _copy_golden_assets(
        reference.repo_path, binary_files, task_dir / "solution" / "golden_assets"
    )
    solve_script = _solve_sh(n_assets)
    (task_dir / "solution" / "solve.sh").write_text(solve_script)
    _copy_golden_assets(reference.repo_path, binary_files, task_dir / "tests" / "test_assets")
    (task_dir / "solution" / "solve.sh").chmod(0o755)
    (task_dir / "solution" / "verify.sh").write_text(_verify_sh(env, test_command, n_assets))
    (task_dir / "solution" / "verify.sh").chmod(0o755)
    (task_dir / "solution" / "README.md").write_text(_solution_readme())

    # Forward instance record
    instance = build_forward_instance(ref, reference, tests, spec, env)
    instances_dir = output_root / "forward_instances"
    instances_dir.mkdir(parents=True, exist_ok=True)
    (instances_dir / f"{ref.instance_id}.json").write_text(json.dumps(asdict(instance), indent=2))

    # quality + verifiable list
    (task_dir / "quality_report.json").write_text(json.dumps(quality_payload, indent=2))
    publish_task_permissions(task_dir)
    append_verifiable_task(output_root, ref.instance_id, quality_payload)

    return task_dir


def build_forward_instance(
    ref: RepoRef,
    reference: ReferenceArtifacts,
    tests: TestArtifacts,
    spec: SpecArtifacts,
    env: EnvArtifacts,
) -> ForwardInstance:
    repo_env = reference.repo_env
    manifest = tests.test_manifest
    return ForwardInstance(
        instance_id=ref.instance_id,
        document=spec.document or "",
        pypi_name=repo_env.pypi_name if repo_env else None,
        image_url=env.inference_image or "",
        user=repo_env.user if repo_env else ref.owner,
        repo=ref.name,
        workdir=repo_env.workdir if repo_env else "/workspace/repo",
        unit_test=manifest.get("unit_test", []),
        test_patch=manifest.get("test_patch", ""),
        test_binary_files=manifest.get("test_binary_files", []),
        difficulty=reference.profile.difficulty,
        test_files=manifest.get("test_files", []),
        passed_ptp=manifest.get("passed_ptp", manifest.get("unit_test", [])),
    )


def _merge_pool_evidence(quality: dict, spec: SpecArtifacts) -> dict:
    """Normalize document/test pool evidence at the final writer boundary.

    Fresh generation records the document pool in ``docs_manifest`` while the
    measured selection records the test pool.  Historical callers may provide
    only one of those records, so this helper is deliberately additive and
    never discards an already-recorded reason.
    """
    payload = dict(quality) if isinstance(quality, dict) else {}
    manifest = spec.docs_manifest if isinstance(spec.docs_manifest, dict) else {}
    selection = payload.get("selection")
    selection = selection if isinstance(selection, dict) else {}

    document_pool = str(manifest.get("pool") or payload.get("document_pool") or "standard")
    document_pool_reason = manifest.get("pool_reason")
    if document_pool_reason is None:
        document_pool_reason = payload.get("document_pool_reason")

    test_pool = str(payload.get("test_pool") or selection.get("pool") or "standard")
    test_pool_reason = payload.get("test_pool_reason")
    if test_pool_reason is None:
        test_pool_reason = selection.get("pool_reason")

    # A document contract overflow is a hard-pool classification in its own
    # right and takes precedence over a standard/test-pool label.  Otherwise
    # preserve the measured selection's hard reason.
    if document_pool == "hard" or document_pool_reason:
        pool = "hard"
        pool_reason = document_pool_reason or "document-contract-exceeds-budget"
    elif test_pool == "hard" or test_pool_reason:
        pool = "hard"
        pool_reason = test_pool_reason or "measured-test-count-over-limit"
    else:
        pool = str(payload.get("pool") or test_pool or "standard")
        pool_reason = payload.get("pool_reason")
        if pool_reason is None:
            pool_reason = test_pool_reason

    payload.update(
        {
            "pool": pool,
            "pool_reason": pool_reason,
            "document_pool": document_pool,
            "document_pool_reason": document_pool_reason,
            "test_pool": test_pool,
            "test_pool_reason": test_pool_reason,
        }
    )
    return payload


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #


def _task_toml(
    ref: RepoRef,
    reference: ReferenceArtifacts,
    env: EnvArtifacts,
    quality: dict | None = None,
) -> str:
    quality = quality if isinstance(quality, dict) else {}
    pool = str(quality.get("pool") or "standard")
    pool_reason = quality.get("pool_reason")
    document_pool = str(quality.get("document_pool") or "standard")
    document_pool_reason = quality.get("document_pool_reason")
    test_pool = str(quality.get("test_pool") or pool)
    test_pool_reason = quality.get("test_pool_reason")
    pool_metadata = (
        f"pool = {json.dumps(pool)}\n"
        f"document_pool = {json.dumps(document_pool)}\n"
        f"test_pool = {json.dumps(test_pool)}\n"
    )
    if pool_reason is not None:
        pool_metadata += f"pool_reason = {json.dumps(str(pool_reason))}\n"
    if document_pool_reason is not None:
        pool_metadata += f"document_pool_reason = {json.dumps(str(document_pool_reason))}\n"
    if test_pool_reason is not None:
        pool_metadata += f"test_pool_reason = {json.dumps(str(test_pool_reason))}\n"
    return (
        'version = "1.0"\n\n'
        "[task]\n"
        f'name = "programgen-forward/{ref.instance_id}"\n'
        "authors = []\n"
        'keywords = ["pgwob", "doc2repo", "from-scratch"]\n\n'
        "[metadata]\n"
        f'repository = "{ref.owner}/{ref.name}"\n'
        f'commit = "{ref.commit}"\n'
        f'language = "{reference.profile.language}"\n'
        'category = "doc2repo"\n'
        'programgen_mode = "forward"\n'
        f'harbor_runtime_contract = "{RUNTIME_CONTRACT}"\n'
        f'artifact_contract_version = "{ARTIFACT_CONTRACT_VERSION}"\n'
        f'renderer_schema_version = "{RENDERER_SCHEMA_VERSION}"\n'
        f'runtime = "{_runtime_metadata(reference, "runtime")}"\n'
        f'runtime_version = "{_runtime_metadata(reference, "version")}"\n'
        + _native_profile_metadata(reference)
        + pool_metadata
        + "\n"
        "[verifier]\n"
        "timeout_sec = 3600.0\n"
        'network_mode = "no-network"\n'
        # The verifier runs in the SAME container as the agent, so the
        # repository the agent reconstructed at /workspace/repo (plus the image's
        # pre-provisioned deps) is present when test.sh re-applies the test patch
        # and runs the suite.
        'environment_mode = "shared"\n\n'
        "[agent]\n"
        "timeout_sec = 7200.0\n"
        'network_mode = "no-network"\n\n'
        "[environment]\n"
        "build_timeout_sec = 1800.0\n"
        "cpus = 4\n"
        "memory_mb = 8192\n"
        "storage_mb = 20480\n"
        "gpus = 0\n"
        "allow_internet = false\n"
        'network_mode = "public"\n'
        "mcp_servers = []\n"
    )


def _runtime_metadata(reference: ReferenceArtifacts, key: str) -> str:
    repo_env = reference.repo_env
    if repo_env is None or not isinstance(repo_env.runtime_manifest, dict):
        return ""
    return str(repo_env.runtime_manifest.get(key) or "").replace('"', "")


def _native_profile_metadata(reference: ReferenceArtifacts) -> str:
    repo_env = reference.repo_env
    manifest = repo_env.runtime_manifest if repo_env else {}
    profile = manifest.get("build_profile") if isinstance(manifest, dict) else None
    if not isinstance(profile, dict):
        return ""
    return f"native_build_profile = {json.dumps(profile, sort_keys=True)}\n"


def _test_sh(
    test_command: list[str],
    python_install_contract: dict | None = None,
    *,
    language: str | None = None,
) -> str:
    cmd = shlex.join(test_command) or "false"
    command_text = " ".join(test_command).lower()
    is_python = (
        language == "python"
        if language is not None
        else "pytest" in command_text or "python" in command_text
    )
    py_install = ""
    if is_python:
        try:
            contract = PythonInstallContract(**(python_install_contract or {}))
        except TypeError:
            contract = None
        if contract is None:
            py_install = (
                "echo 'missing Python install contract' > \"$OUT_FILE\"\n"
                "grade_and_exit install python-install-contract-missing 86\n"
            )
        else:
            setup = python_contract_runtime_shell(contract)
            if contract.runtime_strategy == "editable-install":
                py_install = (
                    f"if ! {setup} "
                    ">/logs/verifier/pip-install.log 2>&1; then\n"
                    '  cat /logs/verifier/pip-install.log > "$OUT_FILE"\n'
                    "  grade_and_exit install python-install-contract-failed 86\n"
                    "fi\n"
                )
            else:
                py_install = setup + "\n"
    rust_sidecar_setup = (
        "if ! python3 - <<'PY' >\"$OUT_FILE\" 2>&1\n"
        "from pathlib import Path\n"
        f"for sidecar in Path('.').rglob('*{RUST_TEST_SIDECAR_SUFFIX}'):\n"
        f"    target_name = sidecar.name.removesuffix('{RUST_TEST_SIDECAR_SUFFIX}') + '.rs'\n"
        "    target = sidecar.with_name(target_name)\n"
        "    if not target.is_file():\n"
        "        raise SystemExit(f'missing Rust source for hidden tests: {target}')\n"
        "    block = sidecar.read_text(encoding='utf-8')\n"
        "    if not block.strip():\n"
        "        raise SystemExit(f'empty Rust hidden-test sidecar: {sidecar}')\n"
        "    source = target.read_text(encoding='utf-8')\n"
        "    if block not in source:\n"
        "        target.write_text(source.rstrip() + '\\n\\n' + block, encoding='utf-8')\n"
        "PY\n"
        "then\n"
        '  cat "$OUT_FILE"\n'
        "  grade_and_exit rust-hidden-tests rust-hidden-test-injection-failed 1\n"
        "fi\n"
        if "cargo test" in command_text
        else ""
    )
    return (
        "#!/bin/bash\n"
        "# Harbor verifier: inject the hidden suite, run it, and score against the\n"
        "# generation-time measured test count. Every path emits reward + metrics.\n"
        "set -uo pipefail\n"
        "mkdir -p /logs/verifier\n"
        'cd "${WORKDIR:-/workspace/repo}"\n'
        "OUT_FILE=/logs/verifier/test-output.log\n"
        ': > "$OUT_FILE"\n'
        'EXPECTED=$(python3 -c \'import json; d=json.load(open("/tests/tests.json")); '
        'print(int(d.get("expected_test_count") or d.get("measured_test_count") or 0))\' '
        "2>/dev/null || echo 0)\n"
        "grade_and_exit() {\n"
        '  local phase="$1" reason="$2" rc="$3"\n'
        '  python3 /tests/grader.py --output "$OUT_FILE" --return-code "$rc" '
        '--expected-count "$EXPECTED" --phase "$phase" --reason "$reason" >/dev/null\n'
        "  cat /logs/verifier/reward.txt\n"
        "  exit 0\n"
        "}\n"
        # Hidden paths are authoritative test payloads. Test discovery is kept
        # source-safe, so these paths cannot be production implementation files.
        "python3 - /tests/test_patch.diff <<'PY' 2>/dev/null || true\n"
        "import os, sys\n"
        "try:\n"
        "    lines = open(sys.argv[1], encoding='utf-8', errors='replace').read().splitlines()\n"
        "except OSError:\n"
        "    lines = []\n"
        "i = 0\n"
        "while i < len(lines):\n"
        "    line = lines[i]\n"
        "    if line.startswith('diff --git a/'):\n"
        "        rest = line[len('diff --git a/'):]\n"
        "        split = rest.find(' b/')\n"
        "        path = rest[:split] if split != -1 else None\n"
        "        is_new = False\n"
        "        j = i + 1\n"
        "        while j < len(lines) and not lines[j].startswith('diff --git '):\n"
        "            is_new = is_new or lines[j].startswith('new file mode')\n"
        "            j += 1\n"
        "        if is_new and path and os.path.isfile(path):\n"
        "            try:\n"
        "                os.remove(path)\n"
        "            except OSError:\n"
        "                pass\n"
        "        i = j\n"
        "        continue\n"
        "    i += 1\n"
        "PY\n"
        "PATCH_APPLIED=0\n"
        "if git apply --check /tests/test_patch.diff 2>/dev/null; then\n"
        "  git apply /tests/test_patch.diff 2>/dev/null && PATCH_APPLIED=1\n"
        "elif git apply --reverse --check /tests/test_patch.diff 2>/dev/null; then\n"
        "  PATCH_APPLIED=1\n"
        "elif patch --dry-run -p1 < /tests/test_patch.diff >/dev/null 2>&1; then\n"
        "  patch -p1 < /tests/test_patch.diff >/dev/null 2>&1 && PATCH_APPLIED=1\n"
        "fi\n"
        'if [ "$PATCH_APPLIED" -ne 1 ]; then\n'
        "  echo 'hidden test patch could not be applied' > \"$OUT_FILE\"\n"
        "  grade_and_exit patch hidden-test-patch-failed 1\n"
        "fi\n"
        f"{py_install}"
        "if [ -d /tests/test_assets ]; then\n"
        '  find /tests/test_assets -mindepth 1 -maxdepth 1 -exec cp -a -t "$PWD" -- {} +\n'
        "fi\n"
        f"{rust_sidecar_setup}"
        f'timeout --signal=TERM --kill-after=30s 3300s {cmd} 2>&1 | tail -c 1500000 > "$OUT_FILE"\n'
        "RC=${PIPESTATUS[0]}\n"
        'cat "$OUT_FILE"\n'
        'if [ "$RC" -eq 124 ] || [ "$RC" -eq 137 ]; then\n'
        '  grade_and_exit tests verifier-timeout "$RC"\n'
        "fi\n"
        'python3 /tests/grader.py --output "$OUT_FILE" --return-code "$RC" '
        '--expected-count "$EXPECTED" --phase tests >/dev/null\n'
        "cat /logs/verifier/reward.txt\n"
    )


def assemble_forward_tests_dir(
    tests_dir: Path,
    *,
    forward_dir: Path,
    test_command: list[str],
    python_install_contract: dict | None,
    test_manifest: dict,
    language: str | None = None,
) -> Path:
    """Write the runnable Harbor verifier harness (test.sh + grader.py + tests.json +
    test_patch.diff) into tests_dir. This is the SAME harness the published task ships;
    the final-image gate builds it into a temp dir so it can re-run golden closed-book
    BEFORE publish (when the output task dir does not yet exist)."""
    tests_dir.mkdir(parents=True, exist_ok=True)
    _copy_if(forward_dir / "test_patch.diff", tests_dir / "test_patch.diff")
    _copy_if(Path(__file__).with_name("grader.py"), tests_dir / "grader.py")
    (tests_dir / "test.sh").write_text(
        _test_sh(test_command, python_install_contract, language=language)
    )
    (tests_dir / "test.sh").chmod(0o755)
    (tests_dir / "tests.json").write_text(
        json.dumps(
            {
                "passed_ptp": test_manifest.get("passed_ptp", test_manifest.get("unit_test", [])),
                "test_files": test_manifest.get("test_files", []),
                "test_command": test_command,
                "test_payload_contract": test_manifest.get("test_payload_contract"),
                "unit_test": test_manifest.get("unit_test", []),
                "expected_test_count": int(test_manifest.get("test_count") or 0),
                "measured_test_count": int(test_manifest.get("test_count") or 0),
                "enumerated_test_count": int(
                    test_manifest.get(
                        "enumerated_test_count",
                        len(test_manifest.get("unit_test", [])),
                    )
                    or 0
                ),
                "test_count_source": test_manifest.get("test_count_source", "measured-suite"),
                "python_install_contract": python_install_contract,
                "test_binary_files": test_manifest.get("test_binary_files", []),
                "artifact_contract_version": ARTIFACT_CONTRACT_VERSION,
                "renderer_schema_version": RENDERER_SCHEMA_VERSION,
                "test_import_contract": test_manifest.get("test_import_contract", []),
                "test_import_contract_digest": test_manifest.get("test_import_contract_digest"),
            },
            indent=2,
        )
    )
    return tests_dir


def _copy_if(src: Path, dest: Path) -> None:
    if src.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)


def _chmod_if(path: Path) -> None:
    if path.exists():
        path.chmod(0o755)


def _copytree_if(
    src: Path,
    dest: Path,
    *,
    preserve_paths: tuple[str, ...] = (),
) -> None:
    """Copy the full repo into the task's environment/ as the `docker build`
    context for the inference image's `COPY repo/ .` (git + heavy build caches
    excluded; deps are (re)provisioned at build time).

    `.git` is excluded on purpose: a nested `.git` cannot be committed into this
    repo (git treats it as an embedded repository), and VCS-based build backends
    (hatch-vcs / setuptools-scm) are handled without it via
    SETUPTOOLS_SCM_PRETEND_VERSION in the provision command."""
    if src.exists():
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(
            src,
            dest,
            symlinks=True,
            ignore=canonical_repository_copy_ignore(src),
        )
        copy_preserved_repository_paths(src, dest, preserve_paths)
        # Production artifacts can originate from secure temp directories with
        # 0700/0600 modes. Harbor may stage a Docker context under a different
        # uid, so make the copied context portable without changing contents or
        # removing any existing executable bit.
        dest.chmod(dest.stat().st_mode | 0o555)
        for path in dest.rglob("*"):
            if path.is_symlink():
                continue
            if path.is_dir():
                path.chmod(path.stat().st_mode | 0o555)
            elif path.is_file():
                path.chmod(path.stat().st_mode | 0o444)


_STRIP_DIR_NAMES = {
    "tests",
    "test",
    "spec",
    "specs",
    "__tests__",
    "docs",
    "doc",
    "examples",
    "example",
    ".pytest_cache",
    "__pycache__",
    "target",
    "build",
    "dist",
    ".github",
    ".idea",
    ".pdm-build",
    ".pdm-python",
    ".claude",
    ".codex",
    ".worktrees",
}


def _copy_closed_workspace(
    src: Path,
    dest: Path,
    *,
    remove_paths: tuple[str, ...] = (),
) -> None:
    """Create the Harbor/K8s initial workspace: build config is kept, but the
    target repo's source, tests, docs/examples, and caches are stripped."""
    _copytree_if(src, dest)
    for relative in remove_paths:
        path = dest / relative
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    for path in sorted(dest.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir() and path.name in _STRIP_DIR_NAMES:
            shutil.rmtree(path, ignore_errors=True)
            continue
        if path.is_file() and (
            (is_source_path(path) and path != dest / "setup.py")
            or (
                path.suffix.lower() in DOC_SUFFIXES
                and path.name.lower() not in LICENSE_DOCUMENT_NAMES
            )
        ):
            path.unlink(missing_ok=True)
            continue
        if path.is_file() and (path.name == ".coverage" or path.name.endswith(".egg-link")):
            path.unlink(missing_ok=True)
    for path in sorted(dest.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass


def _copy_golden_assets(repo_path: Path, binary_files: list[str], dest: Path) -> int:
    """Copy the repo's non-text test fixtures (e.g. sample images) into
    solution/golden_assets/, preserving relative layout. Returns the count."""
    n = 0
    for rel in binary_files:
        src = repo_path / rel
        if not src.is_file():
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
        n += 1
    return n


def _solve_sh(n_assets: int = 0) -> str:
    """Harbor oracle solution: restore the original repository into the live
    workspace. The verifier owns running tests and writing reward."""
    restore_assets = "cp -r /solution/golden_assets/. . 2>/dev/null || true\n" if n_assets else ""
    return (
        "#!/bin/bash\n"
        "# Harbor oracle: restore the original repository into the current task workspace.\n"
        "set -euo pipefail\n"
        'WORKDIR="${WORKDIR:-/workspace/repo}"\n'
        'mkdir -p "$WORKDIR"\n'
        'cd "$WORKDIR"\n'
        "if [ -s /solution/golden.patch ]; then\n"
        "  git apply --check /solution/golden.patch\n"
        "  git apply /solution/golden.patch\n"
        "fi\n"
        f"{restore_assets}"
    )


def _verify_sh(
    env: EnvArtifacts,
    test_command: list[str],
    n_assets: int = 0,
) -> str:
    """Build the shipped images and run the exact oracle plus verifier payload."""
    del test_command, n_assets
    image = shlex.quote(env.evaluation_image or env.inference_image or "pgwob-task:eval")
    return (
        "#!/bin/bash\n"
        "# Exact final-artifact admission self-check.\n"
        "set -euo pipefail\n"
        'HERE="$(cd "$(dirname "$0")/.." && pwd)"\n'
        'bash "$HERE/environment/build_env.sh"\n'
        "docker run --rm \\\n"
        '  -v "$HERE/tests:/tests:ro" \\\n'
        '  -v "$HERE/solution:/solution:ro" \\\n'
        "  -w /workspace/repo \\\n"
        f"  {image} bash -lc '\n"
        "    set -euo pipefail\n"
        "    bash /solution/solve.sh\n"
        "    bash /tests/test.sh\n"
        '    test "$(cat /logs/verifier/reward.txt)" = "1"\n'
        "  '\n"
        'echo "self-check OK: exact eval image + oracle + verifier passed"\n'
    )


def _solution_readme() -> str:
    return (
        "# Solution (reference, closed-book task)\n\n"
        "This is a doc-to-repo task: the model must reconstruct the whole repository "
        "from `../instruction.md` with source and tests stripped. There is no small "
        "bug-fix patch; the reference is the repository's ORIGINAL implementation.\n\n"
        "- `golden.patch` — a unified diff that recreates the COMPLETE original "
        "repository text (implementation + its own tests) verbatim.\n"
        "- `golden_assets/` — binary test fixtures (e.g. sample images) that cannot "
        "travel through a text patch, in their original repo-relative layout.\n"
        "- `solve.sh` — Harbor oracle script: restores `golden.patch` + "
        "`golden_assets/` into the live workspace; Harbor then runs `tests/test.sh`.\n"
        "- `verify.sh` — reproducible admission self-check: builds the inference "
        "image, restores `golden.patch` + `golden_assets/`, runs the test suite, and "
        "asserts the tests actually ran and passed. This proves the task is solvable "
        '(the same "original implementation + tests = pass" gate used at generation).\n\n'
        "`../tests/` (test_patch + eval Dockerfile) is for grading a MODEL "
        "submission; `verify.sh` here is for proving the task itself is well-formed.\n"
    )
