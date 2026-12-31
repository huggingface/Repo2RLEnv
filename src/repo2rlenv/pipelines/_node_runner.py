"""Freeze Node test commands at generation, so package.json can't steer grading.

`npm test` runs whatever `scripts.test` says in the package.json it finds, plus
`pretest` and `posttest`, and jest reads its settings from package.json's `jest`
key unless `--config` is given. Validation therefore resolves the command once,
against the base commit, and the frozen command is what validation measures
and what the task grades with:

* `npm test` / `npm run <name>` / `yarn [run] <name>` / `pnpm [run] <name>`
  become the base script bodies (with `pre`/`post` scripts for npm and yarn),
  arguments appended as npm does, run with the repository's own
  `node_modules/.bin` first on PATH;
* jest gets `--ci` (no new snapshots written), `--config <base config>`, and
  `--verbose` (stripping `--silent`/`--no-verbose`/`--verbose=false`) so
  multi-file suites emit per-test lines;
* mocha gets `--no-config --no-package` when the base has no mocha
  configuration to lose (otherwise its configuration files and package.json
  key are restored from base by the configuration guard), plus `--reporter spec`
  (stripping unsupported `--verbose`/`--silent`);
* vitest gets `--config <base config file>` when there is one, plus
  `--reporter=verbose` (stripping unsupported `--verbose`) so passing files are
  not collapsed to summary lines.

Every runner configuration source this leaves in play is restored from base by
`_pytest_config_guard` before the tests run (see its key and file lists).
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from functools import cache

_SCRIPT = re.compile(
    r"^(?P<tool>npm|yarn|pnpm)\s+(?:(?:run|run-script)\s+(?P<name>[\w:.-]+)|(?P<short>test|t))"
    r"(?P<rest>(?:\s.*)?)$"
)
_YARN_SCRIPT = re.compile(r"^(?P<tool>yarn|pnpm)\s+(?P<name>[\w:.-]+)(?P<rest>(?:\s.*)?)$")
_YARN_BUILTINS = {"add", "install", "remove", "upgrade", "exec", "dlx", "why", "info", "list"}
_JEST_CONFIGS = ("jest.config.js", "jest.config.ts", "jest.config.mjs", "jest.config.cjs")
_JEST_CONFIGS += ("jest.config.json",)
_VITEST_CONFIGS = tuple(
    f"{stem}.config.{ext}"
    for stem in ("vitest", "vite")
    for ext in ["ts", "js", "mts", "mjs", "cts", "cjs"]
)
_MOCHA_CONFIGS = tuple(
    f".mocharc{ext}" for ext in ("", ".js", ".cjs", ".json", ".jsonc", ".yml", ".yaml")
)
_QUOTED_OR_ESCAPED = re.compile(r"""'[^']*'|"(?:[^"\\]|\\[\s\S])*"|\\\r?\n|\\.""")
_SEPARATOR = re.compile(r"&&|\|\||[;|\n]")
# Match only at the command position of a shell segment (after optional grouping,
# negation, env/cross-env assignments, and npx/exec/node_modules/.bin launchers).
_RUNNER_CALL = re.compile(
    r"^[\s({]*(?:!\s+)?"
    r"(?:(?:env|cross-env)\s+|[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    r"(?:npx\s+(?:(?:--no-install|--yes|-y|--)\s+)*|"
    r"(?:pnpm|yarn)\s+exec\s+|"
    r"(?:node\s+)?(?:\./)?node_modules/\.bin/)?"
    r"(?P<runner>jest|vitest|mocha)(?=\s|$|[)}])"
)
_JEST_STRIP_FLAGS = re.compile(
    r"\s+(?:--silent(?:=(?:true|false))?|--no-verbose|--verbose=false)(?=\s|$|[)}])"
)
_VITEST_STRIP_FLAGS = re.compile(r"\s+--verbose(?:=(?:true|false))?(?=\s|$|[)}])")
_MOCHA_STRIP_FLAGS = re.compile(r"\s+(?:--verbose|--silent)(?=\s|$|[)}])")
_CONFIG_FLAG = re.compile(r"\s(?:--config|-c)(?=\s|=|$|[)}])")
_JEST_CI_FLAG = re.compile(r"\s--ci(?=\s|=|$|[)}])")
_JEST_REPORTER_FLAG = re.compile(
    r"\s(?:--verbose(?=\s|=true(?:\s|$|[)}])|$|[)}])|--reporters?(?=\s|=|$|[)}]))"
)
_VITEST_REPORTER_FLAG = re.compile(r"\s--reporter(?=\s|=|$|[)}])")
_MOCHA_NO_CONFIG_FLAG = re.compile(r"\s--no-config(?=\s|=|$|[)}])")
_MOCHA_REPORTER_FLAG = re.compile(r"\s(?:--reporter|-R)(?=\s|=|$|[)}])")


def _scripts(read_base: Callable[[str], str | None]) -> dict[str, str]:
    raw = read_base("package.json")
    try:
        manifest = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    return {k: v for k, v in (scripts or {}).items() if isinstance(v, str)}


def _resolve(segment: str, scripts: dict[str, str], depth: int = 0) -> str:
    """One `&&` segment with npm/yarn/pnpm script calls replaced by their bodies."""
    text = segment.strip()
    match = _SCRIPT.match(text)
    if match is None:
        match = _YARN_SCRIPT.match(text)
        if match is None or match.group("name") in _YARN_BUILTINS:
            return segment
        name = match.group("name")
    else:
        name = match.group("name") or "test"
    body = scripts.get(name)
    if body is None or depth >= 3:
        return segment
    rest = match.group("rest").strip()
    if rest.startswith("-- "):
        rest = rest[3:]
    elif rest == "--":
        rest = ""
    tool = match.group("tool")
    parts = []
    if tool in ("npm", "yarn") and f"pre{name}" in scripts:
        parts.append(resolve_command(scripts[f"pre{name}"], scripts, depth + 1))
    parts.append(resolve_command(f"{body} {rest}".strip(), scripts, depth + 1))
    if tool in ("npm", "yarn") and f"post{name}" in scripts:
        parts.append(resolve_command(scripts[f"post{name}"], scripts, depth + 1))
    return " && ".join(f"( {part} )" for part in parts)


def resolve_command(command: str, scripts: dict[str, str], depth: int = 0) -> str:
    masked = _mask_shell(command)
    bounds: list[tuple[int, int]] = []
    start = 0
    for sep in re.finditer(r"&&", masked):
        bounds.append((start, sep.start()))
        start = sep.end()
    bounds.append((start, len(command)))
    return " && ".join(_resolve(command[left:right], scripts, depth) for left, right in bounds)


def _segments(masked: str) -> list[tuple[int, int]]:
    bounds: list[tuple[int, int]] = []
    start = 0
    for sep in _SEPARATOR.finditer(masked):
        bounds.append((start, sep.start()))
        start = sep.end()
    bounds.append((start, len(masked)))
    return bounds


def _jest_config(read_base: Callable[[str], str | None]) -> str | None:
    config = next((name for name in _JEST_CONFIGS if read_base(name) is not None), None)
    if config is not None:
        return config
    raw = read_base("package.json")
    try:
        if raw and "jest" in json.loads(raw):
            return "package.json"
    except (ValueError, TypeError):
        pass
    return None


def _mocha_is_bare(read_base: Callable[[str], str | None]) -> bool:
    raw = read_base("package.json") or ""
    try:
        has_key = "mocha" in json.loads(raw) if raw else False
    except (ValueError, TypeError):
        has_key = True
    return not has_key and not any(read_base(name) is not None for name in _MOCHA_CONFIGS)


def _vitest_config(read_base: Callable[[str], str | None]) -> str | None:
    return next((name for name in _VITEST_CONFIGS if read_base(name) is not None), None)


def _mask_shell(command: str) -> str:
    """Replace quotes/escapes with same-length placeholders while joining `\\n` continuations."""

    def _replace(match: re.Match[str]) -> str:
        text = match[0]
        if text.startswith("\\") and text.endswith("\n"):
            return " " * len(text)
        return "_" * len(text)

    return _QUOTED_OR_ESCAPED.sub(_replace, command)


def _flag_runners(
    command: str,
    *,
    relocates: bool,
    jest_config: Callable[[], str | None],
    mocha_bare: Callable[[], bool],
    vitest_config: Callable[[], str | None],
) -> str:
    """Pin config and per-test reporter flags on each concrete Node runner call."""
    masked = _mask_shell(command)
    edits: list[tuple[int, int, str]] = []
    for seg_start, seg_end in _segments(masked):
        part = masked[seg_start:seg_end]
        call = _RUNNER_CALL.match(part)
        if call is None:
            continue
        runner = call.group("runner")
        call_end = seg_start + call.end()
        args = re.split(r"\s--(?=\s|$|[)}])", part[call.end() :], maxsplit=1)[0]
        flags: list[str] = []
        if runner == "jest":
            for m in _JEST_STRIP_FLAGS.finditer(args):
                edits.append((call_end + m.start(), call_end + m.end(), ""))
            if not relocates and not _CONFIG_FLAG.search(args):
                config = jest_config()
                if config is not None:
                    flags.append(f"--config {shlex.quote(config)}")
            if not _JEST_CI_FLAG.search(args):
                flags.append("--ci")
            if not _JEST_REPORTER_FLAG.search(args):
                flags.append("--verbose")
        elif runner == "vitest":
            for m in _VITEST_STRIP_FLAGS.finditer(args):
                edits.append((call_end + m.start(), call_end + m.end(), ""))
            if not relocates and not _CONFIG_FLAG.search(args):
                config = vitest_config()
                if config is not None:
                    flags.append(f"--config {shlex.quote(config)}")
            if not _VITEST_REPORTER_FLAG.search(args):
                flags.append("--reporter=verbose")
        elif runner == "mocha":
            for m in _MOCHA_STRIP_FLAGS.finditer(args):
                edits.append((call_end + m.start(), call_end + m.end(), ""))
            if not _MOCHA_NO_CONFIG_FLAG.search(args) and mocha_bare():
                flags.append("--no-config --no-package")
            if not _MOCHA_REPORTER_FLAG.search(args):
                flags.append("--reporter spec")
        if flags:
            edits.append((call_end, call_end, " " + " ".join(flags)))
    for start, end, text in sorted(edits, key=lambda item: (item[0], item[1]), reverse=True):
        command = command[:start] + text + command[end:]
    return command


def freeze_node_commands(test_cmds: list[str], read_base: Callable[[str], str | None]) -> list[str]:
    """`test_cmds` with package.json indirection resolved against base (see module doc)."""
    joined = " && ".join(test_cmds)
    if not re.search(r"\b(npm|yarn|pnpm|jest|mocha|vitest)\b", joined):
        return test_cmds
    cached_read = cache(read_base)
    scripts = _scripts(cached_read)
    frozen = [resolve_command(cmd, scripts) for cmd in test_cmds]
    # Config paths are relative to the repository root; a command that changes
    # directory keeps its config flags as they are.
    relocates = any(re.search(r"(^|[\s;&|(])cd\s", _mask_shell(cmd)) for cmd in frozen)
    jest_config = cache(lambda: _jest_config(cached_read))
    mocha_bare = cache(lambda: _mocha_is_bare(cached_read))
    vitest_config = cache(lambda: _vitest_config(cached_read))
    out = []
    for original, cmd in zip(test_cmds, frozen, strict=True):
        if cmd != original or re.search(r"\b(jest|mocha|vitest)\b", cmd):
            cmd = 'export PATH="$PWD/node_modules/.bin:$PATH" && ' + cmd
        cmd = _flag_runners(
            cmd,
            relocates=relocates,
            jest_config=jest_config,
            mocha_bare=mocha_bare,
            vitest_config=vitest_config,
        )
        out.append(cmd)
    return out
