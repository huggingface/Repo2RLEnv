from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest

from repo2rlenv.campaigns.budget import BudgetExceeded, BudgetLedger
from repo2rlenv.pipelines.recipes.programgen.transport import (
    MessagesRates,
    MeteredMessages,
    ModelChargeUncertain,
    dispatch,
)


@pytest.fixture
def rates():
    return MessagesRates(
        model="test-model",
        context_tokens=1000,
        input=Decimal(1),
        output=Decimal(2),
        cache_read=Decimal("0.1"),
        cache_write_5m=Decimal("1.25"),
        cache_write_1h=Decimal(2),
        source="synthetic test rates",
        long_context_threshold=500,
        long_context_multiplier=Decimal(5),
    )


@pytest.fixture
def meter(tmp_path, rates):
    return MeteredMessages(
        BudgetLedger(tmp_path / "budget.db", limit_usd="1"), tmp_path / "receipts", rates
    )


def request(meter, sender):
    with meter.bind():
        return dispatch(
            sender,
            "https://api.example/v1/messages",
            {"x-api-key": "secret"},
            {"model": "test-model", "max_tokens": 100},
            10,
        )


def test_requires_binding_before_any_network():
    sender = Mock()
    with pytest.raises(RuntimeError, match="bound budget"):
        dispatch(sender, "url", {}, {}, 10)
    sender.assert_not_called()


def test_settles_actual_usage_and_does_not_persist_credentials(meter):
    def sender(*args):
        assert meter.ledger.status()["reserved_usd"] == "0.011000"
        return {"id": "test-id", "usage": {"input_tokens": 100, "output_tokens": 10}}

    response = request(meter, sender)
    assert response["total_cost_usd"] == pytest.approx(0.00012)
    assert meter.ledger.status()["reserved_usd"] == "0.000000"
    assert meter.ledger.status()["accounted_usd"] == "0.000120"
    record = next(meter.receipts.glob("*.json")).read_text()
    assert "secret" not in record and "x-api-key" not in record
    assert json.loads(record)["response_id"] == "test-id"
    receipt = json.loads(record)
    body = (meter.receipts / receipt["request_file"]).read_text()
    assert "secret" not in body and "x-api-key" not in body
    payload = json.loads(body)
    assert payload == {"model": "test-model", "max_tokens": 100}
    assert (
        hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        == (receipt["request_sha256"])
    )


def test_request_evidence_failure_prevents_dispatch_and_releases_allowance(meter, monkeypatch):
    from repo2rlenv.pipelines.recipes.programgen import transport

    def failed_write(path, data):
        raise OSError("private evidence disk is full")

    monkeypatch.setattr(transport, "save_record", failed_write)
    sender = Mock()
    with pytest.raises(OSError, match="evidence disk"):
        request(meter, sender)
    sender.assert_not_called()
    assert meter.ledger.status()["reserved_usd"] == "0.000000"
    assert meter.ledger.status()["accounted_usd"] == "0.000000"


def test_cache_ttl_and_long_context_price_include_cached_tokens(rates):
    cost = rates.cost(
        {
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 200,
            "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 100},
        }
    )
    assert cost == Decimal("0.002375")
    with pytest.raises(ValueError, match="breakdown"):
        rates.cost(
            {
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_creation_input_tokens": 20,
                "cache_creation": {},
            }
        )


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"input_tokens": -1, "output_tokens": 0},
        {"input_tokens": 1, "output_tokens": True},
    ],
)
def test_unknown_usage_retains_reservation_and_blocks_followup(meter, usage):
    with pytest.raises(ModelChargeUncertain):
        request(meter, Mock(return_value={"usage": usage}))
    sender = Mock()
    with pytest.raises(ModelChargeUncertain):
        request(meter, sender)
    sender.assert_not_called()
    assert meter.ledger.status()["reserved_usd"] == "0.011000"


def test_interrupted_stream_is_not_retried(meter):
    from repo2rlenv.pipelines.recipes.programgen.engine.agent import direct

    sender = Mock(side_effect=TimeoutError("stream interrupted"))
    with pytest.raises(ModelChargeUncertain) as failure:
        request(meter, sender)
    assert direct._retryable_messages_error(failure.value) is False
    sender.assert_called_once()
    assert meter.ledger.status()["operations"][0]["status"] == "uncertain"


def test_http_failure_preserves_diagnosis_but_redacts_credentials(meter):
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _MessagesHTTPError

    error = _MessagesHTTPError(
        429, {"error": {"type": "rate_limit_error", "message": "limit for secret"}}
    )
    with pytest.raises(ModelChargeUncertain):
        request(meter, Mock(side_effect=error))
    raw = next(meter.receipts.glob("*.json")).read_text()
    assert "secret" not in raw
    record = json.loads(raw)
    assert record["http_status"] == 429
    assert record["provider_error"] == {
        "type": "rate_limit_error",
        "message": "limit for [redacted]",
    }
    assert meter.ledger.status()["operations"][0]["status"] == "uncertain"


@pytest.mark.parametrize("complete", [False, True])
def test_invalid_tool_response_only_settles_complete_usage(meter, complete):
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _MessagesProtocolError

    response = {"usage": {"input_tokens": 100, "output_tokens": 10}, "content": "invalid"}
    error = _MessagesProtocolError("invalid Messages tool JSON", response)
    error.response_complete = complete
    with pytest.raises(_MessagesProtocolError if complete else ModelChargeUncertain):
        request(meter, Mock(side_effect=error))
    status = meter.ledger.status()
    record = json.loads(next(meter.receipts.glob("*.json")).read_text())
    assert record["failure_message"] == "invalid Messages tool JSON"
    if complete:
        assert status["accounted_usd"] == "0.000120"
        assert status["reserved_usd"] == "0.000000"
        assert record["state"] == "failed_complete"
        assert response["total_cost_usd"] == pytest.approx(0.00012)
        request(meter, Mock(return_value={"usage": {"input_tokens": 1, "output_tokens": 1}}))
    else:
        assert status["reserved_usd"] == "0.011000"


@pytest.mark.parametrize("retry_after", [None, "2"])
def test_native_rate_admission_rejection_can_retry_with_receipt(meter, retry_after):
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _MessagesHTTPError

    error = _MessagesHTTPError(429, {"error": {"type": "rate_limit_error"}}, retry_after)
    with pytest.raises(_MessagesHTTPError if retry_after else ModelChargeUncertain):
        meter.request(
            Mock(side_effect=error),
            "https://api.anthropic.com/v1/messages",
            {},
            {"model": "test-model", "max_tokens": 100},
            10,
        )
    operation = meter.ledger.status()["operations"][0]
    assert operation["status"] == ("settled" if retry_after else "uncertain")
    if retry_after:
        assert operation["actual_micros"] == 0


def test_cap_is_enforced_before_dispatch(tmp_path, rates):
    meter = MeteredMessages(
        BudgetLedger(tmp_path / "budget.db", limit_usd="0.001"), tmp_path / "receipts", rates
    )
    sender = Mock()
    with pytest.raises(BudgetExceeded):
        request(meter, sender)
    sender.assert_not_called()


def test_model_mismatch_is_rejected_before_reservation(meter):
    with meter.bind(), pytest.raises(ValueError, match="rate card"):
        dispatch(Mock(), "url", {}, {"model": "another", "max_tokens": 100}, 10)
    assert meter.ledger.status()["operations"] == []


def test_binding_is_restored_after_session(meter):
    request(meter, Mock(return_value={"usage": {"input_tokens": 1, "output_tokens": 1}}))
    with pytest.raises(RuntimeError, match="bound budget"):
        dispatch(Mock(), "url", {}, {}, 10)


def test_broken_tool_isolation_stops_author_instead_of_spending_more_turns():
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _fatal_tool_failure

    assert _fatal_tool_failure("Read", "Isolated tool failed: bwrap: Can't mount proc")
    assert _fatal_tool_failure("Bash", "Isolated tool refused or failed: containment unavailable")
    assert not _fatal_tool_failure("Bash", "grep exited 1: no matches")
