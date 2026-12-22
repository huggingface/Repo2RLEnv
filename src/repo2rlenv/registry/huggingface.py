"""Hugging Face Container Repos use one owner/name and one tag per build."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from repo2rlenv.registry import probe, push
from repo2rlenv.registry.auth import HF_REGISTRY, RegistryKind, _config_path
from repo2rlenv.registry.push import PushError

_COMPONENT = r"[a-z0-9]+(?:[._-]+[a-z0-9]+)*"
_REPO = re.compile(rf"{_COMPONENT}/{_COMPONENT}")
_DIGEST = r"sha256:[a-f0-9]{64}"
_MANIFEST_TYPES = ",".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
_TIMEOUT = probe.DEFAULT_TIMEOUT_SEC


def container_id(target: str | None) -> str | None:
    """Recognize only an explicit, complete HF target. Never infer an owner."""
    if not target:
        return None
    host, _, repo = target.partition("/")
    if host.lower() != HF_REGISTRY:
        return None
    if host != HF_REGISTRY or not _REPO.fullmatch(repo):
        raise PushError("Use --image-registry cr.hf.co/<owner>/<name> in lowercase, without a tag.")
    return repo


def image_tag(repo_id: str, local_ref: str) -> str:
    """Keep the source readable and distinguish builds that slugify identically."""
    slug = re.sub("[^a-z0-9]+", "-", local_ref.rsplit("/", 1)[-1].lower()).strip("-")
    suffix = hashlib.sha256(local_ref.encode()).hexdigest()[:16]
    return f"{HF_REGISTRY}/{repo_id}:{slug[:100] or 'bootstrap'}-{suffix}"


def _configure_docker(directory: Path, token: str) -> None:
    """Reuse the active daemon, without copying other logins or credential stores."""
    original = _config_path()
    context = os.environ.get("DOCKER_CONTEXT")
    if not context and not os.environ.get("DOCKER_HOST") and original.exists():
        try:
            context = json.loads(original.read_text(encoding="utf-8")).get("currentContext")
        except (OSError, ValueError, AttributeError):
            raise PushError("Cannot read the active Docker context") from None
    encoded = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
    config: dict[str, object] = {"auths": {HF_REGISTRY: {"auth": encoded}}}
    if context and context != "default":
        # --config also switches Docker's context store. Never silently use another daemon.
        config["currentContext"] = context
        try:
            (directory / "contexts").symlink_to(
                (original.parent / "contexts").resolve(strict=True), target_is_directory=True
            )
        except OSError as exc:
            raise PushError("Cannot reuse the active Docker context for HF push") from exc
    path = directory / "config.json"
    with path.open("x", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        json.dump(config, stream)


@dataclass(frozen=True, slots=True)
class ContainerRepo:
    repo_id: str
    token: str | None = field(repr=False)

    def __post_init__(self) -> None:
        container_id(f"{HF_REGISTRY}/{self.repo_id}")

    def visibility(self, *, create_private: bool | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        url = f"https://huggingface.co/api/containers/{self.repo_id}"
        status, _, body = probe._http_request("GET", url, headers=headers)
        if status in (401, 404) and create_private is not None and self.token:
            # The Hub may mask a missing repo as unauthorized. POST is create-only.
            # Re-read even on a conflict so a concurrent creator can't change privacy.
            created, _, _ = probe._http_request(
                "POST",
                url,
                headers={**headers, "Content-Type": "application/json"},
                body=json.dumps({"private": create_private}).encode(),
            )
            if created not in (200, 201, 204, 409):
                raise PushError(
                    f"Could not create HF container {self.repo_id} (HTTP {created}). "
                    "Enable Container Repos and grant write access or use --inline-dockerfile."
                )
            status, _, body = probe._http_request("GET", url, headers=headers)
        if status != 200:
            raise PushError(
                f"Cannot access HF container repo {self.repo_id} (HTTP {status}). "
                "Enable Container Repos, create the repo and check your HF token."
            )
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            raise PushError("Invalid HF container metadata") from None
        if (
            not isinstance(data, dict)
            or str(data.get("id")).lower() != self.repo_id
            or not isinstance(data.get("private"), bool)
        ):
            raise PushError("Unexpected HF container identity or visibility")
        return "private" if data["private"] else "public"

    def _bearer(self, *, write: bool) -> str:
        if write and not self.token:
            raise PushError("Set HF_TOKEN or run hf auth login with write access to the container.")
        # Never forward Hub credentials to a realm supplied by an arbitrary registry.
        ok, error, bearer, _ = probe._l2_token_exchange(
            {
                "realm": "https://huggingface.co/api/registry/token",
                "service": f"https://{HF_REGISTRY}",
            },
            ("oauth2", self.token) if self.token else None,
            namespace=self.repo_id.split("/")[0],
            repository=self.repo_id,
            actions="pull,push" if write else "pull",
            timeout=_TIMEOUT,
        )
        if not ok or not bearer:
            raise PushError(error or "HF registry did not return a token")
        return bearer

    def check(self, *, fast: bool) -> probe.ProbeResult:
        started = time.monotonic()
        result = probe.ProbeResult(
            HF_REGISTRY, RegistryKind.HUGGING_FACE, self.repo_id, (1, 2) if fast else (1, 2, 3, 4)
        )
        try:
            self.visibility()
            result.reachable = True
            bearer = self._bearer(write=True)
            result.authenticated = True
            if not fast:
                self._manifest("latest", bearer, allow_missing=True)
                result.can_read = True
                result.can_write, result.error = probe._l4_can_write(
                    HF_REGISTRY,
                    self.repo_id.split("/")[0],
                    bearer,
                    _TIMEOUT,
                    repository=self.repo_id,
                )
        except (PushError, probe.ProbeError) as exc:
            result.error = str(exc)
        result.elapsed_sec = round(time.monotonic() - started, 3)
        return result

    def _manifest(self, ref: str, bearer: str, *, allow_missing: bool = False) -> str:
        status, headers, _ = probe._http_request(
            "HEAD",
            f"https://{HF_REGISTRY}/v2/{self.repo_id}/manifests/{ref}",
            headers={"Authorization": f"Bearer {bearer}", "Accept": _MANIFEST_TYPES},
        )
        if status == 404 and allow_missing:
            return ""  # An empty repository can still be writable.
        digest = headers.get("docker-content-digest", "")
        if status != 200 or not re.fullmatch(_DIGEST, digest):
            raise PushError(f"Cannot pin HF manifest {self.repo_id}:{ref} (HTTP {status})")
        if ref.startswith("sha256:") and ref != digest:
            raise PushError("HF manifest digest does not match the requested digest")
        return f"{HF_REGISTRY}/{self.repo_id}@{digest}"

    def resolve(self, remote: str) -> str:
        suffix = remote.removeprefix(f"{HF_REGISTRY}/{self.repo_id}")
        if suffix == remote or not re.fullmatch(
            rf"(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,127}}|@{_DIGEST})", suffix
        ):
            raise PushError(f"Expected a tag or digest in {HF_REGISTRY}/{self.repo_id}")
        return self._manifest(suffix[1:], self._bearer(write=False))

    def publish(self, local: str, remote: str) -> str:
        """Push with an isolated Docker login, then confirm the registry digest."""
        if not self.token:
            raise PushError("Publishing to cr.hf.co requires HF_TOKEN or hf auth login")
        if not remote.startswith(f"{HF_REGISTRY}/{self.repo_id}:"):
            raise PushError("Wrong HF container destination")
        if local != remote and push._run(["docker", "tag", local, remote], timeout=60).returncode:
            raise PushError(f"Cannot tag local image {local}")
        with tempfile.TemporaryDirectory(prefix="r2e-hf-") as temp:
            _configure_docker(Path(temp), self.token)
            proc = push._run(["docker", "--config", temp, "push", remote])
        if proc.returncode:
            raise PushError(
                f"Failed to push {remote}. Check container write access and Docker context."
            )
        pinned = self.resolve(remote)
        reported = re.search(rf"\bdigest: ({_DIGEST})\b", proc.stdout)
        if reported and not pinned.endswith("@" + reported[1]):
            raise PushError("HF tag changed during push. Refusing to publish an unrelated digest.")
        return pinned
