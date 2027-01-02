from __future__ import annotations

import json
import subprocess

import pytest

from repo2rlenv.bootstrap import docker
from repo2rlenv.bootstrap.docker import DockerError, ExecResult
from repo2rlenv.pipelines import _candidate_env as env

BASE = "golang@sha256:" + "a" * 64
IMAGE_ID = "sha256:" + "b" * 64
GO_TEST = ["go test ./..."]


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for key, value in (
        ("user.email", "t@example.com"),
        ("user.name", "T"),
        ("core.autocrlf", "false"),
    ):
        _git(root, "config", key, value)
    return root


def _commit(repo, files):
    for path, content in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


def _instructions(recipe, limit=60):
    text = env.candidate_dockerfile(BASE, "c" * 40, recipe, limit=limit)
    return text.replace("\\\n", "").splitlines()


def test_dependency_files_come_from_the_commit_not_the_checkout(repo):
    base = _commit(
        repo,
        {
            "go.mod": b"module x\r\n",
            "tools/go.mod": b"module t\n",
            "go.sum": b"",
            "a.go": b"package x",
        },
    )
    head = _commit(repo, {"go.mod": b"module y\n"})
    (repo / "go.mod").write_bytes(b"uncommitted")
    files = env.dependency_files(repo, base)
    assert files == {"go.mod": b"module x\r\n", "tools/go.mod": b"module t\n", "go.sum": b""}
    assert env.fingerprint(files) != env.fingerprint(env.dependency_files(repo, head))


def test_fingerprint_ignores_source_and_sees_moved_files(repo):
    first = _commit(repo, {"go.mod": b"module x\n", "a.go": b"1"})
    second = _commit(repo, {"a.go": b"2"})
    prints = {env.fingerprint(env.dependency_files(repo, c)) for c in (first, second)}
    assert len(prints) == 1
    assert env.fingerprint({"a/go.mod": b"m"}) != env.fingerprint({"b/go.mod": b"m"})


def test_a_linked_or_missing_go_mod_is_refused(repo):
    commit = _commit(repo, {"README": b"no module"})
    with pytest.raises(env.CandidateError) as failed:
        env.dependency_files(repo, commit)
    assert failed.value.code == "env_install_failed"
    # Written to the index directly: Windows may not allow creating the link.
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=b"/etc/passwd", capture_output=True, check=True,
    ).stdout.decode().strip()  # fmt: skip
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},go.mod")
    _git(repo, "commit", "-qm", "link")
    with pytest.raises(env.CandidateError) as failed:
        env.dependency_files(repo, "HEAD")
    assert failed.value.code == "env_unpinned_dependency"


def test_only_the_system_and_install_steps_have_a_network():
    recipe = env.EnvironmentRecipe(("system-step",), ("install-step",), ("rebuild-step",))
    lines = _instructions(recipe)

    def index(text):
        return next(i for i, line in enumerate(lines) if text in line)

    # The source is not in the build before the dependencies are installed.
    order = [
        index(text)
        for text in (
            "system-step",
            "COPY dependencies/",
            "install-step",
            "reset -q",
            "rebuild-step",
        )
    ]
    assert order == sorted(order)
    assert [line for line in lines if line.startswith("COPY")] == ["COPY dependencies/ /workspace/"]
    offline = index("ENV GOPROXY=off")
    assert index("install-step") < offline < index("reset -q")
    runs_after = [line for line in lines[offline:] if line.startswith("RUN")]
    assert runs_after and all(line.startswith("RUN --network=none ") for line in runs_after)


def test_a_command_stays_one_instruction_with_a_time_limit():
    command = "echo \"a\"\nRUN evil 'b' \\"
    lines = _instructions(env.EnvironmentRecipe(rebuild_cmds=(command,)), limit=7)
    argv = json.loads(lines[-1].removeprefix("RUN --network=none "))
    assert argv[-2:] == ["7", command]
    assert not any(line.startswith("RUN evil") for line in lines)


def test_recipe_digest_covers_every_step():
    recipes = [
        env.EnvironmentRecipe(),
        env.EnvironmentRecipe(system_cmds=("x",)),
        env.EnvironmentRecipe(install_cmds=("x",)),
        env.EnvironmentRecipe(rebuild_cmds=("x",)),
        env.EnvironmentRecipe(rebuild_cmds=("x", "y")),
    ]
    assert len({recipe.digest for recipe in recipes}) == len(recipes)
    assert env.EnvironmentRecipe().digest == recipes[0].digest


@pytest.mark.parametrize(
    ("stage", "output", "code"),
    [
        ("toolchain", "exit code: 41", "toolchain_unsupported"),
        ("toolchain", "exit code: 42", "toolchain_not_clean"),
        ("toolchain", "exit code: 1", "toolchain_failed"),
        ("dependencies", "exit code: 1", "env_install_failed"),
        # 41 and 42 only mean something in the toolchain stage.
        ("dependencies", "exit code: 41", "env_install_failed"),
        ("candidate", "exit code: 124", "env_build_failed"),
        (
            "dependencies",
            "exit code: 1\ngo: go.mod requires go >= 1.99 (running go 1.23.4; GOTOOLCHAIN=local)",
            "toolchain_unsupported",
        ),
    ],
)
def test_a_failed_step_is_the_candidates_reason(stage, output, code):
    text = f'process "x" did not complete successfully: {output}'
    failure = env._failure(stage, ExecResult(1, "", text, 0.0))
    assert isinstance(failure, env.CandidateError) and failure.code == code


@pytest.mark.parametrize("output", ["Cannot connect to the Docker daemon", "", "no space left"])
def test_a_daemon_failure_is_not_the_candidates_reason(output):
    assert isinstance(env._failure("dependencies", ExecResult(1, "", output, 0.0)), DockerError)


def test_a_moved_tag_is_pinned_and_an_unpinnable_image_is_refused(monkeypatch):
    answers = {"golang:1.23": json.dumps([BASE]), "local/image:x": "[]"}
    monkeypatch.setattr(env, "_run", lambda args, **_: ExecResult(0, answers[args[3]], "", 0.0))
    assert env.pin_image("golang:1.23", "linux/amd64") == BASE
    assert env.pin_image(BASE, "linux/amd64") == BASE
    with pytest.raises(DockerError, match="no registry digest"):
        env.pin_image("local/image:x", "linux/amd64")


class _Sandbox:
    def __init__(self, *results):
        self.results, self.cleaned = list(results), False

    def exec(self, command, *, timeout=0):
        return self.results.pop(0)

    def cleanup(self):
        self.cleaned = True


# Only grep finding nothing (exit 1) is proof. An unreadable table is not.
@pytest.mark.parametrize(("exit_code", "stdout"), [(0, "eth0 0000 0102"), (2, ""), (126, "")])
def test_a_network_not_proven_absent_is_refused(monkeypatch, exit_code, stdout):
    sandbox = _Sandbox(ExecResult(exit_code, stdout, "", 0.0))
    monkeypatch.setattr(env.DockerSandbox, "start", lambda *a, **k: sandbox)
    with pytest.raises(env.CandidateError) as failed:
        env.start_offline(IMAGE_ID)
    assert failed.value.code == "network_unenforced"
    assert sandbox.cleaned


@pytest.mark.parametrize("image", ["golang:1.23", "r2e-candidate-env:x", "x@sha256:abc", "sha256:"])
def test_a_reference_that_can_move_is_refused(monkeypatch, image):
    monkeypatch.setattr(env.DockerSandbox, "start", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(ValueError, match="can move"):
        env.start_offline(image)


def _events(*events):
    keys = ("Action", "Package", "Test", "Output")
    return "".join(
        json.dumps({k: v for k, v in zip(keys, event, strict=False) if v}) + "\n"
        for event in events
    )


PASSED = _events(("run", "x/a", "TestA"), ("pass", "x/a", "TestA"), ("pass", "x/a"))
FAILED = _events(("fail", "x/b", "TestB"), ("fail", "x/b"))
NO_FILES = _events(("output", "x/c", "", "?   \tx/c\t[no test files]\n"), ("skip", "x/c"))
# As printed by Go 1.23 and 1.27. Some versions print a setup failure outside the events.
BUILD_FAILED = _events(("output", "x/d", "", "FAIL\tx/d [build failed]\n"), ("fail", "x/d"))
SETUP_FAILED = _events(("output", "x/d", "", "FAIL\tx/d [setup failed]\n"), ("fail", "x/d"))
PLAIN_SETUP_FAILED = "FAIL\tx/d [setup failed]\n"
CRASHED = _events(
    ("run", "x/d", "TestD"), ("output", "x/d", "", "exit status 2\n"), ("fail", "x/d")
)


def _replay(output, exit_code, stderr="", cmds=GO_TEST):
    return env.replay(_Sandbox(ExecResult(exit_code, output, stderr, 1.5)), cmds)


def test_failing_tests_still_prove_the_environment():
    run = _replay(PASSED + FAILED + NO_FILES, 1)
    assert run.statuses == {"x/a::TestA": "PASSED", "x/b::TestB": "FAILED"}
    assert run.packages == {"x/a": "pass", "x/b": "fail", "x/c": "skip"}
    assert (run.exit_code, run.duration_sec) == (1, 1.5)
    assert run.command == "go test -json -count=1 ./..."


@pytest.mark.parametrize("broken", [BUILD_FAILED, SETUP_FAILED, PLAIN_SETUP_FAILED, CRASHED])
@pytest.mark.parametrize("others", [PASSED, PASSED + FAILED, ""])
def test_passing_tests_do_not_hide_a_broken_package(broken, others):
    with pytest.raises(env.CandidateError) as failed:
        _replay(others + broken, 1)
    assert failed.value.code == "env_packages_failed"
    assert "['x/d']" in str(failed.value)
    # The run is kept, so the caller can record what did work.
    assert failed.value.replay.exit_code == 1
    assert failed.value.replay.packages["x/d"] == ("crashed" if broken == CRASHED else "not_built")
    assert ("x/a::TestA" in failed.value.replay.statuses) == bool(others)


@pytest.mark.parametrize(
    ("output", "exit_code", "stderr", "code"),
    [
        ("", 0, "", "env_no_tests"),
        (NO_FILES, 0, "", "env_no_tests"),
        (_events(("skip", "x/a", "TestA"), ("pass", "x/a")), 0, "", "env_no_tests"),
        ("", 1, "go: updates to go.mod needed", "env_no_tests"),
        (PASSED, 3, "", "env_command_failed"),
        (PASSED, 124, "[timeout after 600s]", "env_timeout"),
        (PASSED + FAILED, 124, "[timeout after 600s]", "env_timeout"),
        # 124 from a command of the repository is an ordinary failure.
        (PASSED, 124, "", "env_command_failed"),
    ],
)
def test_a_run_that_does_not_prove_the_environment_has_its_own_reason(
    output, exit_code, stderr, code
):
    with pytest.raises(env.CandidateError) as failed:
        _replay(output, exit_code, stderr)
    assert failed.value.code == code
    assert failed.value.replay.exit_code == exit_code


def test_a_crash_blamed_on_a_test_is_still_a_crash(monkeypatch):
    blamed = {"x/a::TestA": "PASSED", "x/d::TestD": "FAILED"}
    monkeypatch.setattr(env, "parse_logs", lambda *a, **k: blamed)
    with pytest.raises(env.CandidateError) as failed:
        _replay(PASSED + CRASHED, 1)
    assert failed.value.code == "env_packages_failed"


def test_a_tests_own_output_is_not_a_package_result():
    printed = _events(("output", "x/a", "TestA", "FAIL\tx/a [build failed]\n"))
    assert _replay(printed + PASSED, 0).packages == {"x/a": "pass"}


def test_only_this_modules_cache_is_pruned(monkeypatch):
    records = [
        {"ID": "own1", "Description": f"mount / from exec /bin/sh -c : {env._OWNER} && x"},
        {"ID": "own2", "Description": f"[{env._OWNER}-dependencies 2/4] COPY dependencies/ /w/"},
        {"ID": "other", "Description": "mount / from exec /bin/sh -c go mod download"},
        {"ID": "base", "Description": f"pulled from docker.io/library/{BASE}"},
    ]
    prunes = []

    def run(args, **_):
        if args[1:3] == ["builder", "prune"]:
            prunes.append(args)
            del records[0]  # Docker keeps the other one
        return ExecResult(0, json.dumps(records), "", 0.0)

    monkeypatch.setattr(env, "_run", run)
    assert env.prune_build_cache(unused_for="24h") == 1
    assert [args[-3:] for args in prunes] == [["id=^(own1|own2)$", "--filter", "until=24h"]]
    del records[0]
    assert env.prune_build_cache() == 0
    # Without a filter, `docker builder prune` would delete everyone's cache.
    assert len(prunes) == 1


def test_every_build_step_carries_the_owner():
    recipe = env.EnvironmentRecipe(("system-step",), ("install-step",), ("rebuild-step",))
    for line in _instructions(recipe):
        if line.startswith(("RUN", "FROM")):
            assert env._OWNER in line, line


@pytest.mark.parametrize("network", [None, "none"])
def test_the_sandbox_network_is_the_default_unless_asked(monkeypatch, tmp_path, network):
    calls = []

    def run(args, **_):
        calls.append(args)
        return ExecResult(0, "cid", "", 0.0)

    monkeypatch.setattr(docker, "_run", run)
    options = {} if network is None else {"network": network}
    sandbox = docker.DockerSandbox.start("image", tmp_path, **options)
    started = next(args for args in calls if args[1] == "run")
    assert ("--network" in started) == (network is not None)
    if network:
        assert started[started.index("--network") + 1] == network
        assert started.index("--network") < started.index("image")
    assert sandbox.network == network
