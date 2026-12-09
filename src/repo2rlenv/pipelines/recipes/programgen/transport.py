"""Reserve each model request before dispatch; retain ambiguous charges.

The engine's native Messages protocol stays intact. Binding is per agent session
so concurrent specification writers cannot accidentally use another task's ledger.
Prices are supplied explicitly; a new provider/model requires a new rate card.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.execution.lifecycle import save_record

Sender = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]
_ACTIVE: ContextVar[MeteredMessages | None] = ContextVar("programgen_messages", default=None)
_MILLION = Decimal(1_000_000)


class ModelChargeUncertain(RuntimeError):
    """Reconcile retained spend before allowing further paid dispatch."""


def _tokens(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Usage must contain nonnegative integer token counts")
    return value


@dataclass(frozen=True)
class MessagesRates:
    """USD per million tokens, with an optional long-context price tier."""

    model: str
    context_tokens: int
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal
    source: str
    long_context_threshold: int | None = None
    long_context_multiplier: Decimal = Decimal(1)

    def __post_init__(self) -> None:
        rates = (
            self.input,
            self.output,
            self.cache_read,
            self.cache_write_5m,
            self.cache_write_1h,
            self.long_context_multiplier,
        )
        if not self.model or not self.source or self.context_tokens <= 0:
            raise ValueError("A rate card needs a model, source and context limit")
        if any(not r.is_finite() or r < 0 for r in rates):
            raise ValueError("Rates must be finite and nonnegative")
        if self.long_context_multiplier < 1 or self.output <= 0:
            raise ValueError("Invalid output rate or long-context multiplier")
        if self.long_context_threshold is not None and self.long_context_threshold <= 0:
            raise ValueError("Long-context threshold must be positive")

    def reserve(self, max_output: int) -> Decimal:
        # A whole context window is deliberately conservative, including caching
        # writes. Settling after every request releases unused capacity immediately.
        max_input = max(self.input, self.cache_read, self.cache_write_5m, self.cache_write_1h)
        return (
            (self.context_tokens * max_input + _tokens(max_output) * self.output)
            * self.long_context_multiplier
            / _MILLION
        )

    def cost(self, usage: dict[str, Any]) -> Decimal:
        uncached = _tokens(usage["input_tokens"])
        output = _tokens(usage["output_tokens"])
        read = _tokens(usage.get("cache_read_input_tokens", 0))
        written = _tokens(usage.get("cache_creation_input_tokens", 0))
        details = usage.get("cache_creation")
        if details is None:
            # Without a TTL breakdown, retain the more expensive write price.
            write_cost = written * max(self.cache_write_5m, self.cache_write_1h)
        else:
            short = _tokens(details.get("ephemeral_5m_input_tokens", 0))
            long = _tokens(details.get("ephemeral_1h_input_tokens", 0))
            if short + long != written:
                raise ValueError("Cache usage breakdown does not match its total")
            write_cost = short * self.cache_write_5m + long * self.cache_write_1h
        multiplier = (
            self.long_context_multiplier
            if (
                self.long_context_threshold is not None
                and uncached + read + written > self.long_context_threshold
            )
            else Decimal(1)
        )
        return (
            (uncached * self.input + output * self.output + read * self.cache_read + write_cost)
            * multiplier
            / _MILLION
        )


class MeteredMessages:
    def __init__(self, ledger: BudgetLedger, receipts: Path, rates: MessagesRates):
        self.ledger = ledger
        self.receipts = receipts
        self.rates = rates

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    def request(
        self,
        sender: Sender,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        if payload.get("model") != self.rates.model:
            raise ValueError("Request model does not match the explicit rate card")
        if any(o["status"] == "uncertain" for o in self.ledger.status()["operations"]):
            raise ModelChargeUncertain("Outstanding model charge requires reconciliation")
        operation = f"model:{uuid4().hex}"
        path = self.receipts / f"{operation.removeprefix('model:')}.json"
        reservation = self.rates.reserve(_tokens(payload["max_tokens"]))
        self.ledger.reserve(operation, reservation, f"ProgramGen {self.rates.model}")
        receipt = {
            "operation_id": operation,
            "model": self.rates.model,
            "request_sha256": hashlib.sha256(
                json.dumps(payload, sort_keys=True).encode()
            ).hexdigest(),
            "reserved_usd": str(reservation),
            "rate_source": self.rates.source,
            "state": "reserved",
            "cost_basis": "provider_usage_at_configured_rates",
        }
        try:
            save_record(path, receipt)
        except BaseException:
            self.ledger.settle(
                operation, "0", evidence="Receipt persistence failed before dispatch"
            )
            raise
        try:
            result = sender(url, headers, payload, timeout)
            usage = result["usage"]
            cost = self.rates.cost(usage)
            if cost > reservation:
                raise ValueError("Provider usage exceeded the reserved rate-card bound")
            receipt.update(
                state="completed", usage=usage, cost_usd=str(cost), response_id=result.get("id")
            )
            save_record(path, receipt)
            self.ledger.settle(operation, cost, evidence=str(path))
        except BaseException as exc:
            # HTTP errors and truncated streams can still have billed processing.
            # Do not silently retry or discard those reservations.
            self.ledger.mark_uncertain(operation, f"Inspect response/billing; receipt={path}")
            receipt.update(state="uncertain", failure_type=type(exc).__name__)
            status = getattr(exc, "status", None)
            if isinstance(status, int) and 100 <= status <= 599:
                receipt["http_status"] = status
                detail = getattr(exc, "detail", None)
                error = detail.get("error") if isinstance(detail, dict) else None
                if isinstance(error, dict):
                    # Keep actionable validation/rate-limit diagnostics without
                    # persisting authentication headers or an echoed credential.
                    safe = {k: str(error[k]) for k in ("type", "message") if k in error}
                    for key, value in safe.items():
                        for header, secret in headers.items():
                            if secret and header.lower() in {"authorization", "x-api-key"}:
                                value = value.replace(secret, "[redacted]")
                                if secret.startswith("Bearer "):
                                    value = value.replace(secret[7:], "[redacted]")
                        safe[key] = value[:2000]
                    receipt["provider_error"] = safe
            save_record(path, receipt)
            if not isinstance(exc, Exception):
                raise
            raise ModelChargeUncertain(
                f"Model charge requires reconciliation: {operation}"
            ) from exc
        result["total_cost_usd"] = float(cost)
        return result


def dispatch(
    sender: Sender, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    meter = _ACTIVE.get()
    if meter is None:
        raise RuntimeError("ProgramGen model requests require a bound budget ledger")
    return meter.request(sender, url, headers, payload, timeout)
