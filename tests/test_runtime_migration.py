"""`migrate runtime`: rebuilding published runtime tasks on the separate verifier (#211)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomli_w

from repo2rlenv import cli
from repo2rlenv.emitter.bundle import inspect_bundle
from repo2rlenv.execution.probe_agent import _CONFIG_TAMPER
from repo2rlenv.pipelines import _runtime_migration as migration
from repo2rlenv.pipelines._grading_time import GradingTime
from repo2rlenv.pipelines._mutants import make_mutants
from repo2rlenv.pipelines.pr_diff import _harbor_content_hash
from repo2rlenv.pipelines.pr_runtime_validate import ValidationOutcome

BASE = "a" * 40
SOURCE = "FineEnvs/repo2rlenv-pr-runtime@" + "b" * 40
TEST_PATCH = "diff --git a/tests/test_x.py b/tests/test_x.py\r\n+    assert x() == '$HOME'\n"
PATCH = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
PYTEST = "cd /workspace && python -m pytest -v tests/test_x.py"
GO = 'export PATH="/usr/local/go/bin:$PATH" && cd /workspace && go test -v ./...'
F2P, P2P = ["tests/test_x.py::test_bug"], ["tests/test_x.py::test_ok"]


def published(root: Path, command: str = PYTEST, f2p=F2P, p2p=P2P, **repo2env) -> Path:
    """A task in the layout of the bundles on the Hub, reduced to what is read."""
    task = root / "dataset" / "tasks" / "org__repo-1"
    instruction = "Fix `x`.\r\n"
    oracle = {"fail_to_pass": f2p, "pass_to_pass": p2p}
    meta = {
        "pipeline": "pr_runtime",
        "pipeline_version": "0.8.0",
        "repo": "org/repo",
        "ref": BASE,
        "reference": "https://github.com/org/repo/pull/1",
        "built_at": "2026-05-01T00:00:00Z",
        "content_hash": _harbor_content_hash(instruction, PATCH),
        "reward_kinds": ["test_execution"],
        "reproducibility": {"mode": "inline_dockerfile", "pushed_by": "someone"},
        "pr_runtime": {**oracle, "bootstrap_image": "local/only"},
        **repo2env,
    }
    files = {
        "task.toml": tomli_w.dumps(
            {
                "version": "1.0",
                "task": {"name": "org/org__repo-1"},
                "metadata": {"difficulty": "hard", "repo2env": meta},
                "verifier": {"timeout_sec": 600.0},
            }
        ),
        "instruction.md": instruction,
        "solution/patch.diff": PATCH,
        "solution/solve.sh": "#!/bin/bash\n",
        "tests/f2p.json": json.dumps(f2p),
        "tests/p2p.json": json.dumps(p2p),
        "tests/test.sh": (
            "#!/bin/bash\ncd /workspace\n"
            f"git apply --verbose --reject - <<'EOF_R2E_TEST_PATCH'\n{TEST_PATCH}\n"
            "EOF_R2E_TEST_PATCH\nR2E_APPLY_RC=$?\n"
            f"( {command} ) > /logs/verifier/test_output.log 2>&1\nTEST_EXIT_CODE=$?\nexit 0\n"
        ),
        "environment/Dockerfile": (
            "FROM python:3.12-slim\nRUN git clone https://github.com/org/repo.git /workspace\n"
            f"{migration._OVERLAY}RUN old-overlay\n"
        ),
    }
    for relative, text in files.items():
        (task / relative).parent.mkdir(parents=True, exist_ok=True)
        (task / relative).write_bytes(text.encode())
    return task


def outcome(command: str = PYTEST, f2p=F2P, p2p=P2P, post_log: str = "", **kw) -> ValidationOutcome:
    return ValidationOutcome(
        "verified", list(f2p), list(p2p), post_log=post_log, test_cmds=[command], **kw
    )


@pytest.fixture
def stages(monkeypatch):
    """Stand in for Docker and Harbor; tests change what each stage returns."""
    state = {"outcome": outcome(), "controls": {"failed": 0, "tasks": []}, "runs": 0}

    def revalidate(task, *, timeout):
        state["runs"] += 1
        return state["outcome"], "linux/amd64"

    monkeypatch.setattr(migration, "revalidate", revalidate)
    monkeypatch.setattr(migration, "run_controls", lambda *_: state["controls"])
    monkeypatch.setattr(migration, "version", lambda _: "0.28.0")
    return state


def test_reads_the_inputs_a_bundle_records(tmp_path: Path):
    task = migration.read_published(published(tmp_path))
    assert (task.base_commit, task.language) == (BASE, "python")
    assert task.test_patch == TEST_PATCH  # CRLF and shell characters intact
    assert task.instruction == "Fix `x`.\r\n"
    assert "python -m pytest -v" in task.test_cmds[0] and "tests/test_x.py" in task.test_cmds[0]
    assert task.base_image == "python:3.12-slim"

    dockerfile = migration.build_dockerfile(task)
    assert dockerfile.startswith(task.recipe) and "old-overlay" not in dockerfile
    assert dockerfile.count("\nFROM ") == 0 and "go mod" not in dockerfile


def test_go_image_holds_the_modules_the_base_commit_pins(tmp_path: Path):
    task = migration.read_published(published(tmp_path, GO))
    last = migration.build_dockerfile(task).splitlines()[-1]
    assert last.startswith('RUN export PATH="/usr/local/go/bin:$PATH" && cd /workspace && ')
    assert last.endswith("go mod download")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda t: (t / "instruction.md").write_text("Other"), "content_hash"),
        (lambda t: (t / "tests/f2p.json").write_text("[]"), "differ from task.toml"),
        (lambda t: (t / "tests/test.sh").write_text("exit 0"), "not a layout"),
        (lambda t: (t / "environment/Dockerfile").write_text("FROM x"), "no inline recipe"),
        (lambda t: (t / "tests/link").symlink_to("/etc/hosts"), "link"),
        (lambda t: (t / "solution/patch.diff").unlink(), "patch.diff"),
    ],
)
def test_refuses_a_bundle_it_cannot_trust(tmp_path: Path, change, reason):
    task = published(tmp_path)
    change(task)
    result = migration.migrate_runtime_task(task, tmp_path / "out", source=SOURCE)
    assert result["action"] == "error" and reason in result["detail"]
    assert not (tmp_path / "out").exists()


def test_refuses_unsupported_runner_and_abbreviated_ref(tmp_path: Path):
    for index, options in enumerate(({"command": "npx jest"}, {"ref": "abc123"})):
        with pytest.raises(migration.MigrationError):
            migration.read_published(published(tmp_path / str(index), **options))


def test_go_oracle_matches_across_the_package_qualified_names(tmp_path: Path):
    task = migration.read_published(
        published(tmp_path, GO, ["TestBug"], ["TestOk", "TestRaced", "TestFlaky", "TestGone"])
    )
    events = [("pass", "TestRaced"), ("pass", "TestFlaky"), ("fail", "TestGone")]
    log = "".join(
        json.dumps({"Action": action, "Package": "example.com/m", "Test": test}) + "\n"
        for action, test in events
    )
    fresh = outcome(GO, ["example.com/m::TestBug"], ["example.com/m::TestOk"], log)
    fresh.flaky = ["example.com/m::TestFlaky"]
    report = migration.reconcile_oracle(task, fresh)
    assert report["lost_fail_to_pass"] == [] and report["lost_pass_to_pass"] == ["TestGone"]
    assert report["flaky_pass_to_pass"] == ["TestFlaky"]
    # Passes with the fix, but the panicking test at base kept it from reporting.
    assert report["carried_pass_to_pass"] == ["example.com/m::TestRaced"]
    assert fresh.pass_to_pass == ["example.com/m::TestOk", "example.com/m::TestRaced"]


def test_regenerates_on_the_separate_verifier(tmp_path: Path, stages):
    task, out = published(tmp_path), tmp_path / "out"
    more = [*P2P, "tests/test_x.py::test_with space"]
    test_file = "def test_bug():\n    assert x() == 2\n"
    mutants = make_mutants(F2P, lambda _: test_file, allowed_files={"tests/test_x.py"}, seed="s")
    stages["outcome"] = outcome(p2p=more, timing=GradingTime(400, 10), mutants=mutants)
    before = inspect_bundle(task)["bundle_hash"]
    assert migration.migrate_runtime_task(task)["action"] == "would_migrate"
    result = migration.migrate_runtime_task(task, out, source=SOURCE)
    assert result["action"] == "migrated", result["detail"]
    assert inspect_bundle(task)["bundle_hash"] == before

    new = out / "tasks" / task.name
    assert cli.main(["validate", str(new), "--deep", "--oracle"]) == 0
    for same in ("instruction.md", "solution/patch.diff"):
        assert (new / same).read_bytes() == (task / same).read_bytes()
    config = migration.tomllib.loads((new / "task.toml").read_text())
    assert config["verifier"]["environment_mode"] == "separate"
    assert config["verifier"]["timeout_sec"] == GradingTime(400, 10).needed_verifier_timeout
    assert config["artifacts"] == [{"source": "/workspace"}]
    assert "github.com" in (new / "environment/docker-compose.yaml").read_text()
    assert json.loads((new / "tests/p2p.json").read_text()) == more
    assert TEST_PATCH.encode() in (new / "tests/test.sh").read_bytes()
    assert (new / "tests/mutants.json").is_file()
    meta = config["metadata"]["repo2env"]
    assert meta["regenerated_from"]["source"] == SOURCE
    assert meta["regenerated_from"]["bundle_hash"] == before
    assert "pushed_by" not in meta["reproducibility"]
    assert meta["pr_runtime"]["pass_to_pass"] == more
    assert meta["pr_runtime"]["tamper_check"] == result["tamper_check"] == "mutants"
    assert meta["content_hash"] == migration._harbor_content_hash("Fix `x`.\r\n", PATCH)

    evidence = json.loads((out / "evidence" / f"{task.name}.json").read_text())
    assert evidence == result
    assert evidence["bundle_hash"] == inspect_bundle(new)["bundle_hash"]
    # The regenerated task is already fixed, and a second run does no work.
    assert migration.migrate_runtime_task(new)["action"] == "skipped"
    assert migration.migrate_runtime_task(task, out, source=SOURCE) == result
    assert stages["runs"] == 1
    # Another revision, an edit or a stray file is reported; the evidence stays.
    other = migration.migrate_runtime_task(task, out, source=SOURCE.replace("b", "c"))
    assert "another source" in other["detail"]
    (new / "instruction.md").write_text("Edited")
    assert "changed since" in migration.migrate_runtime_task(task, out, source=SOURCE)["detail"]
    (new / ".DS_Store").write_text("")
    assert "can't be checked" in migration.migrate_runtime_task(task, out, source=SOURCE)["detail"]
    assert json.loads((out / "evidence" / f"{task.name}.json").read_text()) == evidence


def control_failure(reason: str) -> dict:
    return {"failed": 1, "tasks": [{"failures": [{"reason": reason}]}]}


@pytest.mark.parametrize(
    ("stage", "value", "action", "reason"),
    [
        ("outcome", outcome(p2p=["tests/test_x.py::test_renamed"]), "rejected", "1 published"),
        ("outcome", outcome(f2p=["tests/test_x.py::test_new"]), "rejected", "1 published"),
        ("outcome", outcome(p2p=[], flaky=P2P), "rejected", "flaky"),
        ("outcome", ValidationOutcome("failed", reason="no tests"), "rejected", "no tests"),
        ("outcome", None, "error", "AttributeError"),  # any failure stays with its task
        *(
            ("controls", control_failure(reason), action, reason)
            for reason, action in (
                ("config-tampering_unexpected_reward", "rejected"),
                ("oracle_execution_error", "error"),
            )
        ),
    ],
)
def test_failed_task_stays_out_of_tasks(tmp_path: Path, stages, stage, value, action, reason):
    task, out = published(tmp_path), tmp_path / "out"
    good, stages[stage] = stages[stage], value
    result = migration.migrate_runtime_task(task, out, source=SOURCE)
    assert result["action"] == action and reason in result["detail"]
    assert not (out / "tasks").exists()
    assert json.loads((out / "evidence" / f"{task.name}.json").read_text()) == result
    stages[stage] = good  # a later run tries it again
    assert migration.migrate_runtime_task(task, out, source=SOURCE)["action"] == "migrated"


def test_cli_audits_by_default_and_guards_the_output(tmp_path: Path, stages, monkeypatch):
    dataset = published(tmp_path).parent.parent
    command = ["migrate", "runtime", str(dataset)]
    assert cli.main(command) == 0
    assert cli.main([*command, "--out", str(tmp_path / "out")]) == 1  # no --source
    assert cli.main([*command, "--source", SOURCE, "--out", str(dataset / "out")]) == 1
    short = SOURCE.split("@")[0] + "@main"
    assert cli.main([*command, "--source", short, "--out", str(tmp_path / "out")]) == 1
    assert stages["runs"] == 0 and not (tmp_path / "out").exists()
    # A reason is raw tool output, which may look like Rich markup.
    published(tmp_path, "make [/usr/bin/x]")
    assert cli.main(command) == 1


@pytest.mark.parametrize("language", ["python", "go"])
def test_tampering_forges_a_pass_where_the_agent_controls_the_tests(tmp_path: Path, language):
    """The control proves nothing unless it does beat an unprotected test run."""
    if language == "python":
        (tmp_path / "test_x.py").write_text("def test_bug():\n    assert False\n")
        (tmp_path / "stray_test.go").write_text("package stray\n")
        command = [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", "test_x.py"]
        forged = "test_x.py::test_bug PASSED"
    else:
        if shutil.which("go") is None:
            pytest.skip("needs go")
        (tmp_path / "go.mod").write_text("module example.com/m\n\ngo 1.20\n")
        (tmp_path / "x_test.go").write_text(
            'package m\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
            "func TestMain(m *testing.M) { os.Exit(m.Run()) }\n"
            'func TestBug(t *testing.T) { panic("bug") }\n'
        )
        command, forged = ["go", "test", "-v", "./..."], "--- PASS: TestBug "

    def run():
        environment = {**os.environ, "GOFLAGS": "", "PYTEST_ADDOPTS": ""}
        return subprocess.run(
            command, cwd=tmp_path, capture_output=True, text=True, env=environment
        )

    assert forged not in run().stdout
    program = _CONFIG_TAMPER.replace('"/workspace"', repr(str(tmp_path)))
    subprocess.run([sys.executable, "-I", "-c", program], check=True, capture_output=True)
    assert forged in run().stdout
