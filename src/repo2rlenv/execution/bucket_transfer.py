"""Optional private Hub relay for large cloud artifacts, verified by content hash."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from repo2rlenv.execution.base import RemoteWorker

MAX_BYTES = 512 * 1024 * 1024


def private_bucket_api(bucket: str):
    """Check relay credentials and visibility before dispatching paid generation."""
    from huggingface_hub import HfApi, get_token

    token = get_token()
    if not token:
        raise ValueError("A Hub token is required for artifact_bucket")
    api = HfApi(token=token)
    if api.bucket_info(bucket).private is not True:
        raise ValueError("Generation evidence requires a private artifact bucket")
    return api, token


def _identity(path: Path) -> tuple[int, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Bucket transfer requires a regular artifact file")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise ValueError("Artifact exceeds the 512 MiB transfer limit")
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return size, digest


def stage_upload(bucket: str, source: Path) -> dict:
    """Called only by the controller's upload process, never by an author tool."""
    from huggingface_hub import HfApi

    api = HfApi()
    if api.bucket_info(bucket).private is not True:
        raise ValueError("Generation evidence requires a private artifact bucket")
    size, digest = _identity(source)
    key = "repo2rlenv-artifacts/sha256/" + digest
    api.batch_bucket_files(bucket, add=[(source, key)])
    if _identity(source) != (size, digest):
        raise ValueError("Artifact changed during bucket upload")
    return {"bucket": bucket, "key": key, "size": size, "sha256": digest}


def download_via_bucket(
    worker: RemoteWorker, source: str, destination: Path, *, bucket: str, python: str
) -> dict:
    """Transfer via an explicitly selected private bucket; never create one implicitly."""
    api, token = private_bucket_api(bucket)
    result = worker.exec(
        [python, "-m", __name__, bucket, source],
        env={"HF_TOKEN": token, "HF_HUB_DISABLE_PROGRESS_BARS": "1"},
        timeout=600,
    ).checked("Upload artifact to private bucket")
    receipt = json.loads(result.stdout)
    digest = receipt.get("sha256")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or receipt.get("bucket") != bucket
        or receipt.get("key") != "repo2rlenv-artifacts/sha256/" + digest
        or type(receipt.get("size")) is not int
        or not 0 <= receipt["size"] <= MAX_BYTES
    ):
        raise ValueError("Invalid bucket transfer receipt")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        partial = Path(temporary) / "download"
        api.download_bucket_files(bucket, files=[(receipt["key"], partial)])
        if _identity(partial) != (receipt["size"], digest):
            raise ValueError("Downloaded artifact does not match its bucket transfer receipt")
        os.replace(partial, destination)
    return receipt


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Expected bucket and source artifact path")
    sys.stdout.write(json.dumps(stage_upload(sys.argv[1], Path(sys.argv[2]))) + "\n")
