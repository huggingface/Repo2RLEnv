"""Build trusted Dockerfiles on Hugging Face Jobs without a Docker daemon.

Acknowledgment: the Kaniko image and container-creds mount follow the HF
Containers extension (https://github.com/huggingface/hf-containers, Apache-2.0).
This independent adapter uses the public Hub SDK and Repo2RLEnv's cache.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

from huggingface_hub import HfApi, Volume

from repo2rlenv.auth import resolve_hf_token, resolve_repo_token
from repo2rlenv.bootstrap import cache
from repo2rlenv.bootstrap.language import detect_language
from repo2rlenv.bootstrap.runner import BootstrapError, _resolve_head_sha, _shallow_clone_at_ref
from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint
from repo2rlenv.execution.lifecycle import save_record
from repo2rlenv.locking import lock_file
from repo2rlenv.registry.auth import HF_REGISTRY
from repo2rlenv.registry.huggingface import ContainerRepo, container_id
from repo2rlenv.registry.naming import slugify_repo
from repo2rlenv.registry.push import PushError
from repo2rlenv.spec.input import AuthSpec, BootstrapSpec, RepoSpec
from repo2rlenv.usage.client import worker_backend

logger = logging.getLogger(__name__)
# huggingface/hf-containers v1.3.0, Kaniko v1.29.3.
BUILDER = (
    "cr.hf.co/huggingface/hf-containers-kaniko@"
    "sha256:8270cd5da1d57d522285d3761bbd3d8dbfea6d9cbf90e8105cc2f5251015827e"
)


def _archive(checkout: Path, dockerfile: bytes, output: Path) -> None:
    """Package the selected commit, not the controller's working directory."""
    source = output.with_suffix(".tar")
    subprocess.run(
        ["git", "-C", str(checkout), "archive", "--format=tar", "-o", str(source), "HEAD"],
        check=True,
        capture_output=True,
        timeout=300,
    )
    with tarfile.open(source) as tree, tarfile.open(output, "w:gz") as context:
        for member in tree:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
                raise BootstrapError("Invalid Git archive path")
            if member.name == "Dockerfile" or path.name in {".env", ".netrc", ".npmrc", ".pypirc"}:
                continue
            if path.name.startswith(".env.") and path.name not in {".env.example", ".env.sample"}:
                continue
            if member.issym():
                target = (checkout / member.name).parent / member.linkname
                if not target.resolve().is_relative_to(checkout.resolve()):
                    raise BootstrapError("Source contains a link outside the build context")
            elif not member.isfile() and not member.isdir():
                raise BootstrapError("Unsupported Git archive entry")
            context.addfile(member, tree.extractfile(member) if member.isfile() else None)
        recipe = tarfile.TarInfo("Dockerfile")
        recipe.size = len(dockerfile)
        context.addfile(recipe, io.BytesIO(dockerfile))


def _build_args(bucket: str, repo_id: str, tag: str) -> dict:
    return {
        "image": BUILDER,
        "command": [
            "/kaniko/executor",
            "--context=tar:///r2e-source/context.tar.gz",
            "--dockerfile=Dockerfile",
            "--registry-mirror=mirror.gcr.io",
            "--push-retry=3",
            f"--destination={tag}",
        ],
        "volumes": [
            Volume(type="bucket", source=bucket, mount_path="/r2e-source", read_only=True),
            Volume(
                type="container-creds",
                source=repo_id,
                mount_path="/kaniko/.docker",
                read_only=False,
            ),
        ],
    }


class _Run:
    """Track paid effects before waiting. Never retry an ambiguous submission."""

    def __init__(self, api: HfApi, receipt: Path, namespace: str, flavor: str, on_phase):
        self.api = api
        self.path = receipt
        self.namespace = namespace
        self.flavor = flavor
        self.on_phase = on_phase
        self.record = {"namespace": namespace, "flavor": flavor}

    def save(self, **fields) -> None:
        self.record.update(fields)
        save_record(self.path, self.record)

    def progress(self, phase: str, detail: str) -> None:
        if self.on_phase:
            self.on_phase(phase, {"detail": detail})

    def execute(self, phase: str, deadline: float, **request) -> None:
        remaining = math.ceil(deadline - time.monotonic())
        if remaining <= 0:
            raise BootstrapError(f"No time left for HF {phase} job")
        name = f"r2e-{phase}-{self.path.stem}"
        self.save(state="submitting", phase=phase, name=name)
        job = self.api.run_job(
            **request,
            namespace=self.namespace,
            name=name,
            flavor=self.flavor,
            timeout=remaining,
            attempts=1,
        )
        try:
            self.save(state="running", **{f"{phase}_job": job.id})
            self.progress(phase, f"https://huggingface.co/jobs/{self.namespace}/{job.id}")
            final = self.api.wait_for_job(
                job_id=job.id,
                namespace=self.namespace,
                timeout=max(0, deadline - time.monotonic()),
                poll_interval=5,
            )
        except BaseException:
            try:
                self.api.cancel_job(job_id=job.id, namespace=self.namespace)
                self.save(state="cancellation_requested")
            except Exception:
                logger.warning("Check HF Job %s/%s before retrying", self.namespace, job.id)
            raise
        if final.status.stage != "COMPLETED":
            self.save(state="failed")
            raise BootstrapError(f"HF {phase} job {job.id} ended in {final.status.stage}")
        self.save(state=f"{phase}_completed")

    def build(self, archive: Path, container: ContainerRepo, tag: str, deadline: float) -> str:
        bucket = f"{self.namespace}/r2e-source-{self.path.stem}"
        self.save(state="staging", bucket=bucket, tag=tag)
        self.api.create_bucket(bucket, visibility="private", exist_ok=False)
        try:
            if self.api.bucket_info(bucket).private is not True:
                raise BootstrapError("HF build context requires a private bucket")
            self.progress("stage", f"hf://buckets/{bucket}")
            self.api.batch_bucket_files(bucket, add=[(archive, "context.tar.gz")])
            self.execute("build", deadline, **_build_args(bucket, container.repo_id, tag))
        finally:
            try:
                self.api.delete_bucket(bucket)
            except Exception:
                self.save(cleanup_pending=True)
                logger.warning("Remove temporary HF bucket %s after checking the job", bucket)
        # Use a unique tag per launch. Only the registry can supply the digest.
        return container.resolve(tag)


def _check_previous_runs(slot: Path) -> None:
    # A lost response may still have started paid work. Never guess that it failed.
    for path in slot.glob("hf-*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("state") in {
            "submitting",
            "running",
            "cancellation_requested",
            "build_completed",
            "smoke_completed",
        }:
            raise BootstrapError(f"Check the previous HF Job in {path} before using --force")


def build_on_hf(
    repo: RepoSpec, spec: BootstrapSpec, auth: AuthSpec, *, force: bool, on_phase
) -> BootstrapResult:
    """Native HF Jobs build. The controller never receives or runs an image."""
    worker_backend("hf-jobs")
    path = spec.user_dockerfile
    if path is None or not path.is_file():
        raise BootstrapError("HF Jobs needs a trusted Dockerfile on the controller")
    recipe = path.read_bytes()
    if not recipe.strip():
        raise BootstrapError("The build Dockerfile is empty")
    token = resolve_hf_token(auth)
    if not token:
        raise BootstrapError("HF Jobs requires HF_TOKEN or hf auth login")
    api = HfApi(token=token, endpoint="https://huggingface.co")
    receipt: Path | None = None
    try:
        namespace = spec.hf_namespace or api.whoami()["name"]
        target = container_id(spec.image_registry)
        if not target:
            slug = slugify_repo(*repo.owner_name)[:96].rstrip("-")
            target = f"{namespace.lower()}/{slug}"
        container = ContainerRepo(target, token)
        with tempfile.TemporaryDirectory(prefix="r2e-hf-build-") as tmp:
            checkout = Path(tmp) / "source"
            _shallow_clone_at_ref(repo.url, repo.ref, resolve_repo_token(repo, auth), checkout)
            sha = _resolve_head_sha(checkout)
            owner_name = "/".join(repo.owner_name)
            language = (
                LanguageHint(spec.languages_hint[0])
                if spec.languages_hint
                else detect_language(checkout)
            )
            options = {
                "language": language.value,
                "provider": "hf-jobs",
                "builder": BUILDER,
                "container": target,
                "namespace": namespace,
                "flavor": spec.hf_flavor or "cpu-basic",
                "dockerfile": hashlib.sha256(recipe).hexdigest(),
                "smoke": spec.smoke_command,
                "commit": sha,
            }
            identity = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()
            slot = cache.cache_key(owner_name, sha, spec.cache_dir, options=options)
            slot.mkdir(parents=True, exist_ok=True)
            receipt = slot / f"hf-{uuid.uuid4().hex[:16]}.json"
            with (slot / "hf.lock").open("a+b") as lock:
                lock_file(lock)
                visibility = container.visibility(
                    create_private=True if spec.image_registry is None else None
                )
                if visibility == "public" and (not spec.image_registry or repo.access != "public"):
                    raise BootstrapError(
                        "Use a private HF container or explicitly select a public target and --access public"
                    )
                if not force:
                    cached = cache.load(owner_name, sha, spec.cache_dir, options=options)
                    if (
                        cached
                        and cached.ref == sha
                        and cached.extra.get("provider") == "hf-jobs"
                        and cached.extra.get("identity") == identity
                        and container.resolve(cached.image_digest) == cached.image_digest
                    ):
                        return cached
                    _check_previous_runs(slot)
                if not container.check(fast=False).can_write:
                    raise BootstrapError(
                        f"Cannot verify write access to {target}. Check HF container permissions."
                    )
                run = _Run(api, receipt, namespace, options["flavor"], on_phase)
                tag = f"{HF_REGISTRY}/{target}:{sha[:12]}-{receipt.stem}"
                archive = Path(tmp) / "context.tar.gz"
                _archive(checkout, recipe, archive)
                started = time.monotonic()
                deadline = started + spec.max_seconds
                digest = run.build(archive, container, tag, deadline)
                run.save(digest=digest)
                if spec.smoke_command:
                    run.execute(
                        "smoke",
                        deadline,
                        image=digest,
                        command=["/bin/sh", "-ec", spec.smoke_command],
                    )
                result = BootstrapResult(
                    image_tag=tag,
                    image_digest=digest,
                    language=language,
                    repo=owner_name,
                    ref=sha,
                    rebuild_cmds=[],
                    test_cmds=[],
                    smoke_passed=bool(spec.smoke_command),
                    verify_passed=bool(spec.smoke_command),
                    verify_detail="HF smoke job passed"
                    if spec.smoke_command
                    else "No smoke test requested",
                    iterations=0,
                    llm_provider="none",
                    pushed_to_registry=True,
                    build_time_sec=round(time.monotonic() - started, 2),
                    extra={
                        "provider": "hf-jobs",
                        "identity": identity,
                        "receipt": receipt.name,
                        "build_job": run.record["build_job"],
                        "smoke_job": run.record.get("smoke_job"),
                    },
                )
                cache.save(result, spec.cache_dir, options=options)
                run.save(state="completed")
                return result
    except BootstrapError:
        raise
    except PushError as exc:
        raise BootstrapError(str(exc)) from exc
    except Exception as exc:
        # SDK response bodies and logs may contain private build text or credentials.
        hint = f" Check {receipt} before retrying." if receipt and receipt.exists() else ""
        raise BootstrapError(f"HF Jobs bootstrap failed ({type(exc).__name__}).{hint}") from None
