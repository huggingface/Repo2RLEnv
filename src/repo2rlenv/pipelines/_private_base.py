"""Offline, local-only task images for private repositories.

The base commit is fetched on the host, so the repository token never reaches a
container. Only a Git store holding that one commit is copied in, replacing the
bootstrap clone, and the result is exported as a single layer: an image built
`FROM` the bootstrap image would keep the clone, fix included, in a lower layer.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from repo2rlenv.bootstrap.docker import DockerSandbox
from repo2rlenv.pipelines.pr_runtime import _GIT_CLEAN_EXCLUDES, PRISTINE
from repo2rlenv.pipelines.pr_runtime_validate import _ensure_git, _ensure_python
from repo2rlenv.registry.integration import PRIVATE_IMAGE_PREFIX

# Reads the token from the environment, so it is in no argument or file.
_CREDENTIAL_HELPER = (
    '!f() { [ "$1" = get ] && printf "username=%s\\npassword=%s\\n" '
    '"$R2E_GIT_USER" "$R2E_GIT_TOKEN"; }; f'
)


def _fetch_base_store(
    repo_url: str, base_commit: str, token: str | None, dest: Path, *, timeout: int
) -> Path:
    """Create a Git store under `dest` holding only `base_commit`; return its .git."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    auth = ["-c", "credential.helper="]
    url = urlsplit(repo_url)
    if token and (url.scheme == "https" or url.hostname in ("127.0.0.1", "localhost")):
        env["R2E_GIT_TOKEN"] = token
        env["R2E_GIT_USER"] = "oauth2" if url.hostname == "gitlab.com" else "x-access-token"
        # Scoped to the repository's host: a redirect elsewhere gets no token.
        auth += ["-c", f"credential.{url.scheme}://{url.netloc}.helper={_CREDENTIAL_HELPER}"]

    def git(*args: str) -> None:
        try:
            result = subprocess.run(
                ["git", "-C", str(dest), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"fetching private base {base_commit[:12]} timed out") from None
        if result.returncode:
            detail = result.stderr.strip()[:400]
            if token:
                detail = detail.replace(token, "***")
            raise RuntimeError(f"could not fetch private base {base_commit[:12]}: {detail}")

    git("init", "-q", "--template=")
    git(*auth, "fetch", "-q", "--depth", "1", "--no-tags", repo_url, base_commit)
    git("update-ref", "--no-deref", "refs/heads/base", base_commit)
    git("symbolic-ref", "HEAD", "refs/heads/base")
    store = dest / ".git"
    (store / "FETCH_HEAD").unlink(missing_ok=True)  # names the private remote
    return store


def install_private_base(
    sandbox: DockerSandbox,
    *,
    repo_url: str,
    base_commit: str,
    token: str | None,
    timeout: int,
) -> None:
    """Replace /workspace's Git store with one holding only `base_commit`."""
    if not _ensure_git(sandbox):
        raise RuntimeError("could not install git in the sandbox")
    with tempfile.TemporaryDirectory(prefix="r2e-private-base-") as directory:
        store = _fetch_base_store(repo_url, base_commit, token, Path(directory), timeout=timeout)
        # Files tracked at the old commit go too: `git clean` keeps dependency
        # directories, so a later version of a vendored file could survive in one.
        _check(
            sandbox.exec(
                "cd /workspace && { git ls-files -z | xargs -0 rm -f -- 2>/dev/null || true; } "
                "&& rm -rf .git",
                timeout=timeout,
            ),
            "remove the bootstrap clone",
        )
        sandbox.copy_in(store, "/workspace/.git", timeout=timeout)
    _check(
        sandbox.exec(
            f"cd /workspace && git reset -q --hard {shlex.quote(base_commit)} "
            f"&& git clean -qfdx {_GIT_CLEAN_EXCLUDES}",
            timeout=timeout,
        ),
        "check out the private base",
    )


def build_private_task_image(
    bootstrap_image: str,
    *,
    repo_url: str,
    base_commit: str,
    task_id: str,
    platform: str,
    token: str | None,
    timeout: int,
) -> str:
    """Build the task's image and return the environment/Dockerfile that uses it."""
    tag = f"{PRIVATE_IMAGE_PREFIX}{task_id.replace('/', '__').lower()}:{base_commit[:12]}"
    with tempfile.TemporaryDirectory(prefix="r2e-private-image-") as directory:
        sandbox = DockerSandbox.start(bootstrap_image, Path(directory), platform=platform)
    with sandbox:
        # The shipped task cannot install these offline.
        if not _ensure_git(sandbox) or not _ensure_python(sandbox):
            raise RuntimeError("could not install git and python3 in the private task image")
        head = sandbox.exec("git -C /workspace rev-parse HEAD", timeout=30)
        _check(head, "read the bootstrap commit")
        install_private_base(
            sandbox, repo_url=repo_url, base_commit=base_commit, token=token, timeout=timeout
        )
        # Bootstrap may have copied its clone elsewhere, for example to /tmp.
        copies = sandbox.exec(
            "find / -xdev -path /workspace/.git -prune -o -type d -name objects -print "
            "2>/dev/null | while IFS= read -r d; do "
            "git -c safe.directory='*' --git-dir=\"${d%/objects}\" cat-file -e "
            f'{head.stdout.strip()}^{{commit}} 2>/dev/null && echo "$d"; done; true',
            timeout=timeout,
        )
        _check(copies, "look for other copies of the bootstrap clone")
        if copies.stdout.strip():
            raise RuntimeError(
                f"the bootstrap image has another copy of the clone: {copies.stdout.strip()[:200]}"
            )
        _check(
            sandbox.exec(
                f"rm -rf {PRISTINE} && mkdir -p /opt/r2e && cp -a /workspace {PRISTINE} "
                "&& chmod 700 /opt/r2e",
                timeout=timeout,
            ),
            "store the verifier's copy",
        )
        sandbox.flatten(tag, config_from=bootstrap_image)
    return (
        "# Auto-generated by Repo2RLEnv (private repository, local image only)\n"
        f"FROM {tag}\n"
        "WORKDIR /workspace\n"
    )


def _check(result, action: str) -> None:
    if not result.ok:
        raise RuntimeError(f"could not {action}: {result.stderr.strip()[:400]}")
