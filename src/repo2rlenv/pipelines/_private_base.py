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
from repo2rlenv.pipelines.pr_runtime_validate import _PYTHONS, _ensure_git, _ensure_python
from repo2rlenv.registry.integration import PRIVATE_IMAGE_PREFIX

# Reads the token from the environment, so it is in no argument or file.
_CREDENTIAL_HELPER = (
    '!f() { [ "$1" = get ] && printf "username=%s\\npassword=%s\\n" '
    '"$R2E_GIT_USER" "$R2E_GIT_TOKEN"; }; f'
)

# `target` and `.next` hold output compiled from the bootstrap commit, so unlike
# the public path they are not kept. The rest are dependency directories.
_CLEAN_EXCLUDES = _GIT_CLEAN_EXCLUDES.replace(" -e target", "").replace(" -e .next", "")

_BASE_STORE = "/r2e-base.git"
# The bootstrap commit's file listing and package names. A validation sandbox is reused
# for later candidates, when the bootstrap clone is already gone.
_BOOTSTRAP_FILES = "/r2e-bootstrap-files.json"

# Prints each file that holds project code from the bootstrap commit, with the reason:
# an exact copy of a file that differs at the base commit, or a non-editable install
# of a package whose source in the repository differs there.
_STALE_CODE_SCRIPT = r"""
import hashlib, json, os, posixpath, re, stat, subprocess, sys
from urllib.parse import unquote, urlsplit

def git(store, *args):
    command = ["git", "-c", "safe.directory=*", "--git-dir=" + store, *args]
    return subprocess.run(command, stdout=subprocess.PIPE, check=True).stdout

def listing(store):
    found = {}
    for entry in git(store, "ls-tree", "-r", "-l", "-z", "HEAD").split(b"\0")[:-1]:
        details, path = entry.split(b"\t", 1)
        mode, kind, name, size = details.decode().split()
        size = int(size) if kind == "blob" and mode != "120000" else 0
        found[path.decode("utf-8", "surrogateescape")] = [name, size]
    return found

def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()

def packages(store, files):
    found = []
    for path, (name, size) in files.items():
        directory, filename = posixpath.split(path)
        if size and filename in ("pyproject.toml", "setup.cfg", "setup.py"):
            text = git(store, "cat-file", "blob", name).decode("utf-8", "replace")
            for match in re.findall(r"\bname\s*=\s*[\"']?([\w.-]+)", text):
                found.append([normalized(match), directory])
    return found

base_store, state = sys.argv[1:]
if not os.path.exists(state):
    files = listing("/workspace/.git")
    with open(state, "w") as handle:
        json.dump([files, packages("/workspace/.git", files)], handle)
with open(state) as handle:
    bootstrap, projects = json.load(handle)
base = listing(base_store)
if bootstrap == base:
    sys.exit()
base_names = {name for name, _ in base.values()}
# Tiny files, such as an empty __init__.py, match unrelated ones.
newer = {
    name: path for path, (name, size) in bootstrap.items()
    if size >= 16 and name not in base_names
}
sizes = {size for name, size in bootstrap.values() if name in newer}
device = os.lstat("/").st_dev

def under(files, directory):
    return {
        path: entry for path, entry in files.items()
        if not directory or path == directory or path.startswith(directory + "/")
    }

def stale_install(path):
    with open(path, encoding="utf-8") as handle:
        origin = json.load(handle)
    url = origin.get("url", "")
    if not url.startswith("file:") or origin.get("dir_info", {}).get("editable", False):
        return None
    package = os.path.basename(os.path.dirname(path))[: -len(".dist-info")].rsplit("-", 1)[0]
    sources = [directory for name, directory in projects if name == normalized(package)]
    location = posixpath.normpath(unquote(urlsplit(url).path))
    if location == "/workspace" or location.startswith("/workspace/"):
        sources.append(location[len("/workspace/"):])
    for source in sources:
        if under(bootstrap, source) != under(base, source):
            return "non-editable install of %s from %s; its source differs at the base commit" % (
                package, posixpath.join("/workspace", source).rstrip("/"))
    return None

def stale(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return None
    if os.path.basename(path) == "direct_url.json":
        return stale_install(path)
    if info.st_size not in sizes:
        return None
    with open(path, "rb") as handle:
        data = b"blob %d\0" % info.st_size + handle.read()
    for digest in (hashlib.sha1(data), hashlib.sha256(data)):
        if digest.hexdigest() in newer:
            return "copy of %s, which differs at the base commit" % ascii(newer[digest.hexdigest()])
    return None

for root, directories, names in os.walk("/"):
    directories[:] = [
        name for name in directories
        if os.path.join(root, name) not in (base_store, "/workspace/.git")
        and os.lstat(os.path.join(root, name)).st_dev == device
    ]
    for name in names:
        path = os.path.join(root, name)
        reason = stale(path)
        if reason:
            print("%s (%s)" % (ascii(path)[1:-1], reason))
"""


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
    """Replace /workspace's Git store with one holding only `base_commit`.

    Raises when the sandbox has project code from the bootstrap commit elsewhere.
    """
    if not _ensure_git(sandbox) or not _ensure_python(sandbox):
        raise RuntimeError("could not install git and python3 in the sandbox")
    # Files tracked at the old commit go too: `git clean` keeps dependency
    # directories, so a later version of a vendored file could survive in one.
    _check(
        sandbox.exec(
            "cd /workspace && { git ls-files -z | xargs -0 rm -f -- 2>/dev/null || true; } "
            f"&& git clean -qfdx {_CLEAN_EXCLUDES} && rm -rf {_BASE_STORE}",
            timeout=timeout,
        ),
        "remove the bootstrap checkout",
    )
    with tempfile.TemporaryDirectory(prefix="r2e-private-base-") as directory:
        store = _fetch_base_store(repo_url, base_commit, token, Path(directory), timeout=timeout)
        sandbox.copy_in(store, _BASE_STORE, timeout=timeout)
    found = sandbox.exec(
        f'for p in {" ".join(_PYTHONS)}; do [ -x "$p" ] && exec "$p" -I -S -c '
        f"{shlex.quote(_STALE_CODE_SCRIPT)} {_BASE_STORE} {_BOOTSTRAP_FILES}; done; exit 1",
        timeout=timeout,
    )
    _check(found, "look for code from the bootstrap commit")
    if found.stdout.strip():
        raise RuntimeError(
            "the bootstrap image keeps project code from another commit: "
            + "; ".join(found.stdout.splitlines()[:3])[:600]
        )
    _check(
        sandbox.exec(
            f"cd /workspace && rm -rf .git && mv {_BASE_STORE} .git "
            f"&& git reset -q --hard {shlex.quote(base_commit)}",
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
        if not _ensure_git(sandbox):
            raise RuntimeError("could not install git in the private task image")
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
                f"rm -rf {PRISTINE} {_BOOTSTRAP_FILES} && mkdir -p /opt/r2e && cp -a /workspace {PRISTINE} "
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
