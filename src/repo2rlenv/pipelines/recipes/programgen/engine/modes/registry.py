# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CreateConfig,
    RepoRef,
    RuntimeConfig,
)

if TYPE_CHECKING:
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import ModeHandler


ModeFactory = Callable[[CreateConfig, StageState, RepoRef], "ModeHandler"]
ModeBuildConfigFactory = Callable[["ModeBuildContext"], CreateConfig]


@dataclass(frozen=True)
class ModeBuildContext:
    """Inputs available when production prepares one mode's build check."""

    candidate: dict[str, Any]
    ref: RepoRef
    state_dir: Path
    runtime: RuntimeConfig
    binary: str | None = None
    base_config: CreateConfig | None = None

    @property
    def repo(self) -> str:
        return str(self.candidate.get("full_name") or f"{self.ref.owner}/{self.ref.name}")


@dataclass(frozen=True)
class ModeRegistration:
    handler_factory: ModeFactory
    build_config_factory: ModeBuildConfigFactory | None = None
    requires_base_config: bool = False


_REGISTRY: dict[str, ModeRegistration] = {}
_BUILTINS_LOADED = False
_BUILTINS_LOCK = threading.RLock()


def normalize_mode(mode: str) -> str:
    name = str(mode or "").strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise ValueError(f"invalid task mode name: {mode!r}")
    return name


def register_mode(
    mode: str,
    factory: ModeFactory,
    *,
    build_config_factory: ModeBuildConfigFactory | None = None,
    requires_base_config: bool = False,
    replace: bool = False,
) -> None:
    name = normalize_mode(mode)
    if name in _REGISTRY and not replace:
        raise ValueError(f"mode is already registered: {name}")
    _REGISTRY[name] = ModeRegistration(
        handler_factory=factory,
        build_config_factory=build_config_factory,
        requires_base_config=requires_base_config,
    )


def unregister_mode(mode: str) -> None:
    _REGISTRY.pop(normalize_mode(mode), None)


def registered_modes() -> tuple[str, ...]:
    _load_builtins()
    return tuple(sorted(_REGISTRY))


def create_mode_handler(
    mode: str,
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
) -> ModeHandler:
    registration = _registration(mode)
    return registration.handler_factory(config, state, ref)


def create_mode_build_config(
    mode: str,
    context: ModeBuildContext,
) -> CreateConfig:
    """Create the mode config without putting mode branches in production."""

    name = normalize_mode(mode)
    registration = _registration(name)
    if registration.requires_base_config and context.base_config is None:
        raise RuntimeError(f"{name.replace('_', '-')} build check requires a create config")
    if registration.build_config_factory is None:
        config = _default_build_config(name, context)
    else:
        config = registration.build_config_factory(context)
    return replace(config, mode=name.replace("_", "-"))


def _registration(mode: str) -> ModeRegistration:
    _load_builtins()
    name = normalize_mode(mode)
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise ValueError(f"unsupported task mode: {mode}") from exc


def _default_build_config(
    mode: str,
    context: ModeBuildContext,
) -> CreateConfig:
    base = context.base_config or CreateConfig(repo=context.repo)
    return replace(
        base,
        repo=context.repo,
        ref=context.ref.commit,
        mode=mode.replace("_", "-"),
        state_dir=context.state_dir,
        runtime=context.runtime,
        resume=True,
        agent=replace(base.agent, run_agent=False),
    )


def _reverse_build_config(context: ModeBuildContext) -> CreateConfig:
    return replace(
        _default_build_config("reverse", context),
        binary=context.binary,
        allow_trivial=True,
    )


def _forward_build_config(context: ModeBuildContext) -> CreateConfig:
    return _default_build_config("forward", context)


def _load_builtins() -> None:
    with _BUILTINS_LOCK:
        _load_builtins_locked()


def _load_builtins_locked() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.mode import ForwardMode
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.reverse.mode import ReverseMode

    register_mode(
        "reverse",
        ReverseMode,
        build_config_factory=_reverse_build_config,
    )
    register_mode(
        "forward",
        ForwardMode,
        build_config_factory=_forward_build_config,
        requires_base_config=True,
    )
    _BUILTINS_LOADED = True
