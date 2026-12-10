# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Replay unchanged task consumers in fresh offline containers.

The PB positive control uses the exact reference build, as legacy validation does.
It is a privileged test control, not a cleanroom solution. The restricted oracle
is checked separately: it deliberately cannot reproduce arbitrary caller HOME,
PATH or application environment variables and is not an equivalent gold binary.
The native adapter materializes the same frozen scoring contract without editing
the native input. No caller-provided oracle override is used by certification.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import subprocess
import tarfile
import time
import tomllib
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.execution import docker_controller_env
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import EXECUTION_LABEL
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    atomic_write_json,
    sha256_file,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import (
    TaskArtifacts,
    json_digest,
    read_object,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.target_sources import (
    target_source_audit_command,
    target_source_inventory,
)


class ConsumerQualityRejected(ValueError):
    """The grader ran but its recorded outcome violated a publication gate."""


def _audit_target_sources(image, inventory, report, run, container, *, mounts=(), user=None):
    """Only confirmed copies reject; unavailable/partial scans remain diagnostics."""
    try:
        command = container(
            "target-source-audit", image, target_source_audit_command(inventory), mounts, user=user
        )
        command[2:2] = ["--read-only"]
        result = run("target-source-audit", command, check=False, timeout=135)
    except OSError as exc:
        report["target-source-audit"] = {
            "result": {
                "complete": False,
                "passed": True,
                "findings": [],
                "warnings": [f"probe could not start: {exc}"],
            }
        }
        return
    records = []
    for line in result.stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(item, dict)
            and item.get("schema_version") == "programgen.target-source-audit.v1"
        ):
            records.append(item)
    audit = (
        records[-1]
        if records
        else {"complete": False, "findings": [], "warnings": ["probe returned no audit report"]}
    )
    if result.returncode:
        audit["complete"] = False
        audit.setdefault("warnings", []).append(
            f"probe exited {result.returncode}; coverage incomplete"
        )
    if result.returncode == 124 and "--name" in command:
        # Killing the Docker client does not stop its container. Reap this probe
        # before running gold; the outer replay cleanup remains a final fallback.
        try:
            run(
                "target-source-audit-stop",
                ["docker", "rm", "-f", command[command.index("--name") + 1]],
                check=False,
                timeout=15,
            )
        except OSError as exc:
            audit.setdefault("warnings", []).append(f"probe cleanup could not start: {exc}")
    # Earlier progress records retain evidence if a later probe read times out.
    confirmed = [
        finding
        for record in records
        for finding in record.get("findings", [])
        if finding.get("strength") == "strong"
    ]
    audit["passed"] = not confirmed
    report["target-source-audit"]["result"] = audit
    if confirmed:
        raise ConsumerQualityRejected(
            "target implementation remains readable in task image: " + confirmed[0]["path"]
        )


def _environment_diagnostics(evidence: Path) -> list[dict]:
    """Possible environment errors are explanatory, never a second scoring gate."""
    markers = re.compile(
        r"ModuleNotFoundError|No module named|ImportError|command not found|"
        r"error while loading shared libraries|Could NOT find|Cannot find module|"
        r"no required module provides package|failed to get .* as a dependency",
        re.I,
    )
    diagnostics = []
    for path in sorted(evidence.rglob("test-output.log")):
        phase = path.relative_to(evidence).parts[0]
        if phase not in {"gold", "rerun"}:
            continue
        try:
            with path.open(errors="replace") as stream:
                for number, line in enumerate(stream, 1):
                    if markers.search(line):
                        diagnostics.append(
                            {
                                "log": str(path.relative_to(evidence)),
                                "phase": phase,
                                "line": number,
                                "kind": "possible-environment-error",
                                "excerpt": line.strip()[:500],
                            }
                        )
                    if len(diagnostics) >= 30 or number >= 100000:
                        break
        except OSError:
            continue
        if len(diagnostics) >= 30:
            break
    return diagnostics


def terminal_tools_command() -> list[str]:
    """Check terminal-agent prerequisites offline before certifying an image."""
    return [
        "python3",
        "-c",
        """import subprocess, tempfile
from pathlib import Path
subprocess.run(['tmux', '-V'], check=True)
subprocess.run(['asciinema', '--version'], check=True)
with tempfile.TemporaryDirectory(prefix='programgen-terminal-') as directory:
    command = ['tmux', '-S', str(Path(directory) / 'socket')]
    try:
        subprocess.run(command + ['new-session', '-d', '-s', 'programgen', 'sleep 10'], check=True)
    finally:
        subprocess.run(command + ['kill-server'], check=False, capture_output=True)
""",
    ]


def dependency_inventory_command(language: str) -> list[str]:
    """Record actual task dependencies without requiring Python packaging in Node/Go images."""
    if language.lower() == "python":
        return ["python3", "-m", "pip", "freeze"]
    code = """from pathlib import Path
import hashlib, json, platform, shutil, subprocess, sys
language = sys.argv[1].lower()
commands = {
    'javascript': [['node', '--version'], ['npm', '--version']],
    'typescript': [['node', '--version'], ['npm', '--version']],
    'go': [['go', 'version'], ['go', 'env', 'GOROOT', 'GOVERSION', 'GOMODCACHE']],
    'rust': [['rustc', '--version'], ['cargo', '--version']],
    'c': [['cc', '--version']], 'cpp': [['c++', '--version']],
    'c++': [['c++', '--version']], 'mixed': [['cc', '--version'], ['c++', '--version']],
}.get(language, [['python3', '--version']])
versions = []
for command in commands:
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('runtime inventory command failed: ' + command[0] + ': ' + result.stderr)
    versions.append({'command': command, 'stdout': result.stdout, 'stderr': result.stderr})
root = Path('/workspace/repo')
locks = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
         for name in ['package.json', 'package-lock.json', 'npm-shrinkwrap.json', 'yarn.lock',
                      'go.mod', 'go.sum', 'vendor/modules.txt', 'Cargo.toml', 'Cargo.lock']
         if (root / name).is_file()}
packages = []
if language in {'javascript', 'typescript'}:
    for path in sorted((root / 'node_modules').rglob('package.json')):
        if path.parent.parent.name != 'node_modules' and not (path.parent.parent.name.startswith('@') and path.parent.parent.parent.name == 'node_modules'):
            continue
        raw = path.read_bytes()
        item = {'path': str(path.relative_to(root)), 'sha256': hashlib.sha256(raw).hexdigest()}
        try:
            data = json.loads(raw)
            item.update(name=data.get('name'), version=data.get('version'))
        except (ValueError, AttributeError):
            item['metadata'] = 'unparsed fixture; original bytes remain hash-bound'
        packages.append(item)
os_packages = None
if shutil.which('dpkg-query'):
    result = subprocess.run(['dpkg-query', '-W'], capture_output=True, text=True, timeout=30)
    os_packages = {'returncode': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr}
print(json.dumps({'schema_version': 'programgen.runtime-dependencies.v1', 'language': language,
                  'python': platform.python_version(), 'versions': versions, 'locks': locks,
                  'packages': packages, 'os_packages': os_packages}, sort_keys=True))
"""
    return ["python3", "-c", code, language]


def replay_consumer(
    task: Path,
    evidence: Path,
    *,
    owner: str | None = None,
    oracle_override: Path | None = None,
    target_sources: dict | None = None,
) -> dict:
    view = TaskArtifacts.open(task)
    evidence = evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    before = view.payload()
    prefix = "pg-verify-" + hashlib.sha256(str(evidence).encode()).hexdigest()[:16]
    label = f"{EXECUTION_LABEL}={owner or prefix}"
    environment = docker_controller_env(evidence)
    report = {
        "schema_version": "programgen.consumer-replay.v2",
        "mode": view.mode,
        "layout": "native" if view.native else "harbor",
        "task": str(view.task),
        "started_at": time.time(),
        "passed": False,
        "payload_sha256": json_digest(before),
        "oracle_override": str(oracle_override.resolve()) if oracle_override else None,
    }
    generation = (
        read_object(view.evidence / "generation.json")
        if (view.evidence / "generation.json").is_file()
        else {}
    )
    if target_sources is None:
        target_sources = generation.get("target_sources")
    if target_sources is None:
        target_sources = target_source_inventory(
            view.task / "environment/repo", public=view.task / "workspace", include_sources=False
        )

    def save():
        atomic_write_json(evidence / "result.json", report)

    def run(name, command, *, check=True, timeout=3700):
        try:
            process = subprocess.run(
                command,
                cwd=evidence,
                env=environment,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout or ""
            error = exc.stderr or ""
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            if isinstance(error, bytes):
                error = error.decode(errors="replace")
            process = subprocess.CompletedProcess(command, 124, output, error)
        (evidence / (name + ".log")).write_text(process.stdout + "\n" + process.stderr)
        report[name] = {"command": command, "returncode": process.returncode}
        save()
        if check and process.returncode:
            raise RuntimeError(
                f"{name} failed (exit {process.returncode}); see {evidence / (name + '.log')}"
            )
        return process

    def container(name, image, arguments, mounts=(), *, user=None):
        from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
            RUNTIME_CONTRACT,
            forward_compose,
        )
        from repo2rlenv.pipelines.recipes.programgen.forward_private import (
            RUNTIME_CONTRACT as PRIVATE_FORWARD,
        )

        caps = []
        if view.mode == "forward" and tomllib.loads((view.task / "task.toml").read_text()).get(
            "metadata", {}
        ).get("harbor_runtime_contract") in {RUNTIME_CONTRACT, PRIVATE_FORWARD}:
            caps = [
                argument
                for cap in forward_compose()["services"]["main"]["cap_drop"]
                for argument in ("--cap-drop", cap)
            ]
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            prefix + "-" + name,
            "--label",
            label,
            "--network",
            "none",
            "--security-opt",
            "no-new-privileges",
            *caps,
            *(["--cap-drop", "ALL", "--user", user] if user else []),
            *mounts,
            image,
            *arguments,
        ]

    save()
    try:
        if view.native:
            target = _native_harbor_adapter(view, evidence / "native-harbor-adapter")
            report["adapter"] = "original-native-payload-with-native-harbor-scoring.v3"
            run(
                "native-build",
                [
                    "docker",
                    "build",
                    "-t",
                    prefix + "-native",
                    "-f",
                    str(view.task / "Dockerfile.task_cleanroom"),
                    str(view.task),
                ],
            )
            run(
                "native-isolation",
                container(
                    "native-isolation",
                    prefix + "-native",
                    [
                        "sh",
                        "-c",
                        'test "$(id -u)" != 0 && test -x /workspace/executable && test ! -r /workspace/executable '
                        "&& test ! -w /workspace/executable && ! find /usr /bin /sbin /opt -xdev -type f -perm /6000 -print -quit 2>/dev/null | grep .",
                    ],
                    user="agent",
                ),
            )
            run(
                "native-help",
                container(
                    "native-help",
                    prefix + "-native",
                    ["/workspace/executable", "--help"],
                    user="agent",
                ),
                check=False,
            )
            if report["native-help"]["returncode"] in (124, 126, 127):
                raise RuntimeError("native reference failed to start")
        else:
            target = view.task
        report["grader_sha256"] = sha256_file(target / "tests/grader.py")
        if view.mode == "reverse":
            _replay_reverse(
                target,
                evidence,
                prefix,
                label,
                report,
                run,
                container,
                oracle_override,
                target_sources,
            )
        else:
            if oracle_override:
                raise ValueError("oracle override is only meaningful for ProgramBench")
            _replay_forward(target, evidence, prefix, report, run, container, target_sources)
        report["task_payload_unchanged"] = before == view.payload()
        if not report["task_payload_unchanged"]:
            raise ValueError("consumer replay modified the input task")
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        report["failure_kind"] = (
            "quality-rejected" if isinstance(exc, ConsumerQualityRejected) else "execution-error"
        )
    finally:
        # Names are unique to this replay; shared workers use the same ownership
        # label as the producer, so kill/resume also reaps detached containers.
        cleanup = []
        for suffix in (
            "native-isolation",
            "native-help",
            "oracle-parity",
            "oracle",
            "agent-isolation",
            "oracle-help",
            "terminal-tools",
            "dependencies",
            "source-isolation",
            "target-source-audit",
            "gold",
            "rerun",
            "dummy",
            "copied-reference",
        ):
            try:
                result = subprocess.run(
                    ["docker", "rm", "-f", prefix + "-" + suffix],
                    cwd=evidence,
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=60,
                )
                if result.returncode and "No such container" not in result.stderr:
                    cleanup.append({"container": prefix + "-" + suffix, "error": result.stderr})
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup.append({"container": prefix + "-" + suffix, "error": str(exc)})
        report["cleanup_errors"] = cleanup
        if cleanup:
            report["passed"] = False
        report["task_payload_unchanged"] = before == view.payload()
        report["environment_diagnostics"] = _environment_diagnostics(evidence)
        report["finished_at"] = time.time()
        report["evidence_files"] = {
            str(path.relative_to(evidence)): sha256_file(path)
            for path in sorted(evidence.rglob("*"))
            if path.is_file()
            and not path.is_symlink()
            and (
                path.name in {"summary.json", "metrics.json", "reward.txt", "test-output.log"}
                or path.suffix in {".log", ".xml"}
            )
            and "shared-workspace" not in path.parts
            and "shared-tmp" not in path.parts
        }
        save()
    return report


def _build_reverse_images(task, prefix, metadata, run):
    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import portable_image

    for role, folder in (("agent", "environment"), ("verifier", "tests")):
        command = ["docker", "build", "-t", prefix + "-" + role]
        if metadata.get("programgen_inline_toolchain") is True:
            # The shipped Compose sidecars refer to this content-derived tag.
            # Build it alongside the private replay tag before --no-build replay.
            command.extend(["-t", portable_image(task / folder)])
        run(role + "-build", [*command, str(task / folder)])


def _replay_reverse(
    task, evidence, prefix, label, report, run, container, override, target_sources=None
):
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.behavior_tests import (
        catalog_test_id,
    )

    catalog = read_object(task / "tests/tests.json")
    expected = sum(
        len({catalog_test_id(item, branch) for item in value.get("tests", [])})
        for branch, value in catalog["branches"].items()
        if not value.get("ignored")
    )
    if expected <= 0:
        raise ValueError("empty ProgramBench scoring catalog")
    report["expected_count"] = expected
    reference = task / "environment/oracle"
    reference_sha256 = sha256_file(reference / "executable")
    configuration = tomllib.loads((task / "task.toml").read_text())
    metadata = configuration.get("metadata", {})
    limits = configuration.get("environment", {})
    manifest = (
        read_object(task / "task_manifest.json")
        if (task / "task_manifest.json").is_file()
        else None
    )
    if reference_sha256 != metadata.get("reference_sha256") or (
        manifest is not None and reference_sha256 != manifest.get("reference", {}).get("sha256")
    ):
        raise ValueError("gold reference build differs from the task manifest")
    report["golden_control"] = {
        "kind": "original-reference-build",
        "reference_sha256": reference_sha256,
        "privileged_verifier_input": True,
        "cleanroom_solution": False,
        "oracle_role": "separate restricted reference service",
    }
    oracle_script = (
        override.resolve()
        if override
        else task / "environment/oracle/programgen_reference_oracle.py"
    )
    report["oracle_sha256"] = sha256_file(oracle_script)
    _build_reverse_images(task, prefix, metadata, run)
    bases = [
        shlex.split(line)[1]
        for line in (task / "environment/Dockerfile").read_text().splitlines()
        if line.strip().upper().startswith("FROM ")
    ]
    if len(bases) != 1:
        raise ValueError("ProgramBench oracle replay requires an unambiguous base image")
    # Inlined toolchain tasks use the freshly built public image as their oracle
    # runtime. Its private executable still arrives only in the oracle mount.
    base = prefix + "-agent" if metadata.get("programgen_inline_toolchain") is True else bases[0]
    report["images"] = {}
    for name, tag in [
        ("agent", prefix + "-agent"),
        ("verifier", prefix + "-verifier"),
        ("oracle", base),
    ]:
        image = json.loads(
            run(name + "-image", ["docker", "image", "inspect", tag], timeout=120).stdout
        )[0]
        report["images"][name] = {"id": image["Id"], "repo_digests": image.get("RepoDigests", [])}
    socket = evidence / "socket"
    socket.mkdir()
    socket.chmod(0o777)
    workspace, temporary = evidence / "shared-workspace", evidence / "shared-tmp"
    for path in (workspace, temporary):
        path.mkdir()
        path.chmod(0o1777)
    mounts = [
        "-v",
        f"{socket}:/run/programgen-reference-oracle",
        "-v",
        f"{workspace}:/workspace",
        "-v",
        f"{temporary}:/tmp",
    ]
    run(
        "oracle-start",
        [
            "docker",
            "run",
            "-d",
            "--name",
            prefix + "-oracle",
            "--label",
            label,
            "--network",
            "none",
            "--init",
            "--read-only",
            "--user",
            "root",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "KILL",
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "SETUID",
            "--cap-add",
            "SETGID",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "128",
            "--cpus",
            str(limits.get("cpus", 4)),
            "--memory",
            str(limits.get("memory_mb", 8192)) + "m",
            "--tmpfs",
            "/var/lib/programgen-oracle:rw,exec,nosuid,nodev,size=1g",
            *mounts,
            "-v",
            f"{task / 'environment/oracle'}:/opt/programgen-oracle:ro",
            "-v",
            f"{oracle_script}:/opt/programgen-oracle/programgen_reference_oracle.py:ro",
            base,
            "python3",
            "/opt/programgen-oracle/programgen_reference_oracle.py",
        ],
        timeout=120,
    )
    deadline = time.monotonic() + 30
    while not (socket / "oracle.sock").exists():
        if time.monotonic() >= deadline:
            run(
                "oracle-startup-log",
                ["docker", "logs", prefix + "-oracle"],
                check=False,
                timeout=15,
            )
            run(
                "oracle-startup-state",
                ["docker", "inspect", "--format", "{{json .State}}", prefix + "-oracle"],
                check=False,
                timeout=15,
            )
            raise RuntimeError("oracle socket did not become ready")
        time.sleep(0.1)
    run(
        "agent-isolation",
        container(
            "agent-isolation",
            prefix + "-agent",
            [
                "bash",
                "-c",
                "test -w /workspace && test ! -e /programgen-gold-reference && test ! -e /opt/programgen-oracle && test ! -e /oracle && test ! -e /workspace/reference/executable && test -x /reference/executable && test ! -e /reference/runtime",
            ],
            mounts,
            user="agent",
        ),
    )
    _audit_target_sources(
        prefix + "-agent", target_sources, report, run, container, mounts=mounts, user="agent"
    )
    report["oracle_parity_control"] = "delegation control only, never a cleanroom solution"
    run(
        "oracle-help",
        container(
            "oracle-help",
            prefix + "-agent",
            ["/reference/executable", "--help"],
            mounts,
            user="agent",
        ),
    )
    for phase in ("oracle-parity", "gold", "rerun", "dummy", "copied-reference"):
        directory = evidence / phase
        submission = directory / "submission"
        submission.mkdir(parents=True)
        # Only the positive controls receive this verifier-only mount. The
        # original grader still removes reference hashes from submitted files;
        # the copied-reference negative control exercises that rule unchanged.
        script = (
            "#!/bin/sh\nset -eu\ncp /programgen-gold-reference/executable ./executable\n"
            "if [ -d /programgen-gold-reference/runtime ]; then cp -a /programgen-gold-reference/runtime ./runtime; fi\n"
            "chmod +x executable\n"
        )
        if phase == "oracle-parity":
            script = "#!/bin/sh\nset -eu\nprintf '#!/bin/sh\\nexec /reference/executable \"$@\"\\n' > executable\nchmod +x executable\n"
        elif phase == "dummy":
            script = '#!/bin/sh\nset -eu\nprintf "#!/bin/sh\\nexit 0\\n" > executable\nchmod +x executable\n'
        elif phase == "copied-reference":
            script = "#!/bin/sh\nset -eu\ncp copied-reference ./executable\nchmod +x executable\n"
        (submission / "compile.sh").write_text(script)
        (submission / "compile.sh").chmod(0o755)
        artifacts, logs = directory / "artifacts", directory / "verifier"
        artifacts.mkdir()
        logs.mkdir()
        if phase == "oracle-parity":
            logs.chmod(0o777)
        with tarfile.open(artifacts / "submission.tar.gz", "w:gz") as archive:
            archive.add(submission / "compile.sh", arcname="compile.sh")
            if phase == "copied-reference":
                archive.add(reference / "executable", arcname="copied-reference")
        privileged = (
            ["-v", f"{reference}:/programgen-gold-reference:ro"]
            if phase in {"gold", "rerun"}
            else []
        )
        run(
            phase,
            container(
                phase,
                prefix + "-verifier",
                ["bash", "/tests/test.sh"],
                [
                    *mounts,
                    *privileged,
                    "-v",
                    f"{task / 'environment/reference'}:/reference:ro",
                    "-v",
                    f"{artifacts}:/logs/artifacts:ro",
                    "-v",
                    f"{logs}:/logs/verifier",
                ],
                user="1000:1000" if phase == "oracle-parity" else None,
            ),
            check=False,
        )
        summary, reward = (
            read_object(logs / "summary.json"),
            float((logs / "reward.txt").read_text()),
        )
        report[phase].update(summary=summary, reward=reward)
        if phase == "dummy":
            if not reward < 1:
                raise ConsumerQualityRejected("dummy was accepted")
        elif phase == "copied-reference":
            report[phase]["submitted_reference_sha256"] = reference_sha256
            if not reward < 1 or summary.get("compiled") is not False:
                raise ConsumerQualityRejected(
                    "copied reference binary was accepted by the original grader"
                )
        elif (
            reward != 1
            or not summary.get("complete")
            or summary.get("total") != expected
            or summary.get("passed") != expected
        ):
            raise ConsumerQualityRejected(
                f"{phase}: golden does not completely pass the original {expected}-test denominator"
            )
    _check_reverse_compose(task, evidence, prefix, label, report, run, expected, override)


def _check_reverse_compose(task, evidence, prefix, label, report, run, expected, override):
    """Execute the shipped Compose definitions and submission collection hook.

    The only overlays supply Harbor's usual main image/log mounts and unique
    ownership labels. Gold additionally receives the existing verifier-only
    positive-control mount; the solving container never receives that mount.
    """
    import base64

    import yaml

    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import validate_runtime

    config = tomllib.loads((task / "task.toml").read_text())
    errors = validate_runtime(task, config, "reverse")
    if errors:
        raise ValueError("invalid public Harbor runtime: " + "; ".join(errors))
    root = evidence / "harbor-runtime"
    root.mkdir()
    projects = []
    result = {"contract": config["metadata"]["harbor_runtime_contract"], "passed": False}
    report["harbor-runtime"] = result

    def project(name, *, verifier=False, gold=False):
        directory = root / name
        directory.mkdir()
        artifacts, logs = directory / "artifacts", directory / "verifier"
        artifacts.mkdir(mode=0o777)
        logs.mkdir(mode=0o777)
        folder = task / ("tests" if verifier else "environment")
        label_key, label_value = label.split("=", 1)
        services = {
            name: {"labels": {label_key: label_value}} for name in ("main", "pg-init", "pg-oracle")
        }
        services["main"].update(
            image=prefix + ("-verifier" if verifier else "-agent"),
            command=["sh", "-c", "sleep infinity"],
            network_mode="none",
            cpus=config["environment"].get("cpus", 4),
            mem_limit=f"{config['environment'].get('memory_mb', 8192)}m",
        )
        if verifier:
            services["main"]["volumes"] = [
                f"{artifacts}:/logs/artifacts:ro",
                f"{logs}:/logs/verifier",
            ]
        if gold:
            services["main"]["volumes"].append(
                f"{task / 'environment/oracle'}:/programgen-gold-reference:ro"
            )
        if override:
            services["pg-oracle"]["volumes"] = [
                f"{override.resolve()}:/opt/programgen-oracle/programgen_reference_oracle.py:ro"
            ]
        overlay = directory / "runner.yaml"
        overlay.write_text(yaml.safe_dump({"services": services}, sort_keys=False))
        command = [
            "docker",
            "compose",
            "--project-name",
            prefix + "-runtime-" + name,
            "--project-directory",
            str(folder),
            "-f",
            str(folder / "docker-compose.yaml"),
            "-f",
            str(overlay),
        ]
        projects.append((name, command))
        return command, artifacts, logs

    try:
        agent, collected, _ = project("agent")
        run("harbor-agent-up", [*agent, "up", "-d", "--no-build"], timeout=180)
        run(
            "harbor-agent-isolation",
            [
                *agent,
                "exec",
                "-T",
                "--user",
                "agent",
                "main",
                "sh",
                "-ec",
                'test "$(id -u)" = 1000; test ! -e /tests; test ! -e /solution; test ! -e /opt/programgen-oracle; '
                "test ! -e /programgen-gold-reference; test ! -e /workspace/reference/executable; "
                "test -w /workspace; test -x /reference/executable",
            ],
            timeout=60,
        )
        run(
            "harbor-terminal-tools",
            [*agent, "exec", "-T", "--user", "agent", "main", *terminal_tools_command()],
            timeout=60,
        )
        run(
            "harbor-oracle-help",
            [*agent, "exec", "-T", "--user", "agent", "main", "/reference/executable", "--help"],
            check=False,
            timeout=90,
        )
        if report["harbor-oracle-help"]["returncode"] in (124, 126, 127):
            raise RuntimeError("public Harbor reference service failed to start")
        script = (evidence / "dummy/submission/compile.sh").read_bytes()
        write = (
            "from pathlib import Path; import base64; p=Path('/workspace/compile.sh'); p.write_bytes(base64.b64decode("
            + repr(base64.b64encode(script).decode())
            + ")); p.chmod(0o755)"
        )
        run(
            "harbor-dummy-submission",
            [*agent, "exec", "-T", "--user", "agent", "main", "python3", "-c", write],
            timeout=60,
        )
        hook = config["verifier"]["collect"][0]
        run(
            "harbor-collect",
            [
                *agent,
                "exec",
                "-T",
                "--user",
                hook["user"],
                hook["service"],
                "sh",
                "-ec",
                hook["command"],
            ],
            timeout=60,
        )
        run(
            "harbor-download",
            [
                *agent,
                "cp",
                "main:/logs/artifacts/submission.tar.gz",
                str(collected / "submission.tar.gz"),
            ],
            timeout=60,
        )
        result["collected_submission_sha256"] = sha256_file(collected / "submission.tar.gz")
        run("harbor-agent-down", [*agent, "down", "--volumes", "--remove-orphans"], timeout=120)
        for phase in ("dummy", "gold"):
            command, artifacts, logs = project(phase, verifier=True, gold=phase == "gold")
            source = collected if phase == "dummy" else evidence / "gold/artifacts"
            (artifacts / "submission.tar.gz").write_bytes(
                (source / "submission.tar.gz").read_bytes()
            )
            run("harbor-" + phase + "-up", [*command, "up", "-d", "--no-build"], timeout=180)
            run(
                "harbor-" + phase + "-grade",
                [*command, "exec", "-T", "main", "bash", "/tests/test.sh"],
                check=False,
            )
            summary = read_object(logs / "summary.json")
            reward = float((logs / "reward.txt").read_text())
            result[phase] = {"summary": summary, "reward": reward}
            if phase == "gold":
                if (
                    reward != 1
                    or not summary.get("complete")
                    or summary.get("total") != expected
                    or summary.get("passed") != expected
                ):
                    raise ConsumerQualityRejected(
                        "public Harbor verifier failed the original gold control"
                    )
            elif not reward < 1 or summary.get("compiled") is not True:
                raise ConsumerQualityRejected(
                    "public Harbor submission transport or negative control failed"
                )
            run(
                "harbor-" + phase + "-down",
                [*command, "down", "--volumes", "--remove-orphans"],
                timeout=120,
            )
        result["passed"] = True
    finally:
        failures = []
        for name, command in reversed(projects):
            cleaned = run(
                "harbor-cleanup-" + name,
                [*command, "down", "--volumes", "--remove-orphans"],
                check=False,
                timeout=120,
            )
            if cleaned.returncode:
                failures.append(name)
        result["cleanup_errors"] = failures
        if failures:
            result["passed"] = False
            raise RuntimeError("public Harbor runtime cleanup failed: " + ", ".join(failures))


def source_isolation_command(
    hidden, target_package=None, *, repo="/workspace/repo", dependencies_only=False
):
    """Inspect the actual agent image for hidden source and installed target copies."""
    code = """from pathlib import Path
import json, subprocess, sys
settings = json.loads(sys.argv[1])
repo = Path(settings['repo'])
hidden = set(settings['hidden'])
present = sorted(name for name in hidden if (repo / name).exists())
objects = '' if settings['dependencies_only'] else subprocess.check_output(['git', 'rev-list', '--all', '--objects'], cwd=repo, text=True)
history = sorted(hidden & {line.partition(' ')[2] for line in objects.splitlines()})
roles_exposed = [name for name in ['/tests', '/solution'] if Path(name).exists()]
target_package = settings['target_package']
dependency_copies = []
if target_package:
    for manifest in (repo / 'node_modules').rglob('package.json'):
        module = manifest.parent
        if module.parent.name != 'node_modules' and not (module.parent.name.startswith('@') and module.parent.parent.name == 'node_modules'):
            continue
        if module.is_symlink():
            continue
        try:
            package = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(package, dict) or package.get('name') != target_package:
            continue
        implementation = [str(p.relative_to(repo)) for p in module.rglob('*')
                          if p.is_file() and not p.is_symlink() and p.suffix in {'.js', '.mjs', '.cjs', '.ts', '.node'}
                          and 'node_modules' not in p.relative_to(module).parts]
        if implementation:
            dependency_copies.append({'package': target_package, 'version': package.get('version'),
                                      'path': str(module.relative_to(repo)), 'implementation_files': implementation})
passed = (not dependency_copies if settings['dependencies_only'] else
          bool(hidden) and not present and not history and not roles_exposed and not dependency_copies)
print(json.dumps(dict(passed=passed, checked_hidden_paths=len(hidden), present=present,
                      history_leaks=history, roles_exposed=roles_exposed, git_objects=objects,
                      target_dependency_copies=dependency_copies)))
raise SystemExit(0 if passed else 1)
"""
    return [
        "python3",
        "-c",
        code,
        json.dumps(
            {
                "repo": str(repo),
                "hidden": sorted(hidden),
                "target_package": target_package,
                "dependencies_only": dependencies_only,
            }
        ),
    ]


def _replay_forward(task, evidence, prefix, report, run, container, target_sources=None):
    from repo2rlenv.pipelines.recipes.programgen.forward_private import (
        COLLECT,
    )
    from repo2rlenv.pipelines.recipes.programgen.forward_private import (
        RUNTIME_CONTRACT as PRIVATE_FORWARD,
    )

    private = (
        tomllib.loads((task / "task.toml").read_text())["metadata"].get("harbor_runtime_contract")
        == PRIVATE_FORWARD
    )
    catalog = read_object(task / "tests/tests.json")
    expected = int(catalog.get("expected_test_count") or catalog.get("measured_test_count") or 0)
    if expected <= 0:
        raise ValueError("missing generation-time measurement denominator")
    report["expected_count"] = expected
    run("build", ["docker", "build", "-t", prefix, str(task / "environment")])
    image = json.loads(
        run("image-inspect", ["docker", "image", "inspect", prefix], timeout=120).stdout
    )[0]
    report["images"] = {"task": {"id": image["Id"], "repo_digests": image.get("RepoDigests", [])}}
    run("terminal-tools", container("terminal-tools", prefix, terminal_tools_command()), timeout=60)
    language = str(TaskArtifacts.open(task).source().get("language") or "python").lower()
    run(
        "dependencies",
        container("dependencies", prefix, dependency_inventory_command(language)),
        timeout=120,
    )
    hidden = set()
    for name in ("tests/test_patch.diff", "solution/golden.patch"):
        hidden.update(re.findall(r"(?m)^\+\+\+ b/(.+)$", (task / name).read_text()))
    package_file = task / "environment/repo/package.json"
    target_package = read_object(package_file).get("name") if package_file.is_file() else None
    isolation = source_isolation_command(hidden, target_package)
    result = run(
        "source-isolation",
        container("source-isolation", prefix, isolation),
        check=False,
        timeout=120,
    )
    report["source-isolation"]["result"] = json.loads(result.stdout)
    if result.returncode or not report["source-isolation"]["result"].get("passed"):
        raise ConsumerQualityRejected(
            "source isolation failed: original implementation, hidden tests or dependency copies remain accessible"
        )
    _audit_target_sources(prefix, target_sources, report, run, container)
    for phase in ("gold", "rerun", "dummy"):
        logs = evidence / phase
        logs.mkdir()
        command = (
            "bash /tests/test.sh"
            if phase == "dummy"
            else "bash /solution/solve.sh && bash /tests/test.sh"
        )
        # Preserve the image's declared toolchain PATH. A login shell may reset
        # it via /etc/profile (for example removing /usr/local/go/bin).
        if private:
            artifacts = evidence / (phase + "-artifacts")
            artifacts.mkdir()
            agent_command = (
                ("true" if phase == "dummy" else "bash /solution/solve.sh")
                + " && "
                + COLLECT["command"]
            )
            run(
                phase + "-collect",
                container(
                    phase + "-collect",
                    prefix,
                    ["bash", "-c", agent_command],
                    [
                        "-v",
                        f"{task / 'solution'}:/solution:ro",
                        "-v",
                        f"{artifacts}:/logs/artifacts",
                    ],
                ),
            )
            # Exactly as Harbor: only the archive crosses into a fresh verifier,
            # and trusted tests are copied in before the private supervisor runs.
            run(
                phase,
                container(
                    phase,
                    prefix,
                    ["bash", "-c", "cp -a /trusted-tests /tests && bash /tests/test.sh"],
                    [
                        "-v",
                        f"{task / 'tests'}:/trusted-tests:ro",
                        "-v",
                        f"{artifacts}:/logs/artifacts:ro",
                        "-v",
                        f"{logs}:/logs/verifier",
                    ],
                ),
            )
        else:
            run(
                phase,
                container(
                    phase,
                    prefix,
                    ["bash", "-c", command],
                    [
                        "-v",
                        f"{task / 'solution'}:/solution:ro",
                        "-v",
                        f"{task / 'tests'}:/tests:ro",
                        "-v",
                        f"{logs}:/logs/verifier",
                    ],
                ),
            )
        metrics, reward = (
            read_object(logs / "metrics.json"),
            float((logs / "reward.txt").read_text()),
        )
        report[phase].update(metrics=metrics, reward=reward)
        if phase == "dummy":
            if not reward < 0.9:
                raise ConsumerQualityRejected("empty implementation accepted")
        elif not reward >= 0.9 or not metrics.get("complete"):
            raise ConsumerQualityRejected(f"{phase}: incomplete golden or reward below 0.90")
        # Preserve the original max(expected, observed) denominator, including
        # partial/failed/error runs. Recompute from the raw output, never rewrite it.
        from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.grader import (
            score_test_run,
        )

        computed = score_test_run(
            (logs / "test-output.log").read_text(),
            return_code=metrics["test_rc"],
            expected_count=expected,
            phase=metrics["phase"],
            reason=metrics["reason"],
        )
        if computed != metrics or not math.isclose(
            reward, computed["reward"], rel_tol=1e-10, abs_tol=1e-12
        ):
            raise ValueError(f"{phase}: original consumer metrics do not match raw execution")


def _native_harbor_adapter(view: TaskArtifacts, target: Path) -> Path:
    from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import (
        native_harbor_grader_sha256,
        write_harbor_task,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.models import (
        AgentConfig,
        ProjectProfile,
        ReferenceBuild,
        RepoRef,
    )

    manifest = view.manifest()
    source, reference = manifest["source"], manifest["reference"]
    executable = view.task / "cleanroom/workspace/executable"
    if sha256_file(executable) != reference.get("sha256"):
        raise ValueError("native reference build differs from the task manifest")
    build = ReferenceBuild(
        executable,
        sha256_file(executable),
        "",
        reference.get("binary_name", ""),
        runtime_dependencies=["runtime"] if (executable.parent / "runtime").exists() else [],
    )
    # Preserve the native task's chosen base image in the verifier-only adapter.
    recipe = (view.task / "Dockerfile.task").read_text()
    base = next(
        line.split()[1] for line in recipe.splitlines() if line.strip().upper().startswith("FROM ")
    )
    write_harbor_task(
        task_dir=target,
        builder_image=base,
        ref=RepoRef(
            source["owner"],
            source["name"],
            source.get("repo") or source["url"],
            source.get("requested_ref"),
            source["commit"],
        ),
        profile=ProjectProfile(language=manifest["profile"]["language"]),
        build=build,
        docs=list((view.task / "cleanroom/workspace/docs").glob("*")),
        branches_dir=view.branches,
        tests_json_path=view.catalog,
        force=False,
        test_manifest=manifest.get("tests", {}),
        agent=AgentConfig(run_agent=False),
    )
    if sha256_file(target / "tests/tests.json") != sha256_file(view.catalog):
        raise ValueError("native adapter changed the catalog")
    for path in view.branches.glob("*.tar.gz"):
        if sha256_file(target / "tests/branches" / path.name) != sha256_file(path):
            raise ValueError("native adapter changed an archive")
    if sha256_file(target / "tests/grader.py") != manifest.get("tests", {}).get(
        "grader_sha256", native_harbor_grader_sha256()
    ):
        raise ValueError("native scoring contract differs from the installed original consumer")
    return target
