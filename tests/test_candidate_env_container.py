"""Candidate environments built and run in Docker, on a synthetic Go module.

The module proxy is part of the toolchain image, so the only network use is the
Go base image and the packages the image lacks.
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import time
import uuid
import zipfile

import pytest

from repo2rlenv.bootstrap.docker import DockerError, DockerSandbox
from repo2rlenv.pipelines import _candidate_env as env
from repo2rlenv.pipelines.pr_runtime import build_environment_dockerfile
from repo2rlenv.pipelines.pr_runtime_validate import validate_pr

pytestmark = pytest.mark.skipif(
    os.environ.get("R2E_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
    reason="set R2E_DOCKER_TESTS=1 to build candidate environments",
)

GO_IMAGE = "golang:1.23-alpine"
TEST_CMDS = ["go test -v ./..."]
DEP = "example.com/dep"


def _run(*args, cwd=None, check=True):
    return subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=300, check=check
    )


def _proxy_cmds() -> tuple[str, ...]:
    """Commands that write a `file://` module proxy with two versions of one module."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for version, function in (("v1.0.0", "Old"), ("v1.1.0", "New")):
            mod = f"module {DEP}\n\ngo 1.21\n"
            module = io.BytesIO()
            with zipfile.ZipFile(module, "w") as z:
                z.writestr(f"{DEP}@{version}/go.mod", mod)
                z.writestr(
                    f"{DEP}@{version}/dep.go",
                    f"package dep\n\nfunc {function}() int {{ return 1 }}\n",
                )
            root = f"{DEP}/@v/{version}"
            archive.writestr(f"{root}.mod", mod)
            archive.writestr(f"{root}.info", f'{{"Version":"{version}"}}')
            archive.writestr(f"{root}.zip", module.getvalue())
    blob = base64.b64encode(out.getvalue()).decode()
    return (
        f"echo {blob} | base64 -d > /tmp/p.zip && mkdir /proxy && unzip -q /tmp/p.zip -d /proxy",
        "go env -w GOPROXY=file:///proxy GOSUMDB=off",
    )


RECIPE = env.EnvironmentRecipe(
    system_cmds=_proxy_cmds(), rebuild_cmds=("tr a-z A-Z < native/source.txt > native/built.bin",)
)
HEAD_ONLY = env.EnvironmentRecipe(system_cmds=_proxy_cmds())


def _write(repo, version, function, *, native="alpha", value=1, go="1.21"):
    (repo / "native").mkdir(exist_ok=True)
    files = {
        "go.mod": f"module example.com/app\n\ngo {go}\n\nrequire {DEP} {version}\n",
        ".gitignore": "native/built.bin\n",
        "native/source.txt": f"{native}\n",
        "app.go": f'package app\n\nimport "{DEP}"\n\nfunc Value() int {{ return dep.{function}() * {value} }}\n',
        "app_test.go": 'package app\n\nimport "testing"\n\n'
        "func TestValue(t *testing.T) {\n\tif Value() < 1 {\n\t\tt.Fatal()\n\t}\n}\n",
    }
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture(scope="module")
def go_sums(images):
    """go.sum for each version, computed by Go itself."""
    script = "".join(
        f"mkdir /s{i} && cd /s{i} && printf 'module x\\n\\ngo 1.21\\n\\nrequire {DEP} {v}\\n' > go.mod"
        f" && go mod download -json {DEP} >/dev/null && printf 'package x\\n\\nimport _ \"{DEP}\"\\n' > x.go"
        " && go mod tidy >/dev/null 2>&1 && base64 -w0 go.sum && echo\n"
        for i, v in enumerate(("v1.0.0", "v1.1.0"))
    )
    tag = images()
    dockerfile = env.candidate_dockerfile(GO_IMAGE, "0" * 40, HEAD_ONLY)
    subprocess.run(
        ["docker", "build", "-t", tag, "--target", "toolchain", "-"],
        input=dockerfile, capture_output=True, text=True, encoding="utf-8", timeout=300, check=True,
    )  # fmt: skip
    out = _run("docker", "run", "--rm", tag, "sh", "-ec", script).stdout.split()
    return {
        v: base64.b64decode(line).decode()
        for v, line in zip(("v1.0.0", "v1.1.0"), out, strict=True)
    }


@pytest.fixture(scope="module")
def images():
    tags = []

    def new():
        tags.append(f"r2e-candidate-test:{uuid.uuid4().hex[:12]}")
        return tags[-1]

    yield new
    for tag in tags:
        _run("docker", "image", "rm", "-f", tag, check=False)


@pytest.fixture(scope="module")
def repo(tmp_path_factory, go_sums):
    """A uses dep v1.0.0. B moves to v1.1.0, which dropped A's API. C changes only the native source."""
    root = tmp_path_factory.mktemp("repo")
    _run("git", "init", "-q", str(root))
    for key, value in (
        ("user.email", "test@example.com"),
        ("user.name", "Test"),
        ("core.autocrlf", "false"),
    ):
        _run("git", "config", key, value, cwd=root)
    commits = {}

    def commit(name, version, function, **kwargs):
        _write(root, version, function, **kwargs)
        (root / "go.sum").write_text(go_sums[version], encoding="utf-8", newline="\n")
        _run("git", "add", "-A", cwd=root)
        _run("git", "commit", "-qm", name, cwd=root)
        commits[name] = _run("git", "rev-parse", "HEAD", cwd=root).stdout.strip()

    commit("A", "v1.0.0", "Old")
    commit("B", "v1.1.0", "New")
    commit("C", "v1.1.0", "New", native="beta")
    commit("future-go", "v1.1.0", "New", go="1.99")
    return root, commits


@pytest.fixture(scope="module")
def candidates(repo, images):
    root, commits = repo
    return {
        name: env.build_candidate(
            root, commits[name], base_image=GO_IMAGE, tag=images(), recipe=RECIPE
        )
        for name in ("A", "B", "C")
    }


def _replay(tag):
    with env.start_offline(tag) as sandbox:
        return env.replay(sandbox, TEST_CMDS)


def test_head_dependencies_fail_where_the_candidate_passes(repo, candidates, images):
    root, commits = repo
    # What `head` mode does: HEAD's modules, then the source reset to the base commit.
    head = images()
    context = root.parent / "head"
    _run("git", "clone", "-q", "--bare", str(root), str(context / "source.git"))
    (context / "Dockerfile").write_text(
        f"FROM {candidates['C'].tag}\n"
        "RUN --mount=type=bind,source=source.git,target=/tmp/all.git git remote add origin /tmp/all.git"
        f" && git fetch -q origin {commits['A']} && git reset -q --hard {commits['A']}\n",
        newline="\n",
    )
    _run("docker", "build", "-t", head, str(context))
    with pytest.raises(env.CandidateError) as failed:
        _replay(head)
    assert failed.value.code == "env_no_tests"
    assert "GOPROXY=off" in str(failed.value)
    assert _replay(candidates["A"].tag) == {"TestValue": "PASSED"}
    assert _replay(candidates["C"].tag) == {"TestValue": "PASSED"}


def test_native_output_follows_the_source_when_manifests_match(candidates):
    b, c = candidates["B"], candidates["C"]
    assert b.dependency_fingerprint == c.dependency_fingerprint
    assert b.dependency_fingerprint != candidates["A"].dependency_fingerprint
    built = [
        _run("docker", "run", "--rm", image.tag, "cat", "native/built.bin").stdout.strip()
        for image in (b, c)
    ]
    assert built == ["ALPHA", "BETA"]


def test_dependency_layer_is_shared_only_for_equal_manifests(candidates):
    def layers(image):
        out = _run("docker", "image", "inspect", image.tag, "--format", "{{json .RootFS.Layers}}")
        return json.loads(out.stdout)

    def shared(x, y):
        return sum(1 for left, right in zip(layers(x), layers(y), strict=False) if left == right)

    a, b, c = (candidates[name] for name in "ABC")
    # B and C differ from the source layer on; A already from the dependency files.
    assert shared(b, c) > shared(a, b) > 0


def test_only_the_base_commit_and_no_module_history_is_shipped(repo, candidates):
    _, commits = repo
    script = (
        "git cat-file --batch-all-objects --batch-check='%(objecttype) %(objectname)'"
        " | grep ^commit; ls -d $(go env GOMODCACHE)/cache/vcs 2>/dev/null; git status --short"
    )
    out = _run(
        "docker", "run", "--rm", candidates["A"].tag, "bash", "-c", script, check=False
    ).stdout
    assert out.split() == ["commit", commits["A"]]


def test_repeated_builds_agree(repo, candidates, images):
    root, commits = repo
    # A changed recipe has its own layers, so nothing below the base image is reused.
    recipe = env.EnvironmentRecipe(
        system_cmds=(f": {uuid.uuid4().hex}", *RECIPE.system_cmds),
        rebuild_cmds=RECIPE.rebuild_cmds,
    )
    again = env.build_candidate(
        root, commits["A"], base_image=GO_IMAGE, tag=images(), recipe=recipe
    )
    script = (
        "git rev-parse HEAD^{tree}; go list -m all; sha256sum native/built.bin;"
        " cd $(go env GOMODCACHE) && find . -type f ! -name '*.lock' -exec sha256sum {} + | sort"
    )
    first, second = (
        _run("docker", "run", "--rm", image.tag, "bash", "-c", script).stdout
        for image in (candidates["A"], again)
    )
    assert first == second
    assert f"{DEP} v1.0.0" in first
    assert _replay(again.tag) == _replay(candidates["A"].tag)


def test_unusable_environments_raise_and_leave_no_image(repo, candidates, images):
    root, commits = repo

    def code(commit, recipe=RECIPE, base_image=GO_IMAGE):
        tag = images()
        with pytest.raises(env.CandidateError) as failed:
            env.build_candidate(
                root, commits[commit], base_image=base_image, tag=tag, recipe=recipe
            )
        assert _run("docker", "image", "inspect", tag, check=False).returncode
        return failed.value.code

    system = RECIPE.system_cmds
    assert code("future-go") == "toolchain_unsupported"
    assert code("A", env.EnvironmentRecipe(system_cmds=("exit 7",))) == "toolchain_failed"
    # A toolchain image that already holds modules or source is a `head` image.
    for leftover in ("mkdir -p /workspace && touch /workspace/x",
                     "mkdir -p $(go env GOMODCACHE)/x"):  # fmt: skip
        dirty = env.EnvironmentRecipe(system_cmds=(*system, leftover))
        assert code("A", dirty) == "toolchain_not_clean"
    broken = env.EnvironmentRecipe(system_cmds=system, install_cmds=("go mod download x@v9 | cat",))
    assert code("A", broken) == "env_install_failed"
    # The rebuild has no network, so it can't fetch what the install step missed.
    online = env.EnvironmentRecipe(
        system_cmds=system, rebuild_cmds=("wget -T 5 -q -O- https://proxy.golang.org",)
    )
    assert code("A", online) == "env_build_failed"


def test_a_reachable_network_is_refused(candidates, monkeypatch):
    tag = candidates["A"].tag
    started = []
    start = DockerSandbox.start

    def ignoring_backend(*args, network, **kwargs):
        started.append(start(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(env.DockerSandbox, "start", ignoring_backend)
    with pytest.raises(env.CandidateError) as failed:
        env.start_offline(tag)
    assert failed.value.code == "network_unenforced"
    assert _run("docker", "inspect", started[0].container_id, check=False).returncode


def test_reference_patch_that_needs_a_new_module(repo, candidates):
    root, commits = repo
    needs = _run("git", "diff", commits["A"], commits["B"], cwd=root).stdout
    # `go.mod` alone would be refused for a syntax error too, which is a different problem.
    broken = _run("git", "diff", commits["B"], commits["C"], cwd=root).stdout.replace(
        "native/source.txt", "native/missing.txt"
    )
    fine = _run("git", "diff", commits["B"], commits["C"], cwd=root).stdout

    def check(name, patch):
        with env.start_offline(candidates[name].tag) as sandbox:
            env.check_reference_patch(sandbox, patch)

    with pytest.raises(env.CandidateError) as failed:
        check("A", needs)
    assert failed.value.code == "env_gold_needs_dependency"
    with pytest.raises(env.CandidateError) as failed:
        check("B", broken)
    assert failed.value.code == "env_gold_unrunnable"
    check("B", fine)


def test_interrupted_build_leaves_no_image(repo, images):
    root, commits = repo
    slow = env.EnvironmentRecipe(system_cmds=RECIPE.system_cmds, install_cmds=("sleep 60",))
    tag = images()
    started = time.monotonic()
    with pytest.raises(env.CandidateError) as failed:
        env.build_candidate(root, commits["A"], base_image=GO_IMAGE, tag=tag, recipe=slow, limit=3)
    assert failed.value.code == "env_install_failed"
    assert time.monotonic() - started < 45
    assert _run("docker", "image", "inspect", tag, check=False).returncode


def test_an_unknown_base_image_is_not_the_candidates_fault(repo, images):
    root, commits = repo
    with pytest.raises(DockerError):
        env.build_candidate(
            root,
            commits["A"],
            base_image="golang@sha256:" + "0" * 64,
            tag=images(),
        )


def test_validation_and_the_shipped_image_work_offline(repo, candidates, images):
    """The candidate image stands in for the bootstrap image in both places it is used."""
    root, commits = repo
    base = commits["A"]
    _run("git", "checkout", "-q", "-B", "work", base, cwd=root)
    _write(root, "v1.0.0", "Old", value=2)
    patch = _run("git", "diff", cwd=root).stdout
    _run("git", "checkout", "-q", ".", cwd=root)
    test = root / "app_test.go"
    test.write_text(
        test.read_text()
        + "\nfunc TestTwo(t *testing.T) {\n\tif Value() != 2 {\n\t\tt.Fatal()\n\t}\n}\n",
        newline="\n",
    )
    test_patch = _run("git", "diff", cwd=root).stdout
    _run("git", "checkout", "-q", ".", cwd=root)
    with env.start_offline(candidates["A"].tag) as sandbox:
        outcome = validate_pr(
            sandbox=sandbox,
            base_commit=base,
            patch=patch,
            test_patch=test_patch,
            test_cmds=TEST_CMDS,
            language="go",
            fresh_stages=True,
        )
    assert (outcome.status, outcome.fail_to_pass, outcome.pass_to_pass) == (
        "verified", ["TestTwo"], ["TestValue"],
    ), outcome.reason + outcome.post_log  # fmt: skip

    shipped = images()
    context = root.parent / "shipped"
    context.mkdir()
    (context / "Dockerfile").write_text(
        build_environment_dockerfile(candidates["A"].tag, base), encoding="utf-8", newline="\n"
    )
    _run("docker", "build", "-t", shipped, str(context))
    assert _replay(shipped) == {"TestValue": "PASSED"}
