# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Per-session delivery contracts, independent of model/provider configuration."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ResponseBudget:
    """Remember an observed response window within one bounded multi-part job."""

    max_tokens: int = 0


@dataclass(frozen=True)
class DeliveryContract:
    # Return mechanical feedback, or None when the complete result is usable.
    validate: Callable[[str], str | None]
    instruction: str
    response_only: bool = False
    response_budget: ResponseBudget | None = None


_DELIVERY = ContextVar("programgen_delivery_contract", default=None)


@contextmanager
def delivery_contract(
    validate,
    *,
    instruction: str,
    response_only: bool = False,
    response_budget: ResponseBudget | None = None,
):
    token = _DELIVERY.set(DeliveryContract(validate, instruction, response_only, response_budget))
    try:
        yield
    finally:
        _DELIVERY.reset(token)


def current_delivery() -> DeliveryContract | None:
    return _DELIVERY.get()


def preserve_previous(path: Path) -> Path | None:
    """Keep exact previous bytes before replacing a resumable log/checkpoint."""
    if not path.is_file():
        return None
    raw = path.read_bytes()
    saved = path.with_name(path.name + ".previous-" + hashlib.sha256(raw).hexdigest())
    try:
        with saved.open("xb") as stream:
            stream.write(raw)
    except FileExistsError:
        if saved.read_bytes() != raw:
            raise ValueError(f"previous evidence changed: {saved}") from None
    return saved
