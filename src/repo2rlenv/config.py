"""Load GenerationInput from YAML, TOML, or build it from CLI flags.

Convention: --config <path> loads a file; CLI flags override file fields.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from repo2rlenv.spec.input import GenerationInput


def load_config_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        loaded = yaml.safe_load(text)
        if loaded is None:
            return {}
    elif suffix == ".toml":
        try:
            import tomllib  # py3.11+
        except ImportError:  # pragma: no cover
            import tomli as tomllib  # type: ignore[import-not-found]
        loaded = tomllib.loads(text)
    elif suffix == ".json":
        import json

        loaded = json.loads(text)
    else:
        raise ValueError(f"unsupported config format: {path.suffix}")
    if not isinstance(loaded, dict):
        raise ValueError(f"config file must contain a mapping, got {type(loaded).__name__}: {path}")
    return loaded


def merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into `base` (override wins) without aliasing."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if v is None:
            continue
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_generation_input(
    config_path: Path | None,
    overrides: dict[str, Any] | None = None,
) -> GenerationInput:
    raw: dict[str, Any] = {}
    if config_path is not None:
        raw = load_config_file(config_path)
    if overrides:
        raw = merge(raw, overrides)
    return GenerationInput.model_validate(raw)
