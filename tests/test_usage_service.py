"""Exercise the Space boundary with synthetic payloads and no live network."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

pytest.importorskip("starlette")
from starlette.testclient import TestClient

from packages.usage.app import collector, create, dashboard, today
from packages.usage.stage import SCHEMA, stage
from packages.usage.store import RETENTION, Store, load
from repo2rlenv.usage.schema import FIELDS

EVENT = {key: values[0] for key, values in FIELDS.items()} | {
    "outputs": "1",
    "candidates": "1",
    "yield_band": "all",
    "author": "unknown",
    "top_skip": "unknown",
}


def test_write_only_and_read_only(tmp_path):
    with TestClient(collector(tmp_path)) as client:
        assert client.get("/").text == "Repo2RLEnv usage collector"
        assert client.get("/v1/count").status_code == 405
        assert client.get("/dashboard").status_code == 404
        headers = {"Authorization": "Bearer sensitive", "X-Forwarded-For": "192.0.2.1"}
        assert client.post("/v1/count", json=EVENT, headers=headers).status_code == 202
    contents = next(tmp_path.iterdir()).read_text()
    assert "sensitive" not in contents and "192.0.2.1" not in contents
    _, days = load(tmp_path)
    assert days[today().isoformat()]["pr_diff/emitted"] == 1
    with TestClient(dashboard(tmp_path)) as reader:
        response = reader.get("/?days=7")
        assert "pr_diff" in response.text and "no-store" in response.headers["cache-control"]
        assert reader.get("/?days=900").status_code == 400
        assert reader.post("/v1/count", json=EVENT).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        EVENT | {"url": "private-repo"},
        EVENT | {"operation": "private-repo"},
        EVENT | {"source": ["secret"]},
        EVENT | {"outputs": 100},
        EVENT | {"outputs": "0"},
        EVENT | {"operation": "validate"},
        {},
        [],
        None,
    ],
)
def test_invalid_reports_leave_no_record(tmp_path, body):
    with TestClient(collector(tmp_path)) as client:
        response = client.post(
            "/v1/count", content=json.dumps(body), headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 400 and not response.content
    assert not list(tmp_path.iterdir())


def test_query_duplicate_key_and_large_request(tmp_path):
    headers = {"Content-Type": "application/json"}
    with TestClient(collector(tmp_path)) as client:
        assert client.post("/v1/count?token=hidden", json=EVENT).status_code == 400
        duplicate = '{"operation":"private",' + json.dumps(EVENT)[1:]
        assert client.post("/v1/count", content=duplicate, headers=headers).status_code == 400
        assert client.post("/v1/count", content="X" * 513, headers=headers).status_code == 413
    assert not list(tmp_path.iterdir())


def test_concurrent_counts_restart_recovery_and_expiry(tmp_path):
    now = date(2026, 12, 22)
    store = Store(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: store.count(now, EVENT), range(80)))
    store.flush(now)
    store.count(now, EVENT)
    store.flush(now)
    _, days = load(tmp_path)
    assert days[now.isoformat()]["interface/cli"] == 81
    (tmp_path / "counts-0.json").write_text("{")
    recovered = Store(tmp_path)
    assert recovered.days[now.isoformat()]["interface/cli"] == 80
    recovered.flush(now + timedelta(days=RETENTION))
    for path in tmp_path.iterdir():
        assert now.isoformat() not in path.read_text()


def test_storage_retry_includes_both_snapshots(tmp_path, monkeypatch):
    now = today()
    store = Store(tmp_path)
    store.count(now, EVENT)
    store.flush(now)
    later = now + timedelta(days=RETENTION)
    store.count(later, EVENT)
    old_slot = tmp_path / "counts-1.json"
    original = type(tmp_path).write_text

    def fail_on_backup(path, *args, **kwargs):
        if path == old_slot:
            raise OSError("unavailable")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "write_text", fail_on_backup)
        with pytest.raises(OSError):
            store.flush(later)
    store.flush(later)
    for slot in tmp_path.iterdir():
        assert now.isoformat() not in slot.read_text()
    assert load(tmp_path)[1][later.isoformat()]["operation/pr_diff"] == 1


def test_only_service_files_are_staged(tmp_path):
    output = tmp_path / "build"
    stage(output)
    for role in ("collector", "dashboard"):
        files = output / role
        assert {file.name for file in files.iterdir()} == {
            "Dockerfile",
            "README.md",
            "requirements.txt",
            "app.py",
            "store.py",
            "schema.py",
            "view.py",
        }
        assert (files / "schema.py").read_bytes() == SCHEMA.read_bytes()
        assert "--no-access-log" in (files / "Dockerfile").read_text()
    with pytest.raises(FileExistsError):
        stage(output)


def test_unconfigured_space_refuses_start(monkeypatch, tmp_path):
    from packages.usage import app

    monkeypatch.setattr(app, "Path", lambda _: tmp_path)
    monkeypatch.setenv("SPACE_ID", "other/space")
    with pytest.raises(RuntimeError, match="Unknown Space"):
        create()
    monkeypatch.setenv("SPACE_ID", "FineEnvs/repo2rlenv-usage")
    assert {route.path for route in create().routes} == {"/", "/v1/count"}
    monkeypatch.setenv("SPACE_ID", "FineEnvs/repo2rlenv-usage-dashboard")
    assert {route.path for route in create().routes} == {"/"}
