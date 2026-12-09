"""Parity tests cannot start local containers or call paid model endpoints."""

from __future__ import annotations

import subprocess
import urllib.request

import pytest


@pytest.fixture(autouse=True)
def offline_parity_tests(monkeypatch):
    for name in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "HF_TOKEN",
        "PROGRAMGEN_HARBOR_BIN",
        "REPO2RLENV_PROGRAMGEN_TOOL_IMAGE",
    ):
        monkeypatch.delenv(name, raising=False)
    original = subprocess.Popen

    def guarded_popen(argv, *args, **kwargs):
        # These fixtures use synthetic temporary files and mock Docker results.
        # Actual environment and Linux isolation validation runs in the cloud.
        command = argv if isinstance(argv, str) else " ".join(map(str, argv))
        if any(name in command for name in ("docker", "podman", "bwrap", "harbor run")):
            pytest.fail("Local sandbox execution is forbidden in parity tests")
        return original(argv, *args, **kwargs)

    def no_network(*args, **kwargs):
        pytest.fail("Parity tests must mock network requests")

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
