from __future__ import annotations

from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from repo2rlenv.registry import push


@pytest.mark.parametrize("host", ["ghcr.io", "localhost:5000"])
def test_bare_docker_hub_digest_does_not_match_another_registry(host: str) -> None:
    inspect = CompletedProcess(["docker", "image", "inspect"], 0, '["acme/widget@sha256:abc"]')
    with patch.object(push, "_run", return_value=inspect):
        assert push._resolve_repo_digest(f"{host}/acme/widget:latest") is None
