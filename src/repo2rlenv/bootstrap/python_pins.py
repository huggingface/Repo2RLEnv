"""Snapshot and replay exact Python package pins across bootstrap and inline recipes."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence

PYTHON_CONSTRAINTS_PATH = "/tmp/r2e-constraints.txt"

_PEP440_VERSION_RE = re.compile(
    r"^(?:[1-9][0-9]*!)?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*"
    r"(?:(?:a|b|rc)(?:0|[1-9][0-9]*))?(?:\.post(?:0|[1-9][0-9]*))?"
    r"(?:\.dev(?:0|[1-9][0-9]*))?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?$",
    re.IGNORECASE,
)
_PIN_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)$")
_ACTIVATE_RE = re.compile(r"(?:^|[;&|(\s])(?:\.|source)\s+([^\s;&|]+/bin/activate)(?=$|[;&|\s])")
_VENV_BIN_RE = re.compile(
    r"(?:^|[;&|(\s])([^\s;&|]+/bin)/(?:python(?:3(?:\.\d+)?)?|pytest)(?=$|[;&|\s])"
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PIP_NAME_RE = re.compile(r"^(?:.+/)?pip(?:3(?:\.\d+)?)?$")
_PYTHON_NAME_RE = re.compile(r"^(?:.+/)?python(?:3(?:\.\d+)?)?$")
_UV_NAME_RE = re.compile(r"^(?:.+/)?uv$")

# Inline stdlib-only probe executed inside the committed Python container.
_PROBE_PYTHON_SCRIPT = (
    "import importlib.metadata as m, json, re\n"
    "ver_re = re.compile("
    r"r'^([1-9][0-9]*!)?(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*"
    r"((a|b|rc)(0|[1-9][0-9]*))?(\.post(0|[1-9][0-9]*))?"
    r"(\.dev(0|[1-9][0-9]*))?(\+[a-z0-9]+(\.[a-z0-9]+)*)?$', re.IGNORECASE)\n"
    "pkgs = {}\n"
    "for d in m.distributions():\n"
    "    name = (d.metadata.get('Name') or '').strip()\n"
    "    ver = (d.version or '').strip()\n"
    "    if not name or not ver or not ver_re.match(ver):\n"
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
    "    key = re.sub(r'[-_.]+', '-', name).lower()\n"
    "    if key == 'pip':\n"
    "        continue\n"
    "    pkgs[key] = f'{name}=={ver}'\n"
    "for line in sorted(pkgs.values(), key=str.lower):\n"
    "    print(line)\n"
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


def extract_python_env_prefix(
    test_cmds: Sequence[object] = (),
    rebuild_cmds: Sequence[object] = (),
) -> str:
    """Extract any virtualenv activation or bin-PATH prefix used by `test_cmds`."""
    for cmd in (*test_cmds, *rebuild_cmds):
        text = str(cmd)
        if m := _ACTIVATE_RE.search(text):
            target = m.group(1)
            quoted = target if target.startswith(("$", "~")) else shlex.quote(target)
            return f". {quoted} && "
    for cmd in (*test_cmds, *rebuild_cmds):
        text = str(cmd)
        if m := _VENV_BIN_RE.search(text):
            bin_dir = m.group(1)
            if bin_dir in ("/usr/bin", "/usr/local/bin", "/bin"):
                continue
            quoted = bin_dir if bin_dir.startswith(("$", "~")) else shlex.quote(bin_dir)
            return f'export PATH={quoted}:"$PATH" && '
    return ""


def python_probe_shell_command(
    test_cmds: Sequence[object] = (),
    rebuild_cmds: Sequence[object] = (),
) -> str:
    """Build a shell command that prints sorted `name==version` constraints inside Docker."""
    prefix = extract_python_env_prefix(test_cmds, rebuild_cmds)
    quoted_script = shlex.quote(_PROBE_PYTHON_SCRIPT)
    return (
        f"{prefix}"
        "if command -v python >/dev/null 2>&1; then py=python; "
        "elif command -v python3 >/dev/null 2>&1; then py=python3; "
        "else exit 0; fi; "
        f'"$py" -c {quoted_script}'
    )


def _scan_shell_tokens(cmd: str) -> list[tuple[str, int, int]]:
    """Lex shell command separators and words outside quotes with original spans."""
    tokens: list[tuple[str, int, int]] = []
    n = len(cmd)
    i = 0
    while i < n:
        if cmd[i] == "\\" and i + 1 < n and cmd[i + 1] == "\n":
            i += 2
            continue
        if cmd[i].isspace():
            if cmd[i] == "\n":
                tokens.append(("\n", i, i + 1))
            i += 1
            continue
        if cmd[i : i + 2] in ("&&", "||"):
            tokens.append((cmd[i : i + 2], i, i + 2))
            i += 2
            continue
        if cmd[i] in ";|&(){}":
            tokens.append((cmd[i], i, i + 1))
            i += 1
            continue

        start = i
        chars: list[str] = []
        in_single = False
        in_double = False
        while i < n:
            ch = cmd[i]
            if in_single:
                if ch == "'":
                    in_single = False
                else:
                    chars.append(ch)
                i += 1
            elif in_double:
                if ch == "\\" and i + 1 < n:
                    chars.append(cmd[i + 1])
                    i += 2
                elif ch == '"':
                    in_double = False
                    i += 1
                else:
                    chars.append(ch)
                    i += 1
            else:
                if ch == "\\" and i + 1 < n:
                    if cmd[i + 1] == "\n":
                        i += 2
                        continue
                    chars.append(cmd[i + 1])
                    i += 2
                elif ch == "'":
                    in_single = True
                    i += 1
                elif ch == '"':
                    in_double = True
                    i += 1
                elif ch.isspace() or ch in ";|&(){}":
                    break
                else:
                    chars.append(ch)
                    i += 1
        tokens.append(("".join(chars), start, i))
    return tokens


def _find_install_token_index(words: list[tuple[str, int, int]]) -> int | None:
    """If a simple command runs `pip install` / `python -m pip install` / `uv pip install`,
    return the index of its `install` token in `words`."""
    idx = 0
    while idx < len(words):
        text = words[idx][0]
        if text in ("then", "do", "else", "elif", "!") or _ENV_ASSIGN_RE.match(text):
            idx += 1
            continue
        break
    if idx >= len(words):
        return None

    exe = words[idx][0]
    rest = [w[0] for w in words[idx + 1 :]]
    if _PIP_NAME_RE.match(exe) and len(rest) >= 1 and rest[0] == "install":
        return idx + 1
    if _PYTHON_NAME_RE.match(exe):
        # Allow Python interpreter flags without arguments (-u, -E, -s, -I, -O) before `-m`.
        j = idx + 1
        while j < len(words) and words[j][0].startswith("-") and words[j][0] != "-m":
            j += 1
        if (
            j + 2 < len(words)
            and words[j][0] == "-m"
            and words[j + 1][0] == "pip"
            and words[j + 2][0] == "install"
        ):
            return j + 2
    if _UV_NAME_RE.match(exe) and len(rest) >= 2 and rest[0] == "pip" and rest[1] == "install":
        return idx + 2
    return None


def pin_python_installs(cmd: str, constraint_path: str = PYTHON_CONSTRAINTS_PATH) -> str:
    """Insert `-c <constraint_path>` after every `pip install` / `uv pip install` invocation."""
    tokens = _scan_shell_tokens(cmd)
    separators = {"&&", "||", ";", "|", "&", "\n", "(", ")", "{", "}"}

    segments: list[list[tuple[str, int, int]]] = []
    cur: list[tuple[str, int, int]] = []
    for tok in tokens:
        if tok[0] in separators:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)

    insert_offsets: list[int] = []
    for words in segments:
        inst_idx = _find_install_token_index(words)
        if inst_idx is None:
            continue
        tail = [w[0] for w in words[inst_idx + 1 :]]
        if constraint_path in tail or any(arg in ("-h", "--help") for arg in tail):
            continue
        insert_offsets.append(words[inst_idx][2])

    if not insert_offsets:
        return cmd

    flag = f" -c {shlex.quote(constraint_path)}"
    out = cmd
    for offset in reversed(insert_offsets):
        out = out[:offset] + flag + out[offset:]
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
