"""Build a candidate's environment at its own base commit (RFC 0035, Go only).

No pipeline uses this yet: `environment=candidate` is still a proposal, and a
bootstrapped image stays the only environment `pr_runtime` validates in.

`head` keeps the dependencies bootstrap installed at the bootstrap ref. Here the
dependencies come from the candidate's base commit, on a toolchain image that
holds neither the repository nor a module cache, and everything after the
dependency install runs without a network.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from repo2rlenv.bootstrap.docker import (
    DockerError,
    DockerSandbox,
    ExecResult,
    _run,
    is_docker_available,
    pull_image,
)
from repo2rlenv.log_parsers import parse_logs
from repo2rlenv.pipelines.pr_runtime import (
    _GIT_CLEAN_EXCLUDES,
    _child_path,
    ensure_system_python,
)

# The files that select a Go build's modules. Every module in the repository is
# included, since a `replace` or a workspace can point at any of them.
_DEPENDENCY_FILES = frozenset({"go.mod", "go.sum", "go.work", "go.work.sum"})
_REGULAR_MODES = frozenset({"100644", "100755"})

# Exit codes of the checks in the toolchain stage.
_TOO_OLD, _NOT_CLEAN = 41, 42
_EXIT_CODE_RE = re.compile(r"did not complete successfully: exit code: (\d+)")
# Go refuses a module whose `go` line is newer than the toolchain.
_NEEDS_NEWER_GO_RE = re.compile(r"requires go >= \S+ \(running go")
# What Go prints offline when a package comes from a module it doesn't have.
_MISSING_MODULE_RE = re.compile(
    r"module lookup disabled by GOPROXY=off|no required module provides package"
    r"|cannot find module providing package|missing go\.sum entry"
)
# The outer shell stays PID 1. BusyBox's `timeout` becomes the command it runs,
# and as PID 1 that command would ignore the signals meant to stop it.
_LIMITED = 'timeout -k 10 "$1" bash -o pipefail -c "$2"; exit $?'
_LIST_PACKAGES = "go list -deps -test ./... >/dev/null"
# An interface may exist without a route (a kernel's default tunnels), so the
# routes decide. Loopback is the only one allowed.
_ANY_ROUTE = (
    "[ -r /proc/net/route ] || exit 2; "
    "{ tail -n +2 /proc/net/route; cat /proc/net/ipv6_route 2>/dev/null; } | grep -vE ' lo *$'"
)


class CandidateError(RuntimeError):
    """The candidate has no usable environment. `code` is the reason to record.

    A broken Docker daemon raises `DockerError` instead: that says nothing about
    the candidate.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass(frozen=True)
class EnvironmentRecipe:
    """The commands that build an environment, by what each step may see.

    `system_cmds` run with a network, before anything from the repository.
    `install_cmds` run with a network and see only the dependency files.
    `rebuild_cmds` run without one, on the whole source tree.
    """

    system_cmds: tuple[str, ...] = ()
    install_cmds: tuple[str, ...] = ("go mod download",)
    rebuild_cmds: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class CandidateImage:
    tag: str
    base_image: str  # pinned by digest
    base_commit: str
    recipe_digest: str
    dependency_fingerprint: str  # paths and contents of the dependency files


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, timeout=300, check=False
    )
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()[:400]
        raise RuntimeError(f"git {args[0]} failed: {message}")
    return result.stdout


def dependency_files(repo: Path, commit: str) -> dict[str, bytes]:
    """The dependency files as committed at `commit`, whatever is checked out."""
    files = {}
    for entry in _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, _, blob = meta.decode("ascii").split()
        path = PurePosixPath(raw_path.decode("utf-8", "surrogateescape"))
        if path.name not in _DEPENDENCY_FILES:
            continue
        # A symlink could name a file outside the repository.
        if mode not in _REGULAR_MODES or ".." in path.parts or "\\" in str(path):
            raise CandidateError("env_unpinned_dependency", f"{path} is not a regular file")
        files[str(path)] = _git(repo, "cat-file", "blob", blob)
    if not any(PurePosixPath(path).name == "go.mod" for path in files):
        raise CandidateError("env_install_failed", f"no go.mod at {commit[:12]}")
    return files


def fingerprint(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path, content in sorted(files.items()):
        digest.update(f"{path}\0{hashlib.sha256(content).hexdigest()}\n".encode())
    return digest.hexdigest()


def pin_image(image: str, platform: str) -> str:
    """`image` by registry digest, so a moved tag can't change the environment."""
    if "@sha256:" in image:
        return image
    inspect = ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"]
    found = _run(inspect, timeout=30)
    if not found.ok:
        pulled = pull_image(image, platform=platform)
        if not pulled.ok:
            raise DockerError(f"failed to pull {image!r}: {pulled.stderr.strip()[:400]}")
        found = _run(inspect, timeout=30)
    digests = json.loads(found.stdout or "null") if found.ok else None
    if not digests:
        raise DockerError(f"{image!r} has no registry digest to pin")
    return digests[0]


def _run_line(command: str, limit: int, flags: str = "") -> str:
    # Killing the `docker build` client does not reliably stop the step it waits
    # for, so the limit is in the step. The JSON form keeps a command with quotes
    # or newlines one instruction.
    return f"RUN {flags}{json.dumps(['bash', '-c', _LIMITED, 'r2e', str(limit), command])}\n"


def candidate_dockerfile(
    base_image: str, base_commit: str, recipe: EnvironmentRecipe, *, limit: int = 1800
) -> str:
    """Three stages, so a failure names its step and Docker caches each by its inputs.

    `limit` is the time in seconds each command may take.
    """
    # Fetched straight from a proxy-less host, a module leaves its whole Git
    # history here, including commits made after the candidate's base.
    drop_history = 'rm -rf "$(go env GOMODCACHE)/cache/vcs"'
    return (
        f"FROM {base_image} AS toolchain\n"
        # Never download another Go to satisfy a `go` or `toolchain` line.
        "ENV GOTOOLCHAIN=local\n"
        "RUN { command -v git && command -v bash; } >/dev/null || \\\n"
        "    (apt-get update && apt-get install -y --no-install-recommends git bash ca-certificates \\\n"
        "     && rm -rf /var/lib/apt/lists/*) || \\\n"
        "    apk add --no-cache git bash ca-certificates\n"
        + ensure_system_python()
        + "".join(_run_line(cmd, limit) for cmd in recipe.system_cmds)
        # Go before 1.21 ignores GOTOOLCHAIN, and builds a module that needs a newer Go.
        + _run_line(f'[ "$(go env GOTOOLCHAIN)" = local ] || exit {_TOO_OLD}', limit)
        + _run_line(
            '[ -z "$(find /workspace "$(go env GOMODCACHE)" -mindepth 1 2>/dev/null | head -n 1)" ]'
            f" || exit {_NOT_CLEAN}",
            limit,
        )
        + "FROM toolchain AS dependencies\n"
        "WORKDIR /workspace\n"
        "COPY dependencies/ /workspace/\n"
        + "".join(
            _run_line(f"{{ {cmd}\n}} && {drop_history}", limit) for cmd in recipe.install_cmds
        )
        + "FROM dependencies AS candidate\n"
        "ENV GOPROXY=off GOSUMDB=off\n"
        + _run_line(
            "git init -q . && git config --global --add safe.directory /workspace"
            " && git fetch -q --depth 1 /tmp/r2e-source.git refs/heads/base"
            f" && git reset -q --hard {base_commit} && git clean -fdxq {_GIT_CLEAN_EXCLUDES}",
            limit,
            "--network=none --mount=type=bind,source=source.git,target=/tmp/r2e-source.git ",
        )
        + "".join(_run_line(cmd, limit, "--network=none ") for cmd in recipe.rebuild_cmds)
    )


def _failure(stage: str, result: ExecResult) -> Exception:
    output = result.stderr + result.stdout
    detail = output.strip()[-1500:]
    exited = _EXIT_CODE_RE.search(output)
    if exited is None:
        return DockerError(f"docker build failed: {detail}")
    if stage == "toolchain":
        code = {_TOO_OLD: "toolchain_unsupported", _NOT_CLEAN: "toolchain_not_clean"}.get(
            int(exited.group(1)), "toolchain_failed"
        )
        return CandidateError(code, detail)
    if _NEEDS_NEWER_GO_RE.search(output):
        return CandidateError("toolchain_unsupported", detail)
    return CandidateError(
        "env_install_failed" if stage == "dependencies" else "env_build_failed", detail
    )


def build_candidate(
    repo: Path,
    base_commit: str,
    *,
    base_image: str,
    tag: str,
    recipe: EnvironmentRecipe | None = None,
    platform: str = "linux/amd64",
    limit: int = 1800,
) -> CandidateImage:
    """Build `tag` with the source and dependencies of `base_commit`.

    `repo` is a host clone that holds the commit and its files (not a partial
    clone). Each command of the recipe may take `limit` seconds. The caller
    removes the image. Nothing falls back to another environment: a failure raises.
    """
    recipe = recipe or EnvironmentRecipe()
    commit = _git(repo, "rev-parse", "--verify", f"{base_commit}^{{commit}}").decode().strip()
    files = dependency_files(repo, commit)
    if not is_docker_available():
        raise DockerError("Docker daemon is not running (or `docker` is not on PATH).")
    pinned = pin_image(base_image, platform)
    with tempfile.TemporaryDirectory(prefix="r2e-candidate-") as directory:
        context = Path(directory)
        for path, content in files.items():
            target = context / "dependencies" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        # Only the base commit goes in: no branch, tag or later commit.
        source = context / "source.git"
        source.mkdir()
        _git(source, "init", "-q", "--bare")
        _git(source, "fetch", "-q", "--depth", "1", "--no-tags", str(repo.resolve()),
             f"{commit}:refs/heads/base")  # fmt: skip
        (context / "Dockerfile").write_text(
            candidate_dockerfile(pinned, commit, recipe, limit=limit),
            encoding="utf-8",
            newline="\n",
        )
        build = ["docker", "build", "--progress=plain", "--platform", platform]
        commands = (*recipe.system_cmds, *recipe.install_cmds, *recipe.rebuild_cmds)
        backstop = limit * (len(commands) + 1) + 600
        for stage in ("toolchain", "dependencies", "candidate"):
            output = ["-t", tag] if stage == "candidate" else ["--output", "type=cacheonly"]
            result = _run([*build, "--target", stage, *output, str(context)], timeout=backstop)
            if not result.ok:
                raise _failure(stage, result)
    return CandidateImage(tag, pinned, commit, recipe.digest, fingerprint(files))


def start_offline(image: str, *, platform: str = "linux/amd64") -> DockerSandbox:
    """A container of `image` that is confirmed to have no route out."""
    with tempfile.TemporaryDirectory(prefix="r2e-offline-") as directory:
        marker = Path(directory)
        (marker / ".keep").write_text("")
        sandbox = DockerSandbox.start(image, marker, platform=platform, network="none")
    try:
        # Exit 1 is grep finding nothing, the only good answer.
        routes = sandbox.exec(_ANY_ROUTE, timeout=30)
        if routes.exit_code != 1:
            raise CandidateError(
                "network_unenforced", routes.truncated(400) or "cannot read routes"
            )
    except BaseException:
        sandbox.cleanup()
        raise
    return sandbox


def _go(command: str) -> str:
    # A login shell resets PATH, which drops the toolchain in the Go images.
    return f'{_child_path("go")}export PATH="$R2E_CHILD_PATH"\ncd /workspace\n{command}'


def replay(sandbox: DockerSandbox, test_cmds: Sequence[str], *, timeout: int = 600) -> dict:
    """Run the tests in an offline sandbox and return their statuses.

    Failing tests are fine, since a base commit can have some. No reported test
    means the environment doesn't work.
    """
    result = sandbox.exec(_go("\n".join(test_cmds)), timeout=timeout)
    statuses = parse_logs(list(test_cmds), f"{result.stdout}\n{result.stderr}", language="go")
    # A package that didn't build reports itself as an ERROR, not a test.
    if not any(status in ("PASSED", "FAILED") for status in statuses.values()):
        raise CandidateError("env_no_tests", result.truncated(1500))
    return statuses


def check_reference_patch(sandbox: DockerSandbox, patch: str) -> None:
    """Raise if the reference patch needs a module the base commit doesn't have.

    The sandbox is changed: use one for this check alone. The error quotes Go's
    output, which can name what the fix depends on, so keep it out of the task.
    """
    base = sandbox.exec(_go(_LIST_PACKAGES), timeout=300)
    if not base.ok:
        raise CandidateError("env_no_tests", base.truncated(1500))
    with tempfile.TemporaryDirectory(prefix="r2e-patch-") as directory:
        file = Path(directory) / "reference.diff"
        file.write_bytes(patch.encode("utf-8"))
        sandbox.copy_in(file, "/tmp/r2e-reference.diff")
    applied = sandbox.exec("cd /workspace && git apply /tmp/r2e-reference.diff", timeout=60)
    if not applied.ok:
        raise CandidateError("env_gold_unrunnable", applied.truncated(1500))
    patched = sandbox.exec(_go(_LIST_PACKAGES), timeout=300)
    if not patched.ok:
        output = patched.truncated(1500)
        missing = _MISSING_MODULE_RE.search(output)
        raise CandidateError(
            "env_gold_needs_dependency" if missing else "env_gold_unrunnable", output
        )
