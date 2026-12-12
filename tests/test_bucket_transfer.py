from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from repo2rlenv.execution.base import CommandResult
from repo2rlenv.execution.bucket_transfer import download_via_bucket, stage_upload


@pytest.fixture
def relay(monkeypatch):
    import huggingface_hub

    api = Mock()
    api.bucket_info.return_value = SimpleNamespace(private=True)
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda **kwargs: api)
    monkeypatch.setattr(huggingface_hub, "get_token", lambda: "synthetic-test-token")
    return api


def test_public_bucket_stops_before_upload_or_dispatch(relay, tmp_path):
    relay.bucket_info.return_value.private = False
    worker = Mock()
    with pytest.raises(ValueError, match="private"):
        download_via_bucket(worker, "/archive", tmp_path / "result", bucket="a/b", python="/py")
    worker.exec.assert_not_called()
    relay.batch_bucket_files.assert_not_called()


@pytest.mark.parametrize("corrupt", [False, True])
def test_relay_verifies_bytes_before_replacing_destination(relay, tmp_path, corrupt):
    content = b"synthetic artifact"
    digest = hashlib.sha256(content).hexdigest()
    receipt = {
        "bucket": "a/b",
        "key": "repo2rlenv-artifacts/sha256/" + digest,
        "size": len(content),
        "sha256": digest,
    }
    worker = Mock()
    worker.exec.return_value = CommandResult(0, json.dumps(receipt))
    relay.download_bucket_files.side_effect = lambda bucket, files: files[0][1].write_bytes(
        b"wrong" if corrupt else content
    )
    target = tmp_path / "result"
    target.write_bytes(b"previous valid artifact")
    if corrupt:
        with pytest.raises(ValueError, match="does not match"):
            download_via_bucket(worker, "/archive", target, bucket="a/b", python="/py")
        assert target.read_bytes() == b"previous valid artifact"
    else:
        assert (
            download_via_bucket(worker, "/archive", target, bucket="a/b", python="/py") == receipt
        )
        assert target.read_bytes() == content
    assert "synthetic-test-token" not in json.dumps(receipt)
    assert worker.exec.call_args.kwargs["env"]["HF_TOKEN"] == "synthetic-test-token"


def test_worker_detects_artifact_changed_during_upload(relay, tmp_path):
    path = tmp_path / "source"
    path.write_bytes(b"original")
    relay.batch_bucket_files.side_effect = lambda *a, **kw: path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed during"):
        stage_upload("a/b", path)


def test_transfer_receipt_cannot_redirect_to_another_object(relay, tmp_path):
    worker = Mock()
    worker.exec.return_value = CommandResult(
        0, json.dumps({"bucket": "a/b", "key": "other", "size": 1, "sha256": "a" * 64})
    )
    with pytest.raises(ValueError, match="Invalid bucket transfer receipt"):
        download_via_bucket(worker, "/archive", tmp_path / "result", bucket="a/b", python="/py")
    relay.download_bucket_files.assert_not_called()
