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
from repo2rlenv.pipelines.pr_runtime import (
    build_environment_dockerfile,
    normalize_test_cmds_for_runtime,
)
from repo2rlenv.pipelines.pr_runtime_validate import validate_pr

pytestmark = pytest.mark.skipif(
    os.environ.get("R2E_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
    reason="set R2E_DOCKER_TESTS=1 to build candidate environments",
)

GO_IMAGE = "golang:1.23-alpine"
TEST_CMDS = ["go test ./..."]
TEST_VALUE = "example.com/app::TestValue"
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
        ["docker", "build", "-t", tag, "--target", "r2e-candidate-env-toolchain", "-"],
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


def _id(tag):
    return _run("docker", "image", "inspect", tag, "--format", "{{.Id}}").stdout.strip()


def _all_images():
    return set(_run("docker", "image", "ls", "-aq", "--no-trunc").stdout.split())


@pytest.fixture(scope="module")
def build(repo):
    """`build_candidate` on the synthetic repository, removing the images afterwards."""
    root, commits = repo
    built = []

    def candidate(name, recipe=RECIPE, **kwargs):
        image = env.build_candidate(
            root, commits.get(name, name), base_image=GO_IMAGE, recipe=recipe, **kwargs
        )
        built.append(image.image_id)
        return image

    yield candidate
    for image_id in built:
        _run("docker", "image", "rm", "-f", image_id, check=False)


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
    # Only HEAD's dependencies are available: this version was never published.
    commit("unpublished", "v1.1.0", "New")
    _write(root, "v9.9.9", "New")
    _run("git", "commit", "-qam", "unpublished", cwd=root)
    commits["unpublished"] = _run("git", "rev-parse", "HEAD", cwd=root).stdout.strip()
    return root, commits


@pytest.fixture(scope="module")
def candidates(build):
    return {name: build(name) for name in ("A", "B", "C")}


def _replay(image_id, cmds=TEST_CMDS):
    with env.start_offline(image_id) as sandbox:
        return env.replay(sandbox, cmds)


def test_head_dependencies_fail_where_the_candidate_passes(repo, candidates, images):
    root, commits = repo
    # What `head` mode does: HEAD's modules, then the source reset to the base commit.
    head = images()
    context = root.parent / "head"
    _run("git", "clone", "-q", "--bare", str(root), str(context / "source.git"))
    parent = images()
    _run("docker", "tag", candidates["C"].image_id, parent)
    (context / "Dockerfile").write_text(
        f"FROM {parent}\n"
        "RUN --mount=type=bind,source=source.git,target=/tmp/all.git git remote add origin /tmp/all.git"
        f" && git fetch -q origin {commits['A']} && git reset -q --hard {commits['A']}\n",
        newline="\n",
    )
    _run("docker", "build", "-t", head, str(context))
    with pytest.raises(env.CandidateError) as failed:
        _replay(_id(head))
    # This Go version stops at the missing module, before it reports any package.
    assert failed.value.code == "env_no_tests"
    assert "GOPROXY=off" in str(failed.value)
    assert (failed.value.replay.exit_code, failed.value.replay.statuses) == (1, {})
    for name in ("A", "C"):
        run = _replay(candidates[name].image_id)
        assert (run.exit_code, run.statuses) == (0, {TEST_VALUE: "PASSED"})
        assert run.packages == {"example.com/app": "pass"}


def test_a_package_that_does_not_build_is_not_hidden(candidates):
    """Go prints this differently across versions, so it is checked against a real one."""
    broken = "mkdir bad && printf 'package bad\\n' > bad/bad.go && printf 'package bad\\n\\nvar x int = \"\"\\n' > bad/bad_test.go"
    crash = (
        'mkdir crash && printf \'package crash\\n\\nimport (\\n\\t"os"\\n\\t"testing"\\n)\\n\\n'
        "func TestMain(m *testing.M) { os.Exit(2) }\\n' > crash/crash_test.go"
    )
    for setup, package, outcome in ((broken, "bad", "not_built"), (crash, "crash", "crashed")):
        with pytest.raises(env.CandidateError) as failed:
            _replay(candidates["A"].image_id, [setup, *TEST_CMDS])
        assert failed.value.code == "env_packages_failed"
        run = failed.value.replay
        assert run.exit_code == 1 and run.statuses[TEST_VALUE] == "PASSED"
        assert run.packages == {"example.com/app": "pass", f"example.com/app/{package}": outcome}


def test_the_commands_share_a_shell_and_keep_the_first_failure(candidates):
    with pytest.raises(env.CandidateError) as failed:
        _replay(
            candidates["A"].image_id,
            ["cd native && export X=1", "(exit 3)", "(exit 4)", "cd .. && echo x=$X", *TEST_CMDS],
        )
    run = failed.value.replay
    assert (failed.value.code, run.exit_code) == ("env_command_failed", 3)
    assert run.statuses == {TEST_VALUE: "PASSED"} and "x=1\n" in run.output


def test_a_run_that_does_not_finish_is_refused(candidates):
    with env.start_offline(candidates["A"].image_id) as sandbox:
        with pytest.raises(env.CandidateError) as failed:
            env.replay(sandbox, [*TEST_CMDS, "sleep 60"], timeout=30)
    assert failed.value.code == "env_timeout"


def test_a_moved_tag_does_not_change_what_runs(candidates):
    a, b = candidates["A"], candidates["B"]
    tag = json.loads(
        _run("docker", "image", "inspect", a.image_id, "--format", "{{json .RepoTags}}").stdout
    )[0]
    assert a.platform == "linux/amd64"
    _run("docker", "tag", b.image_id, tag)
    try:
        assert _id(tag) == b.image_id
        with env.start_offline(a.image_id) as sandbox:
            assert sandbox.exec("git rev-parse HEAD").stdout.strip() == a.base_commit
    finally:
        _run("docker", "tag", a.image_id, tag)


def test_a_failed_candidate_never_uses_heads_environment(repo, candidates, monkeypatch):
    root, commits = repo
    # HEAD's environment is on this machine and works.
    head = candidates["C"].image_id
    assert _replay(head).exit_code == 0
    images, calls = _all_images(), []
    run = env._run
    monkeypatch.setattr(env, "_run", lambda args, **kw: calls.append(args) or run(args, **kw))
    monkeypatch.setattr(env.DockerSandbox, "start", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(env.CandidateError) as failed:
        env.build_candidate(root, commits["unpublished"], base_image=GO_IMAGE, recipe=RECIPE)
    assert failed.value.code == "env_install_failed"
    assert "v9.9.9" in str(failed.value)
    assert _all_images() == images
    # It stopped at the dependencies, and only ever inspected the base image or built.
    targets = [args[args.index("--target") + 1] for args in calls if args[1] == "build"]
    assert targets == ["r2e-candidate-env-toolchain", "r2e-candidate-env-dependencies"]
    assert {args[1] for args in calls} == {"image", "build"}
    assert not any(head in args for args in calls)


def test_native_output_follows_the_source_when_manifests_match(candidates):
    b, c = candidates["B"], candidates["C"]
    assert b.dependency_fingerprint == c.dependency_fingerprint
    assert b.dependency_fingerprint != candidates["A"].dependency_fingerprint
    built = [
        _run("docker", "run", "--rm", image.image_id, "cat", "native/built.bin").stdout.strip()
        for image in (b, c)
    ]
    assert built == ["ALPHA", "BETA"]


def test_dependency_layer_is_shared_only_for_equal_manifests(candidates):
    def layers(image):
        out = _run(
            "docker", "image", "inspect", image.image_id, "--format", "{{json .RootFS.Layers}}"
        )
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
        "docker", "run", "--rm", candidates["A"].image_id, "bash", "-c", script, check=False
    ).stdout
    assert out.split() == ["commit", commits["A"]]


def test_repeated_builds_agree(candidates, build):
    # A changed recipe has its own layers, so nothing below the base image is reused.
    recipe = env.EnvironmentRecipe(
        system_cmds=(f": {uuid.uuid4().hex}", *RECIPE.system_cmds),
        rebuild_cmds=RECIPE.rebuild_cmds,
    )
    again = build("A", recipe)
    script = (
        "git rev-parse HEAD^{tree}; go list -m all; sha256sum native/built.bin;"
        " cd $(go env GOMODCACHE) && find . -type f ! -name '*.lock' -exec sha256sum {} + | sort"
    )
    first, second = (
        _run("docker", "run", "--rm", image.image_id, "bash", "-c", script).stdout
        for image in (candidates["A"], again)
    )
    assert first == second
    assert f"{DEP} v1.0.0" in first
    runs = [_replay(image.image_id) for image in (candidates["A"], again)]
    assert runs[0].statuses == runs[1].statuses and runs[0].packages == runs[1].packages


def test_unusable_environments_raise_and_leave_no_image(candidates, build):
    images = _all_images()

    def code(commit, recipe=RECIPE):
        with pytest.raises(env.CandidateError) as failed:
            build(commit, recipe)
        assert _all_images() == images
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
    started = []
    start = DockerSandbox.start

    def ignoring_backend(*args, network, **kwargs):
        started.append(start(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(env.DockerSandbox, "start", ignoring_backend)
    with pytest.raises(env.CandidateError) as failed:
        env.start_offline(candidates["A"].image_id)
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
        with env.start_offline(candidates[name].image_id) as sandbox:
            env.check_reference_patch(sandbox, patch)

    with pytest.raises(env.CandidateError) as failed:
        check("A", needs)
    assert failed.value.code == "env_gold_needs_dependency"
    with pytest.raises(env.CandidateError) as failed:
        check("B", broken)
    assert failed.value.code == "env_gold_unrunnable"
    check("B", fine)


def _module(folder, version, *, go="1.21", tag="//go:build tools\n\n"):
    """A nested module that imports DEP. The image for A has only v1.0.0 of it."""
    return {
        f"{folder}/go.mod": f"module example.com/app/{folder}\n\ngo {go}\n\nrequire {DEP} {version}\n",
        f"{folder}/tools.go": f'{tag}package tools\n\nimport _ "{DEP}"\n',
    }


OTHER = {"tools/cmd/other.go": 'package cmd\n\nimport _ "example.com/other"\n'}
TAGGED = {"tools/other.go": '//go:build tools\n\npackage tools\n\nimport _ "example.com/other"\n'}
PLAIN = {"tools/plain.go": "package tools\n"}


@pytest.mark.parametrize(
    ("at_base", "patch", "refused"),
    [
        ({}, _module("tools", "v1.0.0"), None),
        ({}, _module("tools", "v1.1.0"), DEP),
        ({}, _module("tools", "v1.1.0", tag=""), DEP),
        ({}, _module("tools", "v1.1.0", go="1.16"), DEP),
        ({}, _module("a/b", "v1.1.0"), DEP),
        # The default install step fetches only the root's modules, so this one never loads.
        (_module("tools", "v1.1.0"), PLAIN, None),
        (_module("tools", "v1.1.0"), OTHER, "example.com/other"),
        # Go stops at the first problem in an older module, here another one after the patch.
        (
            _module("tools", "v1.1.0  // no go.sum", go="1.16"),
            {"tools/go.sum": f"{DEP} v1.1.0/go.mod h1:{'A' * 43}=\n"},
            None,
        ),
        ({"go.work": "go 1.21\n\nuse .\n"}, _module("tools", "v1.1.0"), DEP),
        # Inside a workspace, a module can use its siblings without a version of them.
        (
            {"go.work": "go 1.21\n\nuse (\n\t.\n\t./tools\n)\n"} | _module("tools", "v1.0.0"),
            {"tools/app.go": 'package tools\n\nimport _ "example.com/app"\n'},
            None,
        ),
        ({}, _module("testdata/broken", "v1.1.0"), None),
        # Without a module of its own, a folder belongs to the root.
        ({}, TAGGED, None),
    ],
)
def test_reference_patch_that_changes_a_nested_module(candidates, go_sums, at_base, patch, refused):
    def with_sums(files):
        sums = {
            path.replace("go.mod", "go.sum"): go_sums["v1.1.0" if "v1.1.0" in text else "v1.0.0"]
            for path, text in files.items()
            if path.endswith("go.mod") and "no go.sum" not in text
        }
        return files | sums

    diff = "".join(
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1,{text.count(chr(10))} @@\n"
        + "".join(f"+{line}\n" for line in text.splitlines())
        for path, text in with_sums(patch).items()
    )
    with env.start_offline(candidates["A"].image_id) as sandbox:
        for path, text in with_sums(at_base).items():
            blob = base64.b64encode(text.encode()).decode()
            made = f"mkdir -p $(dirname {path}) && echo {blob} | base64 -d > {path}"
            assert sandbox.exec(made).ok
        if refused is None:
            env.check_reference_patch(sandbox, diff)
            return
        with pytest.raises(env.CandidateError) as failed:
            env.check_reference_patch(sandbox, diff)
    assert failed.value.code == "env_gold_needs_dependency"
    assert refused in str(failed.value)


def test_interrupted_build_leaves_no_image(build):
    slow = env.EnvironmentRecipe(system_cmds=RECIPE.system_cmds, install_cmds=("sleep 60",))
    images = _all_images()
    started = time.monotonic()
    with pytest.raises(env.CandidateError) as failed:
        build("A", slow, limit=3)
    assert failed.value.code == "env_install_failed"
    assert time.monotonic() - started < 45
    assert _all_images() == images


def test_an_unknown_base_image_is_not_the_candidates_fault(repo):
    root, commits = repo
    with pytest.raises(DockerError):
        env.build_candidate(root, commits["A"], base_image="golang@sha256:" + "0" * 64)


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
    with env.start_offline(candidates["A"].image_id) as sandbox:
        outcome = validate_pr(
            sandbox=sandbox,
            base_commit=base,
            patch=patch,
            test_patch=test_patch,
            test_cmds=normalize_test_cmds_for_runtime(TEST_CMDS),
            language="go",
            fresh_stages=True,
        )
    assert (outcome.status, outcome.fail_to_pass, outcome.pass_to_pass) == (
        "verified", ["example.com/app::TestTwo"], [TEST_VALUE],
    ), outcome.reason + outcome.post_log  # fmt: skip

    shipped = images()
    context = root.parent / "shipped"
    context.mkdir()
    # A shipped task names a pushed digest. Without a registry, a new tag stands in.
    parent = images()
    _run("docker", "tag", candidates["A"].image_id, parent)
    (context / "Dockerfile").write_text(
        build_environment_dockerfile(parent, base), encoding="utf-8", newline="\n"
    )
    _run("docker", "build", "-t", shipped, str(context))
    assert _replay(_id(shipped)).statuses == {TEST_VALUE: "PASSED"}


def _cache():
    listed = _run("docker", "system", "df", "-v", "--format", "{{json .BuildCache}}").stdout
    return {record["ID"]: record["Description"] for record in json.loads(listed) or []}


def test_pruning_removes_only_this_modules_cache(repo, build, images, tmp_path):
    """Runs last: it also removes the cache the tests above made."""
    marker = uuid.uuid4().hex
    owned = {i for i, text in _cache().items() if "r2e-candidate-env" in text}
    # Its own chain of steps, so nothing else was built on them.
    recipe = env.EnvironmentRecipe((f": {marker}", *RECIPE.system_cmds))
    image = build("A", recipe)
    mine = {i for i, text in _cache().items() if "r2e-candidate-env" in text} - owned

    def other_build(base):
        """Another project's build, as cache only. Returns its record."""
        step = f"echo {uuid.uuid4().hex} > /other"
        (tmp_path / "Dockerfile").write_text(f"FROM {base}\nRUN {step}\n")
        _run("docker", "build", "--output", "type=cacheonly", str(tmp_path))
        return next(i for i, text in _cache().items() if text.endswith(step))

    unrelated = other_build(GO_IMAGE)
    before = set(_cache())
    env.prune_build_cache(unused_for="24h")
    assert set(_cache()) == before

    tag = images()
    _run("docker", "tag", image.image_id, tag)
    built_on_mine = other_build(tag)
    # Whether steps under another build's cache are kept depends on the image store.
    kept = env.prune_build_cache()
    after = _cache()
    assert {unrelated, built_on_mine} <= set(after)
    assert kept == sum("r2e-candidate-env" in text for text in after.values())

    _run("docker", "builder", "prune", "-af", "--filter", f"id=^{built_on_mine}$")
    before = _cache()
    env.prune_build_cache()
    after = set(_cache())
    assert not mine & after
    assert {i for i, text in before.items() if "r2e-candidate-env" not in text} <= after
    # An image keeps its own layers.
    assert _replay(image.image_id).exit_code == 0
