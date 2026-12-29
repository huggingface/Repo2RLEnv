"""Snapshot and replay exact Python package pins across bootstrap and inline recipes."""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Sequence
from typing import NamedTuple

logger = logging.getLogger(__name__)

PYTHON_CONSTRAINTS_PATH = "/tmp/r2e-constraints.txt"

_PEP440_VERSION_RE = re.compile(
    r"^(?:[1-9][0-9]*!)?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*"
    r"(?:(?:a|b|rc)(?:0|[1-9][0-9]*))?(?:\.post(?:0|[1-9][0-9]*))?"
    r"(?:\.dev(?:0|[1-9][0-9]*))?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?$",
    re.IGNORECASE,
)
_PIN_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PIP_NAME_RE = re.compile(r"^(?:.+/)?pip(?:3(?:\.\d+)?)?$")
_PYTHON_NAME_RE = re.compile(r"^(?:.+/)?python(?:3(?:\.\d+)?)?$")
_PYTEST_NAME_RE = re.compile(r"^(?:.+/)?(?:pytest|py\.test)$")
_UV_NAME_RE = re.compile(r"^(?:.+/)?uv$")
_INSTALL_TEXT_RE = re.compile(r"\bpip(?:3(?:\.\d+)?)?\s+install\b")

# One shell word. Command substitution, heredocs, and ANSI-C quoting never match.
_WORD_RE = re.compile(
    r"""(?:
        \\.                                   # escaped character
      | '[^']*'                               # single-quoted text
      | "(?:\\.|[^"\\`$]|\$(?!\())*"         # double-quoted text, plain expansions only
      | \$(?!['"(])                           # start of a plain expansion
      | >&                                    # descriptor redirect, e.g. 2>&1
      | <(?![<(])                             # input redirect
      | [^\s\\'"`$;|&()<]
    )+""",
    re.VERBOSE | re.DOTALL,
)
_UV_RUN_FLAGS = {"--active", "--all-extras", "--all-groups", "--dev", "--frozen", "--locked"}
_UV_RUN_VALUE_FLAGS = {"--directory", "--extra", "--group", "--project", "--python", "-p"}

# Inline stdlib-only probe executed inside the committed Python container.
_PROBE_PYTHON_SCRIPT = (
    "import importlib.metadata as m, json, re, sys\n"
    # Drop the working directory `-c` adds, so a checkout's own egg-info is not a pin.
    "sys.path[:] = [p for p in sys.path if p]\n"
    f"ver_re = re.compile({_PEP440_VERSION_RE.pattern!r}, re.IGNORECASE)\n"
    "pkgs, seen = {}, set()\n"
    "for d in m.distributions():\n"
    "    name = (d.metadata.get('Name') or '').strip()\n"
    "    ver = (d.version or '').strip()\n"
    "    key = re.sub(r'[-_.]+', '-', name).lower()\n"
    # The first match on sys.path is the one the interpreter imports.
    "    if not name or key in seen:\n"
    "        continue\n"
    "    seen.add(key)\n"
    "    if not ver_re.match(ver):\n"
    "        continue\n"
    "    try:\n"
    "        du = d.read_text('direct_url.json')\n"
    "    except Exception:\n"
    "        du = None\n"
    "    if du:\n"
    "        try:\n"
    "            info = json.loads(du)\n"
    "        except Exception:\n"
    "            info = {}\n"
    "        if info.get('dir_info', {}).get('editable') or info.get('vcs_info'):\n"
    "            continue\n"
    "        if str(info.get('url', '')).startswith('file:'):\n"
    "            continue\n"
    "    try:\n"
    "        installer = (d.read_text('INSTALLER') or '').strip().lower()\n"
    "    except Exception:\n"
    "        installer = ''\n"
    "    loc = str(getattr(d, '_path', '') or '')\n"
    "    if '/dist-packages/' in loc and installer not in ('pip', 'uv', 'poetry', 'pdm'):\n"
    "        continue\n"
    "    if key == 'pip':\n"
    "        continue\n"
    "    pkgs[key] = f'{name}=={ver}'\n"
    "for key in sorted(pkgs):\n"
    "    print(pkgs[key])\n"
)


def normalize_dist_name(name: str) -> str:
    """Return the PEP 503 canonical distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def sanitize_python_constraints(raw: object) -> list[str]:
    """Validate, deduplicate, and sort `pkg==version` constraint lines."""
    if isinstance(raw, str):
        items: Sequence[object] = raw.splitlines()
    elif isinstance(raw, (list, tuple)):
        items = raw
    else:
        return []

    by_key: dict[str, str] = {}
    for item in items:
        if not isinstance(item, str):
            continue
        stripped = item.strip()
        m = _PIN_LINE_RE.match(stripped)
        if not m:
            continue
        name, ver = m.group(1), m.group(2)
        if not _PEP440_VERSION_RE.match(ver):
            continue
        key = normalize_dist_name(name)
        if key == "pip":
            continue
        by_key[key] = f"{name}=={ver}"
    return [by_key[key] for key in sorted(by_key)]


def uses_python_environment(
    language: str | None,
    test_cmds: Sequence[object] = (),
    rebuild_cmds: Sequence[object] = (),
) -> bool:
    """Return True when the bootstrap setup targets Python / pytest."""
    if (language or "").strip().lower() == "python":
        return True
    joined = " ".join(str(c) for c in (*test_cmds, *rebuild_cmds))
    return bool(re.search(r"\b(?:pytest|python(?:3(?:\.\d+)?)?|pip(?:3)?)\b", joined))


class _Word(NamedTuple):
    text: str  # value after quote removal
    raw: str  # source text
    end: int  # offset just past the word


def _split_commands(script: str) -> list[tuple[str, list[_Word]]] | None:
    """Split `script` into (preceding operator, words) simple commands.

    Return None for syntax this lexer does not model (heredocs, substitutions,
    subshells, comments, background jobs, multi-line scripts).
    """
    commands: list[tuple[str, list[_Word]]] = [("", [])]
    i = 0
    while i < len(script):
        if script.startswith("\\\n", i):
            i += 2
        elif script[i] in " \t":
            i += 1
        elif script.startswith(("&&", "||"), i):
            commands.append((script[i : i + 2], []))
            i += 2
        elif script[i] in ";|":
            commands.append((script[i], []))
            i += 1
        else:
            m = _WORD_RE.match(script, i)
            if m is None or script[i] == "#":
                return None
            raw = m.group()
            text = "".join(shlex.split(raw.replace("\\\n", "")))
            commands[-1][1].append(_Word(text, raw, m.end()))
            i = m.end()
    return [(op, words) for op, words in commands if words]


def _split_assignments(words: list[_Word]) -> tuple[list[_Word], list[_Word]]:
    """Separate leading `NAME=value` words from the command they apply to."""
    idx = 0
    while idx < len(words) and _ENV_ASSIGN_RE.match(words[idx].raw):
        idx += 1
    return words[:idx], words[idx:]


# POSIX shell resolver that probes the Python interpreter behind a pytest console
# script without eval: direct `#!` (with optional whitespace or startup flags),
# `#!/usr/bin/env [-S] python...`, and pip/uv/distlib `#!/bin/sh` `'''exec'`
# wrappers used for >127-byte or space-containing virtualenv paths.
_PYTEST_PROBE_SHELL = r"""(set -f
r2e_exe=$(command -v -- {exe}) && [ -f "$r2e_exe" ] && [ -r "$r2e_exe" ] && [ -x "$r2e_exe" ] || exit 3
r2e_cr=$(printf '\r')
{{ IFS= read -r r2e_line || :; IFS= read -r r2e_line2 || :; }} < "$r2e_exe"
r2e_line=${{r2e_line%"$r2e_cr"}}
r2e_line2=${{r2e_line2%"$r2e_cr"}}
case "$r2e_line" in
  '#!'*) r2e_spec=${{r2e_line#??}} ;;
  *) echo "no Python shebang in $r2e_exe" >&2; exit 3 ;;
esac
r2e_trim() {{
  r2e_v=$1
  r2e_v=${{r2e_v#"${{r2e_v%%[![:blank:]]*}}"}}
  r2e_v=${{r2e_v%"${{r2e_v##*[![:blank:]]}}"}}
}}
r2e_next() {{
  r2e_trim "$1"
  r2e_tok=''
  r2e_rem=$r2e_v
  case "$r2e_rem" in
    \'*)
      while :; do
        case "$r2e_rem" in
          \'*)
            r2e_rem=${{r2e_rem#?}}
            case "$r2e_rem" in *\'*) ;; *) return 1 ;; esac
            r2e_tok=$r2e_tok${{r2e_rem%%\'*}}
            r2e_rem=${{r2e_rem#*\'}} ;;
          \"\'\"*)
            r2e_tok=$r2e_tok"'"
            r2e_rem=${{r2e_rem#???}} ;;
          \\\'*)
            r2e_tok=$r2e_tok"'"
            r2e_rem=${{r2e_rem#??}} ;;
          ''|[[:blank:]]*) break ;;
          *) return 1 ;;
        esac
      done ;;
    \"*)
      r2e_rem=${{r2e_rem#?}}
      case "$r2e_rem" in *\"*) ;; *) return 1 ;; esac
      r2e_tok=${{r2e_rem%%\"*}}
      r2e_rem=${{r2e_rem#*\"}}
      case "$r2e_tok" in *'$'*|*'`'*|*'\'*) return 1 ;; esac
      case "$r2e_rem" in ''|[[:blank:]]*) ;; *) return 1 ;; esac ;;
    *)
      r2e_tok=${{r2e_rem%%[[:blank:]]*}}
      r2e_rem=${{r2e_rem#"$r2e_tok"}}
      case "$r2e_tok" in ''|*'$'*|*'`'*|*'\'*|*'"'*|*"'"*|*';'*|*'&'*|*'|'*|*'<'*|*'>'*|*'('*|*')'*) return 1 ;; esac ;;
  esac
  r2e_trim "$r2e_rem"
  r2e_rem=$r2e_v
}}
r2e_is_py() {{
  case "${{1##*/}}" in
    python|python[0-9]|python[0-9].[0-9]|python[0-9].[0-9][0-9]|python[0-9].[0-9][mt]|python[0-9].[0-9][0-9][mt]) return 0 ;;
    *) return 1 ;;
  esac
}}
r2e_is_flag() {{
  case "$1" in
    -[BEIOPsu]*) case "${{1#-}}" in *[!BEIOPsu]*) return 1 ;; esac; return 0 ;;
    *) return 1 ;;
  esac
}}
r2e_trim "$r2e_spec"
r2e_cmd=${{r2e_v%%[[:blank:]]*}}
r2e_rest=${{r2e_v#"$r2e_cmd"}}
r2e_trim "$r2e_rest"
r2e_rest=$r2e_v
case "$r2e_cmd" in */*) ;; *) echo "no Python shebang in $r2e_exe" >&2; exit 3 ;; esac
r2e_sh=0
r2e_split=0
case "${{r2e_cmd##*/}}" in
  sh) [ -z "$r2e_rest" ] && [ -x "$r2e_cmd" ] && r2e_sh=1 ;;
  env) [ "$r2e_rest" = sh ] && [ -x "$r2e_cmd" ] && r2e_sh=1 ;;
esac
if [ "$r2e_sh" -eq 1 ]; then
  r2e_trim "$r2e_line2"
  case "$r2e_v" in
    "'''exec' "*' "$0" "$@"')
      r2e_spec=${{r2e_v#"'''exec' "}}
      r2e_spec=${{r2e_spec%' "$0" "$@"'}}
      r2e_next "$r2e_spec" || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
      r2e_cmd=$r2e_tok
      r2e_rest=$r2e_rem
      r2e_split=1 ;;
    *) echo "no Python shebang in $r2e_exe" >&2; exit 3 ;;
  esac
fi
case "${{r2e_cmd##*/}}" in
  env)
    command -v -- "$r2e_cmd" >/dev/null 2>&1 || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
    case "$r2e_rest" in
      -S[[:blank:]]*) r2e_split=1; r2e_trim "${{r2e_rest#-S}}"; r2e_rest=$r2e_v ;;
    esac
    case "$r2e_rest" in
      --[[:blank:]]*) r2e_trim "${{r2e_rest#--}}"; r2e_rest=$r2e_v ;;
    esac
    r2e_next "$r2e_rest" || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
    r2e_cmd=$r2e_tok
    r2e_rest=$r2e_rem
    if [ -n "$r2e_rest" ] && [ "$r2e_split" -ne 1 ]; then
      echo "no Python shebang in $r2e_exe" >&2; exit 3
    fi ;;
esac
r2e_is_py "$r2e_cmd" || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
set --
if [ -n "$r2e_rest" ]; then
  if [ "$r2e_split" -eq 1 ]; then
    while [ -n "$r2e_rest" ]; do
      r2e_tok=${{r2e_rest%%[[:blank:]]*}}
      r2e_rest=${{r2e_rest#"$r2e_tok"}}
      r2e_trim "$r2e_rest"
      r2e_rest=$r2e_v
      r2e_is_flag "$r2e_tok" || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
      set -- "$@" "$r2e_tok"
    done
  else
    r2e_is_flag "$r2e_rest" || {{ echo "no Python shebang in $r2e_exe" >&2; exit 3; }}
    set -- "$r2e_rest"
  fi
fi
command -- "$r2e_cmd" "$@" -c {script})"""


def _interpreter_probe(words: list[_Word]) -> str | None:
    """Return a command running the probe in the interpreter behind a test command."""
    script = shlex.quote(_PROBE_PYTHON_SCRIPT)
    exe = words[0]
    if _PYTHON_NAME_RE.match(exe.text):
        return f"{exe.raw} -c {script}"
    if _PYTEST_NAME_RE.match(exe.text):
        # A console script names its interpreter in the shebang; PATH may hold another.
        return _PYTEST_PROBE_SHELL.format(exe=exe.raw, script=script)
    if _UV_NAME_RE.match(exe.text) and len(words) > 2 and words[1].text == "run":
        idx = 2
        while idx < len(words) and words[idx].text.startswith("-"):
            flag = words[idx].text
            if flag in _UV_RUN_VALUE_FLAGS:
                idx += 2
            elif flag in _UV_RUN_FLAGS or flag == "--no-sync":
                idx += 1
            else:
                return None
        if idx < len(words) and (
            _PYTHON_NAME_RE.match(words[idx].text) or _PYTEST_NAME_RE.match(words[idx].text)
        ):
            # --no-sync reads the validated environment instead of updating it.
            flags = [w.raw for w in words[2:idx] if w.text != "--no-sync"]
            return " ".join([exe.raw, "run", "--no-sync", *flags, "python", "-c", script])
    return None


def python_probe_shell_command(test_cmds: Sequence[object] = ()) -> str | None:
    """Build a command printing `name==version` pins from the test interpreter.

    The working directory, exports, and activation that precede the test runner are
    replayed. Return None unless every test command uses one identifiable interpreter.
    """
    # Bootstrap verification joins test_cmds the same way, so state carries across entries.
    commands = _split_commands(" && ".join(str(c) for c in test_cmds))
    if commands is None:
        return None
    setup: list[str] = []
    probes: set[str] = set()
    for idx, (op, words) in enumerate(commands):
        if op == "|" and probes:
            continue  # output filter, e.g. `pytest | tail`
        next_op = commands[idx + 1][0] if idx + 1 < len(commands) else ""
        assignments, command = _split_assignments(words)
        exports = [f"export {word.raw}" for word in assignments]
        if not command or command[0].text in ("cd", ".", "source", "export"):
            if op == "||" or next_op in ("|", "||") or (assignments and command):
                return None
            if probes:
                return None  # a later test command may run in a different environment
            setup.extend(exports or [" ".join(word.raw for word in command)])
        elif probes and command[0].text in ("true", ":", "echo"):
            continue
        else:
            probe = _interpreter_probe(command)
            if probe is None:
                return None
            probes.add(" && ".join([*exports, probe]))
    if len(probes) != 1:
        return None
    return " && ".join([*setup, probes.pop()])


def _install_word(words: list[_Word]) -> _Word | None:
    """Return the `install` word of a pip, `python -m pip`, or `uv pip` command."""
    _, command = _split_assignments(words)
    texts = [word.text for word in command]
    idx = 0
    if texts and _PYTHON_NAME_RE.match(texts[0]):
        idx = 1
        while idx < len(texts) and texts[idx].startswith("-") and texts[idx] != "-m":
            idx += 1
        if texts[idx : idx + 2] != ["-m", "pip"]:
            return None
        idx += 1
    elif texts and _UV_NAME_RE.match(texts[0]):
        if texts[1:2] != ["pip"]:
            return None
        idx = 1
    elif not texts or not _PIP_NAME_RE.match(texts[0]):
        return None
    return command[idx + 1] if texts[idx + 1 : idx + 2] == ["install"] else None


def pin_python_installs(cmd: str, constraint_path: str = PYTHON_CONSTRAINTS_PATH) -> str:
    """Insert `-c <constraint_path>` after each unambiguous pip install invocation.

    Commands using unsupported shell syntax are returned verbatim.
    """
    installs = [word for _, words in _split_commands(cmd) or [] if (word := _install_word(words))]
    out = cmd
    for word in reversed(installs):
        out = f"{out[: word.end]} -c {shlex.quote(constraint_path)}{out[word.end :]}"
    if len(_INSTALL_TEXT_RE.findall(cmd)) > len(installs):
        logger.warning("left pip install text unpinned in rebuild command")
    return out


def format_constraints_write_command(
    constraints: Sequence[str],
    constraint_path: str = PYTHON_CONSTRAINTS_PATH,
    *,
    chunk_size: int = 60,
) -> str:
    """Format a POSIX shell command that writes `constraints` to `constraint_path`."""
    qpath = shlex.quote(constraint_path)
    parts: list[str] = []
    for idx in range(0, len(constraints), chunk_size):
        chunk = constraints[idx : idx + chunk_size]
        redir = ">" if idx == 0 else ">>"
        args = " ".join(shlex.quote(item) for item in chunk)
        parts.append(f"printf '%s\\n' {args} {redir} {qpath}")
    return " && ".join(parts)
