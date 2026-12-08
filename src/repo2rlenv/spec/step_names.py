"""Portable step identifiers shared by emission and static validation.

These constraints follow Harbor's task format without importing its runtime.
"""

from __future__ import annotations

import re
import unicodedata

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_DEVICE = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$", re.IGNORECASE)


def is_portable_step_name(name: object) -> bool:
    if not isinstance(name, str):
        return False
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return (
        bool(name.strip())
        and name not in (".", "..")
        and not name.endswith((".", " "))
        and not _INVALID.search(name)
        and not _DEVICE.fullmatch(name.partition(".")[0].rstrip(" "))
        and size <= 255
    )


def step_name_key(name: str) -> str:
    """Detect collisions on case-insensitive, Unicode-normalizing filesystems."""
    return unicodedata.normalize("NFC", name).casefold()
