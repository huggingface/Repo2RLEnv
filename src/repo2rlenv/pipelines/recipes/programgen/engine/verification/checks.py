# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Small explicit checks: missing evidence never defaults to a pass."""

from __future__ import annotations

import math


class Checks:
    def __init__(self):
        self.records = []

    def require(self, name, condition, **evidence):
        self.records.append({"check": name, "passed": bool(condition), **evidence})

    def number(self, name, value, minimum, *, maximum=None):
        valid = (
            type(value) in (int, float)
            and math.isfinite(value)
            and value >= minimum
            and (maximum is None or value <= maximum)
        )
        self.require(
            name,
            valid,
            actual=value,
            minimum=minimum,
            **({"maximum": maximum} if maximum is not None else {}),
        )

    def report(self, **extra):
        return {
            "passed": all(row["passed"] for row in self.records),
            "checks": self.records,
            "errors": [row["check"] for row in self.records if not row["passed"]],
            **extra,
        }
