"""Single-writer rolling counters for a mounted HF bucket. Never journal events."""

from __future__ import annotations

import json
import threading
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from repo2rlenv.usage.schema import FIELDS

RETENTION = 90
# Keep only marginal counts plus outcome by operation. Never index a user or run.
KEYS = {f"{key}/{value}" for key, values in FIELDS.items() for value in values}
KEYS.update(f"{op}/{result}" for op in FIELDS["operation"] for result in FIELDS["outcome"])


def load(root: Path) -> tuple[int, dict[str, Counter]]:
    """Alternating slots avoid depending on atomic rename on an object store."""
    latest = None
    damaged = False
    for slot in (0, 1):
        try:
            payload = json.loads((root / f"counts-{slot}.json").read_bytes())
            generation = payload["generation"]
            if type(generation) is not int or generation <= 0:
                raise ValueError
            days = {}
            for day, counts in payload["days"].items():
                if date.fromisoformat(day).isoformat() != day or not isinstance(counts, dict):
                    raise ValueError
                if any(key not in KEYS or type(v) is not int or v < 0 for key, v in counts.items()):
                    raise ValueError
                days[day] = Counter(counts)
            if latest is None or generation > latest[0]:
                latest = generation, days
        except FileNotFoundError:
            continue
        except (KeyError, ValueError, TypeError, AttributeError):
            damaged = True
    if damaged and latest is None:
        raise ValueError("No readable counters")
    return latest or (0, {})


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.generation, self.days = load(root)
        self.lock = threading.Lock()
        self.dirty = False
        self.refresh_backup = False

    def count(self, today: date, event: dict[str, str]) -> None:
        with self.lock:
            counts = self.days.setdefault(today.isoformat(), Counter())
            counts.update(f"{key}/{value}" for key, value in event.items())
            counts[f"{event['operation']}/{event['outcome']}"] += 1
            self.dirty = True

    def flush(self, today: date) -> None:
        with self.lock:
            cutoff = (today - timedelta(days=RETENTION)).isoformat()
            expired = [day for day in self.days if day <= cutoff]
            self.refresh_backup |= bool(expired)
            if not self.dirty and not self.refresh_backup:
                return
            for day in expired:
                del self.days[day]
            # Refresh both slots on expiry so stale days aren't retained as backups.
            for _ in range(2 if self.refresh_backup else 1):
                generation = self.generation + 1
                payload = json.dumps(
                    {"generation": generation, "days": self.days}, separators=(",", ":")
                )
                (self.root / f"counts-{generation % 2}.json").write_text(payload, encoding="utf-8")
                self.generation = generation
            self.dirty = False
            self.refresh_backup = False
