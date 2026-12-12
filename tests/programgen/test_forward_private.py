"""Trust-boundary checks for Python forward submissions and exported runtimes."""

from __future__ import annotations

import io
import json
import tarfile
import tomllib

import pytest
import tomli_w

from repo2rlenv.pipelines.recipes.programgen import _forward_private_runtime as runtime
from repo2rlenv.pipelines.recipes.programgen.engine.artifacts.harbor import (
    validate_runtime,
    write_forward_runtime,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.python_install import (
    PythonInstallContract,
)
from repo2rlenv.pipelines.recipes.programgen.export import annotate_task


def archive(path, entries):
    with tarfile.open(path, "w:gz") as stream:
        for name, value in entries:
            member = tarfile.TarInfo(name)
            if isinstance(value, bytes):
                member.size = len(value)
                stream.addfile(member, io.BytesIO(value))
            else:
                member.type, member.linkname = value[0], "../../outside"
                stream.addfile(member)


@pytest.mark.parametrize(
    "entries",
    [
        [("../outside", b"bad")],
        [("/absolute", b"bad")],
        [("link", (tarfile.SYMTYPE,))],
        [("link", (tarfile.LNKTYPE,))],
        [("pipe", (tarfile.FIFOTYPE,))],
        [("same", b"one"), ("same", b"two")],
    ],
)
def test_rejects_archive_escape_and_ambiguous_entries(tmp_path, entries):
    source = tmp_path / "input.tar.gz"
    archive(source, entries)
    with pytest.raises(ValueError):
        runtime.restore_submission(source, tmp_path / "restored")
    assert not (tmp_path / "outside").exists()


def test_limits_expanded_bytes_and_file_count(tmp_path, monkeypatch):
    source = tmp_path / "input.tar.gz"
    archive(source, [("large", b"x" * 20)])
    monkeypatch.setattr(runtime, "MAX_BYTES", 10)
    with pytest.raises(ValueError, match="byte limit"):
        runtime.restore_submission(source, tmp_path / "bytes")
    monkeypatch.setattr(runtime, "MAX_FILES", 0)
    with pytest.raises(ValueError, match="entry limit"):
        runtime.restore_submission(source, tmp_path / "files")


def test_prepare_restores_trusted_tests_and_configuration(tmp_path):
    source, workspace, tests = (tmp_path / name for name in ("input.tar.gz", "repo", "tests"))
    workspace.mkdir()
    tests.mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\naddopts = -v\n")
    (tests / "test_patch.diff").write_text(
        "diff --git a/tests/test_api.py b/tests/test_api.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/tests/test_api.py\n@@ -0,0 +1 @@\n+assert 1 == 1\n"
    )
    archive(
        source,
        [
            ("pkg/api.py", b"def api(): return 1\n"),
            ("tests/test_api.py", b"forged tests"),
            ("pytest.ini", b"[pytest]\naddopts = --collect-only"),
            ("conftest.py", b"raise RuntimeError('learner hook')"),
            (".git/config", b"malicious git config"),
            (".venv/lib/sitecustomize.py", b"malicious interpreter hook"),
        ],
    )
    runtime.prepare(source, workspace, tests, tmp_path / "staging")
    assert (workspace / "pkg/api.py").read_text() == "def api(): return 1\n"
    assert (workspace / "tests/test_api.py").read_text() == "assert 1 == 1\n"
    assert (workspace / "pytest.ini").read_text() == "[pytest]\naddopts = -v\n"
    assert not any((workspace / name).exists() for name in (".git", ".venv", "conftest.py"))


def private_task(root):
    (root / "tests").mkdir(parents=True)
    (root / "environment").mkdir()
    config = {
        "task": {"name": "fixture"},
        "metadata": {
            "repository": "fixture/repo",
            "commit": "a" * 40,
            "programgen_mode": "forward",
            "language": "python",
        },
        "agent": {"network_mode": "no-network"},
        "verifier": {"network_mode": "no-network", "environment_mode": "shared"},
        "environment": {"network_mode": "public"},
    }
    (root / "task.toml").write_text(tomli_w.dumps(config))
    (root / "tests/tests.json").write_text(
        json.dumps(
            {
                "expected_test_count": 20,
                "test_command": ["bash", "-lc", "python3 -m pytest -v"],
                "python_install_contract": PythonInstallContract(
                    strategy="source-roots",
                    project_root=".",
                    package_roots=(".",),
                    build_backend=None,
                    build_system_requires=(),
                    editable=False,
                ).to_dict(),
            }
        )
    )
    write_forward_runtime(root)
    (root / "tests/Dockerfile").write_text("FROM nonportable-generator-cache:local\n")
    annotate_task(root, org="test")
    return tomllib.loads((root / "task.toml").read_text())


def test_python_exports_are_private_but_not_automatically_quality_accepted(tmp_path):
    config = private_task(tmp_path)
    assert config["verifier"]["environment_mode"] == "separate"
    assert not (tmp_path / "tests/Dockerfile").exists()
    assert config["metadata"]["repo2env"]["evaluation"]["status"] == "unverified"
    assert validate_runtime(tmp_path, config, "forward") == []


@pytest.mark.parametrize(
    "tamper", ["helper", "collector", "shared", "artifacts", "internet", "image"]
)
def test_certification_rejects_weakened_private_contract(tmp_path, tamper):
    config = private_task(tmp_path)
    if tamper == "helper":
        (tmp_path / "tests/private_forward.py").write_text("print('forged')")
    elif tamper == "collector":
        config["verifier"]["collect"][0]["command"] = "tar -czf /all.tgz /"
    elif tamper == "shared":
        config["verifier"]["environment_mode"] = "shared"
    elif tamper == "artifacts":
        config["artifacts"] = [{"source": "/usr/local"}]
    elif tamper == "image":
        (tmp_path / "tests/Dockerfile").write_text("FROM unreviewed:latest\n")
    else:
        config["verifier"]["network_mode"] = "public"
    assert validate_runtime(tmp_path, config, "forward")
