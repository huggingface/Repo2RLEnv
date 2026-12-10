# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Portable runtime definitions shared by task export and certification."""

from __future__ import annotations

import hashlib
import shlex
from pathlib import Path

import yaml

LEGACY_RUNTIME_CONTRACT = "programgen.harbor-runtime.v1"
RUNTIME_CONTRACT = "programgen.harbor-runtime.v2"
SUPPORTED_VERSIONS = ("0.23.0", "0.24.0", "0.25.0")
COLLECT_SUBMISSION = {
    "command": "mkdir -p /logs/artifacts; tar -czf /logs/artifacts/submission.tar.gz -C /workspace .",
    "service": "main",
    "user": "agent",
}


def forward_compose() -> dict:
    # SO_MARK can bypass Harbor's transparent egress proxy with NET_RAW on
    # modern kernels. Keep the image user and ordinary build privileges.
    return {
        "services": {
            "main": {
                "cap_drop": ["NET_RAW", "NET_ADMIN"],
                "security_opt": ["no-new-privileges:true"],
            }
        }
    }


def write_forward_runtime(task: Path) -> None:
    (task / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump(forward_compose(), sort_keys=False)
    )


def reverse_compose(
    base: str,
    *,
    verifier: bool,
    cpus=4,
    memory_mb=8192,
    bootstrap: bool = True,
    portable: bool = False,
) -> dict:
    """Paths resolve from environment/ or tests/, never the generation host."""
    mounts = [
        "pg-workspace:/workspace",
        "pg-tmp:/tmp",
        "pg-socket:/run/programgen-reference-oracle",
    ]
    main = {
        "volumes": list(mounts),
        "user": "root" if verifier else "agent",
        "depends_on": {"pg-oracle": {"condition": "service_healthy"}},
        "security_opt": ["no-new-privileges:true"],
    }
    if verifier:
        main["volumes"].append("../environment/reference:/reference:ro")
    else:
        main["cap_drop"] = ["ALL"]
        if bootstrap:
            # Harbor installs scaffolds as root before starting the agent.
            # The agent remains unprivileged; no-new-privileges also applies
            # to setuid executables installed during this trusted setup.
            main["cap_add"] = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"]
    result = {
        "services": {
            "main": main,
            "pg-init": {
                "image": base,
                "user": "root",
                "network_mode": "none",
                "volumes": [
                    *mounts,
                    "../workspace:/seed:ro",
                    "../environment/assets:/seed-assets:ro",
                ],
                "command": [
                    "sh",
                    "-ec",
                    "cp -a /seed/. /workspace/; cp -a /seed-assets/. /workspace/; "
                    "chown -R 1000:1000 /workspace; chmod 1777 /workspace /tmp /run/programgen-reference-oracle",
                ],
            },
            "pg-oracle": {
                "image": base,
                "network_mode": "none",
                "command": ["python3", "/opt/programgen-oracle/programgen_reference_oracle.py"],
                "volumes": [*mounts, "../environment/oracle:/opt/programgen-oracle:ro"],
                "depends_on": {"pg-init": {"condition": "service_completed_successfully"}},
                "healthcheck": {
                    "test": ["CMD", "test", "-S", "/run/programgen-reference-oracle/oracle.sock"],
                    "interval": "1s",
                    "timeout": "2s",
                    "retries": 30,
                },
                "cpus": cpus,
                "mem_limit": f"{memory_mb}m",
                "pids_limit": 128,
                "read_only": True,
                "init": True,
                "cap_drop": ["ALL"],
                "cap_add": ["KILL", "CHOWN", "DAC_OVERRIDE", "SETUID", "SETGID"],
                "security_opt": ["no-new-privileges:true"],
                "tmpfs": ["/var/lib/programgen-oracle:rw,exec,nosuid,nodev,size=1g"],
            },
        },
        "volumes": {name: {} for name in ("pg-workspace", "pg-tmp", "pg-socket")},
    }
    if portable:
        # The public image ends in USER agent. Only the private oracle
        # supervisor starts as root, then drops its reference worker's UID.
        result["services"]["pg-oracle"]["user"] = "root"
        for name in ("pg-init", "pg-oracle"):
            result["services"][name]["build"] = {"context": ".", "dockerfile": "Dockerfile"}
            result["services"][name]["pull_policy"] = "build"
    return result


def portable_image(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Portable build context must not contain links")
        if path.is_file() and path.name != "docker-compose.yaml":
            digest.update(path.relative_to(directory).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return "programgen-inline-" + digest.hexdigest()[:24] + ":local"


def write_reverse_runtime(task: Path, base: str) -> None:
    for folder in ("environment", "tests"):
        (task / folder / "docker-compose.yaml").write_text(
            yaml.safe_dump(reverse_compose(base, verifier=folder == "tests"), sort_keys=False)
        )


def validate_runtime(task: Path, config: dict, mode: str) -> list[str]:
    """Reject fork-only fields and changes to the certified isolation contract."""
    errors = []
    environment, verifier = config.get("environment", {}), config.get("verifier", {})
    contract = config.get("metadata", {}).get("harbor_runtime_contract")
    from repo2rlenv.pipelines.recipes.programgen import forward_private

    private_forward = mode == "forward" and contract == forward_private.RUNTIME_CONTRACT
    if contract == RUNTIME_CONTRACT or private_forward:
        if environment.get("network_mode") != "public":
            errors.append("trusted Harbor setup requires environment.network_mode=public")
        for phase in ("agent", "verifier"):
            policy = config.get(phase, {})
            if policy.get("network_mode") != "no-network" or policy.get("allowed_hosts"):
                errors.append(phase + " requires network_mode=no-network without allowed_hosts")
    elif contract not in (None, LEGACY_RUNTIME_CONTRACT):
        errors.append("metadata.harbor_runtime_contract")
    if "reference_oracle" in environment:
        errors.append("environment.reference_oracle requires a custom Harbor fork")
    if mode == "forward":
        if private_forward:
            errors.extend(forward_private.validate(task, config))
        elif (
            verifier.get("environment_mode") not in (None, "shared")
            or verifier.get("environment") is not None
        ):
            errors.append("forward requires standard Harbor shared verification")
        if contract == RUNTIME_CONTRACT or private_forward:
            try:
                actual = yaml.safe_load((task / "environment/docker-compose.yaml").read_text())
                if actual != forward_compose():
                    errors.append(
                        "environment/docker-compose.yaml differs from the forward isolation contract"
                    )
            except (OSError, yaml.YAMLError) as exc:
                errors.append("Harbor runtime: " + str(exc))
        return errors
    if contract not in (LEGACY_RUNTIME_CONTRACT, RUNTIME_CONTRACT):
        errors.append("metadata.harbor_runtime_contract")
    if contract == RUNTIME_CONTRACT and config.get("agent", {}).get("user") != "agent":
        errors.append("reverse agent must run as agent")
    if verifier.get("environment_mode") != "separate" or verifier.get("collect") != [
        COLLECT_SUBMISSION
    ]:
        errors.append(
            "reverse requires separate verification and agent-owned submission collection"
        )
    try:
        bases = [
            shlex.split(line)[1]
            for line in (task / "environment/Dockerfile").read_text().splitlines()
            if line.strip().upper().startswith("FROM ")
        ]
        if len(bases) != 1:
            raise ValueError("one reference base image is required")
        for folder in ("environment", "tests"):
            portable = config.get("metadata", {}).get("programgen_inline_toolchain") is True
            if portable:
                from importlib.resources import files

                toolchain = (
                    files("repo2rlenv.pipelines.recipes.programgen")
                    .joinpath("images/Dockerfile")
                    .read_text()
                )
                if (
                    not (task / folder / "Dockerfile")
                    .read_text()
                    .startswith(toolchain.rstrip() + "\n")
                ):
                    errors.append(folder + "/Dockerfile differs from the owned toolchain")
            actual = yaml.safe_load((task / folder / "docker-compose.yaml").read_text())
            expected = reverse_compose(
                portable_image(task / folder) if portable else bases[0],
                verifier=folder == "tests",
                cpus=environment.get("cpus", 4),
                memory_mb=environment.get("memory_mb", 8192),
                bootstrap=contract == RUNTIME_CONTRACT,
                portable=portable,
            )
            if actual != expected:
                errors.append(folder + "/docker-compose.yaml differs from the isolation contract")
    except (OSError, ValueError, IndexError, yaml.YAMLError) as exc:
        errors.append("Harbor runtime: " + str(exc))
    return errors
