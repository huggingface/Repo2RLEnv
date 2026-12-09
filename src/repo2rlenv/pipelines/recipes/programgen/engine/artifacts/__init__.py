# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated artifacts."""

from __future__ import annotations

import threading
from pathlib import Path

_verifiable_lock = threading.Lock()


def append_verifiable_task(output_dir: Path, task_id: str, quality: dict) -> None:
    if not quality.get("recommended_for_training"):
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    record = output_dir / "verifiable_tasks.txt"
    with _verifiable_lock:
        existing = set(record.read_text().splitlines()) if record.exists() else set()
        if task_id not in existing:
            with record.open("a") as f:
                f.write(task_id + "\n")
