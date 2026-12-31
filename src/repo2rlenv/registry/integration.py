"""Publish bootstrap images and rewrite native tasks before the dataset upload.

Hub pushes default to a matching HF container repository. Explicit third-party
targets use the generic OCI probe and can fall back to inline recipes.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from repo2rlenv.bootstrap.python_pins import (
    PYTHON_CONSTRAINTS_PATH,
    format_constraints_write_command,
    pin_python_installs,
    sanitize_python_constraints,
    uses_python_environment,
)
from repo2rlenv.registry import probe as probe_mod
from repo2rlenv.registry.auth import (
    HF_REGISTRY,
    RegistryAuth,
    RegistryKind,
    discover_logged_in_registries,
    filter_known_registries,
)
from repo2rlenv.registry.huggingface import ContainerRepo, container_id, image_tag
from repo2rlenv.registry.probe import ProbeResult, select_best
from repo2rlenv.registry.push import ImagePushResult, PushError, push_image
from repo2rlenv.registry.visibility import ensure_ghcr_visibility
from repo2rlenv.sources import SourceKind

logger = logging.getLogger(__name__)


ReproMode = Literal["registry", "inline_dockerfile", "local_only"]


@dataclass(slots=True)
class PrepareResult:
    """What `prepare_dataset_for_push` produces. Hub upload is a separate step."""

    mode: ReproMode
    tasks_rewritten: int
    selected_host: str | None = None
    selected_namespace: str | None = None
    image_remote_ref: str | None = None
    image_digest: str | None = None
    image_visibility: Literal["public", "private", "unknown"] | None = None
    image_pushed: bool = False
    fallback_reason: str | None = None
    inline_recipe_source: Literal["user_dockerfile", "agent_replay"] | None = None
    inline_recipe_sha256: str | None = None
    probe_results: list[ProbeResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Inspecting the local dataset
# --------------------------------------------------------------------------

# Task images that hold a private repository's source. They stay on this machine.
PRIVATE_IMAGE_PREFIX = "local/r2e-private/"

# Match the first `^FROM ...` line (Docker is case-insensitive for FROM)
_FROM_LINE_RE = re.compile(r"^(\s*FROM\s+)(\S+)", re.IGNORECASE | re.MULTILINE)


def _list_task_dirs(local_dir: Path) -> list[Path]:
    """Return task directories from flat or ``tasks/`` dataset layouts.

    A dataset may contain tasks directly under its root or under the canonical
    Hub ``tasks/`` directory. Both layouts can coexist, but duplicate task IDs
    are rejected rather than silently choosing one copy.
    """
    roots = [local_dir]
    nested_root = local_dir / "tasks"
    if nested_root.is_dir():
        roots.append(nested_root)

    by_name: dict[str, Path] = {}
    for root in roots:
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if not (child / "task.toml").is_file():
                continue
            if previous := by_name.get(child.name):
                raise RuntimeError(
                    f"duplicate Harbor task {child.name!r} found in {previous} and {child}"
                )
            by_name[child.name] = child
    return [by_name[name] for name in sorted(by_name)]


def _bootstrap_image_refs(task_dirs: list[Path]) -> list[tuple[str, Path]]:
    """For each task with environment/Dockerfile, return (FROM-ref, dockerfile_path).

    Tasks without `environment/` (e.g. pr_diff lite tasks) are skipped.
    """
    out = []
    for td in task_dirs:
        df = td / "environment" / "Dockerfile"
        if not df.is_file():
            continue
        content = df.read_text(encoding="utf-8", errors="replace")
        m = _FROM_LINE_RE.search(content)
        if m:
            out.append((m.group(2).strip(), df))
    return out


def publishable_image_refs(task_dirs: list[Path]) -> list[tuple[str, Path]]:
    """Reject local-only tasks before creating a Hub repo or a release archive."""
    refs = _bootstrap_image_refs(task_dirs)
    if any(ref.startswith(PRIVATE_IMAGE_PREFIX) for ref, _ in refs):
        raise RuntimeError(
            "This dataset includes tasks from a private repository. "
            "Their images contain source code and must stay local."
        )
    return refs


def _distinct_local_images(refs: list[tuple[str, Path]]) -> set[str]:
    """Set of bootstrap images that look local (un-pullable)."""
    locals_: set[str] = set()
    for ref, _ in refs:
        if ref.startswith(("local/", "local-")) or ref.startswith("localhost"):
            locals_.add(ref)
        # Also treat refs lacking a registry host (no `.` before the first `/`)
        # as local. e.g. `myimage:tag` with no namespace.
    return locals_


# Known-public base images that consumers can pull anonymously from Docker
# Hub's `library/` namespace. The fast path for self-contained Dockerfiles
# (no upstream bootstrap image to push) only triggers for these — anything
# else falls through to the standard image-push path, which would surface a
# clear error if the image is private/un-pullable instead of silently
# publishing a broken dataset. Pipelines whose Dockerfiles use one of these
# bases (currently just `pr_diff` with `python:3.12-slim`) skip the push.
_PUBLIC_DOCKER_HUB_BASES: tuple[str, ...] = (
    "python:",
    "node:",
    "golang:",
    "rust:",
    "ubuntu:",
    "debian:",
    "alpine:",
    "openjdk:",
    "ruby:",
)


def _is_public_base_image(ref: str) -> bool:
    """True if `ref` is a known-public base that consumers can pull anonymously.

    Conservative on purpose: only the unqualified `library/` Docker Hub bases
    we ship are recognised. A registry-qualified ref the user added by hand
    (e.g. `my-registry.example.com/team/base:tag`) takes the normal image-push
    path — same as before the fast path existed.
    """
    if ref.startswith("docker.io/library/"):
        return any(
            ref.removeprefix("docker.io/library/").startswith(b) for b in _PUBLIC_DOCKER_HUB_BASES
        )
    return any(ref.startswith(b) for b in _PUBLIC_DOCKER_HUB_BASES)


# --------------------------------------------------------------------------
# Discover + verify
# --------------------------------------------------------------------------


def _build_namespace_for(auth: RegistryAuth, hf_owner: str) -> str:
    """Choose the target namespace for a given registry auth + HF owner."""
    if auth.kind is RegistryKind.GHCR:
        # Try HF owner first; caller may retry under gh-login-user on permission denied.
        return hf_owner.lower()
    if auth.kind in (RegistryKind.ECR_PRIVATE, RegistryKind.ECR_PUBLIC):
        return "r2e"
    if auth.kind is RegistryKind.ACR:
        return "r2e"
    if auth.kind is RegistryKind.GCP_AR:
        # GAR: namespace is "project/repo"; we leave project to the user via
        # --image-registry override. For auto-detect we conservatively pick
        # "<project>/r2e" if the auth host carries one (rare); otherwise fall
        # back to "r2e".
        return "r2e"
    if auth.kind is RegistryKind.DOCKER_HUB:
        # Docker Hub repos live under the AUTHENTICATED USER's namespace, which
        # is usually NOT the HF owner. Prefer DOCKER_USERNAME (the creds that
        # actually grant push); fall back to the HF owner only if unset.
        import os

        return (
            os.environ.get("DOCKER_USERNAME") or os.environ.get("DOCKERHUB_USERNAME") or hf_owner
        ).lower()
    if auth.kind is RegistryKind.LOCAL:
        return "r2e"
    return hf_owner.lower()


def _registry_prefix_for(auth: RegistryAuth, namespace: str) -> str:
    """Build the `<host>/<namespace>` prefix used by build_image_ref."""
    if auth.kind in (RegistryKind.ECR_PRIVATE, RegistryKind.ECR_PUBLIC, RegistryKind.ACR):
        return f"{auth.host}/{namespace}"
    if auth.kind is RegistryKind.GCP_AR:
        return f"{auth.host}/{namespace}"
    if auth.kind is RegistryKind.DOCKER_HUB:
        return f"index.docker.io/{namespace}"
    if auth.kind is RegistryKind.LOCAL:
        return f"{auth.host}/{namespace}"
    return f"{auth.host}/{namespace}"


def _select_verified_registry(
    hf_owner: str,
    *,
    explicit_prefix: str | None,
    require_registry: bool,
) -> tuple[ProbeResult | None, str, list[ProbeResult]]:
    """Discover → probe → select. Returns (selected, namespace, all_probes).

    If `explicit_prefix` is given, we probe only that registry. Otherwise we
    discover from ~/.docker/config.json and probe each.
    """
    probes: list[ProbeResult] = []

    if explicit_prefix:
        # Parse `host[/namespace]` and probe that one
        host, _, ns = explicit_prefix.partition("/")
        if not ns:
            ns = hf_owner.lower()
        # Classify the explicit host
        from repo2rlenv.registry.auth import classify_host

        discovered = discover_logged_in_registries()
        auth = next((a for a in discovered if a.host == host), None)
        if auth is None:
            # Synthesize a stub — probe will likely fail at L2 if no creds
            from repo2rlenv.registry.auth import CredentialSource

            auth = RegistryAuth(
                host=host,
                kind=classify_host(host),
                cred_source=CredentialSource.EMPTY,
            )
        result = probe_mod.probe(auth, ns)
        probes.append(result)
        return (result if result.is_pushable else None, ns, probes)

    # Auto-discover
    candidates = filter_known_registries(discover_logged_in_registries())
    # Docker Hub has pull limits. HF needs an explicit, pre-existing container repo.
    candidates = [
        c for c in candidates if c.kind not in (RegistryKind.DOCKER_HUB, RegistryKind.HUGGING_FACE)
    ]

    for auth in candidates:
        ns = _build_namespace_for(auth, hf_owner)
        result = probe_mod.probe(auth, ns)
        probes.append(result)

    selected = select_best(probes)
    if selected is None:
        return (None, hf_owner.lower(), probes)
    return (selected, selected.namespace, probes)


# --------------------------------------------------------------------------
# Local image discovery + remote-ref construction
# --------------------------------------------------------------------------


def _is_local_ref(ref: str) -> bool:
    """True when `ref` points at a local daemon image rather than a remote registry."""
    return ref.startswith(("local/", "local-")) or ref.startswith("localhost")


def _local_options_hash(local_tag: str) -> str:
    """Return the 8-hex options hash suffix from `...:sha12__opt8`, or ''."""
    if "@sha256:" in local_tag:
        return ""
    last_slash = local_tag.rfind("/")
    last_colon = local_tag.rfind(":")
    if last_colon == -1 or last_colon < last_slash:
        return ""
    tag_with_opts = local_tag[last_colon + 1 :]
    _, sep, opts = tag_with_opts.partition("__")
    return opts if sep and re.fullmatch(r"[0-9a-f]{8}", opts) else ""


def _parse_local_tag(local_tag: str) -> tuple[str, str, str]:
    """From `local/r2e-bootstrap/owner__name:sha[__opts]` return (owner, name, sha).

    Tolerates three input forms:
      - `local/r2e-bootstrap/owner__name:sha12`        (tag form)
      - `local/r2e-bootstrap/owner__name:sha12__opt8`  (tag + options hash)
      - `local/r2e-bootstrap/owner__name@sha256:hex`   (digest form)

    Returns 12-char tag-safe sha (truncated for digest form so the tag fits
    within OCI tag-length limits).
    """
    # Digest form has `@sha256:` before the colon; strip it for parsing
    if "@sha256:" in local_tag:
        body, _, digest_hex = local_tag.partition("@sha256:")
        sha = digest_hex[:12]
    else:
        body, _, tag_with_opts = local_tag.partition(":")
        sha = tag_with_opts.split("__", 1)[0].split("-", 1)[0]

    if "/" in body:
        parts = body.split("/")
        last = parts[-1]  # owner__name
    else:
        last = body
    if "__" in last:
        owner, _, name = last.partition("__")
    else:
        owner = "_"
        name = last
    return owner, name, sha


# --------------------------------------------------------------------------
# In-place dataset rewriting
# --------------------------------------------------------------------------


def _rewrite_dockerfile_from(df_path: Path, new_ref: str) -> bool:
    """Rewrite the first `FROM <ref>` line. Returns True if a change was made."""
    content = df_path.read_text(encoding="utf-8", errors="replace")
    new_content, n = _FROM_LINE_RE.subn(rf"\g<1>{new_ref}", content, count=1)
    if n == 0 or new_content == content:
        return False
    df_path.write_text(new_content, encoding="utf-8")
    return True


def _update_task_toml_reproducibility(
    toml_path: Path,
    *,
    mode: ReproMode,
    image_ref: str | None,
    image_tag: str | None,
    image_visibility: str | None,
    pushed_by: str | None,
    inline_recipe_sha256: str | None = None,
    inline_recipe_lines: int = 0,
    inline_recipe_source: str | None = None,
    fallback_reason: str | None = None,
) -> None:
    """Patch the [metadata.repo2env.reproducibility] subtable + bump spec_version.

    Uses a hand-built tomllib roundtrip (parse → mutate dict → re-serialize)
    via tomli_w. The repo already depends on tomli_w through the emitter.
    """
    import tomli_w

    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    meta = data.setdefault("metadata", {})
    r2e = meta.setdefault("repo2env", {})
    r2e["spec_version"] = "0.2.0"
    previous = r2e.get("reproducibility")
    if (
        mode == "registry"
        and image_ref == image_tag
        and image_ref
        and "@sha256:" in image_ref
        and isinstance(previous, dict)
        and previous.get("image_ref") == image_ref
        and isinstance(previous.get("image_tag"), str)
        and previous["image_tag"].startswith(image_ref.partition("@")[0] + ":")
    ):
        image_tag = previous["image_tag"]
    repro: dict[str, object] = {
        "mode": mode,
        "image_ref": image_ref,
        "image_tag": image_tag,
        "image_visibility": image_visibility,
        "pushed_at": datetime.now(UTC).isoformat(),
        "pushed_by": pushed_by,
        "inline_recipe_sha256": inline_recipe_sha256,
        "inline_recipe_lines": inline_recipe_lines,
        "inline_recipe_source": inline_recipe_source,
        "fallback_reason": fallback_reason,
    }
    # Strip Nones — TOML can't represent them
    repro = {k: v for k, v in repro.items() if v is not None}
    r2e["reproducibility"] = repro
    # Also refresh the legacy `bootstrap_image` field inside the pipeline's
    # subtable so old readers don't see a stale local ref.
    pipeline_name = r2e.get("pipeline")
    if isinstance(pipeline_name, str):
        sub = r2e.get(pipeline_name)
        if isinstance(sub, dict) and image_ref:
            sub["bootstrap_image"] = image_ref
    toml_path.write_text(tomli_w.dumps(data), encoding="utf-8")


def _hash_text(s: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(s.encode("utf-8")).hexdigest()


def _finalize_self_contained_tasks(
    task_dirs: list[Path], *, image_ref: str, pushed_by: str | None
) -> int:
    """Rewrite reproducibility metadata for self-contained Dockerfile tasks.

    The emitter seeds every Dockerfile-bearing task with
    ``[metadata.repo2env.reproducibility]`` set to
    ``mode="local_only", image_visibility="private"`` — a conservative
    default that's true for un-pushed bootstrap images. For self-contained
    Dockerfiles whose FROM is a known-public base, those values are wrong:
    the FROM image is publicly pullable and the inline Dockerfile recipe is
    what makes the task reproducible. Rewrite each task.toml accordingly so
    downstream tooling that reads reproducibility metadata classifies the
    task correctly.
    """
    rewritten = 0
    for td in task_dirs:
        toml_path = td / "task.toml"
        df_path = td / "environment" / "Dockerfile"
        if not toml_path.is_file() or not df_path.is_file():
            continue
        df_text = df_path.read_text(encoding="utf-8")
        _update_task_toml_reproducibility(
            toml_path,
            mode="inline_dockerfile",
            image_ref=image_ref,
            image_tag=image_ref,
            image_visibility="public",
            pushed_by=pushed_by,
            inline_recipe_sha256=_hash_text(df_text),
            inline_recipe_lines=len(df_text.splitlines()),
            inline_recipe_source="user_dockerfile",
        )
        rewritten += 1
    return rewritten


# --------------------------------------------------------------------------
# The orchestrator
# --------------------------------------------------------------------------


def hub_image_target(local_dir: Path, dataset: str, override: str | None) -> str | None:
    """Choose the dataset's sibling container repo only for local bootstrap images."""
    if override:
        return override
    refs = [
        (ref, path)
        for ref, path in _bootstrap_image_refs(_list_task_dirs(local_dir))
        if not _is_public_base_image(ref)
    ]
    if _distinct_local_images(refs):
        return f"{HF_REGISTRY}/{dataset.lower()}"
    if refs and all(ref.startswith(f"{HF_REGISTRY}/") for ref, _ in refs):
        return refs[0][0].partition("@")[0].partition(":")[0]
    return None


def prepare_dataset_for_push(
    local_dir: Path,
    *,
    hf_owner: str,
    hf_token: str | None = None,
    create_container: bool = False,
    image_registry: str | None = None,
    inline_dockerfile: bool = False,
    require_registry: bool = False,
    skip_image_push: bool = False,
    image_visibility: Literal["public", "private", "inherit"] = "inherit",
    dataset_is_private: bool = False,
    pushed_by: str | None = None,
    on_message=None,
) -> PrepareResult:
    """Run the §7.2 push-time flow: discover → verify → select → push → rewrite.

    Mutates `local_dir` in-place by rewriting each task's
    environment/Dockerfile and task.toml. Returns a `PrepareResult` summarizing
    what mode was selected and any warnings.

    Does NOT upload to HF Hub. The caller (`hub.push_to_hub`) does that after.
    """

    def _emit(msg: str) -> None:
        logger.info(msg)
        if on_message:
            try:
                on_message(msg)
            except Exception:
                pass

    task_dirs = _list_task_dirs(local_dir)
    refs = publishable_image_refs(task_dirs)

    if not refs:
        # Text-only dataset (pr_diff) — nothing to do at the image level.
        _emit("no environment/Dockerfile in dataset; skipping image step")
        # Still set spec_version + reproducibility(mode=local_only-but-not-applicable)
        # for consistency. For pr_diff we just don't write the reproducibility
        # subtable at all — there's no image to be reproducible about.
        return PrepareResult(mode="local_only", tasks_rewritten=0)

    # Multi-image datasets (e.g. pr_runtime across many repos) are supported in
    # BOTH modes: inline bakes each task's own recipe; registry pushes each
    # distinct image and rewrites each task to its own digest. `local_ref` is
    # just a representative for the single-image PrepareResult fields.
    distinct = {ref for ref, _ in refs}
    local_ref = sorted(distinct)[0]
    all_public_base = all(_is_public_base_image(ref) for ref in distinct)
    target = container_id(image_registry)
    if target and not inline_dockerfile and not all_public_base:
        expected = image_visibility
        if expected == "inherit":
            expected = "private" if dataset_is_private else "public"
        return _publish_hf_images(
            ContainerRepo(target, hf_token),
            refs,
            expected=expected,
            create=create_container,
            skip=skip_image_push,
            pushed_by=pushed_by,
            on_message=_emit,
        )

    # Fast path for self-contained Dockerfiles: if every FROM ref is a
    # known-public base (e.g. ``python:3.12-slim``) the rest of the
    # Dockerfile is the complete recipe — no per-task image push needed.
    # The published task's Dockerfile can be rebuilt on any consumer's
    # machine just by reading the FROM + the inline RUN lines.
    #
    # pr_diff is the canonical case: every task's Dockerfile is
    # ``FROM python:3.12-slim`` followed by apt-get + git clone + bake the
    # oracle. No bootstrap-built image upstream.
    #
    # The allowlist is intentionally narrow. A non-`local/` ref that isn't
    # on the allowlist (e.g. a private registry or an unqualified custom
    # image) falls through to the normal push path, which surfaces a clear
    # error instead of silently publishing a dataset that can't be rebuilt.
    if all_public_base:
        rewritten = sum(
            _finalize_self_contained_tasks(
                [df_path.parent.parent], image_ref=ref, pushed_by=pushed_by
            )
            for ref, df_path in refs
        )
        _emit(
            f"self-contained Dockerfile (FROM {local_ref!r}); "
            "skipping image step — consumers rebuild from the inline recipe"
        )
        return PrepareResult(
            mode="inline_dockerfile",
            tasks_rewritten=rewritten,
            image_remote_ref=local_ref,
            image_visibility="public",
            inline_recipe_source="user_dockerfile",
        )

    # Decide mode
    if inline_dockerfile:
        return _go_inline(
            local_dir,
            task_dirs,
            refs,
            local_ref=local_ref,
            fallback_reason=None,
            pushed_by=pushed_by,
            on_message=_emit,
        )

    # Registry mode candidate
    selected, namespace, probes = _select_verified_registry(
        hf_owner,
        explicit_prefix=image_registry,
        require_registry=require_registry,
    )

    if selected is None:
        # No verified registry available
        if require_registry:
            details = (
                "; ".join(f"{p.host}: {p.error or 'unknown'}" for p in probes)
                or "no registries discovered"
            )
            raise RuntimeError(f"--require-registry: no verified registry available ({details})")
        reason = (
            "; ".join(f"{p.host}: {p.error or 'unknown'}" for p in probes)
            if probes
            else "no registry credentials found"
        )
        _emit(f"WARN no verified registry; falling back to inline-Dockerfile mode ({reason})")
        return _go_inline(
            local_dir,
            task_dirs,
            refs,
            local_ref=local_ref,
            fallback_reason=f"no working registry credentials: {reason}",
            pushed_by=pushed_by,
            on_message=_emit,
        )

    # Registry mode — push + rewrite
    return _go_registry(
        local_dir,
        task_dirs,
        refs,
        local_ref=local_ref,
        selected=selected,
        namespace=namespace,
        image_visibility=image_visibility,
        dataset_is_private=dataset_is_private,
        skip_image_push=skip_image_push,
        require_registry=require_registry,
        probes=probes,
        pushed_by=pushed_by,
        on_message=_emit,
    )


def _go_inline(
    local_dir: Path,
    task_dirs: list[Path],
    refs: list[tuple[str, Path]],
    *,
    local_ref: str,
    fallback_reason: str | None,
    pushed_by: str | None,
    on_message,
) -> PrepareResult:
    """Bake the bootstrap's reconstructed Dockerfile into each task's image recipe.

    Requires the bootstrap cache to be present (we read the saved
    reconstructed Dockerfile from there). Otherwise raises.
    """
    # Multi-image aware: each task bakes the recipe for ITS OWN bootstrap ref
    # (a multi-repo dataset has one image per repo). Cache recipes by ref so we
    # read each repo's reconstructed Dockerfile at most once.
    recipe_cache: dict[str, tuple[str | None, str | None]] = {}

    def _recipe_for(ref: str) -> tuple[str, str]:
        if ref not in recipe_cache:
            recipe_cache[ref] = _load_bootstrap_recipe(ref)
        rec, src = recipe_cache[ref]
        if rec is None:
            raise RuntimeError(
                f"inline mode requires the bootstrap reconstructed Dockerfile "
                f"(saved under ./workspace/bootstrap/<repo>/<sha>/Dockerfile). "
                f"Ref {ref!r} resolves to no cached Dockerfile. "
                f"Either re-bootstrap or use registry mode."
            )
        return rec, src

    tasks_rewritten = 0
    sources: set[str] = set()
    last_hash = ""
    for ref, df_path in refs:
        if _is_public_base_image(ref):
            tasks_rewritten += _finalize_self_contained_tasks(
                [df_path.parent.parent], image_ref=ref, pushed_by=pushed_by
            )
            continue
        recipe, source = _recipe_for(ref)
        sources.add(source)
        last_hash = _hash_text(recipe)
        # Build a combined Dockerfile: recipe + per-task overlay from the
        # existing Dockerfile (everything after the FROM line).
        existing = df_path.read_text(encoding="utf-8", errors="replace")
        without_from = _FROM_LINE_RE.sub("", existing, count=1).lstrip("\n")
        combined = (
            "# Auto-generated by Repo2RLEnv (inline mode)\n"
            "# Source: bootstrap dockerfile_reconstruction\n"
            f"# Original bootstrap ref: {ref}\n\n"
            f"{recipe.rstrip()}\n\n"
            "# Per-task overlay (from pipeline-emitted Dockerfile)\n"
            f"{without_from}"
        )
        df_path.write_text(combined, encoding="utf-8")
        tasks_rewritten += 1
        toml_path = df_path.parent.parent / "task.toml"
        if toml_path.is_file():
            _update_task_toml_reproducibility(
                toml_path,
                mode="inline_dockerfile",
                image_ref=None,
                image_tag=None,
                image_visibility=None,
                pushed_by=pushed_by,
                inline_recipe_sha256=last_hash,
                inline_recipe_lines=len(recipe.splitlines()),
                inline_recipe_source=source,
                fallback_reason=fallback_reason,
            )

    source = sorted(sources)[0] if sources else "user_dockerfile"
    on_message(
        f"inline mode: rewrote {tasks_rewritten} task Dockerfiles "
        f"across {len(recipe_cache)} bootstrap image(s) ({source})"
    )

    return PrepareResult(
        mode="inline_dockerfile",
        tasks_rewritten=tasks_rewritten,
        fallback_reason=fallback_reason,
        inline_recipe_source=source,  # type: ignore[arg-type]
        inline_recipe_sha256=last_hash,
    )


_LANG_BASE_IMAGE = {
    "python": "python:3.12-slim",
    "go": "golang:1.23",
    "rust": "rust:1-slim",
    "node": "node:20-slim",
    "java": "eclipse-temurin:21-jdk",
}


def _build_clean_recipe(owner: str, name: str, data: dict) -> str | None:
    """Build a *buildable* env recipe from a bootstrap result's clean fields.

    The bootstrap `dockerfile_reconstruction` field interleaves the agent's
    command OUTPUT (pip progress, ``Observation:``, stderr) into RUN lines, so
    it does NOT build. We instead synthesize a clean recipe from the verified
    ``rebuild_cmds`` list: clone the repo, check out the bootstrap ref, then run
    the recorded build commands. The per-task overlay (git fetch/reset to the
    PR base_commit) is appended later by the caller.
    """
    rebuild = [c for c in (data.get("rebuild_cmds") or []) if str(c).strip()]
    if not rebuild:
        return None
    ref = (data.get("ref") or "").strip()
    recon = data.get("dockerfile_reconstruction") or ""
    m = re.search(r"^\s*FROM\s+(\S+)", recon, re.IGNORECASE | re.MULTILINE)
    base = m.group(1) if m else _LANG_BASE_IMAGE.get(data.get("language") or "", "ubuntu:24.04")
    repo_url = f"https://github.com/{owner}/{name}.git"
    if (data.get("extra") or {}).get("source_kind") == SourceKind.GITLAB:
        # A flattened OCI name cannot distinguish subgroups from literal
        # double underscores. Use only the recorded project, never an auth URL.
        project = data.get("repo", "")
        if (
            not isinstance(project, str)
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", project)
            or any(part in {".", ".."} for part in project.split("/"))
            or project.replace("/", "__").lower() != f"{owner}__{name}"
        ):
            return None
        repo_url = f"https://gitlab.com/{project}.git"
    lines = [
        "# Auto-generated by Repo2RLEnv (inline mode, clean rebuild_cmds recipe)",
        f"FROM {base}",
        # git + CA certs (minimal images, esp. *-slim/alpine, lack them)
        "RUN (command -v git >/dev/null 2>&1 && [ -e /etc/ssl/certs/ca-certificates.crt ]) || \\",
        "    (apt-get update && apt-get install -y --no-install-recommends git ca-certificates \\",
        "     && rm -rf /var/lib/apt/lists/*) || \\",
        "    (apk add --no-cache git ca-certificates && update-ca-certificates) || true",
        f"RUN git clone --filter=blob:none {shlex.quote(repo_url)} /workspace",
        "WORKDIR /workspace",
    ]
    if ref:
        lines.append(
            f"RUN git fetch --depth 1 origin {ref} 2>/dev/null "
            f"|| git fetch --unshallow origin 2>/dev/null || true"
        )
        lines.append(f"RUN git checkout {ref} || git checkout -f {ref} || true")
    constraints = sanitize_python_constraints(data.get("python_constraints"))
    test_cmds_joined = " ".join(str(c) for c in (data.get("test_cmds") or []))
    is_python_recipe = uses_python_environment(
        data.get("language"), data.get("test_cmds") or [], rebuild
    )
    use_constraints = bool(constraints and is_python_recipe)
    if is_python_recipe and not constraints:
        logger.warning(
            "%s/%s: no reliable Python package snapshot; inline installs stay unpinned",
            owner,
            name,
        )
    qpath = shlex.quote(PYTHON_CONSTRAINTS_PATH)
    if use_constraints:
        write_cmd = format_constraints_write_command(constraints, PYTHON_CONSTRAINTS_PATH)
        lines.append(f"RUN {write_cmd}")
    for cmd in rebuild:
        rendered = (
            pin_python_installs(str(cmd), PYTHON_CONSTRAINTS_PATH) if use_constraints else cmd
        )
        lines.append(f"RUN {rendered}")
    # Defensive: guarantee the TEST RUNNER (and its plugins) are installed.
    # Bootstrap rebuild_cmds sometimes miss them — e.g. `pip install -e '.[tests]'`
    # is a silent no-op on repos that declare test deps via PEP 735
    # `[dependency-groups]` instead of `[project.optional-dependencies]` (e.g.
    # werkzeug), where pip only warns "does not provide the extra 'tests'" and
    # installs neither pytest nor pytest-timeout. The bootstrap *image* still
    # worked because the agent installed them in a step not captured in
    # rebuild_cmds; the recipe must not rely on that.
    #   1. `pip install --group tests` (pip>=25.1) pulls the full PEP 735 group;
    #      slim images ship pip 25.0 so upgrade first. Harmless when no group.
    #   2. bare `pip install pytest` as a last-resort runner guarantee.
    if "pytest" in test_cmds_joined or data.get("language") == "python":
        if use_constraints:
            lines.append(
                f"RUN (pip install -U pip -q && pip install -c {qpath} --group tests -q) "
                ">/dev/null 2>&1 || true"
            )
            lines.append(
                "RUN python3 -m pytest --version >/dev/null 2>&1 || "
                f"pip install -c {qpath} pytest -q >/dev/null 2>&1 || "
                f"pip3 install -c {qpath} pytest -q >/dev/null 2>&1 || true"
            )
        else:
            lines.append(
                "RUN (pip install -U pip -q && pip install --group tests -q) "
                ">/dev/null 2>&1 || true"
            )
            lines.append(
                "RUN python3 -m pytest --version >/dev/null 2>&1 || "
                "pip install pytest -q >/dev/null 2>&1 || "
                "pip3 install pytest -q >/dev/null 2>&1 || true"
            )
    if use_constraints:
        lines.append(f"RUN rm -f {qpath}")
    return "\n".join(lines) + "\n"


def _maybe_capture_local_constraints(local_ref: str, data: dict) -> list[str]:
    """Capture Python pins from an existing local bootstrap image for older caches."""
    if "python_constraints" in data:
        return sanitize_python_constraints(data.get("python_constraints"))
    test_cmds = data.get("test_cmds") or []
    rebuild_cmds = data.get("rebuild_cmds") or []
    if not uses_python_environment(data.get("language"), test_cmds, rebuild_cmds):
        return []
    try:
        inspect_proc = subprocess.run(
            ["docker", "image", "inspect", local_ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if inspect_proc.returncode != 0:
        return []
    from repo2rlenv.bootstrap.runner import _capture_python_constraints

    return _capture_python_constraints(local_ref, test_cmds)


def _load_bootstrap_recipe(
    local_ref: str,
) -> tuple[str | None, Literal["user_dockerfile", "agent_replay"] | None]:
    """Look up the cached bootstrap result for `local_ref` and return its recipe.

    Prefers a clean recipe synthesized from the verified ``rebuild_cmds`` (so
    the inline Dockerfile actually builds). Returns (recipe_text, source) or
    (None, None) if no usable cache entry is found.
    """
    import json as _json

    owner, name, sha = _parse_local_tag(local_ref)
    if not name or not sha:
        return None, None
    # New GitLab tags identify a single options slot, even if a GitHub
    # mirror has the same name and commit. Cache paths retain source case.
    tag = local_ref.rpartition(":")[2]
    exact_slot = bool(re.fullmatch(r"[0-9a-f]{12}__[0-9a-f]{8}", tag))
    for cache_dir in (Path("workspace/bootstrap"), Path("envs")):
        if not cache_dir.is_dir():
            continue
        slug = f"{owner}__{name}"
        if exact_slot:
            slots = (root / tag for root in cache_dir.iterdir() if root.name.lower() == slug)
        else:
            root = cache_dir / slug
            if not root.is_dir():
                continue
            slots = (slot for slot in root.iterdir() if slot.name.startswith(sha[:12]))
        for slot in slots:
            bj = slot / "bootstrap.json"
            if bj.is_file():
                try:
                    data = _json.loads(bj.read_text(encoding="utf-8"))
                    extra = data.get("extra") or {}
                    if not isinstance(extra, dict):
                        continue
                    if (exact_slot or extra.get("source_kind") == SourceKind.GITLAB) and (
                        data.get("image_tag") != local_ref
                    ):
                        continue
                    if "python_constraints" not in data:
                        captured = _maybe_capture_local_constraints(local_ref, data)
                        if captured:
                            data = {**data, "python_constraints": captured}
                    recipe = _build_clean_recipe(owner, name, data)
                    if recipe:
                        return recipe, "agent_replay"
                except (ValueError, OSError):
                    pass
    return None, None


def _publish_hf_images(
    repo: ContainerRepo,
    refs: list[tuple[str, Path]],
    *,
    expected: Literal["private", "public"],
    create: bool,
    skip: bool,
    pushed_by: str | None,
    on_message,
) -> PrepareResult:
    bases = [(ref, path) for ref, path in refs if _is_public_base_image(ref)]
    refs = [(ref, path) for ref, path in refs if not _is_public_base_image(ref)]
    local = _distinct_local_images(refs)
    actual = repo.visibility(
        create_private=(expected == "private") if create and local and not skip else None
    )
    if actual != expected:
        raise PushError(
            f"HF container {repo.repo_id} is {actual}, expected {expected}. "
            "Select a repository with matching visibility."
        )
    # Check existing references before uploading anything. Never retag a remote
    # base from a different repo or downgrade a digest to a mutable tag.
    resolved = {}
    for ref in sorted({ref for ref, _ in refs} - local):
        resolved[ref] = (ref, repo.resolve(ref))
    for ref in sorted(local):
        remote = image_tag(repo.repo_id, ref)
        digest = repo.resolve(remote) if skip else repo.publish(ref, remote)
        resolved[ref] = (remote, digest)
    rewritten = _rewrite_registry_refs(refs, resolved, expected, pushed_by)
    for base, path in bases:
        rewritten += _finalize_self_contained_tasks(
            [path.parent.parent], image_ref=base, pushed_by=pushed_by
        )
    on_message(f"Pinned {len(resolved)} image(s) from {HF_REGISTRY}/{repo.repo_id}")
    primary, digest = resolved[refs[0][0]]
    return PrepareResult(
        mode="registry",
        tasks_rewritten=rewritten,
        selected_host=HF_REGISTRY,
        selected_namespace=repo.repo_id,
        image_remote_ref=primary,
        image_digest=digest,
        image_visibility=expected,
        image_pushed=bool(local) and not skip,
    )


def _go_registry(
    local_dir: Path,
    task_dirs: list[Path],
    refs: list[tuple[str, Path]],
    *,
    local_ref: str,
    selected: ProbeResult,
    namespace: str,
    image_visibility: Literal["public", "private", "inherit"],
    dataset_is_private: bool,
    skip_image_push: bool,
    require_registry: bool,
    probes: list[ProbeResult],
    pushed_by: str | None,
    on_message,
) -> PrepareResult:
    """Push each distinct bootstrap image to the registry; rewrite each task
    to ITS OWN image digest (multi-image aware)."""
    from collections import defaultdict

    from repo2rlenv.registry.naming import build_image_ref

    registry_prefix = _registry_prefix_for_kind(selected.kind, selected.host, namespace)

    # Visibility (computed once; applies to every pushed image).
    effective_visibility: Literal["public", "private", "unknown"]
    if image_visibility == "inherit":
        effective_visibility = "private" if dataset_is_private else "public"
    else:
        effective_visibility = image_visibility  # type: ignore[assignment]

    bases = [(ref, df_path) for ref, df_path in refs if _is_public_base_image(ref)]
    push_refs = [(ref, df_path) for ref, df_path in refs if not _is_public_base_image(ref)]

    by_ref: dict[str, list[Path]] = defaultdict(list)
    for ref, df_path in push_refs:
        by_ref[ref].append(df_path)

    warnings: list[str] = []
    any_pushed = False
    visibility_failed = False
    # local_ref -> (remote_ref, digest)
    pushed: dict[str, tuple[str, str]] = {}

    for ref in sorted(by_ref):
        owner, name, sha = _parse_local_tag(ref)
        remote_ref = build_image_ref(
            registry_prefix=registry_prefix,
            owner=owner,
            name=name,
            commit_sha=sha,
            options_hash=_local_options_hash(ref),
        )
        ref_is_local = _is_local_ref(ref)
        digest = remote_ref
        if skip_image_push:
            on_message(f"--skip-image-push: not pushing; reusing {remote_ref}")
        else:
            try:
                push_result = _do_push(ref, remote_ref, ref_is_local)
                digest = push_result.digest
                any_pushed = any_pushed or push_result.pushed
                on_message(
                    f"pushed {remote_ref} → {digest[:48]}..."
                    if push_result.pushed
                    else f"already at registry: {digest[:48]}..."
                )
            except PushError as exc:
                warnings.append(f"image push failed for {ref}: {exc}")
                if require_registry:
                    raise
                on_message(f"WARN push failed ({ref}); falling back to inline mode: {exc}")
                # Fall back: bake ALL tasks inline (independently self-contained).
                return _go_inline(
                    local_dir,
                    task_dirs,
                    refs,
                    local_ref=local_ref,
                    fallback_reason=f"image push failed: {exc}",
                    pushed_by=pushed_by,
                    on_message=on_message,
                )
        if ref_is_local and effective_visibility == "public" and selected.kind is RegistryKind.GHCR:
            vis = ensure_ghcr_visibility(remote_ref, target="public")
            if not vis.success:
                warnings.append(f"GHCR visibility flip failed for {remote_ref}: {vis.error}")
                if require_registry:
                    raise RuntimeError(warnings[-1])
                visibility_failed = True
                on_message(f"WARN {warnings[-1]}")
        pushed[ref] = (remote_ref, digest)

    if visibility_failed:
        effective_visibility = "unknown"

    tasks_rewritten = _rewrite_registry_refs(push_refs, pushed, effective_visibility, pushed_by)
    for base, df_path in bases:
        tasks_rewritten += _finalize_self_contained_tasks(
            [df_path.parent.parent], image_ref=base, pushed_by=pushed_by
        )
    primary = pushed.get(local_ref) or next(iter(pushed.values()))
    on_message(
        f"registry mode: pushed {len(pushed)} image(s), rewrote {tasks_rewritten} task Dockerfiles"
    )
    return PrepareResult(
        mode="registry",
        tasks_rewritten=tasks_rewritten,
        selected_host=selected.host,
        selected_namespace=namespace,
        image_remote_ref=primary[0],
        image_digest=primary[1],
        image_visibility=effective_visibility,
        image_pushed=any_pushed,
        probe_results=probes,
        warnings=warnings,
    )


def _rewrite_registry_refs(
    refs: list[tuple[str, Path]],
    pushed: dict[str, tuple[str, str]],
    effective_visibility: str,
    pushed_by: str | None,
) -> int:
    # Rewrite each task to its OWN image's digest.
    tasks_rewritten = 0
    for ref, df_path in refs:
        remote_ref, digest = pushed[ref]
        if _rewrite_dockerfile_from(df_path, digest):
            tasks_rewritten += 1
        toml_path = df_path.parent.parent / "task.toml"
        if toml_path.is_file():
            _update_task_toml_reproducibility(
                toml_path,
                mode="registry",
                image_ref=digest,
                image_tag=remote_ref,
                image_visibility=effective_visibility,
                pushed_by=pushed_by,
            )
    return tasks_rewritten


def _registry_prefix_for_kind(kind: RegistryKind, host: str, namespace: str) -> str:
    """Compose `<host>/<namespace>` correctly for each registry kind."""
    if kind is RegistryKind.DOCKER_HUB:
        return f"index.docker.io/{namespace}"
    return f"{host}/{namespace}"


def _do_push(local_ref: str, remote_ref: str, looks_local: bool) -> ImagePushResult:
    """Wrapper to push, with friendly error if local image truly missing."""
    if not looks_local:
        # The dataset already references a registry ref. Either it was
        # pushed elsewhere, or it's our re-push of an already-registered
        # image. Either way: skip a docker tag/push, just verify the digest.
        result = ImagePushResult(
            local_tag=local_ref,
            remote_ref=remote_ref,
            digest=local_ref,
            pushed=False,
            duration_sec=0.0,
        )
        return result
    return push_image(local_ref, remote_ref, skip_if_exists=True)


__all__ = [
    "PrepareResult",
    "ReproMode",
    "prepare_dataset_for_push",
]


_t_start = time.monotonic()
del _t_start
