from __future__ import annotations

import hashlib
import io
import json
import tarfile

import pytest

from repo2rlenv.execution.artifacts import unpack_evidence
from repo2rlenv.execution.harbor import read_trial


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", tarfile.REGTYPE),
        ("job/link", tarfile.SYMTYPE),
        ("/absolute", tarfile.REGTYPE),
        ("job/pipe", tarfile.FIFOTYPE),
    ],
)
def test_remote_evidence_rejects_unsafe_archives_before_publishing(tmp_path, name, kind):
    archive = tmp_path / "evidence.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        member = tarfile.TarInfo(name)
        member.type = kind
        member.linkname = "/etc/passwd"
        stream.addfile(member)
    with pytest.raises(ValueError, match="unsafe"):
        unpack_evidence(archive, tmp_path / "output", root_name="job")
    assert not (tmp_path / "output/job").exists()


def test_archive_size_limit_is_checked_before_extraction(tmp_path):
    archive = tmp_path / "evidence.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        member = tarfile.TarInfo("job/binary")
        member.size = 8
        stream.addfile(member, io.BytesIO(b"\0" * 8))
    with pytest.raises(ValueError, match="limits"):
        unpack_evidence(archive, tmp_path / "output", root_name="job", max_bytes=4)
    assert not (tmp_path / "output/job").exists()


def test_trial_exception_cannot_be_reported_as_valid_contrast(tmp_path):
    (tmp_path / "trial").mkdir()
    path = tmp_path / "trial/result.json"
    path.write_text(
        json.dumps(
            {
                "exception_info": {"exception_type": "RuntimeError"},
                "verifier_result": {"rewards": {"reward": 0}},
            }
        )
    )
    assert not read_trial(tmp_path).completed
    path.write_text(
        json.dumps({"exception_info": None, "verifier_result": {"rewards": {"reward": 0}}})
    )
    assert read_trial(tmp_path).completed
    (tmp_path / "second-trial").mkdir()
    (tmp_path / "second-trial/result.json").write_text(path.read_text())
    with pytest.raises(ValueError, match="exactly one"):
        read_trial(tmp_path)


def test_read_trial_accepts_null_verifier_rewards(tmp_path):
    """Harbor's VerifierResult serializes unset rewards as `{"rewards": null}`."""
    (tmp_path / "trial").mkdir()
    path = tmp_path / "trial/result.json"
    path.write_text(
        json.dumps(
            {
                "exception_info": None,
                "verifier_result": {"rewards": None},
                "agent_result": {"cost_usd": 0.25},
            }
        )
    )
    evidence = read_trial(tmp_path)
    assert evidence.reward is None
    assert evidence.exception_type is None
    assert evidence.cost_usd == 0.25
    assert not evidence.completed


def test_read_trial_accepts_real_harbor_unset_verifier_result(tmp_path):
    pytest.importorskip("harbor")
    from harbor.models.trial.result import VerifierResult

    (tmp_path / "trial").mkdir()
    path = tmp_path / "trial/result.json"
    path.write_text(
        json.dumps(
            {
                "exception_info": None,
                "verifier_result": VerifierResult().model_dump(),
                "agent_result": {"cost_usd": 0.25},
            }
        )
    )
    evidence = read_trial(tmp_path)
    assert evidence.reward is None
    assert evidence.exception_type is None
    assert evidence.cost_usd == 0.25
    assert not evidence.completed


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"verifier_result": "invalid"},
        {"verifier_result": {"rewards": "invalid"}},
        {"exception_info": "RuntimeError"},
        {"agent_result": "invalid"},
    ],
)
def test_read_trial_rejects_non_mapping_sections(tmp_path, payload):
    (tmp_path / "trial").mkdir()
    (tmp_path / "trial/result.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="JSON object"):
        read_trial(tmp_path)


@pytest.mark.parametrize(
    "agent_result",
    [
        "invalid",
        {"metadata": "invalid"},
        {"metadata": {"budget": "invalid"}},
        {"metadata": {"budget": {"reserved_usd": "0.000000", "operations": None}}},
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": ["not-a-dict"],
                    "accounted_usd": "0.020000",
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": None,
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": "not-a-number",
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": False,
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": "0.020000",
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "NaN",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": "0.020000",
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": True,
                }
            }
        },
        {
            "metadata": {
                "budget": {
                    "reserved_usd": "0.000000",
                    "operations": [{"status": "settled", "actual_micros": 20000}],
                    "accounted_usd": "Infinity",
                }
            }
        },
    ],
)
def test_responses_cost_incomplete_on_missing_or_malformed_budget_fields(tmp_path, agent_result):
    from repo2rlenv.execution.harbor import TrialEvidence, responses_cost_is_complete

    path = tmp_path / "result.json"
    path.write_text(json.dumps({"agent_result": agent_result}))
    evidence = TrialEvidence(None, "RuntimeError", path, 0.02)
    assert not responses_cost_is_complete(evidence)


@pytest.mark.parametrize("cost_usd", [True, False, float("nan"), float("inf"), -0.02])
def test_responses_cost_incomplete_on_invalid_evidence_cost(tmp_path, cost_usd):
    from repo2rlenv.execution.harbor import TrialEvidence, responses_cost_is_complete

    path = tmp_path / "result.json"
    path.write_text(
        json.dumps(
            {
                "agent_result": {
                    "metadata": {
                        "budget": {
                            "reserved_usd": "0.000000",
                            "operations": [{"status": "settled", "actual_micros": 20000}],
                            "accounted_usd": "0.020000",
                        }
                    }
                }
            }
        )
    )
    evidence = TrialEvidence(None, "RuntimeError", path, cost_usd)
    assert not responses_cost_is_complete(evidence)


def test_parallel_runtime_installs_share_one_complete_environment(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Event

    from repo2rlenv.execution.runtime_install import install

    content = b"owned test wheel"
    root = tmp_path / hashlib.sha256(content).hexdigest()
    uploads = [root / f"upload-{i}/repo2rlenv-0.9.1-py3-none-any.whl" for i in range(2)]
    for path in uploads:
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
    calls = []
    installing, release = Event(), Event()

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "venv":
            python = Path(argv[-1]) / "bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
        else:
            installing.set()
            assert release.wait(5)

    monkeypatch.setattr("repo2rlenv.execution.runtime_install.subprocess.run", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(install, root, uploads[0])
        assert installing.wait(5)
        second = pool.submit(install, root, uploads[1])
        assert not (root / "installed").exists()
        release.set()
        first.result()
        second.result()
    assert [argv[1] for argv in calls] == ["venv", "pip"]
    assert (root / "installed").read_text().strip() == root.name
    assert not any(path.parent.exists() for path in uploads)


def test_runtime_hash_mismatch_never_runs_installation(tmp_path, monkeypatch):
    from repo2rlenv.execution.runtime_install import install

    root = tmp_path / ("a" * 64)
    uploaded = root / "upload-1/runtime.whl"
    uploaded.parent.mkdir(parents=True)
    uploaded.write_bytes(b"wrong content")
    monkeypatch.setattr(
        "repo2rlenv.execution.runtime_install.subprocess.run",
        lambda *a, **k: pytest.fail("Corrupt wheel must not execute"),
    )
    with pytest.raises(ValueError, match="content address"):
        install(root, uploaded)
    assert not (root / "installed").exists()
