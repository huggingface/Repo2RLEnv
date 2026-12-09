# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Read pinned historical inventories without production/lease dependencies."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.config import _normalize_mode
from repo2rlenv.pipelines.recipes.programgen.engine.inventory import (
    candidate_bank_record_to_build_candidate,
)


def normalize_candidate(row: dict[str, Any], default_mode: str) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("candidate must be an object")
    # Buildable records wrap the canonical candidate; raw bank rows do not.
    nested = row.get("candidate")
    source = nested if isinstance(nested, dict) and nested.get("full_name") else row
    repo = str(
        source.get("full_name") or source.get("repo_key") or source.get("repo") or ""
    ).strip()
    commit = str(
        source.get("commit_sha")
        or source.get("commit")
        or source.get("ref")
        or row.get("commit")
        or ""
    ).lower()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"candidate {repo} requires a full 40-character commit_sha")
    if not repo or "/" not in repo:
        raise ValueError("candidate requires repo_key/full_name")
    origin = source.get("source_candidate")
    origin = origin if isinstance(origin, dict) else {}
    mode = _normalize_mode(
        row.get("mode")
        or source.get("mode")
        or source.get("mode_hint")
        or row.get("mode_hint")
        or origin.get("mode")
        or origin.get("mode_hint")
        or default_mode
    ).replace("-", "_")
    if source.get("candidate_key") and source.get("owner") and source.get("name"):
        candidate = dict(source)
    else:
        candidate = candidate_bank_record_to_build_candidate(
            {**source, "repo_key": repo, "commit_sha": commit}
        )
    candidate.update(full_name=repo, commit=commit, mode=mode)
    candidate["candidate_key"] = str(source.get("candidate_key") or candidate["candidate_key"])
    candidate["binary"] = source.get("binary") or row.get("binary") or candidate.get("binary")
    candidate["source_candidate"] = source.get("source_candidate") or source
    for field in ("inventory_revision", "inventory_repo"):
        if field in row or field in source:
            candidate[field] = row.get(field, source.get(field))
    return candidate


def identity(candidate: dict[str, Any]) -> str:
    """Collision-free internal identity; never change the public candidate key."""
    return json.dumps(
        [
            candidate["mode"],
            candidate["full_name"].lower(),
            candidate["commit"],
            candidate.get("binary") or "",
        ],
        separators=(",", ":"),
    )


def read_candidates(path: Path, *, modes: tuple[str, ...] = ()) -> Iterator[dict[str, Any]]:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            yield from _jsonl(stream)
    elif path.suffix == ".json":
        value = json.loads(path.read_text())
        if isinstance(value, dict) and isinstance(value.get("modes"), dict):
            yield from _manifest_rows(value, lambda name: _local_payload(path, name), modes)
        else:
            rows = value if isinstance(value, list) else value.get("candidates")
            if not isinstance(rows, list):
                raise ValueError(f"invalid inventory: {path}")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("candidate must be an object")
                yield row
    else:
        with path.open(encoding="utf-8") as stream:
            yield from _jsonl(stream)


def _jsonl(stream):
    for number, line in enumerate(stream, 1):
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"candidate on line {number} must be an object")
            yield value


def _safe_path(name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not name:
        raise ValueError(f"invalid manifest payload path: {name!r}")
    return path.as_posix()


def _local_payload(manifest: Path, name: str) -> Path:
    name = _safe_path(name)
    # The original manifests use dataset-root-relative versions/v1/... paths.
    if name.startswith("versions/") and manifest.parent.parent.name == "versions":
        root = manifest.parent.parent.parent
    else:
        root = manifest.parent
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("manifest payload escapes dataset root")
    return path


def _manifest_rows(manifest, materialize, modes, shard_ids=()):
    selected = {_normalize_mode(m).replace("-", "_") for m in modes}
    for mode, block in manifest["modes"].items():
        # External historical inventory directory labels are an import format,
        # not aliases accepted by configuration or candidate normalization.
        imported = {"with_binary": "reverse", "without_binary": "forward"}.get(mode, mode)
        if imported not in {"reverse", "forward"}:
            continue
        normalized = _normalize_mode(imported)
        if selected and normalized not in selected:
            continue
        for shard in block["shards"]:
            if shard_ids and str(shard["id"]) not in shard_ids:
                continue
            path = materialize(_safe_path(shard["path"]))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != shard.get("sha256"):
                raise ValueError(f"inventory checksum mismatch: {shard['path']}")
            count = 0
            for row in read_candidates(path):
                count += 1
                yield {**row, "mode": normalized}
            if count != int(shard["count"]):
                raise ValueError(f"inventory count mismatch: {shard['path']}")


def read_hf_candidates(settings: dict[str, Any], *, modes: tuple[str, ...] = ()):
    from huggingface_hub import HfApi, hf_hub_download

    repo = settings["repo_id"]
    token = settings.get("token") or os.getenv(settings.get("token_env", "HF_TOKEN"))
    revision = settings.get("revision", "main")
    # Resolve once, so all files in a batch come from the same immutable revision.
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        revision = HfApi(token=token).repo_info(repo, repo_type="dataset", revision=revision).sha

    def download(name):
        return Path(
            hf_hub_download(
                repo_id=repo, repo_type="dataset", revision=revision, filename=name, token=token
            )
        )

    manifest = json.loads(
        download(f"versions/{settings.get('version', 'v1')}/manifest.json").read_text()
    )
    for row in _manifest_rows(
        manifest,
        download,
        modes or tuple(settings.get("modes", ())),
        tuple(settings.get("shard_ids", ())),
    ):
        yield {**row, "inventory_revision": revision, "inventory_repo": repo}
