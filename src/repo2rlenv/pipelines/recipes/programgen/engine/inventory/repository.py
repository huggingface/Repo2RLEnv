# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated inventory repository."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import stat
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timezone  # noqa: F401
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution import CommandError, CommandResult
from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import resolve_runtime
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    ProjectProfile,
    RepoRef,
    StaticResult,
)

_GITHUB_RE = re.compile(
    r"^(?:https://github\.com/)?(?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?/?$"
)


_SUBMODULE_UPDATE_TIMEOUT_SECONDS = 600


_PUBLIC_GITHUB_SENTINEL_URL = "https://github.com/octocat/Hello-World.git"


_GIT_NONINTERACTIVE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "Never",
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
    "GIT_SSH_COMMAND": "ssh -oBatchMode=yes -oStrictHostKeyChecking=yes",
}


_GITHUB_URL_REWRITES = (
    "url.https://github.com/.insteadOf=git@github.com:",
    "url.https://github.com/.insteadOf=ssh://git@github.com/",
    "url.https://github.com/.insteadOf=git://github.com/",
)


_REPOSITORY_ERROR_CODES = frozenset(
    {
        "auth_challenge",
        "not_found",
        "rate_limit",
        "network",
        "timeout",
        "host_key",
        "unknown",
    }
)


class RepositoryOperationError(CommandError):
    """A sanitized, machine-readable failure at the Git process boundary."""

    def __init__(
        self,
        *,
        operation: str,
        code: str,
        result: CommandResult,
    ) -> None:
        normalized_code = code if code in _REPOSITORY_ERROR_CODES else "unknown"
        sanitized = CommandResult(
            args=[_redact_sensitive_text(str(arg)) for arg in result.args],
            returncode=result.returncode,
            stdout=_redact_sensitive_text(result.stdout),
            stderr=_redact_sensitive_text(result.stderr),
        )
        self.operation = str(operation or "git")
        self.code = normalized_code
        self.result = sanitized
        self.evidence = _repository_error_evidence(sanitized)
        diagnostic = str(self.evidence.get("diagnostic") or "Git command failed")
        RuntimeError.__init__(
            self,
            f"Git {self.operation} failed [{self.code}] "
            f"(exit {sanitized.returncode}): {diagnostic}",
        )

    def to_record(self) -> dict[str, Any]:
        return redact_repository_evidence(
            {
                "operation": self.operation,
                "code": self.code,
                "returncode": self.result.returncode,
                "evidence": dict(self.evidence),
            }
        )


@dataclass(frozen=True)
class RepositoryProbeResult:
    healthy: bool
    checked_at: str
    latency_seconds: float
    operation: str
    code: str | None = None
    evidence: dict[str, Any] | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "healthy": self.healthy,
            "checked_at": self.checked_at,
            "latency_seconds": self.latency_seconds,
            "operation": self.operation,
            "code": self.code,
            "evidence": dict(self.evidence or {}),
        }


def _git_args(*args: str) -> list[str]:
    command = [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        "credential.interactive=false",
    ]
    for rewrite in _GITHUB_URL_REWRITES:
        command.extend(("-c", rewrite))
    command.extend(args)
    return command


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 600,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
) -> CommandResult:
    operation = _git_operation(args)
    env = os.environ.copy()
    # Credentials travel as GIT_CONFIG_* environment (never argv, never the
    # clone's .git/config); non-interactive guards always win over them.
    env.update(extra_env or {})
    env.update(_GIT_NONINTERACTIVE_ENV)
    # Always clear Git environment variables to prevent "not a git repository"
    # errors when running commands like ls-remote that don't need a local repo.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
    ):
        env.pop(key, None)
    if cwd is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(cwd.resolve().parent)
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        result = CommandResult(
            args=args,
            returncode=124,
            stdout=_coerce_process_text(exc.stdout),
            stderr=(
                _coerce_process_text(exc.stderr)
                + f"\nGit command timed out after {timeout} seconds"
            ).strip(),
        )
        raise RepositoryOperationError(
            operation=operation,
            code="timeout",
            result=result,
        ) from exc
    result = CommandResult(
        args=args,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
    if check and result.returncode != 0:
        raise RepositoryOperationError(
            operation=operation,
            code=classify_repository_error(result),
            result=result,
        )
    return result


def classify_repository_error(result: CommandResult) -> str:
    """Normalize raw Git output once, before it reaches production policy."""

    text = f"{result.stdout}\n{result.stderr}".lower()
    if any(
        marker in text
        for marker in (
            "host key verification failed",
            "remote host identification has changed",
            "the authenticity of host",
            "no matching host key type found",
        )
    ):
        return "host_key"
    if any(
        marker in text
        for marker in (
            "rate limit",
            "rate_limit",
            "too many requests",
            "secondary rate limit",
            "abuse detection",
            "returned error: 429",
            "http 429",
        )
    ):
        return "rate_limit"
    if any(
        marker in text
        for marker in (
            "timed out",
            "operation timeout",
            "operation timed out",
            "timeout was reached",
        )
    ):
        return "timeout"
    if any(
        marker in text
        for marker in (
            "unable to read askpass response",
            "could not read username",
            "could not read password",
            "authentication failed",
            "invalid username or password",
            "permission denied (publickey",
            "terminal prompts disabled",
            "returned error: 401",
            "returned error: 403",
        )
    ):
        return "auth_challenge"
    if any(
        marker in text
        for marker in (
            "repository not found",
            "does not appear to be a git repository",
            "couldn't find remote ref",
            "could not find remote ref",
            "remote ref does not exist",
            "not our ref",
            "returned error: 404",
        )
    ):
        return "not_found"
    if any(
        marker in text
        for marker in (
            "could not resolve host",
            "failed to connect",
            "connection refused",
            "connection reset",
            "connection closed",
            "connection aborted",
            "network is unreachable",
            "temporary failure in name resolution",
            "tls connection was non-properly terminated",
            "ssl connect error",
            "gnutls_recv error",
            "unexpected disconnect",
            "early eof",
            "rpc failed",
            "expected flush after ref listing",
            "returned error: 500",
            "returned error: 502",
            "returned error: 503",
            "returned error: 504",
        )
    ):
        return "network"
    return "unknown"


def probe_public_github_sentinel(
    *,
    url: str = _PUBLIC_GITHUB_SENTINEL_URL,
    timeout: int = 30,
) -> RepositoryProbeResult:
    """Probe a stable public repo through the exact production Git boundary."""

    started = time.monotonic()
    checked_at = datetime.now(UTC).isoformat()
    try:
        _run_git(
            _git_args("ls-remote", "--exit-code", url, "HEAD"),
            timeout=timeout,
        )
    except RepositoryOperationError as exc:
        return RepositoryProbeResult(
            healthy=False,
            checked_at=checked_at,
            latency_seconds=round(time.monotonic() - started, 3),
            operation="sentinel-ls-remote",
            code=exc.code,
            evidence=dict(exc.evidence),
        )
    return RepositoryProbeResult(
        healthy=True,
        checked_at=checked_at,
        latency_seconds=round(time.monotonic() - started, 3),
        operation="sentinel-ls-remote",
    )


def _git_operation(args: list[str]) -> str:
    index = 1 if args and args[0] == "git" else 0
    while index < len(args):
        arg = str(args[index])
        if arg in {"-c", "--config-env"}:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        if arg == "submodule" and index + 1 < len(args):
            return f"submodule-{args[index + 1]}"
        return arg
    return "git"


def _coerce_process_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _repository_error_evidence(result: CommandResult) -> dict[str, Any]:
    stdout = _truncate_evidence(result.stdout)
    stderr = _truncate_evidence(result.stderr)
    diagnostic = stderr.strip() or stdout.strip() or "Git command produced no diagnostic"
    return {
        "command": [_redact_sensitive_text(str(arg)) for arg in result.args],
        "returncode": result.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "diagnostic": _truncate_evidence(diagnostic, limit=2_000),
    }


def redact_repository_evidence(value: Any) -> Any:
    """Recursively redact credentials before evidence crosses a boundary."""

    if isinstance(value, dict):
        return {str(key): redact_repository_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_repository_evidence(item) for item in value]
    if isinstance(value, str):
        return _redact_sensitive_text(value)
    return value


def _truncate_evidence(value: str, *, limit: int = 4_000) -> str:
    text = _redact_sensitive_text(str(value or ""))
    if len(text) <= limit:
        return text
    middle = "\n[programgen: Git evidence truncated]\n"
    head = limit // 2
    return text[:head] + middle + text[-(limit - head) :]


def _redact_sensitive_text(value: str) -> str:
    text = str(value or "")
    text = re.sub(
        r"(?i)(https?://)([^/@\s]+(?::[^/@\s]*)?@)",
        r"\1[REDACTED]@",
        text,
    )
    text = re.sub(
        r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s'\"]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(
        r"(?i)([?&](?:access_token|token|api_key)=)[^&\s'\"]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(
        r"(?<![A-Za-z0-9])(?:github_pat_|gh[pousr]_|hf_|sk-)[A-Za-z0-9_-]{8,}",
        "[REDACTED]",
        text,
    )
    return text


def parse_github_repo(repo: str) -> tuple[str, str, str]:
    match = _GITHUB_RE.match(repo.strip())
    if not match:
        raise ValueError("repo must be GitHub owner/name or https://github.com/owner/name")
    owner = match.group("owner")
    name = match.group("name")
    return owner, name, f"https://github.com/{owner}/{name}.git"


def resolve_ref(repo: str, requested_ref: str | None) -> RepoRef:
    owner, name, url = parse_github_repo(repo)
    default_branch = None
    if requested_ref is None:
        symref = _run_git(_git_args("ls-remote", "--symref", url, "HEAD"), timeout=120)
        for line in symref.stdout.splitlines():
            if line.startswith("ref:") and line.endswith("\tHEAD"):
                default_branch = line.split()[1].removeprefix("refs/heads/")
                break
        head = _run_git(_git_args("ls-remote", url, "HEAD"), timeout=120)
        commit = head.stdout.split()[0]
    else:
        result = _run_git(_git_args("ls-remote", url, requested_ref), timeout=120)
        if result.stdout.strip():
            commit = result.stdout.split()[0]
        else:
            all_refs = _run_git(_git_args("ls-remote", url), timeout=120)
            commit = (
                expand_short_sha_from_ls_remote(requested_ref, all_refs.stdout)
                or resolve_short_sha_via_github_api(owner, name, requested_ref)
                or requested_ref
            )
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
        raise ValueError(f"could not resolve {requested_ref or 'HEAD'} to a commit SHA")
    return RepoRef(
        owner=owner.lower(),
        name=name.lower(),
        url=url,
        requested_ref=requested_ref,
        commit=commit.lower(),
        default_branch=default_branch,
    )


def expand_short_sha_from_ls_remote(short_sha: str, output: str) -> str | None:
    if not re.fullmatch(r"[0-9a-fA-F]{7,39}", short_sha):
        return None
    matches = []
    wanted = short_sha.lower()
    for line in output.splitlines():
        parts = line.split()
        if not parts:
            continue
        sha = parts[0].lower()
        if re.fullmatch(r"[0-9a-f]{40}", sha) and sha.startswith(wanted):
            matches.append(sha)
    unique = sorted(set(matches))
    return unique[0] if len(unique) == 1 else None


def resolve_short_sha_via_github_api(owner: str, name: str, short_sha: str) -> str | None:
    if not re.fullmatch(r"[0-9a-fA-F]{7,39}", short_sha):
        return None
    url = f"https://api.github.com/repos/{owner}/{name}/commits/{short_sha}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except (OSError, urllib.error.HTTPError, json.JSONDecodeError):
        return None
    sha = str(data.get("sha", "")).lower()
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def clone_at_ref(ref: RepoRef, dest: Path, *, clean_existing: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if not (dest / ".git").exists():
            shutil.rmtree(dest)
            _run_git(
                _git_args("clone", "--depth", "1", "--no-checkout", ref.url, str(dest)),
                timeout=900,
            )
        elif _checkout_matches(dest, ref.commit):
            if clean_existing:
                _reset_clean_existing_checkout(dest)
                _run_git(_git_args("clean", "-ffdx"), cwd=dest, timeout=300)
            # A matching HEAD does not prove that an earlier submodule update
            # completed. Resume it before exposing a cached checkout to builds.
            if (dest / ".gitmodules").is_file():
                _update_submodules(dest, force=clean_existing)
            return
    else:
        _run_git(
            _git_args("clone", "--depth", "1", "--no-checkout", ref.url, str(dest)),
            timeout=900,
        )
    _run_git_network(
        _git_args("fetch", "--depth", "1", "origin", ref.commit), cwd=dest, timeout=300
    )
    _run_git(_git_args("checkout", "--detach", "FETCH_HEAD"), cwd=dest, timeout=300)
    _update_submodules(dest)


def _update_submodules(dest: Path, *, force: bool = False) -> None:
    _run_git_network(
        # Interrupted clones may have the right HEAD but an empty index. A
        # clean reset of our checkout must restore its submodule files too.
        _git_args(
            "submodule",
            "update",
            "--init",
            "--recursive",
            "--depth",
            "1",
            *(["--force"] if force else []),
        ),
        cwd=dest,
        timeout=_SUBMODULE_UPDATE_TIMEOUT_SECONDS,
    )


def _run_git_network(args: list[str], *, cwd: Path, timeout: int) -> CommandResult:
    """Retry one transient fetch/update failure within the original deadline.

    Authentication, missing refs, malformed submodules and local checkout
    errors retain their original outcomes. Clone is deliberately excluded:
    retrying it in-place could reuse an incomplete destination directory.
    """
    deadline = time.monotonic() + timeout
    try:
        return _run_git(args, cwd=cwd, timeout=timeout)
    except RepositoryOperationError as exc:
        if exc.code not in {"network", "timeout"}:
            raise
        remaining = int(deadline - time.monotonic())
        if remaining <= 5:
            raise
        time.sleep(5)
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise
        return _run_git(args, cwd=cwd, timeout=remaining)


def _reset_clean_existing_checkout(dest: Path) -> None:
    """Recover one abandoned index lock while resetting an owned checkout."""

    args = _git_args("reset", "--hard", "HEAD")
    try:
        _run_git(args, cwd=dest, timeout=300)
    except RepositoryOperationError as exc:
        if not _remove_stale_index_lock(dest, exc):
            raise
        # Deliberately retry only once. A second failure is the real result.
        _run_git(args, cwd=dest, timeout=300)


def _remove_stale_index_lock(dest: Path, exc: RepositoryOperationError) -> bool:
    diagnostic = f"{exc.result.stdout}\n{exc.result.stderr}".lower()
    if "index.lock" not in diagnostic or "file exists" not in diagnostic:
        return False

    git_dir = dest / ".git"
    lock_path = git_dir / "index.lock"
    try:
        lock_stat = lock_path.lstat()
    except OSError:
        return False
    if git_dir.is_symlink() or not git_dir.is_dir():
        return False
    if not stat.S_ISREG(lock_stat.st_mode) or lock_path.is_symlink():
        return False
    try:
        lock_path.unlink()
    except OSError:
        return False
    return True


def _checkout_matches(dest: Path, commit: str) -> bool:
    result = _run_git(_git_args("rev-parse", "--verify", "HEAD"), cwd=dest, check=False, timeout=30)
    return result.returncode == 0 and result.stdout.strip().lower() == commit.lower()


DOC_NAMES = {
    "README",
    "README.md",
    "README.rst",
    "README.txt",
    "USAGE",
    "USAGE.md",
    "CHANGELOG.md",
    "LICENSE",
}


DOC_NAMES_LOWER = {name.lower() for name in DOC_NAMES}


_CMAKE_COMMAND_RE = re.compile(
    r"\b(?P<command>project|enable_language)\s*\((?P<arguments>.*?)\)",
    re.IGNORECASE | re.DOTALL,
)


_CMAKE_CPP_SUFFIXES = {".cc", ".cp", ".cpp", ".cxx", ".c++"}


_CMAKE_IGNORED_SOURCE_DIRS = {
    ".git",
    ".programgen-build",
    "_build",
    "build",
    "deps",
    "external",
    "extern",
    "node_modules",
    "third-party",
    "third_party",
    "vendor",
}


def profile_project(repo_path: Path) -> ProjectProfile:
    profile = ProjectProfile()
    names = {p.name for p in repo_path.iterdir()}

    if "go.mod" in names:
        profile.language = "go"
        profile.build_system = "go"
        profile.candidate_binaries.extend(_go_candidates(repo_path))
    elif {"pom.xml", "build.gradle", "build.gradle.kts"} & names:
        profile.language = "java"
        profile.build_system = "maven" if "pom.xml" in names else "gradle"
    elif "Cargo.toml" in names:
        profile.language = "rust"
        profile.build_system = "cargo"
        profile.candidate_binaries.extend(_rust_candidates(repo_path))
    elif "package.json" in names and (
        not _has_native_root_manifest(names) or _package_has_node_runtime_surface(repo_path)
    ):
        profile.language = "typescript" if _looks_like_typescript(repo_path) else "javascript"
        profile.build_system = "npm"
        profile.candidate_binaries.extend(_npm_candidates(repo_path))
    elif (
        _pyproject_declares_python_project(repo_path)
        or "setup.py" in names
        or "setup.cfg" in names
        or _has_python_entrypoint_candidate(repo_path)
    ):
        profile.language = "python"
        profile.build_system = "python"
        profile.candidate_binaries.extend(_python_candidates(repo_path))
    elif "CMakeLists.txt" in names:
        profile.language = _cmake_project_language(repo_path)
        profile.build_system = "cmake"
    elif {"configure.ac", "configure.in"} & names:
        profile.language = _native_source_language(repo_path)
        profile.build_system = "autotools"
    elif any(name in names for name in ("Makefile", "makefile", "GNUmakefile")):
        profile.language = _make_project_language(repo_path)
        profile.build_system = "python" if profile.language == "python" else "make"
        if profile.language == "python":
            profile.candidate_binaries.extend(_python_candidates(repo_path))
    elif _is_python_source_tree(repo_path):
        profile.language = "python"
        profile.build_system = "python"
        profile.candidate_binaries.extend(_python_candidates(repo_path))

    profile.docs = discover_docs(repo_path)
    _collect_repo_stats(repo_path, profile)
    _score_candidate(profile)
    return profile


def _is_python_source_tree(repo_path: Path) -> bool:
    """Recognize Python libraries without packaging or a command-line entry."""
    other_sources = {
        ".c",
        ".cc",
        ".cp",
        ".cpp",
        ".cxx",
        ".h",
        ".hpp",
        ".go",
        ".rs",
        ".java",
        ".hs",
        ".zig",
        ".js",
        ".ts",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".kt",
    }
    saw_python = False
    for _, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".")
            and name.lower() not in _CMAKE_IGNORED_SOURCE_DIRS
            and name not in {"target", "__pycache__"}
        ]
        for filename in filenames:
            suffix = Path(filename).suffix.lower()
            if suffix in other_sources:
                return False
            if suffix == ".py":
                saw_python = True
    return saw_python


def _pyproject_declares_python_project(repo_path: Path) -> bool:
    pyproject_path = repo_path / "pyproject.toml"
    if not pyproject_path.is_file():
        return False
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False

    if isinstance(data.get("project"), dict):
        return True
    tool = data.get("tool")
    if isinstance(tool, dict) and any(
        isinstance(tool.get(name), dict) for name in ("flit", "pdm", "poetry")
    ):
        return True
    build_system = data.get("build-system")
    if not isinstance(build_system, dict):
        return False
    backend = str(build_system.get("build-backend") or "").lower()
    return any(
        marker in backend
        for marker in (
            "flit",
            "hatchling",
            "maturin",
            "mesonpy",
            "pdm",
            "poetry",
            "scikit_build",
            "setuptools",
        )
    )


def _cmake_project_language(repo_path: Path) -> str:
    cmake_path = repo_path / "CMakeLists.txt"
    try:
        with cmake_path.open("r", encoding="utf-8", errors="replace") as stream:
            cmake_text = stream.read(1_000_000)
    except OSError:
        cmake_text = ""

    declared: set[str] = set()
    uncommented = re.sub(r"(?m)#.*$", "", cmake_text)
    for match in _CMAKE_COMMAND_RE.finditer(uncommented):
        command = match.group("command").lower()
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9_+.-]*", match.group("arguments"))
        if command == "enable_language":
            language_tokens = tokens
        else:
            upper_tokens = [token.upper() for token in tokens]
            if "LANGUAGES" in upper_tokens:
                language_tokens = tokens[upper_tokens.index("LANGUAGES") + 1 :]
            elif any(
                keyword in upper_tokens for keyword in ("VERSION", "DESCRIPTION", "HOMEPAGE_URL")
            ):
                language_tokens = []
            else:
                language_tokens = tokens[1:]
        declared.update(token.upper() for token in language_tokens)

    has_cxx = "CXX" in declared or "C++" in declared
    has_c = "C" in declared
    if has_cxx and has_c:
        return "mixed"
    if has_cxx:
        return "cpp"
    if has_c:
        return "c"
    return _native_source_language(repo_path, default="cpp")


def _native_source_language(repo_path: Path, *, default: str = "unknown") -> str:
    """Classify native sources as ``c``, ``cpp`` or ``mixed``.

    Returning ``cpp`` for the first C++ suffix seen would drop the C half of a
    mixed repository, which then builds under C++-only flags/compiler.
    """
    saw_c = False
    saw_cpp = False
    for _, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = [
            dirname
            for dirname in dirnames
            if not dirname.startswith(".")
            and dirname.lower() not in _CMAKE_IGNORED_SOURCE_DIRS
            and not dirname.lower().startswith("cmake-build-")
        ]
        for filename in filenames:
            suffix = Path(filename).suffix
            if suffix == ".C" or suffix.lower() in _CMAKE_CPP_SUFFIXES:
                saw_cpp = True
            elif suffix == ".c":
                saw_c = True
            if saw_c and saw_cpp:
                return "mixed"
    if saw_cpp:
        return "cpp"
    return "c" if saw_c else default


def _make_project_language(repo_path: Path) -> str:
    native_language = _native_source_language(repo_path, default="unknown")
    if native_language != "unknown":
        return native_language
    if _has_source_suffix(repo_path, ".py"):
        return "python"
    return "unknown"


def _has_source_suffix(repo_path: Path, suffix: str) -> bool:
    for _, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = [
            dirname
            for dirname in dirnames
            if not dirname.startswith(".")
            and dirname.lower() not in _CMAKE_IGNORED_SOURCE_DIRS
            and not dirname.lower().startswith("cmake-build-")
        ]
        if any(Path(filename).suffix.lower() == suffix for filename in filenames):
            return True
    return False


def discover_docs(repo_path: Path) -> list[Path]:
    docs: list[Path] = []
    for child in repo_path.iterdir():
        if child.is_file() and child.name.lower() in DOC_NAMES_LOWER:
            docs.append(child)
    for dirname in ("docs", "doc", "man", "examples"):
        root = repo_path / dirname
        if root.exists() and root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and path.suffix.lower() in {
                    ".md",
                    ".rst",
                    ".txt",
                    ".1",
                    ".5",
                    ".8",
                }:
                    docs.append(path)
    return docs[:80]


def _go_candidates(repo_path: Path) -> list[str]:
    result: list[str] = []
    cmd_dir = repo_path / "cmd"
    if cmd_dir.is_dir():
        for child in sorted(cmd_dir.iterdir()):
            if child.is_dir() and any(p.suffix == ".go" for p in child.glob("*.go")):
                result.append(f"./cmd/{child.name}")
    if any(p.suffix == ".go" for p in repo_path.glob("*.go")):
        result.append(".")
    return result


def _rust_candidates(repo_path: Path) -> list[str]:
    """Discover local Cargo targets without requiring Cargo on the host.

    Workspace membership and manifest targets follow the Cargo reference:
    https://doc.rust-lang.org/cargo/reference/workspaces.html
    https://doc.rust-lang.org/cargo/reference/cargo-targets.html
    """
    root = repo_path.resolve()

    def inside(path: Path) -> bool:
        try:
            return path.resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            return False

    def manifest(folder: Path) -> dict:
        path = folder / "Cargo.toml"
        if not inside(path):
            return {}
        try:
            return tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            return {}

    data = manifest(root)
    workspace = data.get("workspace", {})
    workspace = workspace if isinstance(workspace, dict) else {}
    members = [root]
    seen = {root}
    excludes = workspace.get("exclude", [])
    excludes = (
        [item for item in excludes if isinstance(item, str)] if isinstance(excludes, list) else []
    )
    for field in ("default-members", "members"):
        patterns = workspace.get(field, [])
        for pattern in patterns if isinstance(patterns, list) else []:
            if (
                not isinstance(pattern, str)
                or not pattern
                or pattern in {".", "./"}
                or Path(pattern).is_absolute()
                or ".." in Path(pattern).parts
            ):
                continue
            try:
                folders = sorted(root.glob(pattern))
            except (OSError, ValueError, NotImplementedError):
                continue
            for folder in folders:
                if not inside(folder) or not folder.is_dir() or not inside(folder / "Cargo.toml"):
                    continue
                relative = folder.relative_to(root)
                if any(relative.match(excluded) for excluded in excludes if excluded):
                    continue
                resolved = folder.resolve()
                if resolved not in seen and (folder / "Cargo.toml").is_file():
                    seen.add(resolved)
                    members.append(folder)

    result: list[str] = []
    inherited = workspace.get("package", {})
    inherited = inherited if isinstance(inherited, dict) else {}
    for folder in members:
        package_data = data if folder == root else manifest(folder)
        if "workspace" in package_data and "package" not in package_data:
            continue  # A virtual manifest cannot itself define a package binary.
        package = package_data.get("package", {})
        package = package if isinstance(package, dict) else {}
        name = package.get("name") or folder.name
        name = name if isinstance(name, str) else folder.name
        declared = package_data.get("bin", [])
        declared = (
            [item for item in declared if isinstance(item, dict)]
            if isinstance(declared, list)
            else []
        )
        claimed = set()
        for item in declared:
            target = item.get("name")
            if not isinstance(target, str) or not target:
                continue
            path = item.get("path")
            if isinstance(path, str):
                if not inside(folder / path):
                    continue
                claimed.add((folder / path).resolve())
            else:
                # A named src/bin target or the package's conventional main.
                for path in (
                    folder / "src/bin" / (target + ".rs"),
                    folder / "src/bin" / target / "main.rs",
                ):
                    if inside(path) and path.is_file():
                        claimed.add(path.resolve())
                if target == name and inside(folder / "src/main.rs"):
                    claimed.add((folder / "src/main.rs").resolve())
            result.append(target)
        edition = package.get("edition", "2015")
        if isinstance(edition, dict) and edition.get("workspace"):
            edition = inherited.get("edition", "2015")
        automatic = package.get(
            "autobins",
            not (
                edition == "2015"
                and any(
                    field in package_data for field in ("lib", "bin", "example", "test", "bench")
                )
            ),
        )
        if not automatic:
            continue
        src_main = folder / "src/main.rs"
        if inside(src_main) and src_main.is_file() and src_main.resolve() not in claimed:
            result.append(name)
        src_bin = folder / "src/bin"
        if inside(src_bin) and src_bin.is_dir():
            for path in sorted(src_bin.glob("*.rs")):
                if inside(path) and path.is_file() and path.resolve() not in claimed:
                    result.append(path.stem)
            for path in sorted(src_bin.iterdir()):
                main = path / "main.rs"
                if (
                    path.is_dir()
                    and inside(main)
                    and main.is_file()
                    and main.resolve() not in claimed
                ):
                    result.append(path.name)
    return list(dict.fromkeys(result))


def _python_candidates(repo_path: Path) -> list[str]:
    result: list[str] = []
    pyproject = repo_path / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            scripts = data.get("project", {}).get("scripts", {})
            for _name, target in sorted(scripts.items()):
                if isinstance(target, str) and ":" in target:
                    result.append(f"py:module_func:{target.strip()}")
            poetry_scripts = data.get("tool", {}).get("poetry", {}).get("scripts", {})
            for _name, target in sorted(poetry_scripts.items()):
                if isinstance(target, str):
                    target = target.strip()
                    if ":" in target:
                        result.append(f"py:module_func:{target}")
                    elif target:
                        result.append(f"py:module:{target}")
        except (OSError, tomllib.TOMLDecodeError):
            pass
    setup_cfg = repo_path / "setup.cfg"
    if setup_cfg.exists():
        parser = configparser.ConfigParser()
        try:
            parser.read(setup_cfg)
            if parser.has_section("options.entry_points") and parser.has_option(
                "options.entry_points", "console_scripts"
            ):
                for line in parser.get("options.entry_points", "console_scripts").splitlines():
                    if "=" in line and ":" in line:
                        result.append(f"py:module_func:{line.split('=', 1)[1].strip()}")
        except configparser.Error:
            pass
    setup_py = repo_path / "setup.py"
    if setup_py.exists():
        try:
            text = setup_py.read_text(encoding="utf-8", errors="ignore")
            for match in re.finditer(
                r"['\"]([A-Za-z0-9_.-]+)\s*=\s*([A-Za-z0-9_.]+:[A-Za-z0-9_]+)['\"]",
                text,
            ):
                result.append(f"py:module_func:{match.group(2)}")
        except OSError:
            pass
    for child in sorted(repo_path.iterdir()):
        if child.is_dir() and (child / "__main__.py").exists():
            result.append(f"py:module:{child.name}")
    for rel in ("main.py", "cli.py"):
        if (repo_path / rel).exists():
            result.append(f"py:file:{rel}")
    return _dedupe(result)


def _has_python_entrypoint_candidate(repo_path: Path) -> bool:
    if (repo_path / "main.py").exists() or (repo_path / "cli.py").exists():
        return True
    return any(child.is_dir() and (child / "__main__.py").exists() for child in repo_path.iterdir())


def _looks_like_typescript(repo_path: Path) -> bool:
    if (repo_path / "tsconfig.json").exists():
        return True
    try:
        package = json.loads((repo_path / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        package = {}
    deps = (
        {**package.get("dependencies", {}), **package.get("devDependencies", {})}
        if isinstance(package, dict)
        else {}
    )
    if "typescript" in deps or "ts-node" in deps:
        return True
    return any(path.suffix == ".ts" for path in repo_path.glob("src/**/*.ts"))


def _has_native_root_manifest(names: set[str]) -> bool:
    return bool(
        {"CMakeLists.txt", "Makefile", "makefile", "GNUmakefile", "configure.ac", "configure.in"}
        & names
    )


def _package_has_node_runtime_surface(repo_path: Path) -> bool:
    try:
        package = json.loads((repo_path / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        package = {}
    if isinstance(package, dict) and any(
        package.get(field) for field in ("bin", "main", "exports")
    ):
        return True

    runtime_suffixes = {".cjs", ".js", ".jsx", ".mjs", ".ts", ".tsx"}
    for path in repo_path.iterdir():
        if path.is_file() and path.suffix.lower() in runtime_suffixes:
            return True
    for dirname in ("app", "bin", "lib", "src"):
        root = repo_path / dirname
        if root.is_dir() and any(
            path.is_file() and path.suffix.lower() in runtime_suffixes for path in root.rglob("*")
        ):
            return True
    return False


def _npm_candidates(repo_path: Path) -> list[str]:
    result: list[str] = []
    try:
        package = json.loads((repo_path / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        package = {}
    bin_field = package.get("bin") if isinstance(package, dict) else None
    if isinstance(bin_field, str):
        result.append(f"node:{bin_field.strip().lstrip('./')}")
    elif isinstance(bin_field, dict):
        for name, path in sorted(bin_field.items()):
            if isinstance(path, str) and path.strip():
                result.append(f"npm-bin:{name}={path.strip().lstrip('./')}")
    for rel in (
        "cli.js",
        "index.js",
        "bin/cli.js",
        "bin/index.js",
        "dist/cli.js",
        "dist/index.js",
    ):
        if (repo_path / rel).exists():
            result.append(f"node:{rel}")
    return _dedupe(result)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _score_candidate(profile: ProjectProfile) -> None:
    if profile.language in {"go", "rust", "c", "cpp", "mixed"}:
        profile.reasons.append("compiled-language")
    if profile.language in {"python", "javascript", "typescript"}:
        profile.reasons.append("interpreted-language")
    if profile.docs:
        profile.reasons.append("usage-docs-present")
    if profile.candidate_binaries:
        profile.reasons.append("binary-target-candidate")
        if profile.language in {"python", "javascript", "typescript"}:
            profile.reasons.append("wrapper-entrypoint-candidate")
    if (
        profile.language in {"go", "rust", "python", "javascript", "typescript"}
        and profile.candidate_binaries
    ) or profile.language in {"c", "cpp", "mixed"}:
        profile.difficulty = "medium"
    else:
        profile.difficulty = "unrated"


def _collect_repo_stats(repo_path: Path, profile: ProjectProfile) -> None:
    source_suffixes = {
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".go",
        ".rs",
        ".java",
        ".hs",
        ".zig",
        ".py",
        ".js",
        ".ts",
    }
    ignored_parts = {".git", "target", "node_modules", ".venv", "__pycache__"}
    max_depth = 0
    for path in repo_path.rglob("*"):
        if any(part in ignored_parts for part in path.parts):
            continue
        if path.is_file() and path.suffix.lower() in source_suffixes:
            profile.source_files += 1
            rel = path.relative_to(repo_path)
            max_depth = max(max_depth, len(rel.parts) - 1)
            try:
                with path.open(errors="ignore") as f:
                    profile.code_lines += sum(1 for _ in f)
            except OSError:
                profile.risk_flags.append(f"unreadable:{rel}")
    profile.max_depth = max_depth


@dataclass(frozen=True)
class TrivialityAssessment:
    is_trivial: bool
    reasons: list[str]
    score: int = 0


def assess_triviality(profile: ProjectProfile) -> TrivialityAssessment:
    reasons: list[str] = []
    score = 0
    if profile.language == "unknown" or profile.build_system == "unknown":
        reasons.append("unknown-build-system")
    else:
        score += 2
    if not profile.docs:
        reasons.append("missing-docs")
    else:
        score += 2
    if profile.build_system in {"python", "npm"} and not profile.candidate_binaries:
        reasons.append("no-obvious-executable-entrypoint")
    if profile.language in {"go", "rust"} and not profile.candidate_binaries:
        reasons.append("no-obvious-binary-target")
    if profile.candidate_binaries:
        score += 2
    if profile.source_files >= 3:
        score += 1
    if profile.code_lines >= 200:
        score += 1

    hard_reasons = {
        "unknown-build-system",
        "missing-docs",
        "no-obvious-executable-entrypoint",
        "no-obvious-binary-target",
    }
    return TrivialityAssessment(
        is_trivial=any(reason in hard_reasons for reason in reasons),
        reasons=reasons,
        score=score,
    )


CloneFn = Callable[..., None]


ProfileFn = Callable[[object], ProjectProfile]


def run_static_check(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    *,
    candidate: dict[str, Any] | None = None,
    clone: CloneFn = clone_at_ref,
    profile: ProfileFn = profile_project,
    runtime_resolver=resolve_runtime,
    checkout_validator: Callable[[Path], dict[str, Any] | None] | None = None,
) -> StaticResult:
    """Checkout, profile, and resolve runtime exactly once for a resolved commit."""

    state.start("static_check")
    repo_path = state.root / "repo"
    if not (config.dry_run and repo_path.exists()):
        clone(ref, repo_path)
    checkout_metadata = checkout_validator(repo_path) if checkout_validator is not None else None
    project = profile(repo_path)
    runtime_manifest = runtime_resolver(repo_path, project, config.runtime)
    triviality = assess_triviality(project)
    state.write_json(
        "candidate_report.json",
        {
            "repo": ref,
            "profile": project,
            "runtime_manifest": runtime_manifest,
            "triviality": triviality,
            "recommended": not triviality.is_trivial,
        },
    )
    state.finish(
        "static_check",
        {
            "instance_id": ref.instance_id,
            "language": project.language,
            "runtime_fingerprint": runtime_manifest.get("fingerprint"),
        },
    )
    return StaticResult(
        ref=ref,
        repo_path=repo_path,
        profile=project,
        runtime_manifest=runtime_manifest,
        work_dir=state.root,
        candidate=dict(candidate or {}),
        metadata={
            "triviality": _triviality_record(triviality),
            "checkout": dict(checkout_metadata or {}),
        },
    )


def _triviality_record(assessment: TrivialityAssessment) -> dict[str, Any]:
    return {
        "is_trivial": assessment.is_trivial,
        "score": assessment.score,
        "reasons": list(assessment.reasons),
    }
