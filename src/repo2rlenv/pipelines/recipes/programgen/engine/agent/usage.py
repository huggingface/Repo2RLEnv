# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Per-session usage and cost accounting, independent of the model transport."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass
class GenerationCostCollector:
    health_locus: str | None = field(default=None, repr=False, kw_only=True)
    last_successful_response_at: float | None = field(default=None, init=False)
    models: set[str] = field(default_factory=set)
    sessions_attempted: int = 0
    sessions_reported: int = 0
    sessions_priced: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    num_turns: int = 0
    cost_usd: float = 0.0
    _lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )

    def _observe_service_response(self):
        self.last_successful_response_at = time.time()

    def record_attempt(self, model: str | None) -> None:
        with self._lock:
            self.sessions_attempted += 1
            if model:
                self.models.add(str(model))

    def record_result(self, message: Any, model: str | None) -> None:
        if type(message).__name__ != "ResultMessage":
            return
        usage = _message_usage(message)
        input_tokens = _usage_int(usage, "input_tokens")
        output_tokens = _usage_int(usage, "output_tokens")
        cache_read_tokens = _usage_int(usage, "cache_read_input_tokens", "cache_read_tokens")
        cache_creation_tokens = _usage_int(
            usage, "cache_creation_input_tokens", "cache_creation_tokens"
        )
        raw_cost = getattr(message, "total_cost_usd", None)
        try:
            cost = float(raw_cost) if raw_cost is not None else None
        except (TypeError, ValueError):
            cost = None
        token_total = input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens
        with self._lock:
            if model:
                self.models.add(str(model))
            self.sessions_reported += 1
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.cache_read_tokens += cache_read_tokens
            self.cache_creation_tokens += cache_creation_tokens
            self.num_turns += _safe_int(getattr(message, "num_turns", 0))
            if output_tokens > 0 and not getattr(message, "is_error", False):
                self._observe_service_response()
            if cost is not None and (cost > 0 or token_total == 0):
                self.sessions_priced += 1
                self.cost_usd += max(0.0, cost)

    def record_direct_result(
        self,
        *,
        usage: Mapping[str, Any] | None,
        model: str | None,
        num_turns: int = 0,
        total_cost_usd: Any = None,
        complete: bool = True,
    ) -> None:
        """Record one complete *or partial* direct Messages session.

        A Messages conversation can contain several HTTP turns.  The direct
        runner calls this exactly once after the conversation ends, so the
        accounting denominator remains sessions rather than requests.  A
        missing provider price is intentionally retained as an unpriced
        reported session instead of being mistaken for a free successful run.
        """

        usage = usage if isinstance(usage, Mapping) else {}
        input_tokens = _usage_int(usage, "input_tokens")
        output_tokens = _usage_int(usage, "output_tokens")
        cache_read_tokens = _usage_int(usage, "cache_read_input_tokens", "cache_read_tokens")
        cache_creation_tokens = _usage_int(
            usage, "cache_creation_input_tokens", "cache_creation_tokens"
        )
        try:
            cost = float(total_cost_usd) if total_cost_usd is not None else None
        except (TypeError, ValueError):
            cost = None
        token_total = input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens
        with self._lock:
            if model:
                self.models.add(str(model))
            self.sessions_reported += 1
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.cache_read_tokens += cache_read_tokens
            self.cache_creation_tokens += cache_creation_tokens
            self.num_turns += _safe_int(num_turns)
            if complete and output_tokens > 0:
                self._observe_service_response()
            # A transport/protocol/tool failure may still have provider usage,
            # but it is not a fully reported generation.  Keep its token
            # evidence while withholding the price so ``cost_complete`` cannot
            # claim success for a partial session.
            if complete and cost is not None and (cost > 0 or token_total == 0):
                self.sessions_priced += 1
                self.cost_usd += max(0.0, cost)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            if self.sessions_priced == self.sessions_reported == self.sessions_attempted:
                cost_source = "provider_reported"
            elif self.sessions_priced:
                cost_source = "partial_provider_reported"
            elif self.sessions_reported:
                cost_source = "unpriced_tokens"
            else:
                cost_source = "unavailable"
            return {
                "models": sorted(self.models),
                "last_successful_response_at": self.last_successful_response_at,
                "sessions_attempted": self.sessions_attempted,
                "sessions_reported": self.sessions_reported,
                "sessions_priced": self.sessions_priced,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens,
                "cache_creation_tokens": self.cache_creation_tokens,
                "num_turns": self.num_turns,
                "cost_usd": round(self.cost_usd, 12),
                "cost_source": cost_source,
                "cost_complete": (
                    self.sessions_attempted == self.sessions_reported == self.sessions_priced
                ),
            }


_ACTIVE_GENERATION_COST: ContextVar[GenerationCostCollector | None] = ContextVar(
    "programgen_generation_cost", default=None
)


@contextmanager
def generation_cost_scope(*, health_locus: str | None = None) -> Iterator[GenerationCostCollector]:
    collector = GenerationCostCollector(health_locus=health_locus)
    token = _ACTIVE_GENERATION_COST.set(collector)
    try:
        yield collector
    finally:
        _ACTIVE_GENERATION_COST.reset(token)


def _record_generation_attempt(model: str | None) -> None:
    collector = _ACTIVE_GENERATION_COST.get()
    if collector is not None:
        collector.record_attempt(model)


def _record_generation_result(message: Any, model: str | None) -> None:
    collector = _ACTIVE_GENERATION_COST.get()
    if collector is not None:
        collector.record_result(message, model)


def _record_direct_generation_result(
    *,
    usage: Mapping[str, Any] | None,
    model: str | None,
    num_turns: int,
    total_cost_usd: Any = None,
    complete: bool = True,
) -> None:
    """Record one completed/partial direct session as one provider result.

    A direct agent session may make several HTTP requests.  Summing their
    usage here and recording once keeps the production accounting invariant:
    one Program-Gen generation invocation equals one attempted session.
    """

    collector = _ACTIVE_GENERATION_COST.get()
    if collector is None:
        return
    collector.record_direct_result(
        usage=usage or {},
        model=model,
        num_turns=num_turns,
        total_cost_usd=total_cost_usd,
        complete=complete,
    )


def _message_usage(message: Any) -> Mapping[str, Any]:
    usage = getattr(message, "usage", None)
    return usage if isinstance(usage, Mapping) else {}


def _usage_int(usage: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        if key in usage:
            return _safe_int(usage.get(key))
    return 0


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
