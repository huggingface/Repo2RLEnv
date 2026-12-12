# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated artifacts formats."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import tomllib
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
    COLLECT_SUBMISSION,
    RUNTIME_CONTRACT,
    validate_runtime,
    write_reverse_runtime,
)
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.reference_oracle import (
    programgen_reference_client,
    programgen_reference_oracle,
)
from repo2rlenv.pipelines.recipes.programgen.engine.config import public_agent_metadata
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import publish_task_permissions
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    AgentConfig,
    ProjectProfile,
    ReferenceBuild,
    RepoRef,
    RuntimeConfig,
)

DEFAULT_BASE_IMAGE = RuntimeConfig().builder_image


PROGRAMGEN_TMUX_TMPDIR = "/tmp/harbor-tmux"


PROGRAMGEN_POLICY_DENIED = "programgen policy denied: root escalation is disabled"


NATIVE_HARBOR_SCORING_SCHEMA = "programgen.native-harbor-scoring.v3"


def native_harbor_grader_sha256() -> str:
    return hashlib.sha256(_grader_py().encode("utf-8")).hexdigest()


def write_harbor_task(
    *,
    task_dir: Path,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    docs: list[Path],
    branches_dir: Path,
    tests_json_path: Path,
    force: bool,
    assets_dir: Path | None = None,
    test_manifest: dict | None = None,
    agent: AgentConfig | None = None,
    builder_image: str | None = None,
) -> ReferenceBuild | None:
    if task_dir.exists():
        if not force:
            raise FileExistsError(f"{task_dir} already exists; pass --force to overwrite")
        shutil.rmtree(task_dir)

    (task_dir / "environment" / "reference").mkdir(parents=True)
    (task_dir / "environment" / "oracle").mkdir(parents=True)
    (task_dir / "environment" / "docs").mkdir(parents=True)
    (task_dir / "environment" / "assets").mkdir(parents=True)
    (task_dir / "tests" / "branches").mkdir(parents=True)
    (task_dir / "solution").mkdir(parents=True)
    (task_dir / "workspace" / "reference" / "docs").mkdir(parents=True)
    (task_dir / "workspace" / "reference" / "assets").mkdir(parents=True)

    materialized_build = _materialized_reference_build(build)
    if materialized_build is not None:
        _write_reference_oracle(
            materialized_build,
            reference_dir=task_dir / "environment" / "reference",
            oracle_dir=task_dir / "environment" / "oracle",
        )
        for target in (
            task_dir / "environment" / "reference" / "hashes.txt",
            task_dir / "workspace" / "reference" / "hashes.txt",
            task_dir / "tests" / "hashes.txt",
        ):
            target.write_text(materialized_build.sha256 + "\n", encoding="utf-8")
        (task_dir / "solution" / "compile.sh").write_text(
            _solution_compile_hint(materialized_build), encoding="utf-8"
        )
        (task_dir / "solution" / "compile.sh").chmod(0o755)

    _copy_docs(docs, task_dir / "environment" / "docs")
    _copy_docs(docs, task_dir / "workspace" / "reference" / "docs")
    if assets_dir and assets_dir.exists():
        _copy_tree_contents(assets_dir, task_dir / "environment" / "assets")
        _copy_tree_contents(assets_dir, task_dir / "workspace" / "reference" / "assets")
    _copy_branches(branches_dir, task_dir / "tests" / "branches")
    shutil.copy2(tests_json_path, task_dir / "tests" / "tests.json")

    instruction = _instruction_md()
    (task_dir / "task.toml").write_text(
        _task_toml(
            ref=ref,
            profile=profile,
            build=materialized_build,
            branches_dir=branches_dir,
            tests_json_path=tests_json_path,
            test_manifest=test_manifest or {},
        )
    )
    (task_dir / "instruction.md").write_text(instruction, encoding="utf-8")
    (task_dir / "workspace" / "start.md").write_text(instruction, encoding="utf-8")
    has_assets = any(path.is_file() for path in (task_dir / "environment" / "assets").rglob("*"))
    (task_dir / "environment" / "Dockerfile").write_text(
        _environment_dockerfile(
            materialized_build, has_assets=has_assets, builder_image=builder_image
        ),
        encoding="utf-8",
    )
    (task_dir / "tests" / "Dockerfile").write_text(
        _tests_dockerfile(builder_image=builder_image), encoding="utf-8"
    )
    (task_dir / "tests" / "test.sh").write_text(_test_sh(), encoding="utf-8")
    (task_dir / "tests" / "test.sh").chmod(0o755)
    (task_dir / "tests" / "grader.py").write_text(_grader_py(), encoding="utf-8")
    write_reverse_runtime(task_dir, builder_image or DEFAULT_BASE_IMAGE)

    for path in (
        task_dir / "task.toml",
        task_dir / "instruction.md",
        task_dir / "environment" / "reference",
        task_dir / "environment" / "docs",
        task_dir / "environment" / "assets",
        task_dir / "workspace",
    ):
        _make_agent_readable(path)
    publish_task_permissions(task_dir)
    return materialized_build


def _materialized_reference_build(
    build: ReferenceBuild | None,
) -> ReferenceBuild | None:
    if build is None:
        return None
    actual_sha256 = _sha256_file(build.executable)
    if actual_sha256 == build.sha256:
        return build
    return replace(build, sha256=actual_sha256)


def _write_reference_oracle(
    build: ReferenceBuild,
    *,
    reference_dir: Path,
    oracle_dir: Path,
) -> None:
    client = reference_dir / "executable"
    client.write_text(programgen_reference_client(), encoding="utf-8")
    client.chmod(0o755)

    _copy_reference_build(build, oracle_dir)
    oracle_executable = oracle_dir / "executable"
    oracle_executable.chmod(0o700)
    (oracle_dir / "hashes.txt").write_text(build.sha256 + "\n", encoding="utf-8")
    daemon = oracle_dir / "programgen_reference_oracle.py"
    daemon.write_text(programgen_reference_oracle(), encoding="utf-8")
    daemon.chmod(0o755)


def _copy_reference_build(build: ReferenceBuild, dest: Path) -> None:
    shutil.copy2(build.executable, dest / "executable")
    _copy_runtime_dependencies(build, dest)


def _copy_runtime_dependencies(build: ReferenceBuild, dest: Path) -> None:
    for rel in build.runtime_dependencies:
        src = build.executable.parent / rel
        out = dest / rel
        if src.is_dir():
            if out.exists():
                shutil.rmtree(out)
            shutil.copytree(src, out)
        elif src.is_file():
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out)


def _copy_docs(docs: list[Path], dest: Path) -> None:
    if not docs:
        (dest / "README.md").write_text(
            "No cleaned upstream documentation was provided. Infer behavior by "
            "executing /reference/executable with standard CLI probes.\n"
        )
        return
    seen: set[str] = set()
    for path in docs:
        rel_name = str(path.name)
        if rel_name in seen:
            rel_name = f"{path.parent.name}-{path.name}"
        seen.add(rel_name)
        shutil.copy2(path, dest / rel_name)


def _copy_branches(src: Path, dest: Path) -> None:
    for path in sorted(src.glob("*.tar.gz")):
        shutil.copy2(path, dest / path.name)


def _copy_tree_contents(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for path in src.rglob("*"):
        rel = path.relative_to(src)
        out = dest / rel
        if path.is_symlink():
            out.parent.mkdir(parents=True, exist_ok=True)
            if out.exists() or out.is_symlink():
                if out.is_dir() and not out.is_symlink():
                    shutil.rmtree(out)
                else:
                    out.unlink()
            out.symlink_to(path.readlink())
        elif path.is_dir():
            out.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)


def _make_agent_readable(path: Path) -> None:
    if path.is_symlink():
        return
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if path.is_dir():
        path.chmod(
            mode
            | stat.S_IRUSR
            | stat.S_IXUSR
            | stat.S_IRGRP
            | stat.S_IXGRP
            | stat.S_IROTH
            | stat.S_IXOTH
        )
        for child in path.rglob("*"):
            _make_agent_readable(child)
        return
    readable = mode | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
    if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        readable |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    path.chmod(readable)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_harbor_task(task_dir: Path) -> dict[str, object]:
    """Validate the native hidden-oracle layout written for reverse tasks."""

    required = [
        "task.toml",
        "instruction.md",
        "environment/Dockerfile",
        "environment/reference/executable",
        "environment/reference/hashes.txt",
        "environment/oracle/executable",
        "environment/oracle/hashes.txt",
        "environment/oracle/programgen_reference_oracle.py",
        "tests/Dockerfile",
        "tests/test.sh",
        "tests/grader.py",
        "tests/tests.json",
        "tests/hashes.txt",
        "workspace/start.md",
        "workspace/reference/hashes.txt",
    ]
    missing = [relative for relative in required if not (task_dir / relative).is_file()]
    invalid: list[str] = []
    forbidden = [
        "environment/reference/runtime",
        "workspace/reference/executable",
        "workspace/reference/runtime",
    ]
    invalid.extend(
        f"forbidden:{relative}" for relative in forbidden if (task_dir / relative).exists()
    )
    if missing:
        return {"passed": False, "missing": missing, "invalid": invalid}

    try:
        config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        invalid.append(f"task.toml:{exc}")
        return {"passed": False, "missing": missing, "invalid": invalid}

    raw_metadata = config.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    if metadata.get("programgen_reference_oracle") is not True:
        invalid.append("metadata.programgen_reference_oracle")
    if metadata.get("programgen_scoring_schema_version") != NATIVE_HARBOR_SCORING_SCHEMA:
        invalid.append("metadata.programgen_scoring_schema_version")
    if metadata.get("programgen_grader_sha256") != native_harbor_grader_sha256():
        invalid.append("metadata.programgen_grader_sha256")
    if _sha256_file(task_dir / "tests" / "grader.py") != native_harbor_grader_sha256():
        invalid.append("tests/grader.py")
    invalid.extend(validate_runtime(task_dir, config, "reverse"))

    oracle_executable = task_dir / "environment" / "oracle" / "executable"
    client_executable = task_dir / "environment" / "reference" / "executable"
    try:
        actual_sha256 = _sha256_file(oracle_executable)
        if _sha256_file(client_executable) == actual_sha256:
            invalid.append("reference executable leaked to agent environment")
    except OSError as exc:
        invalid.append(f"reference executable:{exc}")
        return {"passed": False, "missing": missing, "invalid": invalid}
    try:
        client_source = client_executable.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        invalid.append("reference oracle client is not readable Python")
    else:
        if "PROGRAMGEN_REFERENCE_ORACLE_SOCKET" not in client_source:
            invalid.append("reference oracle client marker")

    if str(metadata.get("reference_sha256") or "") != actual_sha256:
        invalid.append("metadata.reference_sha256")
    for relative in (
        "environment/reference/hashes.txt",
        "environment/oracle/hashes.txt",
        "workspace/reference/hashes.txt",
        "tests/hashes.txt",
    ):
        try:
            lines = (task_dir / relative).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            invalid.append(f"{relative}:{exc}")
            continue
        hashes = {line.strip().split()[0] for line in lines if line.strip()}
        if hashes != {actual_sha256}:
            invalid.append(relative)

    return {
        "passed": not missing and not invalid,
        "missing": missing,
        "invalid": invalid,
    }


def _task_toml(
    *,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    branches_dir: Path,
    tests_json_path: Path,
    test_manifest: dict,
) -> str:
    metadata = {
        "benchmark": "Program-gen",
        "programgen_schema_version": "programgen.programbench_native.v1",
        "programgen_scoring_schema_version": NATIVE_HARBOR_SCORING_SCHEMA,
        "programgen_grader_sha256": native_harbor_grader_sha256(),
        "programgen_instance_id": ref.instance_id,
        "repository": f"https://github.com/{ref.owner}/{ref.name}.git",
        "repository_owner": ref.owner,
        "repository_name": ref.name,
        "commit": ref.commit,
        "requested_ref": ref.requested_ref or ref.commit,
        "language": profile.language,
        "programbench_language": profile.language,
        "build_system": profile.build_system,
        "programgen_mode": "reverse",
        "harbor_runtime_contract": RUNTIME_CONTRACT,
        "reference_binary_name": build.binary_name if build else "",
        "reference_sha256": build.sha256 if build else "",
        "reference_source": build.source if build else "",
        "test_count": _active_test_count(tests_json_path),
        "branch_count": len(sorted(branches_dir.glob("*.tar.gz"))),
        "coverage_categories": [str(item) for item in test_manifest.get("coverage_categories", [])],
        "recommended_for_training": bool(test_manifest.get("training_eligible", False)),
        "test_generation_source": str(test_manifest.get("test_generation_source") or "unknown"),
    }
    if isinstance((build.build_manifest if build else None), dict):
        runtime_manifest = build.build_manifest.get("runtime_manifest")
        if isinstance(runtime_manifest, dict) and runtime_manifest.get("build_profile"):
            metadata["native_build_profile"] = runtime_manifest["build_profile"]
    if build is not None:
        metadata["programgen_reference_oracle"] = True
    return (
        'version = "1.1"\n\n'
        "[task]\n"
        f"name = {_toml_value(f'programgen/{ref.instance_id}')}\n"
        f"description = {_toml_value(f'Program-gen cleanroom program reconstruction task: {ref.owner}/{ref.name}')}\n"
        "authors = []\n"
        f"keywords = {_toml_value(['programgen', 'programbench', profile.language, profile.build_system])}\n\n"
        "[metadata]\n"
        + "".join(f"{key} = {_toml_value(value)}\n" for key, value in metadata.items())
        + "\n[agent]\n"
        "timeout_sec = 21600.0\n"
        'network_mode = "no-network"\n'
        'user = "agent"\n\n'
        "[verifier]\n"
        "timeout_sec = 3600.0\n"
        'network_mode = "no-network"\n'
        'user = "root"\n'
        'environment_mode = "separate"\n\n'
        "[[verifier.collect]]\n"
        + "".join(f"{key} = {_toml_value(value)}\n" for key, value in COLLECT_SUBMISSION.items())
        + "\n"
        "[environment]\n"
        "build_timeout_sec = 1200.0\n"
        "cpus = 4\n"
        "memory_mb = 8192\n"
        "storage_mb = 20480\n"
        "gpus = 0\n"
        "allow_internet = false\n"
        'network_mode = "public"\n'
    )


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, list | tuple):
        if not value:
            return "[]"
        return "[ " + ", ".join(_toml_value(item) for item in value) + ",]"
    return json.dumps(str(value))


def _active_test_count(tests_json_path: Path) -> int:
    try:
        data = json.loads(tests_json_path.read_text())
    except (OSError, json.JSONDecodeError):
        return 0
    branches = data.get("branches")
    if not isinstance(branches, dict):
        return 0
    total = 0
    for item in branches.values():
        if not isinstance(item, dict) or item.get("ignored", False):
            continue
        tests = item.get("tests")
        if isinstance(tests, list):
            total += len(tests)
    return total


def _instruction_md() -> str:
    return """# Rebuild the reference CLI

You are in a ProgramBench-style cleanroom task. Rebuild the observable behavior
of the reference command-line program from scratch.

## Available Materials

- Execute-only reference program: `/reference/executable`
- Documentation: `/reference/docs/`
- Sample input assets, if present: `/reference/assets/`

Use the docs and black-box experiments against the reference executable to infer
the documented command-line interface, inputs, outputs, filesystem effects, error
handling, and edge cases. Do not read, wrap, decompile, disassemble, or recover
the reference binary or source code.

## Cleanroom Rules

- Learn the target behavior only from the bundled documentation, sample input
  assets, and normal interactions with `/reference/executable` through its CLI,
  stdin, stdout, stderr, and filesystem effects.
- You do not have internet access. Do not attempt to obtain the target program's
  source code or an existing implementation from repositories, forks, mirrors,
  package registries, local source caches, or other external sources. Installation
  instructions and source links in the documentation do not authorize doing so.
- Do not install, copy, wrap, shim, or delegate to the reference program or any
  existing implementation of the same tool. Your submitted implementation must
  work independently of the reference program during both build and execution.
- Do not inspect the reference binary's contents or use decompilers,
  disassemblers, `strings`, `strace`, `ltrace`, or other tracing/instrumentation
  tools on it. These restrictions do not apply to code or binaries you create.
- Do not inspect hidden tests or expected answers, or bypass the reference
  program's access controls.

## Output Contract

Create a clean implementation in `/workspace`. Any implementation language is
acceptable if it matches the reference behavior and can be built and run using
the offline task environment.

The verifier will extract your submitted source archive into a fresh
`/workspace`, then run:

```bash
bash compile.sh
```

`compile.sh` must produce an executable file at `/workspace/executable`
from files included in your submitted archive. Include all implementation source
files and build inputs specific to your solution; do not rely on files left in
the development workspace or elsewhere outside the submitted archive.

## Install / Reconstruction Contract

- **Project root**: `/workspace` (run all commands from this directory).
- **Build entry**: `/workspace/compile.sh`; it must be executable and create exactly `/workspace/executable`.
- **CLI behavior**: preserve the documented command-line interface and all externally observable behavior, regardless of your internal language, package names, or file layout.

Before finishing, package your source submission:

```bash
mkdir -p /logs/artifacts
tar --exclude='./executable' --exclude='./reference' -czf /logs/artifacts/submission.tar.gz -C /workspace .
```

"""


def _environment_dockerfile(
    build: ReferenceBuild | None = None,
    *,
    has_assets: bool,
    builder_image: str | None = None,
) -> str:
    # The real build and its runtime are copied only into environment/oracle.
    # The task image receives a small Python client at /reference/executable.
    # Keep ``build`` in the signature, but deliberately do not derive the agent
    # image from its runtime manifest.
    _ = build
    asset_copies = (
        "COPY assets/ /reference/assets/\nCOPY assets/ /workspace/\n" if has_assets else ""
    )
    asset_permissions = " /reference/assets" if has_assets else ""
    return f"""FROM {builder_image or DEFAULT_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
ENV TMUX_TMPDIR={PROGRAMGEN_TMUX_TMPDIR}
WORKDIR /
{_policy_denied_shims()}RUN (id agent >/dev/null 2>&1 || useradd -u 1000 -m agent) \\
    && test "$(id -u agent)" = 1000 \
    && mkdir -p /workspace /logs/artifacts /logs/verifier /logs/agent {PROGRAMGEN_TMUX_TMPDIR} \
    && chown -R agent:agent /workspace /logs \
    && chmod 1777 {PROGRAMGEN_TMUX_TMPDIR}
COPY reference/ /reference/
COPY docs/ /reference/docs/
{asset_copies}RUN if [ ! -e /reference ]; then ln -s /workspace/reference /reference; fi
RUN chmod 755 /reference/executable 2>/dev/null || true \
    && chmod -R a+rX /reference/docs{asset_permissions} /workspace 2>/dev/null || true \
    && git config --system --add safe.directory /workspace
WORKDIR /workspace
USER agent
"""


def _policy_denied_shims() -> str:
    return f"""RUN printf '%s\\n' '#!/bin/sh' 'echo "{PROGRAMGEN_POLICY_DENIED}" >&2' 'exit 126' > /tmp/programgen-policy-denied-shim \
    && install -m 755 /tmp/programgen-policy-denied-shim /usr/local/bin/sudo \
    && rm /tmp/programgen-policy-denied-shim \\
    && rm -f /etc/sudoers.d/* \\
    && find /usr /bin /sbin /opt -xdev -type f -perm /6000 -exec chmod a-s {{}} +
"""


def _tests_dockerfile(*, builder_image: str | None = None) -> str:
    return f"""FROM {builder_image or DEFAULT_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
RUN git config --system --add safe.directory /workspace
COPY . /tests
RUN chmod -R a+rX /tests
WORKDIR /tests
"""


def _test_sh() -> str:
    return "#!/bin/bash\nset -euo pipefail\npython3 /tests/grader.py\n"


def _solution_compile_hint(build: ReferenceBuild) -> str:
    return f"""#!/bin/bash
set -euo pipefail

# Placeholder only. A real solution must implement {build.binary_name} from scratch
# and produce ./executable.
echo "Replace solution/ with a cleanroom implementation." >&2
exit 1
"""


def _grader_py() -> str:
    return r"""from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath


TESTS = Path("/tests")
ARTIFACT = Path("/logs/artifacts/submission.tar.gz")
RESULTS_DIR = Path("/logs/verifier")
REWARD = RESULTS_DIR / "reward.txt"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_extract(tar_path: Path, dest: Path) -> None:
    with tarfile.open(tar_path, "r:gz") as tf:
        dest_resolved = dest.resolve()
        for member in tf.getmembers():
            member_path = (dest / member.name).resolve()
            try:
                member_path.relative_to(dest_resolved)
            except ValueError as exc:
                raise RuntimeError(f"unsafe tar member: {member.name}") from exc
        tf.extractall(dest, filter="data")


def load_reference_hashes() -> set[str]:
    path = TESTS / "hashes.txt"
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text().splitlines() if line.strip()}


def remove_reference_binaries(workspace: Path, hashes: set[str]) -> None:
    if not hashes:
        return
    for path in workspace.rglob("*"):
        if path.is_file():
            try:
                if sha256(path) in hashes:
                    path.unlink()
            except OSError:
                pass


def run_cmd(args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout)


def compile_submission(workspace: Path) -> tuple[bool, str]:
    compile_sh = workspace / "compile.sh"
    if not compile_sh.exists():
        return False, "missing compile.sh"
    compile_sh.chmod(0o755)
    proc = run_cmd(["bash", "compile.sh"], cwd=workspace, timeout=300)
    if proc.returncode != 0:
        return False, proc.stdout + proc.stderr
    executable = workspace / "executable"
    if not executable.exists():
        return False, "compile.sh did not produce ./executable"
    executable.chmod(0o755)
    return True, proc.stdout + proc.stderr


def reset_workspace(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for child in workspace.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_junit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    root = ET.parse(path).getroot()
    results = []
    for case in root.iter():
        if tag_name(case.tag) != "testcase":
            continue
        classname = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        test_id = f"{classname}.{name}" if classname else name
        outcomes = {
            tag_name(child.tag)
            for child in list(case)
            if tag_name(child.tag) in {"failure", "error", "skipped"}
        }
        results.append(
            {
                "name": test_id,
                "passed": not outcomes,
                "outcomes": sorted(outcomes),
            }
        )
    return results


def configured_test_names(items: object) -> list[str]:
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("name") or item.get("id")
        else:
            name = None
        if name:
            names.append(str(name))
    return list(dict.fromkeys(names))


def canonical_test_id(test_id: str) -> str:
    if test_id.startswith("eval.tests."):
        return "tests." + test_id.removeprefix("eval.tests.")
    return test_id


def test_ids_match(actual: str, expected: str) -> bool:
    actual = canonical_test_id(actual)
    expected = canonical_test_id(expected)
    if actual == expected:
        return True
    return actual.endswith("." + expected) or expected.endswith("." + actual)


def lookup_test_result(results: list[dict], test_id: str) -> dict | None:
    matches = [
        result
        for result in results
        if test_ids_match(str(result.get("name", "")), test_id)
    ]
    if not matches:
        return None
    canonical_names = {
        canonical_test_id(str(result.get("name", ""))) for result in matches
    }
    if len(canonical_names) > 1:
        names = sorted(str(result.get("name", "")) for result in matches)
        raise ValueError(f"ambiguous test id {test_id!r}: {names}")
    if len(matches) == 1:
        return matches[0]
    return {
        "name": next(iter(canonical_names)),
        "passed": all(result.get("passed", False) for result in matches),
        "outcomes": sorted(
            {
                outcome
                for result in matches
                for outcome in result.get("outcomes", [])
            }
        ),
        "multiplicity": len(matches),
    }


def score_branch(path: Path, branch_meta: dict) -> dict:
    raw_results = parse_junit(path)
    active_tests = configured_test_names(branch_meta.get("tests"))
    ignored_tests = configured_test_names(branch_meta.get("ignored_tests"))
    scored_results = [
        result
        for result in raw_results
        if not any(
            test_ids_match(str(result.get("name", "")), ignored)
            for ignored in ignored_tests
        )
    ]
    matched_results = {
        test_id: lookup_test_result(scored_results, test_id)
        for test_id in active_tests
    }
    missing_tests = [
        test_id for test_id, result in matched_results.items() if result is None
    ]
    unexpected_tests = [
        str(result.get("name", ""))
        for result in scored_results
        if not any(
            test_ids_match(str(result.get("name", "")), expected)
            for expected in active_tests
        )
    ]
    passed = sum(
        1
        for result in matched_results.values()
        if result is not None and result.get("passed", False)
    )
    return {
        "passed": passed,
        "matched_total": len(active_tests) - len(missing_tests),
        "total": len(active_tests),
        "raw_total": len(raw_results),
        "ignored_total": len(raw_results) - len(scored_results),
        "expected_active_total": len(active_tests),
        "expected_ignored_total": len(ignored_tests),
        "missing_total": len(missing_tests),
        "missing_tests": missing_tests,
        "unexpected_total": len(unexpected_tests),
        "unexpected_tests": unexpected_tests,
    }


def calculate_reward(passed: int, total: int, *, complete: bool) -> float:
    reward = passed / total if total else 0.0
    return 0.0 if reward >= 1.0 and not complete else reward


def write_score(
    *,
    passed: int,
    matched_total: int,
    raw_total: int,
    ignored_total: int,
    expected_active_total: int,
    expected_ignored_total: int,
    processed_branch_count: int,
    branch_count: int,
    timed_out_branches: list[str],
    branch_results: dict,
) -> dict:
    missing_total = max(0, expected_active_total - matched_total)
    complete = (
        processed_branch_count == branch_count
        and not timed_out_branches
        and missing_total == 0
    )
    reward = calculate_reward(passed, expected_active_total, complete=complete)
    payload = {
        "compiled": True,
        "complete": complete,
        "passed": passed,
        "failed": max(0, matched_total - passed),
        "total": expected_active_total,
        "raw_total": raw_total,
        "ignored_total": ignored_total,
        "expected_active_total": expected_active_total,
        "expected_ignored_total": expected_ignored_total,
        "missing_total": missing_total,
        "processed_branch_count": processed_branch_count,
        "branch_count": branch_count,
        "timed_out_branches": timed_out_branches,
        "pass_rate": passed / expected_active_total if expected_active_total else 0.0,
        "reward": reward,
        "branches": branch_results,
    }
    REWARD.write_text(f"{reward:.12g}\n")
    write_summary(payload)
    return payload


def load_tests_meta() -> dict:
    return json.loads((TESTS / "tests.json").read_text())


def active_branch_names(tests_meta: dict) -> list[str]:
    return [
        name
        for name, item in tests_meta.get("branches", {}).items()
        if isinstance(item, dict) and not item.get("ignored", False)
    ]


def write_summary(payload: dict) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "summary.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True)
    )


def captured_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    # Default to reward 0 immediately so verifier timeouts or external kills
    # still leave Harbor with a valid reward file.
    REWARD.write_text("0\n")
    if not ARTIFACT.exists():
        write_summary({"error": "missing submission artifact"})
        return 1

    tests_meta = load_tests_meta()
    branches_meta = tests_meta.get("branches", {})
    branch_names = active_branch_names(tests_meta)
    expected_active_total = sum(
        len(configured_test_names(branches_meta.get(branch, {}).get("tests")))
        for branch in branch_names
    )
    expected_ignored_total = sum(
        len(configured_test_names(branches_meta.get(branch, {}).get("ignored_tests")))
        for branch in branch_names
    )
    branch_count = len(branch_names)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = Path("/workspace")
        reset_workspace(workspace)
        safe_extract(ARTIFACT, workspace)
        remove_reference_binaries(workspace, load_reference_hashes())
        ok, compile_log = compile_submission(workspace)
        (RESULTS_DIR / "compile.log").write_text(compile_log)
        if not ok:
            REWARD.write_text("0\n")
            write_summary({"compiled": False, "error": compile_log[-4000:]})
            return 1

        executable_backup = root / "executable"
        shutil.copy2(workspace / "executable", executable_backup)
        branch_results: dict[str, dict] = {}
        timed_out_branches: list[str] = []
        passed = matched_total = raw_total = ignored_total = 0
        processed_branch_count = 0
        write_score(
            passed=passed,
            matched_total=matched_total,
            raw_total=raw_total,
            ignored_total=ignored_total,
            expected_active_total=expected_active_total,
            expected_ignored_total=expected_ignored_total,
            processed_branch_count=processed_branch_count,
            branch_count=branch_count,
            timed_out_branches=timed_out_branches,
            branch_results=branch_results,
        )
        for branch in branch_names:
            branch_meta = branches_meta.get(branch, {})
            branch_tar = TESTS / "branches" / f"{branch}.tar.gz"
            if not branch_tar.exists():
                result = score_branch(TESTS / "missing-results.xml", branch_meta)
                result["error"] = "missing branch archive"
                branch_results[branch] = result
                processed_branch_count += 1
                write_score(
                    passed=passed,
                    matched_total=matched_total,
                    raw_total=raw_total,
                    ignored_total=ignored_total,
                    expected_active_total=expected_active_total,
                    expected_ignored_total=expected_ignored_total,
                    processed_branch_count=processed_branch_count,
                    branch_count=branch_count,
                    timed_out_branches=timed_out_branches,
                    branch_results=branch_results,
                )
                continue
            safe_extract(branch_tar, workspace)
            shutil.copy2(executable_backup, workspace / "executable")
            (workspace / "executable").chmod(0o755)
            env = os.environ.copy()
            env["CANDIDATE_EXECUTABLE"] = str(workspace / "executable")
            timed_out = False
            try:
                proc = subprocess.run(
                    ["bash", "eval/run.sh"],
                    cwd=workspace,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=300,
                )
                returncode = proc.returncode
                output = proc.stdout + proc.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                returncode = 124
                output = captured_text(exc.stdout) + captured_text(exc.stderr)
                timed_out_branches.append(branch)
            (RESULTS_DIR / f"{branch}.log").write_text(output)
            result = score_branch(workspace / "eval" / "results.xml", branch_meta)
            result["returncode"] = returncode
            result["timed_out"] = timed_out
            passed += result["passed"]
            matched_total += result["matched_total"]
            raw_total += result["raw_total"]
            ignored_total += result["ignored_total"]
            branch_results[branch] = result
            processed_branch_count += 1
            write_score(
                passed=passed,
                matched_total=matched_total,
                raw_total=raw_total,
                ignored_total=ignored_total,
                expected_active_total=expected_active_total,
                expected_ignored_total=expected_ignored_total,
                processed_branch_count=processed_branch_count,
                branch_count=branch_count,
                timed_out_branches=timed_out_branches,
                branch_results=branch_results,
            )
            shutil.rmtree(workspace / "eval", ignore_errors=True)

    write_score(
        passed=passed,
        matched_total=matched_total,
        raw_total=raw_total,
        ignored_total=ignored_total,
        expected_active_total=expected_active_total,
        expected_ignored_total=expected_ignored_total,
        processed_branch_count=processed_branch_count,
        branch_count=branch_count,
        timed_out_branches=timed_out_branches,
        branch_results=branch_results,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        summary_path = RESULTS_DIR / "summary.json"
        if summary_path.is_file():
            try:
                payload = json.loads(summary_path.read_text())
            except (OSError, ValueError):
                payload = {}
        else:
            payload = {}
        if not REWARD.is_file():
            REWARD.write_text("0\n")
        payload["complete"] = False
        payload["verifier_error"] = repr(exc)
        payload["traceback"] = traceback.format_exc()[-4000:]
        write_summary(payload)
        raise SystemExit(1)
"""


GO_VERSION = "1.23.0"


def public_docs_manifest(manifest: dict) -> dict:
    """Keep the published file inventory independent of the generation workspace."""
    public = {
        key: manifest[key]
        for key in ("policy", "generated_from_help", "leak_scan_pass")
        if key in manifest
    }
    for section in ("docs", "assets"):
        if isinstance(manifest.get(section), dict):
            public[section] = public_docs_manifest(manifest[section])

    def portable(path: str) -> str:
        return PureWindowsPath(path).name if PureWindowsPath(path).anchor else path

    for key in ("included", "excluded"):
        if not isinstance(manifest.get(key), list):
            continue
        rows = []
        for entry in manifest[key]:
            if isinstance(entry, str):
                rows.append(portable(entry))
            elif isinstance(entry, dict):
                row = {
                    field: portable(entry[field])
                    for field in ("path", "source", "output")
                    if isinstance(entry.get(field), str)
                }
                if isinstance(entry.get("reason"), str):
                    row["reason"] = entry["reason"]
                rows.append(row)
        public[key] = rows
    return public


def public_test_manifest(manifest: dict) -> dict:
    fields = (
        "status",
        "strategy",
        "test_generation_source",
        "training_eligible",
        "branches",
        "test_count",
        "generated_tests",
        "generated_test_count",
        "harvested_tests",
        "harvested_test_count",
        "ignored_tests",
        "ignored_test_count",
        "flagged_tests",
        "discarded_tests",
        "fixture_count",
        "coverage",
        "coverage_categories",
        "assertion_lint",
        "dummy_validation",
        "semantic_review",
    )
    return {
        **{key: manifest[key] for key in fields if key in manifest},
        **public_agent_metadata(manifest),
    }


def write_programbench_native_task(
    *,
    native_output: Path,
    ref: RepoRef,
    profile: ProjectProfile,
    build: ReferenceBuild | None,
    docs: list[Path],
    assets_dir: Path,
    branches_dir: Path,
    tests_json_path: Path,
    test_manifest: dict,
    docs_manifest: dict,
    quality: dict,
    force: bool = False,
    builder_image: str | None = None,
) -> Path:
    task_dir = native_output / "tasks" / ref.instance_id
    blobs_tests_dir = native_output / "blobs" / ref.instance_id / "tests"
    existing = [path for path in (task_dir, blobs_tests_dir) if path.exists()]
    if existing and not force:
        paths = ", ".join(str(path) for path in existing)
        raise FileExistsError(
            f"ProgramBench-native output already exists: {paths}; pass --force to overwrite"
        )
    if task_dir.exists():
        shutil.rmtree(task_dir)
    if blobs_tests_dir.exists():
        shutil.rmtree(blobs_tests_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    blobs_tests_dir.mkdir(parents=True, exist_ok=True)

    (task_dir / "task.yaml").write_text(_task_yaml(ref, profile, build))
    shutil.copy2(tests_json_path, task_dir / "tests.json")
    for archive in sorted(branches_dir.glob("*.tar.gz")):
        shutil.copy2(archive, blobs_tests_dir / archive.name)

    _write_cleanroom_context(task_dir, build, docs, assets_dir)
    (task_dir / "Dockerfile.task").write_text(
        _task_dockerfile(profile, builder_image=builder_image)
    )
    (task_dir / "Dockerfile.task_cleanroom").write_text(
        _cleanroom_dockerfile(profile, builder_image=builder_image)
    )
    (task_dir / "build_images.sh").write_text(_build_images_sh(ref))
    (task_dir / "build_images.sh").chmod(0o755)
    (task_dir / "inference.md").write_text(_inference_md(ref, native_output))
    (task_dir / "task_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "programgen.programbench_native.v1",
                "task": {
                    "instance_id": ref.instance_id,
                    "image_name": f"programbench/{ref.docker_name}",
                    "task_dir": f"tasks/{ref.instance_id}",
                    "blob_dir": f"blobs/{ref.instance_id}",
                },
                "source": {
                    "owner": ref.owner,
                    "name": ref.name,
                    "url": ref.url,
                    "commit": ref.commit,
                    "requested_ref": ref.requested_ref,
                    "default_branch": ref.default_branch,
                },
                "profile": {
                    "language": profile.language,
                    "programbench_language": _programbench_language(profile.language),
                    "build_system": profile.build_system,
                    "difficulty": profile.difficulty,
                },
                "reference": {
                    "sha256": build.sha256 if build else None,
                    "binary_name": build.binary_name if build else None,
                    "source": build.source if build else None,
                },
                "tests": public_test_manifest(test_manifest),
                "docs": public_docs_manifest(docs_manifest),
                "quality": {**quality, **public_agent_metadata(quality)},
            },
            indent=2,
            sort_keys=True,
            default=str,
        )
    )
    return task_dir


def write_programbench_native_validation(
    *,
    native_output: Path,
    ref: RepoRef,
    test_manifest: dict,
    quality: dict,
) -> Path:
    validate_dir = native_output / "validate" / ref.instance_id
    if validate_dir.exists():
        shutil.rmtree(validate_dir)
    validate_dir.mkdir(parents=True, exist_ok=True)

    dummy_validation = test_manifest.get("dummy_validation") or {}
    assertion_lint = test_manifest.get("assertion_lint") or {}
    summary = {
        "instance_id": ref.instance_id,
        "recommended_for_training": bool(quality.get("recommended_for_training")),
        "test_generation_source": test_manifest.get("test_generation_source", "unknown"),
        "strategy": test_manifest.get("strategy", "unknown"),
        "test_count": int(test_manifest.get("test_count", 0)),
        "generated_test_count": int(test_manifest.get("generated_test_count", 0)),
        "ignored_test_count": int(test_manifest.get("ignored_test_count", 0)),
        "gold_tests_pass": bool(dummy_validation.get("gold_passed", False)),
        "dummy_tests_fail": bool(dummy_validation.get("dummy_failed", False)),
        "assertion_lint_pass_rate": assertion_lint.get("pass_rate", 0.0),
        "coverage_categories": test_manifest.get("coverage_categories", []),
        "agent_provenance": public_agent_metadata(test_manifest).get("agent_provenance"),
    }

    (validate_dir / "validation_summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True)
    )
    (validate_dir / "quality_report.json").write_text(
        json.dumps({**quality, **public_agent_metadata(quality)}, indent=2, sort_keys=True)
    )
    (validate_dir / "dummy_validation.json").write_text(
        json.dumps(dummy_validation, indent=2, sort_keys=True)
    )
    (validate_dir / "assertion_lint.json").write_text(
        json.dumps(assertion_lint, indent=2, sort_keys=True)
    )
    return validate_dir


def sync_programbench_task(*, native_task_dir: Path, programbench_dir: Path) -> Path:
    target = programbench_dir / "src" / "programbench" / "data" / "tasks" / native_task_dir.name
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(native_task_dir / "task.yaml", target / "task.yaml")
    shutil.copy2(native_task_dir / "tests.json", target / "tests.json")
    return target


def _task_yaml(ref: RepoRef, profile: ProjectProfile, build: ReferenceBuild | None) -> str:
    repo = f"{ref.owner}/{ref.name}"
    hashes = [build.sha256] if build else []
    lines = [
        f"repository: {repo}",
        f"commit: {ref.commit}",
        f"language: {_programbench_language(profile.language)}",
        f"difficulty: {profile.difficulty}",
        "eval_clean_hashes:",
    ]
    lines.extend(f"- {item}" for item in hashes)
    return "\n".join(lines) + "\n"


def _programbench_language(language: str) -> str:
    mapping = {
        "rust": "rs",
        "go": "go",
        "c": "c",
        "c++": "cpp",
        "cpp": "cpp",
        "java": "java",
        "haskell": "hs",
    }
    return mapping.get(language.lower(), language.lower() or "unknown")


def _write_cleanroom_context(
    task_dir: Path, build: ReferenceBuild | None, docs: list[Path], assets_dir: Path
) -> None:
    context = task_dir / "cleanroom"
    workspace = context / "workspace"
    (workspace / "assets").mkdir(parents=True, exist_ok=True)
    if build is not None:
        shutil.copy2(build.executable, workspace / "executable")
        _copy_programbench_runtime_dependencies(build, workspace)
        (workspace / "hashes.txt").write_text(build.sha256 + "\n")
    for doc in docs:
        if doc.is_file():
            shutil.copy2(doc, workspace / doc.name)
    if assets_dir.exists():
        _copy_programbench_tree_contents(assets_dir, workspace / "assets")


def _copy_programbench_runtime_dependencies(build: ReferenceBuild, workspace: Path) -> None:
    for rel in build.runtime_dependencies:
        src = build.executable.parent / rel
        dest = workspace / rel
        if src.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest)
        elif src.is_file():
            shutil.copy2(src, dest)


def _copy_programbench_tree_contents(src: Path, dest: Path) -> None:
    for path in src.rglob("*"):
        if path.is_file():
            out = dest / path.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)


def _task_dockerfile(
    profile: ProjectProfile | None = None, *, builder_image: str | None = None
) -> str:
    rust_setup = (
        _rust_toolchain_setup() if profile is not None and profile.language == "rust" else ""
    )
    return f"""FROM {builder_image or DEFAULT_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y \\
    bash ca-certificates coreutils file git make gcc g++ python3 python3-pip \\
    curl wget tar pkg-config cmake nodejs npm \\
    && rm -rf /var/lib/apt/lists/*
ENV GOLANG_VERSION={GO_VERSION}
RUN curl -fsSL "https://go.dev/dl/go${{GOLANG_VERSION}}.linux-amd64.tar.gz" -o /tmp/go.tgz \\
    && rm -rf /usr/local/go \\
    && tar -C /usr/local -xzf /tmp/go.tgz \\
    && rm /tmp/go.tgz
ENV PATH="/usr/local/go/bin:/root/.cargo/bin:${{PATH}}"
{rust_setup}RUN pip3 install pytest pillow
RUN git config --system --add safe.directory /workspace
WORKDIR /workspace
"""


def _cleanroom_dockerfile(
    profile: ProjectProfile | None = None, *, builder_image: str | None = None
) -> str:
    rust_setup = (
        _rust_toolchain_setup() if profile is not None and profile.language == "rust" else ""
    )
    return f"""FROM {builder_image or DEFAULT_BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y \\
    bash ca-certificates coreutils file git make gcc g++ python3 python3-pip \\
    curl wget tar pkg-config cmake sudo \\
    && rm -rf /var/lib/apt/lists/*
ENV GOLANG_VERSION={GO_VERSION}
RUN curl -fsSL "https://go.dev/dl/go${{GOLANG_VERSION}}.linux-amd64.tar.gz" -o /tmp/go.tgz \\
    && rm -rf /usr/local/go \\
    && tar -C /usr/local -xzf /tmp/go.tgz \\
    && rm /tmp/go.tgz
ENV PATH="/usr/local/go/bin:/root/.cargo/bin:${{PATH}}"
{rust_setup}RUN (id agent >/dev/null 2>&1 || useradd -u 1000 -m agent) \\
    && test "$(id -u agent)" = 1000 \\
    && mkdir -p /workspace \\
    && rm -f /etc/sudoers.d/* \\
    && find /usr /bin /sbin /opt -xdev -type f -perm /6000 -exec chmod a-s {{}} +
COPY cleanroom/workspace/ /workspace/
RUN chown -R agent:agent /workspace \\
    && chown root:root /workspace/executable 2>/dev/null || true \\
    && chmod 111 /workspace/executable 2>/dev/null || true \\
    && chmod -R a+rX /workspace/assets 2>/dev/null || true \\
    && find /workspace -maxdepth 1 -type f ! -name executable -exec chmod a+r {{}} +
WORKDIR /workspace
USER agent
"""


def _rust_toolchain_setup() -> str:
    return "RUN curl https://sh.rustup.rs -sSf | sh -s -- -y --profile minimal\n"


def _build_images_sh(ref: RepoRef) -> str:
    image = f"programbench/{ref.docker_name}"
    return f"""#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
docker build -t {image}:task -f Dockerfile.task .
docker build -t {image}:task_cleanroom -f Dockerfile.task_cleanroom .
"""


def _inference_md(ref: RepoRef, native_output: Path) -> str:
    image = f"programbench/{ref.docker_name}:task_cleanroom"
    return f"""# Inference for {ref.instance_id}

Use the cleanroom image for inference. The ProgramBench task interface exposes
the gold executable as `./executable` in `/workspace`, alongside cleaned usage
docs and assets.

```bash
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges -it {image}
```

Place trajectories, submissions, and ProgramBench eval results under the repository-level artifacts directory:

```text
programbench-artifacts/<run_name>/{ref.instance_id}/
  submission.tar.gz
  {ref.instance_id}.traj.json
  {ref.instance_id}.eval.json
```
"""
