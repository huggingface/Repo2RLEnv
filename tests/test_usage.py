"""Controller telemetry stays optional, categorical and independent of generation."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace as Box

import pytest

from repo2rlenv.pipelines import PIPELINES
from repo2rlenv.pipelines.recipes.catalog import IMPLEMENTATIONS
from repo2rlenv.usage import client, schema


@pytest.fixture
def reports(monkeypatch):
    captured = []
    monkeypatch.setattr(client, "os", Box(environ={}))
    monkeypatch.setattr(client, "_HOST", "example.invalid")
    monkeypatch.setattr(client, "_send", captured.append)
    return captured


def pipeline(recipe="native", access="auto"):
    return Box(
        input=Box(
            repo=Box(access=access, url="private-repository"),
            pipeline=Box(name=Box(value="pr_runtime"), recipe=recipe, options={"token": "secret"}),
            source=Box(kind="repository"),
            sandbox=Box(provider="none"),
        )
    )


@client.generation
def generate(self):
    client.worker_backend("daytona")
    return Box(candidates=10, emitted=3, skipped=7, skip_reasons={"private-exception": 7})


def test_catalog_coverage():
    native = {k: v for k, v in PIPELINES.items() if getattr(v, "native_supported", True)}
    assert set(schema.PIPELINES) == native.keys() | IMPLEMENTATIONS.keys() | {
        "tasksmith",
        "tasksmith_batch",
    }
    for entry in IMPLEMENTATIONS.values():
        module, name = entry.split(":")
        assert hasattr(getattr(importlib.import_module(module), name).run, "__wrapped__")
    for cls in native.values():
        assert hasattr(cls.run, "__wrapped__")


@pytest.mark.parametrize("switch", [*client._BLOCKERS, "RANK", "LOCAL_RANK", "SLURM_PROCID"])
def test_suppression_overrides_consent(switch, monkeypatch, reports):
    client.os.environ[switch] = "1"
    assert generate(pipeline()).emitted == 3
    assert reports == []


@pytest.mark.parametrize("value", ["0", "off", "false", "", "invalid"])
def test_default_on_and_opt_out_at_call_time(value, reports):
    generate(pipeline())
    assert len(reports) == 1
    client.os.environ["REPO2RLENV_USAGE"] = value
    generate(pipeline())
    assert len(reports) == 1
    client.os.environ["REPO2RLENV_USAGE"] = "1"
    generate(pipeline())
    assert len(reports) == 2


def test_private_and_unknown_sources_of_identifiers(reports):
    generate(pipeline(access="private"))
    private = pipeline()
    private.input.output = Box(visibility="private")
    generate(private)
    generate(pipeline(recipe="my-private-experiment"))
    assert not reports


def test_cli_and_nested_sdk_report_once(reports):
    @client.generation
    def outer(self):
        return generate(self)

    def command(_):
        outer(pipeline("programgen"))
        return 0

    assert client.dispatch(Box(command="generate", func=command)) == 0
    assert len(reports) == 1
    event = reports[0]
    assert schema.valid(event)
    assert event["operation"] == "programgen" and event["interface"] == "cli"
    assert event["backend"] == "daytona"
    assert event["top_skip"] == "other"
    assert event["outputs"] == "2-5" and event["yield_band"] == "25_to_49"
    assert "private" not in json.dumps(event) and "secret" not in json.dumps(event)
    assert generate(pipeline()).emitted == 3
    assert len(reports) == 2 and reports[1]["interface"] == "python"


@pytest.mark.parametrize(
    ("error", "status"), [(ValueError("private text"), "error"), (KeyboardInterrupt(), "cancelled")]
)
def test_failure_is_unchanged_and_has_no_raw_error(error, status, reports):
    @client.generation
    def failed(self):
        raise error

    with pytest.raises(type(error)) as caught:
        failed(pipeline())
    assert caught.value is error
    assert reports[0]["outcome"] == status and "private" not in json.dumps(reports)


def test_reporter_failure_cannot_change_result(monkeypatch, reports):
    def broken(*args):
        raise OSError("offline")

    monkeypatch.setattr(client, "_send", broken)
    assert generate(pipeline()).emitted == 3


def test_tasksmith_batch_and_tool_reporting(reports):
    @client.tasksmith
    def pilot(self):
        return {"inputs": 1, "generated": 0}

    @client.tasksmith_batch
    def batch():
        return {"candidates": {"private": {}}, "new_verified": 1, "generated_unverified": 0}

    pilot(Box(options=Box(provider="modal", author_runtime="pi", gpus=1)))
    assert reports[0]["author"] == "pi" and reports[0]["compute"] == "gpu"
    batch()
    assert client.dispatch(Box(command="validate", func=lambda _: 1)) == 1
    client.dispatch(Box(command="pipelines", func=lambda _: 0))
    client.dispatch(Box(command="push", check_auth=True, func=lambda _: 0))
    client.dispatch(Box(command="push", private=True, func=lambda _: 0))
    client.dispatch(Box(command="quality", quality_action="show", func=lambda _: 0))
    assert [r["outcome"] for r in reports] == ["empty", "emitted", "nonzero"]
    assert all(schema.valid(r) for r in reports)
    assert "private" not in json.dumps(reports)


def test_usage_inspection_never_sends(capsys, reports):
    from repo2rlenv.cli import main

    assert main(["usage", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "enabled"
    assert data["fields"] == json.loads(json.dumps(schema.FIELDS))
    assert main(["--no-telemetry", "usage"]) == 0
    assert "disabled" in capsys.readouterr().out
    assert client.enabled()
    assert not reports


def test_command_opt_out_suppresses_nested_calls_and_resets(reports, tmp_path):
    from repo2rlenv.cli import main

    assert main(["--no-telemetry", "validate", str(tmp_path)]) == 1
    for option in ({"no_telemetry": True}, {"access": "private"}, {"visibility": "private"}):
        client.dispatch(Box(command="generate", func=lambda _: generate(pipeline()), **option))
    assert not reports
    assert generate(pipeline()).emitted == 3
    assert len(reports) == 1


def test_nonstandard_inputs_do_not_break_generation(reports):
    assert generate(Box()).emitted == 3
    assert not reports


def test_maximum_payload_fits():
    longest = {key: max(values, key=len) for key, values in schema.FIELDS.items()}
    assert len(json.dumps(longest).encode("ascii")) <= schema.MAX_BYTES


def test_real_cli_validation_does_not_record_path_or_task_name(reports, tmp_path):
    from repo2rlenv.cli import main

    target = tmp_path / "sensitive-project"
    target.mkdir()
    assert main(["validate", str(target)]) == 1
    (target / "task.toml").write_text('version = "1"\n[task]\nname = "sensitive-name"\n')
    assert main(["validate", str(target)]) == 0
    assert [r["outcome"] for r in reports] == ["nonzero", "completed"]
    assert all(schema.valid(r) and r["operation"] == "validate" for r in reports)
    assert "sensitive" not in json.dumps(reports)


def test_no_new_requests_when_queue_is_full(monkeypatch):
    import threading

    monkeypatch.setattr(client, "enabled", lambda: True)
    monkeypatch.setattr(client, "_in_flight", threading.BoundedSemaphore(0))
    attempted = []
    monkeypatch.setattr(client, "_post", attempted.append)
    assert generate(pipeline()).emitted == 3
    assert not attempted


def test_only_cli_waits_for_delivery_and_wait_is_bounded(monkeypatch):
    import threading

    waits = []

    class PendingRequest:
        def __init__(self, *, target, args, daemon):
            assert target is client._post and daemon

        def start(self):
            pass

        def join(self, timeout):
            waits.append(timeout)

    monkeypatch.setattr(client, "enabled", lambda: True)
    monkeypatch.setattr(client, "_in_flight", threading.BoundedSemaphore(2))
    monkeypatch.setattr(client, "threading", Box(Thread=PendingRequest))
    generate(pipeline())
    assert not waits
    client.dispatch(Box(command="validate", func=lambda _: 0))
    assert waits == [1.0]


def test_transport_sends_no_credentials_and_does_not_follow_redirect(monkeypatch):
    requests = []

    class FakeConnection:
        def __init__(self, host, timeout):
            assert host == client._HOST and timeout == 1

        def request(self, *args):
            requests.append(args)

        def getresponse(self):
            return Box(status=307, close=lambda: None)

        def close(self):
            pass

    monkeypatch.setenv("HF_TOKEN", "sensitive")
    monkeypatch.setenv("HF_ENDPOINT", "http://localhost:1")
    monkeypatch.setattr(client, "HTTPSConnection", FakeConnection)
    monkeypatch.setattr(client, "_HOST", "example.invalid")
    monkeypatch.setattr(client, "enabled", lambda: True)
    token = client._cli.set(True)
    try:
        generate(pipeline())
        client._send({"extra": "not allowed"})
    finally:
        client._cli.reset(token)
    ((method, path, data, headers),) = requests
    assert (method, path) == ("POST", "/v1/count")
    assert headers == {"Content-Type": "application/json"}
    assert b"sensitive" not in data and schema.valid(json.loads(data))
