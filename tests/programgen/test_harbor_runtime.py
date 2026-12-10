# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
"""Standard Harbor outputs preserve isolation and survive relocation."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tomllib

import pytest
import yaml

from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.formats import write_harbor_task
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
    COLLECT_SUBMISSION,
    LEGACY_RUNTIME_CONTRACT,
    RUNTIME_CONTRACT,
    forward_compose,
    reverse_compose,
    validate_runtime,
    write_forward_runtime,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    AgentConfig,
    CreateConfig,
    ProjectProfile,
    ReferenceBuild,
    RepoEnv,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.verification.artifacts import TaskArtifacts


@pytest.fixture
def task(tmp_path):
    binary = tmp_path / "fixture"
    binary.write_bytes(b"fixture executable")
    branches = tmp_path / "branches"
    branches.mkdir()
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"branches": {}}))
    task = tmp_path / "task"
    write_harbor_task(
        task_dir=task,
        ref=RepoRef("fixture", "repo", "https://example.invalid/repo", None, "a" * 40),
        profile=ProjectProfile(language="c"),
        build=ReferenceBuild(
            binary, hashlib.sha256(binary.read_bytes()).hexdigest(), "cc", "fixture"
        ),
        docs=[],
        branches_dir=branches,
        tests_json_path=catalog,
        force=False,
        agent=AgentConfig(run_agent=False),
    )
    return task


@pytest.mark.parametrize("verifier", [False, True])
def test_reference_only_mounted_in_oracle_service(verifier):
    config = reverse_compose("fixture:latest", verifier=verifier, cpus=2, memory_mb=1024)
    main, oracle = config["services"]["main"], config["services"]["pg-oracle"]
    assert not any("environment/oracle" in mount for mount in main["volumes"])
    assert oracle["network_mode"] == "none"
    assert oracle["read_only"] and oracle["cap_drop"] == ["ALL"]
    assert "KILL" in oracle["cap_add"]
    assert oracle["security_opt"] == ["no-new-privileges:true"]
    assert main["user"] == ("root" if verifier else "agent")
    assert oracle["pids_limit"] == 128 and oracle["mem_limit"] == "1024m" and oracle["cpus"] == 2
    assert any(mount.endswith("/opt/programgen-oracle:ro") for mount in oracle["volumes"])
    for service in config["services"].values():
        assert all(not mount.split(":")[0].startswith("/") for mount in service.get("volumes", []))
    assert "cp -a /seed-assets/. /workspace/" in config["services"]["pg-init"]["command"][-1]


@pytest.mark.parametrize("verifier", [False, True])
def test_inline_oracle_supervisor_does_not_inherit_the_public_image_user(verifier):
    services = reverse_compose("fixture:local", verifier=verifier, portable=True)["services"]
    assert services["pg-oracle"]["user"] == "root"
    assert services["main"]["user"] == ("root" if verifier else "agent")
    assert services["pg-oracle"]["read_only"]
    assert services["pg-oracle"]["cap_drop"] == ["ALL"]


def test_output_is_complete_before_certification_and_relocatable(task, tmp_path):
    config = tomllib.loads((task / "task.toml").read_text())
    assert "reference_oracle" not in config["environment"]
    assert config["verifier"]["environment_mode"] == "separate"
    assert config["verifier"]["collect"] == [COLLECT_SUBMISSION]
    assert COLLECT_SUBMISSION["user"] == config["agent"]["user"] == "agent"
    assert validate_runtime(task, config, "reverse") == []
    before = TaskArtifacts.open(task).generation_contract()
    assert all(
        "task/" + folder + "/docker-compose.yaml" in before for folder in ("environment", "tests")
    )
    moved = tmp_path / "another location" / "task"
    shutil.copytree(task, moved)
    shutil.rmtree(task)
    assert TaskArtifacts.open(moved).generation_contract() == before
    assert validate_runtime(moved, config, "reverse") == []


@pytest.mark.parametrize(
    "change",
    [
        "reference-mount",
        "root-agent",
        "oracle-network",
        "collect-user",
        "fork-field",
        "missing-compose",
        "agent-user",
        "agent-network",
        "verifier-network",
        "agent-hosts",
        "extra-capability",
    ],
)
def test_runtime_changes_cannot_pass_layout_validation(task, change):
    config = tomllib.loads((task / "task.toml").read_text())
    file = task / "environment/docker-compose.yaml"
    compose = yaml.safe_load(file.read_text())
    if change == "collect-user":
        config["verifier"]["collect"][0]["user"] = "root"
    elif change == "fork-field":
        config["environment"]["reference_oracle"] = {"enabled": True}
    elif change == "missing-compose":
        file.unlink()
    elif change == "agent-user":
        config["agent"]["user"] = "root"
    elif change in ("agent-network", "verifier-network"):
        config[change.split("-")[0]]["network_mode"] = "public"
    elif change == "agent-hosts":
        config["agent"]["allowed_hosts"] = ["github.com"]
    else:
        if change == "reference-mount":
            compose["services"]["main"]["volumes"].append("../environment/oracle:/answer:ro")
        elif change == "root-agent":
            compose["services"]["main"]["user"] = "root"
        elif change == "extra-capability":
            compose["services"]["main"]["cap_add"].append("SYS_ADMIN")
        else:
            compose["services"]["pg-oracle"]["network_mode"] = "host"
        file.write_text(yaml.safe_dump(compose))
    assert validate_runtime(task, config, "reverse")


def test_legacy_reverse_contract_remains_exact(task):
    config = tomllib.loads((task / "task.toml").read_text())
    config["metadata"]["harbor_runtime_contract"] = LEGACY_RUNTIME_CONTRACT
    for section in ("agent", "verifier", "environment"):
        config[section].pop("network_mode")
    path = task / "environment/docker-compose.yaml"
    compose = yaml.safe_load(path.read_text())
    compose["services"]["main"].pop("cap_add")
    path.write_text(yaml.safe_dump(compose))
    assert validate_runtime(task, config, "reverse") == []
    compose["services"]["main"]["cap_add"] = ["CHOWN"]
    path.write_text(yaml.safe_dump(compose))
    assert validate_runtime(task, config, "reverse")


@pytest.mark.parametrize("phase", ["agent", "verifier"])
def test_forward_bootstrap_contract_requires_offline_phases(tmp_path, phase):
    (tmp_path / "environment").mkdir()
    write_forward_runtime(tmp_path)
    config = {
        "metadata": {"harbor_runtime_contract": RUNTIME_CONTRACT},
        "environment": {"network_mode": "public"},
        "agent": {"network_mode": "no-network"},
        "verifier": {"network_mode": "no-network", "environment_mode": "shared"},
    }
    assert validate_runtime(tmp_path, config, "forward") == []
    config[phase].pop("network_mode")
    assert validate_runtime(tmp_path, config, "forward")


@pytest.mark.parametrize(
    "change", ["raw-sockets", "network-admin", "privilege-gain", "missing-compose"]
)
def test_forward_runtime_cannot_bypass_egress_control(tmp_path, change):
    (tmp_path / "environment").mkdir()
    config = {
        "metadata": {"harbor_runtime_contract": RUNTIME_CONTRACT},
        "environment": {"network_mode": "public"},
        "agent": {"network_mode": "no-network"},
        "verifier": {"network_mode": "no-network", "environment_mode": "shared"},
    }
    compose = forward_compose()
    if change == "privilege-gain":
        compose["services"]["main"].pop("security_opt")
    elif change != "missing-compose":
        compose["services"]["main"]["cap_drop"].remove(
            "NET_RAW" if change == "raw-sockets" else "NET_ADMIN"
        )
    if change != "missing-compose":
        (tmp_path / "environment/docker-compose.yaml").write_text(yaml.safe_dump(compose))
    assert validate_runtime(tmp_path, config, "forward")


@pytest.mark.parametrize(
    "mode,accepted", [(None, True), ("shared", True), ("same", False), ("separate", False)]
)
def test_forward_uses_public_shared_verification(tmp_path, mode, accepted):
    config = {"verifier": {"environment_mode": mode}}
    assert (not validate_runtime(tmp_path, config, "forward")) == accepted


@pytest.mark.parametrize(
    "language", ["python", "go", "rust", "javascript", "typescript", "java", "c", "cpp"]
)
def test_forward_images_include_offline_terminal_tools(language):
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env import (
        _inference_dockerfile,
    )

    env = RepoEnv(
        image_tag="fixture:local",
        workdir="/workspace/repo",
        test_command=["true"],
        repo="fixture/repo",
        commit="a" * 40,
        language=language,
    )
    recipe = _inference_dockerfile(
        ProjectProfile(language=language), env, CreateConfig(repo="fixture/repo"), ["true"]
    )
    assert recipe.count("python3 tmux asciinema") == 2


def test_missing_terminal_tools_rejects_consumer_certification(tmp_path, monkeypatch):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import replay_consumer

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text('[metadata]\nprogramgen_mode="forward"\n')
    (task / "tests/tests.json").write_text('{"expected_test_count":20}')
    (task / "tests/grader.py").write_text("# fixture\n")
    (task / "environment/Dockerfile").write_text("FROM fixture:local\n")

    def run(command, **kwargs):
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(
                command, 0, '[{"Id":"fixture","RepoDigests":[]}]', ""
            )
        if command[:2] == ["docker", "run"] and "asciinema" in command[-1]:
            return subprocess.CompletedProcess(command, 1, "", "missing terminal tools")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    result = replay_consumer(task, tmp_path / "evidence")
    assert not result["passed"] and "terminal-tools failed" in result["error"]
    assert result["task_payload_unchanged"]


def test_inline_toolchain_removes_generation_worker_image_dependency(task):
    from repo2rlenv.pipelines.recipes.programgen.export import annotate_task

    annotate_task(task, org="tests")
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["metadata"]["programgen_inline_toolchain"] is True
    assert validate_runtime(task, config, "reverse") == []
    for folder in ("environment", "tests"):
        recipe = (task / folder / "Dockerfile").read_text()
        assert "FROM programgen-toolchain:local" not in recipe
        assert "FROM ubuntu:22.04" in recipe
        compose = yaml.safe_load((task / folder / "docker-compose.yaml").read_text())
        for service in ("pg-init", "pg-oracle"):
            assert compose["services"][service]["build"] == {
                "context": ".",
                "dockerfile": "Dockerfile",
            }
            assert compose["services"][service]["pull_policy"] == "build"
        assert compose["services"]["pg-oracle"]["network_mode"] == "none"
        assert not any(
            "environment/oracle" in value for value in compose["services"]["main"]["volumes"]
        )
    (task / "environment/Dockerfile").write_text("FROM ubuntu:22.04\n")
    assert validate_runtime(task, config, "reverse")


@pytest.mark.parametrize("portable", [False, True])
def test_reverse_replay_builds_the_images_referenced_by_shipped_sidecars(task, portable):
    from repo2rlenv.pipelines.recipes.programgen.engine.verification.consumer import (
        _build_reverse_images,
    )
    from repo2rlenv.pipelines.recipes.programgen.export import annotate_task

    if portable:
        annotate_task(task, org="tests")
    config = tomllib.loads((task / "task.toml").read_text())
    commands = []
    _build_reverse_images(
        task, "trial", config["metadata"], lambda name, args: commands.append(args)
    )
    for command, folder, role in zip(
        commands, ("environment", "tests"), ("agent", "verifier"), strict=True
    ):
        tags = [command[i + 1] for i, value in enumerate(command) if value == "-t"]
        assert "trial-" + role in tags
        assert command[-1] == str(task / folder)
        if portable:
            compose = yaml.safe_load((task / folder / "docker-compose.yaml").read_text())
            for sidecar in ("pg-init", "pg-oracle"):
                assert compose["services"][sidecar]["image"] in tags
        else:
            assert tags == ["trial-" + role]
