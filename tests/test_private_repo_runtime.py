"""Private repositories: offline task images that hold no clone, history or token (#296).

The container tests (R2E_DOCKER_TESTS=1) run `commit_runtime` against a local Git
server that requires a token, then read every layer of the exported image.
"""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import platform as host_platform
import shutil
import subprocess
import tarfile
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from repo2rlenv import github
from repo2rlenv.bootstrap import docker as docker_mod
from repo2rlenv.bootstrap import runner
from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint
from repo2rlenv.github import PullRequestSummary
from repo2rlenv.pipelines import _private_base
from repo2rlenv.pipelines.commit_runtime import CommitRuntimePipeline
from repo2rlenv.pipelines.pr_runtime import PRRuntimePipeline
from repo2rlenv.registry.auth import HF_REGISTRY
from repo2rlenv.registry.integration import PRIVATE_IMAGE_PREFIX, prepare_dataset_for_push
from repo2rlenv.spec.input import BootstrapSpec, GenerationInput, RepoSpec
from repo2rlenv.spec.options import CommitRuntimeOptions, PRRuntimeOptions

TOKEN = "r2e_fake_token_DO_NOT_LEAK_98765"
FIX_MARKER = "SECRET_SOLUTION_MARKER_42"
REPO_URL = "https://github.com/acme/private"

needs_docker = pytest.mark.skipif(
    os.environ.get("R2E_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
    reason="set R2E_DOCKER_TESTS=1 to build private-repo images",
)


@pytest.fixture(autouse=True)
def _isolated_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the machine's Git settings out, such as the macOS Keychain helper."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


class _GitAuthHandler(http.server.BaseHTTPRequestHandler):
    """Minimal Smart-HTTP git server requiring Basic Auth with FAKE_TOKEN."""

    repo_root: Path
    expected_token: str
    git_http_backend: str

    def log_message(self, format: str, *args) -> None:
        return

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(auth.removeprefix("Basic ")).decode("utf-8")
        except Exception:
            return False
        _, _, password = decoded.partition(":")
        return password == self.expected_token

    def _serve(self) -> None:
        if not self._authorized():
            body = b"authentication required\n"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="private-git"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        path, _, query = self.path.partition("?")
        env = {
            **os.environ,
            "GIT_PROJECT_ROOT": str(self.repo_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
        }
        proc = subprocess.run(
            [self.git_http_backend],
            input=body,
            capture_output=True,
            env=env,
            check=False,
        )
        raw_headers, sep, payload = proc.stdout.partition(b"\r\n\r\n")
        if not sep:
            raw_headers, _, payload = proc.stdout.partition(b"\n\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in raw_headers.decode("latin-1").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.lower() == "status":
                status = int(v.strip().split()[0])
            else:
                headers.append((k.strip(), v.strip()))
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def private_repo(tmp_path: Path):
    """ancestor -> base -> fix, served over HTTP to clients that present TOKEN."""
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    _git(work, "init", "-q", "-b", "main")
    (work / ".gitignore").write_text(".venv/\n")
    (work / "app.py").write_text("ANCESTOR = True\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "ancestor")
    (work / "app.py").write_text("def answer():\n    return 1\n")
    (work / "tests" / "test_app.py").write_text(
        "from app import answer\n\n\ndef test_type():\n    assert isinstance(answer(), int)\n"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "base")
    base = _git(work, "rev-parse", "HEAD")
    (work / "app.py").write_text(f"def answer():\n    return 42  # {FIX_MARKER}\n")
    with (work / "tests" / "test_app.py").open("a") as handle:
        handle.write("\n\ndef test_value():\n    assert answer() == 42\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "fix: return the right answer from the answer function")
    fix = _git(work, "rev-parse", "HEAD")

    root = tmp_path / "srv"
    root.mkdir()
    bare = root / "private.git"
    _git(tmp_path, "clone", "--bare", "-q", str(work), str(bare))
    _git(bare, "config", "uploadpack.allowFilter", "true")
    _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    backend = str(Path(_git(tmp_path, "--exec-path")) / "git-http-backend")
    handler = type(
        "BoundGitAuthHandler",
        (_GitAuthHandler,),
        {"repo_root": root, "expected_token": TOKEN, "git_http_backend": backend},
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{server.server_address[1]}"
    yield SimpleNamespace(
        host=host,
        url=f"http://{host}/private.git",
        base=base,
        fix=fix,
        diff=_git(work, "diff", base, fix) + "\n",
        base_objects=set(
            _git(work, "rev-list", "--objects", "--no-object-names", "-1", base).split()
        ),
    )
    server.shutdown()
    server.server_close()


def _stored_objects(git_dir: Path) -> set[str]:
    listed = subprocess.run(
        [
            "git",
            f"--git-dir={git_dir}",
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname)",
        ],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    return set(listed.stdout.split())


def test_base_store_holds_only_the_base_commit(tmp_path: Path, private_repo):
    dest = tmp_path / "store"
    dest.mkdir()
    store = _private_base._fetch_base_store(
        private_repo.url, private_repo.base, TOKEN, dest, timeout=60
    )
    assert _stored_objects(store) == private_repo.base_objects
    assert _git(dest, "rev-parse", "HEAD") == private_repo.base
    assert _git(dest, "remote") == ""
    text = b"".join(p.read_bytes() for p in store.rglob("*") if p.is_file())
    assert TOKEN.encode() not in text
    assert private_repo.host.encode() not in text


@pytest.mark.parametrize("token", [None, "wrong-token"])
def test_base_fetch_without_access_fails(tmp_path: Path, private_repo, token):
    with pytest.raises(RuntimeError, match="could not fetch private base") as error:
        _private_base._fetch_base_store(
            private_repo.url, private_repo.base, token, tmp_path, timeout=60
        )
    assert "wrong-token" not in str(error.value)


def test_token_is_in_no_git_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1, stderr=f"fatal: {TOKEN} rejected")

    monkeypatch.setattr(_private_base.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as error:
        _private_base._fetch_base_store(REPO_URL, "a" * 40, TOKEN, tmp_path, timeout=5)
    assert calls
    assert TOKEN not in json.dumps(calls)
    assert TOKEN not in str(error.value)


def test_token_is_not_offered_over_plain_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    environments = []

    def fake_run(args, **kwargs):
        environments.append(kwargs["env"])
        (tmp_path / ".git").mkdir(exist_ok=True)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(_private_base.subprocess, "run", fake_run)
    _private_base._fetch_base_store(
        "http://git.example.com/a/b", "a" * 40, TOKEN, tmp_path, timeout=5
    )
    assert all("R2E_GIT_TOKEN" not in env for env in environments)


@pytest.mark.parametrize("access", ["private", "public"])
def test_bootstrap_never_pushes_a_private_repository_to_a_generic_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str
):
    commands = []

    def fake_run(args, **kwargs):
        commands.append(args)
        return docker_mod.ExecResult(0, "sha256:abc", "", 0.0)

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    monkeypatch.setattr(runner, "_run", fake_run)
    monkeypatch.setattr(runner, "is_docker_available", lambda: True)
    monkeypatch.setattr(runner, "resolve_repo_token", lambda *a: TOKEN)
    monkeypatch.setattr(runner, "_shallow_clone_at_ref", lambda u, r, t, dest, **k: dest.mkdir())
    monkeypatch.setattr(runner, "_resolve_head_sha", lambda path: "a" * 40)
    result = runner.ensure_bootstrap(
        RepoSpec(url=REPO_URL, access=access),
        BootstrapSpec(
            user_dockerfile=dockerfile, image_registry="ghcr.io/acme", cache_dir=tmp_path / "cache"
        ),
        SimpleNamespace(qualified_name="test/model"),
    )
    pushed = any(command[:2] == ["docker", "push"] for command in commands)
    assert pushed is result.pushed_to_registry is (access == "public")
    assert result.image_tag.startswith("local/") is (access == "private")


def test_push_refuses_before_creating_a_hub_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from unittest.mock import Mock

    from repo2rlenv.hub import push_to_hub
    from repo2rlenv.spec.input import AuthSpec

    task = tmp_path / "tasks" / "example"
    (task / "environment").mkdir(parents=True)
    (task / "task.toml").touch()
    (task / "environment/Dockerfile").write_text(f"FROM {PRIVATE_IMAGE_PREFIX}example:abc\n")
    api = Mock()
    monkeypatch.setattr("huggingface_hub.HfApi", lambda token: api)
    monkeypatch.setattr("repo2rlenv.hub.resolve_hf_token", lambda auth: TOKEN)
    with pytest.raises(RuntimeError, match="private repository"):
        push_to_hub(tmp_path, "acme/private", AuthSpec(), inline_dockerfile=True)
    assert not api.mock_calls


@pytest.mark.parametrize("inline_dockerfile", [False, True])
@pytest.mark.parametrize("registry", ["ghcr.io/acme", f"{HF_REGISTRY}/acme/private"])
def test_push_refuses_a_private_task(tmp_path: Path, registry: str, inline_dockerfile: bool):
    environment = tmp_path / "task-1" / "environment"
    environment.mkdir(parents=True)
    (tmp_path / "task-1" / "task.toml").write_text("")
    dockerfile = environment / "Dockerfile"
    dockerfile.write_text(f"FROM {PRIVATE_IMAGE_PREFIX}acme__private-1:abc\n")
    with pytest.raises(RuntimeError, match="private repository"):
        prepare_dataset_for_push(
            tmp_path,
            hf_owner="acme",
            image_registry=registry,
            inline_dockerfile=inline_dockerfile,
        )
    assert PRIVATE_IMAGE_PREFIX in dockerfile.read_text()


def _redirect_github(monkeypatch: pytest.MonkeyPatch, private_repo) -> None:
    # Send the GitHub URL, with or without a token in it, to the local server.
    authed = f"http://x-access-token:{TOKEN}@{private_repo.host}/private.git"
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for index, url in enumerate(
        (REPO_URL, REPO_URL.replace("https://", f"https://x-access-token:{TOKEN}@"))
    ):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", f"url.{authed}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", url)


def _pipeline_input(name: str, options, out: Path):
    spec = {
        "repo": {"url": REPO_URL, "access": "private"},
        "pipeline": {"name": name},
        "bootstrap": {"platform": _platform(), "image_registry": "ghcr.io/acme"},
        "output": {"org": "acme", "dataset_name": "private", "destination": str(out)},
    }
    return GenerationInput.model_validate(spec), options


def _bootstrap(image: str, ref: str) -> BootstrapResult:
    return BootstrapResult(
        image_digest=image,
        image_tag=image,
        language=LanguageHint.PYTHON,
        repo="acme/private",
        ref=ref,
        rebuild_cmds=[],
        test_cmds=["python -m pytest -v"],
        smoke_passed=True,
        iterations=0,
        build_time_sec=0,
        llm_provider="test",
    )


def _platform() -> str:
    return "linux/arm64" if host_platform.machine() in ("arm64", "aarch64") else "linux/amd64"


def test_failed_base_fetch_skips_one_commit_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_repo
):
    def fail(*args, **kwargs):
        raise RuntimeError("could not fetch private base")

    _redirect_github(monkeypatch, private_repo)
    monkeypatch.setattr(_private_base, "install_private_base", fail)
    monkeypatch.setattr(
        CommitRuntimePipeline,
        "_start_validation_sandbox",
        lambda self: SimpleNamespace(cleanup=lambda: None),
    )
    out = tmp_path / "out"
    result = CommitRuntimePipeline(
        *_pipeline_input("commit_runtime", CommitRuntimeOptions(limit=1), out),
        bootstrap=_bootstrap("unused", private_repo.fix),
    ).run(out)
    assert result.emitted == 0
    assert result.skip_reasons == {"infra_error": 1}
    journal = json.loads((tmp_path / "out.journal.json").read_text())
    assert [entry["outcome"] for entry in journal["candidates"].values()] == ["error"]


# --- container tests -------------------------------------------------------

BOOTSTRAP_DOCKERFILE = r"""
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest==8.3.5
ENV TRICKY="a \"quoted\" \$HOME \\ value=1" EMPTY=""
EXPOSE 8080/tcp
STOPSIGNAL SIGTERM
COPY repo /workspace
WORKDIR /workspace
RUN mkdir .venv && echo dependency > .venv/installed
ENTRYPOINT ["/usr/bin/env"]
CMD ["sleep", "infinity"]
"""


def _docker(*args: str, timeout: int = 600, check: bool = True):
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    assert not check or result.returncode == 0, result.stderr[-2000:]
    return result


@pytest.fixture(params=["full", "partial"])
def bootstrap_image(request, tmp_path: Path, private_repo):
    """An image holding the bootstrap clone at the fix, as `ensure_bootstrap` leaves it."""
    context = tmp_path / "context"
    clone = context / "repo"
    context.mkdir()
    authed = f"http://x-access-token:{TOKEN}@{private_repo.host}/private.git"
    # A SHA ref takes the `--filter=blob:none` path.
    ref = "HEAD" if request.param == "full" else private_repo.fix
    runner._shallow_clone_at_ref(authed, ref, None, clone)
    runner._scrub_clone_credentials(clone, REPO_URL)
    promisors = list((clone / ".git" / "objects" / "pack").glob("*.promisor"))
    assert bool(promisors) is (request.param == "partial")
    (context / "Dockerfile").write_text(BOOTSTRAP_DOCKERFILE)
    tag = f"local/r2e-test-bootstrap:{uuid.uuid4().hex[:8]}"
    _docker("build", "-q", "--platform", _platform(), "-t", tag, str(context))
    yield tag
    _docker("image", "rm", "-f", tag, check=False)


def _read_image(tag: str, out: Path, secrets: list[str]) -> SimpleNamespace:
    """Every layer of an exported image: which secrets and Git objects it holds."""
    archive = out / "image.tar"
    _docker("save", "-o", str(archive), tag)
    found = SimpleNamespace(layers=0, secrets=set(), objects=set(), stores=set())

    def search(data: bytes) -> None:
        found.secrets |= {secret for secret in secrets if secret.encode() in data}

    with tarfile.open(archive) as image:
        manifest = json.load(image.extractfile("manifest.json"))[0]
        search(image.extractfile(manifest["Config"]).read())
        for index, name in enumerate(manifest["Layers"]):
            found.layers += 1
            root = out / f"layer-{index}"
            with tarfile.open(fileobj=io.BytesIO(image.extractfile(name).read())) as layer:
                for member in layer:
                    path = member.name.removeprefix("./")
                    if not member.isfile():
                        continue
                    data = layer.extractfile(member).read()
                    search(path.encode() + b"\n" + data)
                    if "/.git/" in f"/{path}":
                        (root / path).parent.mkdir(parents=True, exist_ok=True)
                        (root / path).write_bytes(data)
            for store in root.rglob(".git"):
                (store / "refs").mkdir(exist_ok=True)
                found.stores.add(str(store.relative_to(root)))
                found.objects |= _stored_objects(store)
    archive.unlink()
    return found


def _runtime_config(tag: str) -> dict:
    config = docker_mod._image_config(tag)
    return {key: config.get(key) or None for key in docker_mod._RUNTIME_SETTINGS}


@needs_docker
@pytest.mark.parametrize("name", ["commit_runtime", "pr_runtime"])
def test_private_task_is_offline_and_holds_no_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_repo, bootstrap_image: str, name: str
):
    _redirect_github(monkeypatch, private_repo)
    pull = PullRequestSummary(
        number=7,
        title="Return the right answer",
        body="The answer function returns the wrong value.",
        state="MERGED",
        merged_at="2026-01-01T00:00:00Z",
        base_ref="main",
        base_sha=private_repo.base,
        head_sha=private_repo.fix,
        is_draft=False,
        url=f"{REPO_URL}/pull/7",
        changed_files=["app.py", "tests/test_app.py"],
    )
    monkeypatch.setattr(github, "list_merged_prs", lambda *a, **k: [pull])
    monkeypatch.setattr(github, "fetch_pr_diff", lambda *a, **k: private_repo.diff)
    pipeline_class, options = {
        "commit_runtime": (CommitRuntimePipeline, CommitRuntimeOptions(limit=1)),
        "pr_runtime": (PRRuntimePipeline, PRRuntimeOptions(limit=1)),
    }[name]
    out = tmp_path / "out"
    pipeline = pipeline_class(
        *_pipeline_input(name, options, out),
        bootstrap=_bootstrap(bootstrap_image, private_repo.fix),
    )
    result = pipeline.run(out)
    assert result.emitted == 1, result.skip_reasons
    task = next(path.parent for path in out.rglob("task.toml"))
    dockerfile = (task / "environment" / "Dockerfile").read_text()
    private_image = dockerfile.split("FROM ", 1)[1].split()[0]
    assert private_image.startswith(PRIVATE_IMAGE_PREFIX)
    task_image = f"local/r2e-test-task:{uuid.uuid4().hex[:8]}"
    container = f"r2e-test-{uuid.uuid4().hex[:8]}"
    try:
        bundle = b"".join(p.read_bytes() for p in task.rglob("*") if p.is_file())
        assert TOKEN.encode() not in bundle

        # Exported layers. The bootstrap image proves this check finds the fix.
        (tmp_path / "control").mkdir()
        secrets = [TOKEN, FIX_MARKER, private_repo.fix, private_repo.host, REPO_URL]
        control = _read_image(bootstrap_image, tmp_path / "control", secrets)
        assert {FIX_MARKER, private_repo.fix, REPO_URL} <= control.secrets
        assert private_repo.fix in control.objects
        (tmp_path / "private").mkdir()
        image = _read_image(private_image, tmp_path / "private", secrets)
        assert image.layers == 1
        assert image.stores == {"workspace/.git", "opt/r2e/pristine/.git"}
        assert image.objects == private_repo.base_objects
        assert image.secrets == set()

        # Image config.
        assert _runtime_config(private_image) == _runtime_config(bootstrap_image)
        history = _docker("history", "--no-trunc", private_image).stdout
        assert TOKEN not in history and private_repo.fix not in history

        # Running container, built and run without a network.
        _docker(
            "build", "-q", "--network=none", "--pull=false", "-t", task_image,
            str(task / "environment"),
        )  # fmt: skip
        _docker("run", "-d", "--network=none", "--name", container, task_image, "sleep", "600")

        def run(script: str):
            return _docker("exec", container, "bash", "-c", script, check=False)

        clean = run(
            f'set -e; test "$(git rev-parse HEAD)" = {private_repo.base}; '
            'test -z "$(git remote)"; test -z "$(git status --porcelain)"; '
            "test -z \"$(git config --list | grep -iE 'credential|promisor|partialclone')\"; "
            "git fsck --full --strict; git rev-list --objects --missing=error HEAD >/dev/null; "
            'test "$(cat .venv/installed)" = dependency; '
            """test "$TRICKY" = 'a "quoted" $HOME \\ value=1'"""
        )
        assert clean.returncode == 0, clean.stdout + clean.stderr

        _docker("cp", f"{task / 'tests'}/.", f"{container}:/tests")
        _docker("cp", str(task / "solution"), f"{container}:/solution")

        def reward() -> float:
            graded = run("mkdir -p /logs/verifier && bash /tests/test.sh")
            shown = run("cat /logs/verifier/reward.txt")
            assert shown.returncode == 0, graded.stdout[-3000:] + graded.stderr[-3000:]
            return float(shown.stdout)

        assert reward() == 0.0
        solved = run("bash /solution/solve.sh")
        assert solved.returncode == 0, solved.stderr
        assert reward() == 1.0
    finally:
        _docker("rm", "-f", container, check=False)
        _docker("image", "rm", "-f", task_image, private_image, check=False)


SITE_PACKAGES = "/usr/local/lib/python3.12/site-packages"


def _package(directory: str, name: str) -> str:
    """A shell command that writes a package holding the module `name`."""
    text = (
        r'[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
        rf'[project]\nname = "{name}"\nversion = "1"\n'
        rf'[tool.setuptools]\npy-modules = ["{name}"]\n'
    )
    return f"mkdir -p {directory} && printf '{text}' > {directory}/pyproject.toml"


COMMIT = "git add -A && git -c user.name=t -c user.email=t@example.com commit -qm packaging"


@needs_docker
@pytest.mark.parametrize("name", ["commit_runtime", "pr_runtime"])
@pytest.mark.parametrize(
    ("extra", "stale"),
    [
        (
            f"RUN cp app.py {SITE_PACKAGES}/app.py",
            rf"{SITE_PACKAGES}/app.py \(copy of 'app.py', which differs",
        ),
        ("RUN cp app.py .venv/app.py", r"/workspace/.venv/app.py \(copy of 'app.py'"),
        # An install whose files differ from the source, as a build step can leave.
        (
            f"RUN {_package('.', 'app')} && pip install -q . "
            f"&& echo '# built' >> {SITE_PACKAGES}/app.py",
            r"direct_url.json \(non-editable install of app from /workspace;",
        ),
        # The same project, installed from a wheel outside the checkout.
        (
            f"RUN {_package('.', 'app')} && {COMMIT} && pip wheel -q -w /tmp/wheels . "
            f"&& pip install -q /tmp/wheels/*.whl && echo '# built' >> {SITE_PACKAGES}/app.py",
            r"direct_url.json \(non-editable install of app from /workspace;",
        ),
        (f"RUN {_package('.', 'app')} && pip install -q -e .", None),
        # A local dependency that is not the project.
        (
            f"RUN {_package('/srv/dep', 'dep')} && echo 'x = 1' > /srv/dep/dep.py "
            "&& pip install -q /srv/dep",
            None,
        ),
        ("RUN mkdir -p target .next && cp app.py target/ && cp app.py .next/", None),
    ],
)
def test_project_code_from_the_newer_commit_is_not_kept(
    tmp_path: Path, private_repo, monkeypatch: pytest.MonkeyPatch, extra: str, stale, name: str
):
    context = tmp_path / "context"
    context.mkdir()
    authed = f"http://x-access-token:{TOKEN}@{private_repo.host}/private.git"
    runner._shallow_clone_at_ref(authed, "HEAD", None, context / "repo")
    (context / "Dockerfile").write_text(BOOTSTRAP_DOCKERFILE + extra + "\n")
    boot = f"local/r2e-test-bootstrap:{uuid.uuid4().hex[:8]}"
    _docker("build", "-q", "--platform", _platform(), "-t", boot, str(context))
    pipeline_class, options = {
        "commit_runtime": (CommitRuntimePipeline, CommitRuntimeOptions(limit=1)),
        "pr_runtime": (PRRuntimePipeline, PRRuntimeOptions(limit=1)),
    }[name]
    out = tmp_path / "out"
    pipeline = pipeline_class(
        *_pipeline_input(name, options, out), bootstrap=_bootstrap(boot, private_repo.fix)
    )
    task_id = f"r2e-test-{uuid.uuid4().hex[:8]}"
    arguments = {
        "repo_url": private_repo.url,
        "base_commit": private_repo.base,
        "token": TOKEN,
        "timeout": 120,
    }

    def build() -> str:
        return _private_base.build_private_task_image(
            boot, task_id=task_id, platform=_platform(), **arguments
        )

    try:
        with pipeline._start_validation_sandbox() as sandbox:
            # Twice: the sandbox is reused, and the clone is gone the second time.
            for _ in range(2):
                if stale is None:
                    _private_base.install_private_base(sandbox, **arguments)
                    assert not sandbox.exec(f"grep -r {FIX_MARKER} /workspace").stdout
                    if "/srv/dep" in extra:
                        assert sandbox.exec("python -c 'import dep'").ok
                else:
                    with pytest.raises(RuntimeError, match=stale):
                        _private_base.install_private_base(sandbox, **arguments)
        if stale is not None:
            with pytest.raises(RuntimeError, match=stale):
                build()
        else:
            image = build().split("FROM ", 1)[1].split()[0]
            exported = _read_image(image, tmp_path, [FIX_MARKER, private_repo.fix])
            assert exported.secrets == set()
    finally:
        _docker("image", "rm", "-f", boot, check=False)
        listed = _docker("images", "-q", f"{PRIVATE_IMAGE_PREFIX}{task_id}").stdout.split()
        if listed:
            _docker("image", "rm", "-f", *listed, check=False)


@needs_docker
@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("RUN cp -r /workspace /srv/copy", "keeps project code from another commit"),
        ("RUN git clone -q --bare file:///workspace /srv/copy.git", "another copy of the clone"),
        ("VOLUME /data", "declares volumes"),
        ("HEALTHCHECK CMD true", "settings not preserved"),
    ],
)
def test_unsupported_bootstrap_images_are_refused(
    tmp_path: Path, private_repo, extra: str, message: str
):
    context = tmp_path / "context"
    context.mkdir()
    authed = f"http://x-access-token:{TOKEN}@{private_repo.host}/private.git"
    runner._shallow_clone_at_ref(authed, "HEAD", None, context / "repo")
    (context / "Dockerfile").write_text(
        BOOTSTRAP_DOCKERFILE + "RUN git config --global --add safe.directory '*'\n" + extra + "\n"
    )
    boot = f"local/r2e-test-bootstrap:{uuid.uuid4().hex[:8]}"
    task_id = f"r2e-test-{uuid.uuid4().hex[:8]}"
    _docker("build", "-q", "--platform", _platform(), "-t", boot, str(context))
    try:
        with pytest.raises(RuntimeError, match=message):
            _private_base.build_private_task_image(
                boot,
                repo_url=private_repo.url,
                base_commit=private_repo.base,
                task_id=task_id,
                platform=_platform(),
                token=TOKEN,
                timeout=120,
            )
        listed = _docker("images", "-q", f"{PRIVATE_IMAGE_PREFIX}{task_id}").stdout
        assert listed.strip() == ""
    finally:
        _docker("image", "rm", "-f", boot, check=False)
