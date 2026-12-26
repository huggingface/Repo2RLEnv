"""Harbor task emitter writes the right files."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from repo2rlenv.emitter.harbor import HarborStep, HarborTask, write_harbor_task


def _assert_executable(path: Path) -> None:
    # Windows has no POSIX exec bits (chmod(0o755) is a no-op there), so the
    # mode can only be checked on POSIX hosts.
    if os.name != "nt":
        assert path.stat().st_mode & 0o111


def _make_task(name: str = "demo__repo-1") -> HarborTask:
    return HarborTask(
        name=name,
        org="myorg",
        description="example",
        instruction="# Issue\n\nfix the bug",
        oracle_diff="--- a/x.py\n+++ b/x.py\n@@\n-1\n+2\n",
        repo2env={
            "pipeline": "pr_diff",
            "pipeline_version": "0.1.0",
            "repo": "demo/repo",
        },
    )


def test_writes_full_directory(tmp_path: Path):
    task = _make_task()
    out = write_harbor_task(task, tmp_path)
    assert out == tmp_path / "demo__repo-1"
    assert (out / "task.toml").is_file()
    assert (out / "instruction.md").is_file()
    assert (out / "solution" / "patch.diff").is_file()


@pytest.mark.parametrize("sibling", ["demo__repo-1-backup", "outside"])
def test_aux_files_cannot_escape_into_sibling_directories(tmp_path: Path, sibling: str):
    task = _make_task()
    task.aux_files = {f"../{sibling}/escaped.txt": "must not be written"}

    with pytest.raises(ValueError, match="aux_file path escapes task dir"):
        write_harbor_task(task, tmp_path)

    assert not (tmp_path / sibling / "escaped.txt").exists()


def test_aux_files_cannot_follow_a_symlink_into_a_sibling(tmp_path: Path):
    task = _make_task()
    task_dir = tmp_path / task.name
    task_dir.mkdir()
    outside = tmp_path / f"{task.name}-backup"
    outside.mkdir()
    try:
        (task_dir / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host does not support directory symlinks")
    task.aux_files = {"linked/escaped.txt": "must not be written"}

    with pytest.raises(ValueError, match="aux_file path escapes task dir"):
        write_harbor_task(task, tmp_path)

    assert not (outside / "escaped.txt").exists()


def test_aux_files_allow_nested_files_within_the_task(tmp_path: Path):
    task = _make_task()
    task.aux_files = {"tests/fixtures/input.txt": "input"}
    out = write_harbor_task(task, tmp_path)
    assert (out / "tests/fixtures/input.txt").read_text(encoding="utf-8") == "input"


def test_task_toml_is_valid_toml_with_harbor_layout(tmp_path: Path):
    task = _make_task()
    out = write_harbor_task(task, tmp_path)
    data = tomllib.loads((out / "task.toml").read_text())
    assert data["version"] == "1.0"
    # Harbor requires task.name in `org/name` format — we emit the qualified form
    assert data["task"]["name"] == "myorg/demo__repo-1"
    # Directory name still uses the bench-friendly slug (filesystem-safe)
    assert out.name == "demo__repo-1"
    r2e = data["metadata"]["repo2env"]
    assert r2e["pipeline"] == "pr_diff"
    assert r2e["spec_version"] == "0.2.0"
    assert r2e["content_hash"].startswith("sha256:")
    assert "diff_similarity" in r2e["reward_kinds"]


def test_instruction_and_oracle_round_trip(tmp_path: Path):
    task = _make_task()
    out = write_harbor_task(task, tmp_path)
    assert (out / "instruction.md").read_text() == task.instruction
    assert (out / "solution" / "patch.diff").read_text() == task.oracle_diff


def test_solve_sh_emitted_and_executable(tmp_path: Path):
    """Harbor's oracle agent runs solve.sh in the container — must exist + be +x."""
    task = _make_task()
    out = write_harbor_task(task, tmp_path)
    solve = out / "solution" / "solve.sh"
    assert solve.is_file()
    _assert_executable(solve)
    content = solve.read_text()
    assert content.startswith("#!/bin/bash")
    # Must reference patch.diff (the canonical oracle artifact)
    assert "patch.diff" in content
    assert "git apply" in content


def test_content_hash_is_deterministic(tmp_path: Path):
    a = write_harbor_task(_make_task("a"), tmp_path / "a")
    b = write_harbor_task(_make_task("b"), tmp_path / "b")
    da = tomllib.loads((a / "task.toml").read_text())
    db = tomllib.loads((b / "task.toml").read_text())
    # Same instruction + oracle ⇒ same content_hash, regardless of name.
    assert da["metadata"]["repo2env"]["content_hash"] == db["metadata"]["repo2env"]["content_hash"]


def test_writes_environment_and_test_script_when_provided(tmp_path: Path):
    """Sandbox-required tasks (pr_runtime) emit Dockerfile + test.sh."""
    task = _make_task("sandbox-task")
    task.environment_dockerfile = "FROM ubuntu:24.04\nWORKDIR /workspace\n"
    task.test_script = "#!/bin/bash\nset -e\npytest -x\n"
    out = write_harbor_task(task, tmp_path)

    assert (out / "environment" / "Dockerfile").is_file()
    assert (out / "tests" / "test.sh").is_file()
    assert (out / "environment" / "Dockerfile").read_text() == task.environment_dockerfile
    assert (out / "tests" / "test.sh").read_text() == task.test_script
    # test.sh must be executable so Harbor can run it directly
    _assert_executable(out / "tests" / "test.sh")

    # reward_kinds upgrades to test_execution primary when test_script is present
    data = tomllib.loads((out / "task.toml").read_text())
    assert data["metadata"]["repo2env"]["reward_kinds"] == ["test_execution", "diff_similarity"]


def test_writes_aux_files_under_task_dir(tmp_path: Path):
    """Aux files (e.g. tests/verifier.py, tests/f2p.json) are written verbatim."""
    task = _make_task("aux-task")
    task.test_script = "#!/bin/bash\ntrue\n"
    task.aux_files = {
        "tests/verifier.py": "print('hi')\n",
        "tests/f2p.json": '["a::b"]',
        "tests/p2p.json": "[]",
    }
    out = write_harbor_task(task, tmp_path)
    assert (out / "tests" / "verifier.py").read_text() == "print('hi')\n"
    assert (out / "tests" / "f2p.json").read_text() == '["a::b"]'
    assert (out / "tests" / "p2p.json").read_text() == "[]"


def test_aux_file_path_cannot_escape_task_dir(tmp_path: Path):
    """Defensive: an aux_file path that escapes the task dir is rejected."""
    import pytest

    task = _make_task("escape-task")
    task.aux_files = {"../../etc/evil": "x"}
    with pytest.raises(ValueError, match="escapes task dir"):
        write_harbor_task(task, tmp_path)


def test_omits_environment_and_test_script_when_absent(tmp_path: Path):
    """Lite tasks (pr_diff) don't write environment/ or tests/."""
    task = _make_task("lite-task")
    out = write_harbor_task(task, tmp_path)
    assert not (out / "environment").exists()
    assert not (out / "tests").exists()


def test_reproducibility_subtable_seeded_for_runtime_tasks(tmp_path: Path):
    """v0.8.2.post3: tasks with environment/Dockerfile get the local_only marker."""
    task = _make_task("rt-task")
    task.environment_dockerfile = (
        "FROM local/r2e-bootstrap/pallets__click:a1b2c3d4e5f6\nWORKDIR /workspace\n"
    )
    task.test_script = "#!/bin/bash\npytest\n"
    out = write_harbor_task(task, tmp_path)
    data = tomllib.loads((out / "task.toml").read_text())
    repro = data["metadata"]["repo2env"]["reproducibility"]
    assert repro["mode"] == "local_only"
    assert repro["image_ref"] == "local/r2e-bootstrap/pallets__click:a1b2c3d4e5f6"
    assert repro["image_visibility"] == "private"


def test_no_reproducibility_subtable_for_lite_tasks(tmp_path: Path):
    """pr_diff tasks (no environment/) skip the subtable entirely."""
    task = _make_task("lite-task")
    out = write_harbor_task(task, tmp_path)
    data = tomllib.loads((out / "task.toml").read_text())
    assert "reproducibility" not in data["metadata"]["repo2env"]


def test_reproducibility_caller_override_preserved(tmp_path: Path):
    """If the pipeline pre-populates reproducibility, the emitter doesn't overwrite."""
    task = _make_task("custom-task")
    task.environment_dockerfile = "FROM ubuntu\n"
    task.repo2env["reproducibility"] = {
        "mode": "registry",
        "image_ref": "ghcr.io/foo/bar@sha256:abc",
    }
    out = write_harbor_task(task, tmp_path)
    data = tomllib.loads((out / "task.toml").read_text())
    repro = data["metadata"]["repo2env"]["reproducibility"]
    assert repro["mode"] == "registry"
    assert repro["image_ref"] == "ghcr.io/foo/bar@sha256:abc"


def test_separate_verifier_and_artifacts_in_task_toml(tmp_path: Path):
    task = _make_task()
    task.verifier = {"environment_mode": "separate", "user": "root"}
    task.artifacts = [{"source": "/workspace"}]
    config = tomllib.loads((write_harbor_task(task, tmp_path) / "task.toml").read_text())
    assert config["verifier"] == {
        "timeout_sec": 300.0,
        "environment_mode": "separate",
        "user": "root",
    }
    assert config["artifacts"] == [{"source": "/workspace"}]


def test_shared_verifier_by_default(tmp_path: Path):
    config = tomllib.loads((write_harbor_task(_make_task(), tmp_path) / "task.toml").read_text())
    assert config["verifier"] == {"timeout_sec": 300.0}
    assert "artifacts" not in config


def _make_multi_step_task(**kwargs) -> HarborTask:
    task = _make_task()
    task.instruction = ""
    task.oracle_diff = ""
    task.steps = [
        HarborStep(
            name="implement",
            instruction="add the feature",
            oracle_diff="--- a/x.py\n+++ b/x.py\n@@\n-1\n+2\n",
            test_script="#!/bin/bash\necho implement\n",
            aux_files={"tests/f2p.json": "[]"},
            min_reward=1.0,
        ),
        HarborStep(name="extend", instruction="extend it", oracle_diff="--- a/y.py\n"),
    ]
    for key, value in kwargs.items():
        setattr(task, key, value)
    return task


def test_multi_step_task_toml_and_layout(tmp_path: Path):
    out = write_harbor_task(_make_multi_step_task(multi_step_reward_strategy="mean"), tmp_path)
    data = tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))
    assert data["version"] == "1.1"
    assert data["multi_step_reward_strategy"] == "mean"
    assert data["steps"] == [
        {
            "name": "implement",
            "agent": {"timeout_sec": 1800.0},
            "verifier": {"timeout_sec": 300.0},
            "min_reward": 1.0,
        },
        {"name": "extend", "agent": {"timeout_sec": 1800.0}, "verifier": {"timeout_sec": 300.0}},
    ]
    assert not (out / "instruction.md").exists()
    assert not (out / "solution").exists()
    step = out / "steps" / "implement"
    assert (step / "instruction.md").read_text(encoding="utf-8") == "add the feature"
    assert (step / "solution" / "patch.diff").read_text(encoding="utf-8").startswith("--- a/x.py")
    assert (step / "tests" / "f2p.json").read_text(encoding="utf-8") == "[]"
    _assert_executable(step / "tests" / "test.sh")
    _assert_executable(step / "solution" / "solve.sh")
    assert not (out / "steps" / "extend" / "tests").exists()


def test_multi_step_content_hash_covers_every_step(tmp_path: Path):
    def digest(task: HarborTask, dest: Path) -> str:
        out = write_harbor_task(task, dest)
        data = tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))
        return data["metadata"]["repo2env"]["content_hash"]

    base = digest(_make_multi_step_task(), tmp_path / "a")
    changed = _make_multi_step_task()
    changed.steps[1].instruction = "extend it differently"
    assert digest(changed, tmp_path / "b") != base


def test_step_tests_set_executable_reward_metadata(tmp_path: Path):
    out = write_harbor_task(_make_multi_step_task(), tmp_path)
    data = tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))
    assert "test_execution" in data["metadata"]["repo2env"]["reward_kinds"]


@pytest.mark.parametrize("name", ["round 1", "caf\u00e9", "x" * 255])
def test_multi_step_names_match_real_harbor_contract(tmp_path: Path, name: str):
    pytest.importorskip("harbor")
    from harbor.models.task.task import Task

    task = _make_multi_step_task(test_script="#!/bin/bash\necho 1\n")
    task.steps[0].name = name
    out = write_harbor_task(task, tmp_path)
    loaded = Task(out)
    assert loaded.has_steps
    assert loaded.step_instruction(name) == task.steps[0].instruction
    assert [step.name for step in loaded.config.steps] == [name, "extend"]


@pytest.mark.parametrize("path", ["", ".", "./", "sub/.."])
def test_aux_files_reject_root_directory_paths(tmp_path: Path, path: str):
    task = _make_task()
    task.aux_files = {path: "must not target root"}
    with pytest.raises(ValueError, match="aux_file path escapes task dir"):
        write_harbor_task(task, tmp_path)
    assert not (tmp_path / task.name).exists()


def test_aux_files_reject_absolute_paths_even_inside_task_dir(tmp_path: Path):
    task = _make_task()
    inside = str((tmp_path / task.name / "inside.txt").resolve())
    task.aux_files = {inside: "must be relative"}
    with pytest.raises(ValueError, match="aux_file path escapes task dir"):
        write_harbor_task(task, tmp_path)
    assert not (tmp_path / task.name).exists()


@pytest.mark.parametrize("path", ["../implement-backup/escape.txt", "../../outside.txt", "", "."])
def test_step_aux_files_remain_in_step_directory(tmp_path: Path, path: str):
    task = _make_multi_step_task()
    task.steps[1].aux_files = {path: "must not escape"}
    with pytest.raises(ValueError, match="aux_file path escapes task dir"):
        write_harbor_task(task, tmp_path)
    assert not (tmp_path / task.name).exists()
    assert not list(tmp_path.rglob("escape.txt"))
    assert not list(tmp_path.rglob("outside.txt"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"instruction": "top-level instruction"},
        {"oracle_diff": "--- a/z.py\n"},
        {"multi_step_reward_strategy": "max"},
    ],
)
def test_multi_step_rejects_task_level_fields(tmp_path: Path, kwargs):
    with pytest.raises(ValueError):
        write_harbor_task(_make_multi_step_task(**kwargs), tmp_path)


@pytest.mark.parametrize(
    "names",
    [
        ["a/b"],
        ["../up"],
        ["CON"],
        ["nul.txt"],
        ["step."],
        ["step "],
        ["x" * 256],
        ["dup", "DUP"],
        ["caf\u00e9", "cafe\u0301"],
        ["\ud800"],
    ],
)
def test_multi_step_rejects_bad_step_names(tmp_path: Path, names):
    task = _make_multi_step_task()
    task.steps = [HarborStep(name=n, instruction="x", oracle_diff="y") for n in names]
    with pytest.raises(ValueError):
        write_harbor_task(task, tmp_path)
    assert not (tmp_path / task.name).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("umask", [0o002, 0o077])
def test_an_emitted_task_can_be_inspected_under_any_umask(tmp_path, umask):
    from repo2rlenv.emitter.bundle import inspect_bundle

    task = HarborTask(
        name="t",
        org="o",
        description="d",
        instruction="Fix it.\n",
        oracle_diff="",
        repo2env={"pipeline": "pr_runtime"},
        environment_dockerfile="FROM x\n",
        test_script="exit 0\n",
    )
    previous = os.umask(umask)
    try:
        path = write_harbor_task(task, tmp_path)
    finally:
        os.umask(previous)

    assert inspect_bundle(path)["bundle_hash"].startswith("sha256:")
    assert os.access(path / "tests" / "test.sh", os.X_OK)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_reemitting_preserves_unrelated_file_modes(tmp_path: Path):
    task = _make_task()
    out = write_harbor_task(task, tmp_path)
    notes = out / "notes"
    notes.write_text("private", encoding="utf-8")
    notes.chmod(0o600)
    write_harbor_task(task, tmp_path)
    assert notes.stat().st_mode & 0o777 == 0o600


def test_emitted_text_assets_use_lf_line_endings(tmp_path: Path):
    task = _make_task("lf-task")
    task.environment_dockerfile = "FROM python:3.12-slim\nWORKDIR /workspace\n"
    task.test_script = "#!/bin/bash\nset -e\n"
    task.aux_files = {"tests/oracle.patch": "--- a/x.py\n+++ b/x.py\n"}
    out = write_harbor_task(task, tmp_path)

    for rel in (
        "task.toml",
        "instruction.md",
        "solution/patch.diff",
        "solution/solve.sh",
        "environment/Dockerfile",
        "tests/test.sh",
        "tests/oracle.patch",
    ):
        data = (out / rel).read_bytes()
        assert b"\n" in data
        assert b"\r\n" not in data
