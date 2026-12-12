# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated agent direct."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from math import ceil, isfinite
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.network import validate_service_url

_TOOL_NAMES = ("Read", "Write", "Edit", "MultiEdit", "Bash", "Glob", "Grep", "LS")


_TOOL_ALIASES = {
    "read": "Read",
    "read_file": "Read",
    "read-file": "Read",
    "write": "Write",
    "write_file": "Write",
    "write-file": "Write",
    "edit": "Edit",
    "edit_file": "Edit",
    "edit-file": "Edit",
    "multiedit": "MultiEdit",
    "multi_edit": "MultiEdit",
    "multi-edit": "MultiEdit",
    "bash": "Bash",
    "shell": "Bash",
    "glob": "Glob",
    "grep": "Grep",
    "ls": "LS",
    "list": "LS",
    "list_directory": "LS",
    "list-directory": "LS",
}


_SYSTEM_PATH_PREFIXES = ("/bin/", "/dev/", "/proc/", "/sys/", "/usr/")


_TMP_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:tmp)(?:/[A-Za-z0-9._+@%:=,-]+)+")


def is_custom_model(model: str | None) -> bool:
    """Return whether *model* is not a Claude Code native model/alias."""

    value = str(model or "").strip().lower()
    return bool(value) and not value.startswith(("claude-", "sonnet", "opus", "haiku"))


def endpoint_url(base_url: str | None) -> str:
    """Normalize an Anthropic-compatible base URL to ``/v1/messages``."""

    base = validate_service_url(base_url or "").rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


ROUTING_KEY_HEADER = "x-litellm-routing-key"


_ROUTING_KEY_LIMIT = 1024


def routing_key_for(cwd: Path) -> str:
    """Stable per-task key for the gateway's sticky routing.

    The LiteLLM gateways bind ``x-litellm-routing-key`` to one backend so every
    turn of a task's conversations hits the same prefix cache. The key is the
    task workspace identity (``work/<owner>__<repo>.<sha>``, or that directory's
    ``repo`` child), prefixed with the production mode so the two modes of one
    candidate never share a binding.
    """
    root = cwd.expanduser().resolve()
    if root.name == "repo":
        root = root.parent
    mode = next(
        (part for part in reversed(root.parts) if part in {"reverse", "forward"}),
        "task",
    )
    raw = f"programgen/{mode}/{root.name}"
    safe = re.sub(r"[^A-Za-z0-9_.@/-]", "-", raw)
    if len(safe) > _ROUTING_KEY_LIMIT:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        safe = safe[: _ROUTING_KEY_LIMIT - 13] + "-" + digest
    return safe


def agent_setting(config: Any, name: str, default: Any = None) -> Any:
    """Read a local transport setting with its documented default."""
    value = getattr(config, name, None)
    return default if value is None else value


def agent_credential(config: Any, env: dict[str, str]) -> str:
    """Use an explicit key, a named variable, then the standard credential variables."""
    token = str(getattr(config, "api_key", None) or "").strip()
    variable = str(agent_setting(config, "auth_token_env") or "").strip()
    return (
        token
        or (str(env.get(variable) or "").strip() if variable else "")
        or str(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    )


def _headers(config: Any, env: dict[str, str], *, routing_key: str | None = None) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    raw_custom = str(env.get("ANTHROPIC_CUSTOM_HEADERS") or "")
    for line in raw_custom.splitlines():
        name, separator, value = line.partition(":")
        if separator and name.strip() and value.strip():
            headers[name.strip()] = value.strip()
    if routing_key:
        headers[ROUTING_KEY_HEADER] = routing_key
    if user_agent := agent_setting(config, "http_user_agent"):
        headers["User-Agent"] = str(user_agent)

    scheme = str(agent_setting(config, "auth_scheme", "x-api-key") or "x-api-key")
    scheme = scheme.strip().lower().replace("_", "-")
    token = agent_credential(config, env)
    if scheme in {"none", "no-auth", "unauthenticated"}:
        return headers
    if scheme in {"bearer", "authorization", "authorization-bearer"}:
        headers["Authorization"] = f"Bearer {token}"
    else:
        # Anthropic's documented header is x-api-key.  Gateways accepting only
        # bearer auth can select it through auth_scheme.
        headers["x-api-key"] = token
    return headers


def _tool_specs(names: Iterable[str]) -> list[dict[str, Any]]:
    wanted = {_TOOL_ALIASES.get(str(name).strip().lower(), str(name).strip()) for name in names}
    specs: list[dict[str, Any]] = []
    definitions: dict[str, tuple[str, dict[str, Any]]] = {
        "Read": (
            "Read a UTF-8 text file. Paths are relative to the repository unless absolute.",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["file_path"],
            },
        ),
        "Write": (
            "Write UTF-8 text to a file, creating parent directories when needed.",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["content"],
            },
        ),
        "Edit": (
            "Replace an exact string in a UTF-8 text file.",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["old_string", "new_string"],
            },
        ),
        "MultiEdit": (
            "Apply several exact replacements to one UTF-8 text file.",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "path": {"type": "string"},
                    "edits": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["edits"],
            },
        ),
        "Bash": (
            "Run a non-interactive shell command in the repository within the "
            "remaining session budget. Shell process-signalling commands are "
            "unavailable; manage subprocess lifetimes within their owning script.",
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum seconds for this command. Defaults "
                        "to the remaining session budget and cannot exceed it.",
                    },
                },
                "required": ["command"],
            },
        ),
        "Glob": (
            "List files matching a glob pattern.",
            {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
        ),
        "Grep": (
            "Search text files with a regular expression.",
            {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "glob": {"type": "string"},
                    "output_mode": {"type": "string"},
                },
                "required": ["pattern"],
            },
        ),
        "LS": (
            "List a directory.",
            {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        ),
    }
    for name in _TOOL_NAMES:
        if name in wanted:
            description, schema = definitions[name]
            specs.append({"name": name, "description": description, "input_schema": schema})
    return specs


def _path_value(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _resolve_path(root: Path, raw: str, allowed_roots: tuple[Path, ...]) -> Path:
    if not raw:
        raise ValueError("a file path is required")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.expanduser().resolve()
    for allowed in allowed_roots:
        try:
            resolved.relative_to(allowed)
            return resolved
        except ValueError:
            continue
    raise ValueError(f"path is outside the agent workspace: {raw}")


def _scoped_read_error(
    raw: str, tool: str, root: Path, read_paths: tuple[str, ...] | None
) -> str | None:
    if read_paths is None or tool not in {"Read", "Grep"}:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    allowed = set()
    for item in read_paths:
        path = Path(item)
        if not path.is_absolute():
            path = root / path
        allowed.add(path.resolve())
    if tool == "Read":
        if candidate not in allowed:
            return f"{tool} is limited to the current capability source files"
    elif tool == "Grep":  # noqa: SIM102
        if not any(path == candidate or path in candidate.parents for path in allowed):
            return f"{tool} is limited to the current capability source files"
    return None


def _command_scope_error(
    command: str,
    *,
    root: Path,
    allowed_roots: tuple[Path, ...],
    _shell_depth: int = 0,
) -> str | None:
    """Reject obvious shell attempts to leave the repository workspace.

    The direct runner has no Claude Code sandbox or permission hook.  Running a
    shell with ``cwd=root`` is therefore insufficient: a model can still issue
    ``find /home/...`` or ``cd ..``.  This deliberately conservative check
    catches absolute path operands and explicit directory changes while
    leaving normal compiler/test commands untouched.  Read/Write/Glob/Grep
    enforce the same boundary through ``_resolve_path``.
    """

    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        return f"invalid shell command: {exc}"

    # These host processes share a Unix user with other candidates. A process
    # group for each command handles timeout cleanup, but does not constrain a
    # model-issued kill/pkill/killall to that group. Reject direct shell signal
    # commands before launch; a command name used as an ordinary argument is
    # still valid (for example, probing a reference CLI's `kill` subcommand).
    command_expected = True
    skip_option_argument = False
    timeout_duration_expected = False
    prefix = None
    wrappers = {
        "env",
        "command",
        "builtin",
        "exec",
        "nohup",
        "nice",
        "timeout",
        "setsid",
    }
    argument_options = {
        "-u",
        "--unset",
        "-C",
        "--chdir",
        "-a",
        "-n",
        "--adjustment",
        "-s",
        "--signal",
        "-k",
        "--kill-after",
    }
    for index, token in enumerate(tokens):
        if token and all(char in ";|&()\n" for char in token):
            command_expected = True
            skip_option_argument = timeout_duration_expected = False
            prefix = None
            continue
        if not command_expected:
            continue
        if skip_option_argument:
            skip_option_argument = False
            continue
        if token in {"if", "then", "elif", "else", "while", "until", "do", "!", "time"}:
            continue
        if prefix and token.startswith("-"):
            if prefix == "command" and token in {"-v", "-V"}:
                command_expected = False
            skip_option_argument = token in argument_options
            continue
        if timeout_duration_expected:
            timeout_duration_expected = False
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token, re.DOTALL):
            continue
        executable = Path(token).name
        if executable in wrappers:
            prefix = executable
            timeout_duration_expected = executable == "timeout"
            continue
        if executable in {"kill", "pkill", "killall", "killall5"}:
            return (
                "Bash process signalling is not task-scoped and was rejected "
                "without execution. Use bounded subprocess lifetimes inside "
                "the owning task script."
            )
        if executable in {"bash", "sh", "dash", "zsh"}:
            following = tokens[index + 1 :]
            if len(following) >= 2 and following[0].startswith("-") and "c" in following[0]:
                if _shell_depth >= 8:
                    return "nested shell commands exceed the task scope check depth"
                nested_error = _command_scope_error(
                    following[1],
                    root=root,
                    allowed_roots=allowed_roots,
                    _shell_depth=_shell_depth + 1,
                )
                if nested_error:
                    return nested_error
        command_expected = False

    def inside(path: Path) -> bool:
        resolved = path.expanduser().resolve()
        return any(resolved == allowed or allowed in resolved.parents for allowed in allowed_roots)

    for index, token in enumerate(tokens):
        # ``cd ..`` is the common relative escape.  Only inspect the operand
        # of cd so a source string/grep pattern containing ``..`` is harmless.
        if token == "cd" and index + 1 < len(tokens):
            operand = tokens[index + 1]
            candidate = Path(operand)
            if not candidate.is_absolute():
                candidate = root / candidate
            if not inside(candidate):
                return "Bash path is outside the agent workspace"
            continue

        # Absolute path operands are unambiguous.  System executables and
        # pseudo-files are allowed; repository/artifact paths must be under an
        # explicitly allowed root.
        if token.startswith("/") and not token.startswith("//"):
            candidate = Path(token)
            if inside(candidate):
                continue
            if token.startswith(_SYSTEM_PATH_PREFIXES):
                continue
            return "Bash path is outside the agent workspace"
    return None


def _rewrite_task_tmp_paths(
    command: str,
    *,
    allowed_roots: tuple[Path, ...],
    scratch_root: Path | None,
) -> tuple[str, str | None]:
    """Map safe one-off ``/tmp/<file>`` paths into task-local scratch.

    Models frequently use a short absolute temporary path while constructing
    an offline test (for example ``/tmp/gold_help.out``).  The direct runner
    cannot grant the process-wide ``/tmp`` directory without allowing one task
    to read another task's files.  A task therefore gets a private scratch
    directory, and only a *new direct-child file* of ``/tmp`` is rewritten.
    Existing paths, nested paths, and traversal-like paths remain violations;
    artifacts and gold files already under the task workspace are left alone.
    """

    if scratch_root is None:
        return command, None
    scratch = scratch_root.expanduser().resolve()
    scratch.mkdir(parents=True, exist_ok=True)

    def inside(path: Path) -> bool:
        return any(path == root or root in path.parents for root in allowed_roots)

    raw_matches = [match.group(0) for match in _TMP_PATH_RE.finditer(command)]

    def replace(match: Any) -> str:
        raw = str(match.group(0))
        candidate = Path(raw).expanduser().resolve()
        if inside(candidate):
            return raw
        parts = Path(raw).parts
        if len(parts) < 3 or parts[0] != "/" or parts[1] != "tmp":
            raise ValueError("Bash path is outside the agent workspace")
        relative_parts = parts[2:]
        if any(part in {"", ".", ".."} for part in relative_parts):
            raise ValueError("Bash path is outside the agent workspace")
        if candidate.exists():
            raise ValueError("Bash path is outside the agent workspace")
        target = scratch.joinpath(*relative_parts).resolve()
        if scratch not in target.parents:
            raise ValueError("Bash path is outside the agent workspace")
        if len(relative_parts) > 1 and not target.parent.exists():
            parent_raw = "/tmp/" + "/".join(relative_parts[:-1])
            if parent_raw not in raw_matches and not re.search(r"\bmkdir(?:\s+-p)?\b", command):
                raise ValueError("Bash path is outside the agent workspace")
        return str(target)

    try:
        rewritten = _TMP_PATH_RE.sub(replace, command)
        # ``cd /tmp`` is a common prelude before a model creates a scratch
        # directory. Rewrite the directory itself as well; otherwise the
        # shell would still enter the host-global temporary directory and a
        # following relative path could cross task boundaries.
        rewritten = re.sub(
            r"(?<![A-Za-z0-9_])/(?:tmp)(?![A-Za-z0-9_./])",
            str(scratch),
            rewritten,
        )
    except ValueError as exc:
        return command, str(exc)
    return rewritten, None


def _task_workspace_roots(cwd: Path, manifest_path: Path | None) -> tuple[Path, ...]:
    """Resolve only the work/artifact directories of this candidate.

    Local tasks put artifacts beside ``repo``. Production keeps the same
    candidate in two trees: ``work/<instance>/repo`` and
    ``programgen_state/<instance>``. Never grant their shared shard parent,
    which also contains unrelated candidates and production ledgers.
    """
    if manifest_path is None:
        return ()
    repo = cwd.expanduser().resolve()
    if repo.name != "repo":
        return ()
    task_root = repo.parent
    manifest_parent = manifest_path.expanduser().resolve().parent
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import current_execution_workspace

    owner = current_execution_workspace()
    if owner is not None and repo.is_relative_to(owner) and manifest_parent.is_relative_to(owner):
        return tuple(dict.fromkeys((task_root, manifest_parent)))
    if manifest_parent.is_relative_to(task_root):
        return (task_root,)
    if task_root.parent.name == "work":
        artifacts = task_root.parent.parent / "programgen_state" / task_root.name
        if (
            artifacts.is_dir()
            and artifacts.resolve() == artifacts
            and manifest_parent.is_relative_to(artifacts)
        ):
            return (task_root, artifacts)
    return ()


def _task_workspace_root(cwd: Path, manifest_path: Path | None) -> Path | None:
    roots = _task_workspace_roots(cwd, manifest_path)
    return roots[0] if roots else None


def _session_workspace_roots(cwd: Path, manifest_path: Path | None) -> tuple[Path, ...]:
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import current_execution_workspace

    roots = tuple(
        dict.fromkeys(
            (
                cwd.resolve(),
                *_task_workspace_roots(cwd, manifest_path),
                *((manifest_path.resolve().parent,) if manifest_path else ()),
            )
        )
    )
    owner = current_execution_workspace()
    if (
        owner is not None
        and cwd.resolve().is_relative_to(owner)
        and any(not path.is_relative_to(owner) for path in roots)
    ):
        raise ValueError("agent session path escapes its owned candidate workspace")
    return roots


def _fatal_tool_failure(name: str, result: str) -> bool:
    """Return whether a tool error must terminate the direct session.

    A model's exploratory ``ls``/``grep``/build command commonly returns a
    non-zero status (missing optional file, no matches, etc.).  Sending that
    result back as an ``is_error`` tool response lets the model recover.  Do
    keep rejected boundary requests as errors so the model can retry inside
    the task directory. No forbidden operation is executed. Malformed
    tool arguments and unknown tools still terminate the session. A shell
    syntax rejection or a killed command timeout is returned to the model,
    which can correct the command or split the work within the same session.
    The command timeout and overall session deadline remain enforced.
    """

    text = str(result or "").lower()
    return text.startswith(
        (
            "unknown tool:",
            "invalid arguments",
            "isolated tool failed:",
            "isolated tool refused or failed:",
        )
    )


def _execute_tool(
    name: str,
    payload: dict[str, Any],
    *,
    root: Path,
    allowed_roots: tuple[Path, ...],
    read_paths: tuple[str, ...] | None,
    timeout_seconds: int,
    scratch_root: Path | None = None,
    cancellation=None,
) -> tuple[str, bool]:
    """Run every model tool outside the credential-bearing controller."""
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import isolated_process_env
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.sandbox import contained_argv
    from repo2rlenv.pipelines.recipes.programgen.tool_isolation import cleanup, launcher_environment

    writable = tuple(
        dict.fromkeys((root, *allowed_roots, *((scratch_root,) if scratch_root else ())))
    )
    for path in writable:
        path.mkdir(parents=True, exist_ok=True)
    request = dict(
        name=name,
        payload=payload,
        root=str(root),
        allowed_roots=[str(path) for path in allowed_roots],
        read_paths=read_paths,
        timeout_seconds=timeout_seconds,
        scratch_root=str(scratch_root) if scratch_root else None,
    )
    code = """import json, sys
from pathlib import Path
from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _execute_local_tool
r = json.load(sys.stdin)
r['root'] = Path(r['root'])
r['allowed_roots'] = tuple(map(Path, r['allowed_roots']))
r['scratch_root'] = Path(r['scratch_root']) if r['scratch_root'] else None
print(json.dumps(_execute_local_tool(**r)))
"""
    try:
        environment = isolated_process_env(root, prepare=False)
        environment.update(
            HOME="/tmp/programgen-home",
            TMPDIR="/tmp",
            XDG_CONFIG_HOME="/tmp/programgen-home/.config",
            XDG_CACHE_HOME="/tmp/programgen-home/.cache",
            XDG_DATA_HOME="/tmp/programgen-home/.local/share",
            GNUPGHOME="/tmp/programgen-home/.gnupg",
        )
        argv, _ = contained_argv(
            [sys.executable, "-c", code],
            cwd=root,
            read_roots=(Path(__file__).resolve().parents[1],),
            write_roots=writable,
            environment=environment,
        )
        proc = subprocess.Popen(
            argv,
            cwd=root,
            env=launcher_environment(argv, environment),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            text=True,
            encoding="utf-8",
        )
        try:
            deadline = time.monotonic() + timeout_seconds + 5
            input_text = json.dumps(request)
            while True:
                if cancellation is not None and cancellation.is_set():
                    raise InterruptedError("tool session cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout_seconds)
                try:
                    stdout, stderr = proc.communicate(input_text, timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    input_text = None
            if proc.returncode:
                return "Isolated tool failed: " + stderr[-2000:], True
            result, failed = json.loads(stdout)
            return str(result), bool(failed)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            cleanup(argv)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return f"Isolated tool refused or failed: {exc}", True


def _execute_local_tool(
    name, payload, *, root, allowed_roots, read_paths, timeout_seconds, scratch_root=None
):
    """Implementation called only inside the tool subprocess isolation boundary."""
    canonical = _TOOL_ALIASES.get(str(name).strip().lower(), str(name).strip())
    if canonical not in _TOOL_NAMES:
        return f"unknown tool: {name}", True
    if not isinstance(payload, dict):
        return f"invalid arguments for {canonical}: expected an object", True
    raw_path = _path_value(payload, "file_path", "path")
    if canonical in {"Read", "Grep"}:
        reason = _scoped_read_error(raw_path, canonical, root, read_paths)
        if reason:
            return reason, True
    try:
        if canonical == "Read":
            path = _resolve_path(root, raw_path, allowed_roots)
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines(keepends=True)
            offset = max(0, int(payload.get("offset", 0) or 0))
            limit = payload.get("limit")
            selected = (
                lines[offset:] if limit is None else lines[offset : offset + max(1, int(limit))]
            )
            return "".join(selected), False
        if canonical == "Write":
            path = _resolve_path(root, raw_path, allowed_roots)
            content = payload.get("content")
            if not isinstance(content, str):
                raise ValueError("content must be a string")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            return f"Wrote {path}", False
        if canonical == "Edit":
            path = _resolve_path(root, raw_path, allowed_roots)
            old = payload.get("old_string")
            new = payload.get("new_string")
            if not isinstance(old, str) or not isinstance(new, str):
                raise ValueError("old_string and new_string must be strings")
            text = path.read_text(encoding="utf-8")
            count = text.count(old)
            if count == 0:
                raise ValueError("old_string was not found")
            if not payload.get("replace_all") and count > 1:
                raise ValueError("old_string matched more than once")
            text = (
                text.replace(old, new) if payload.get("replace_all") else text.replace(old, new, 1)
            )
            path.write_text(text, encoding="utf-8")
            return f"Edited {path}", False
        if canonical == "MultiEdit":
            path = _resolve_path(root, raw_path, allowed_roots)
            edits = payload.get("edits")
            if not isinstance(edits, list):
                raise ValueError("edits must be an array")
            text = path.read_text(encoding="utf-8")
            for edit in edits:
                if not isinstance(edit, dict):
                    raise ValueError("each edit must be an object")
                old, new = edit.get("old_string"), edit.get("new_string")
                if not isinstance(old, str) or not isinstance(new, str) or old not in text:
                    raise ValueError("invalid or missing edit old_string")
                text = text.replace(old, new, -1 if edit.get("replace_all") else 1)
            path.write_text(text, encoding="utf-8")
            return f"Edited {path}", False
        if canonical == "Bash":
            command = payload.get("command")
            if not isinstance(command, str) or not command.strip():
                raise ValueError("command must be a non-empty string")
            command, tmp_error = _rewrite_task_tmp_paths(
                command,
                allowed_roots=allowed_roots,
                scratch_root=scratch_root,
            )
            if tmp_error:
                return tmp_error, True
            scope_error = _command_scope_error(command, root=root, allowed_roots=allowed_roots)
            if scope_error:
                return scope_error, True
            requested = int(payload.get("timeout", timeout_seconds) or timeout_seconds)
            limit = max(1, min(requested, max(1, timeout_seconds)))
            # Candidate tools run inside ProgramGen's own checkout. Stop Git
            # discovery at the task directory so a candidate's git-aware
            # binary cannot create branches, commits, hooks or worktrees in
            # the host repository, and drop any inherited GIT_* selection.
            ceilings = {str(root.resolve().parent)}
            if scratch_root is not None:
                ceilings.add(str(scratch_root.resolve().parent))
            child_env = {
                key: value for key, value in os.environ.items() if not key.startswith("GIT_")
            }
            child_env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(sorted(ceilings))
            child_env["GIT_TERMINAL_PROMPT"] = "0"
            if scratch_root is not None:
                scratch_home = scratch_root / "home"
                child_dirs = (
                    scratch_root,
                    scratch_home,
                    scratch_home / ".ssh",
                    scratch_root / "xdg-config",
                    scratch_root / "xdg-cache",
                    scratch_root / "xdg-data",
                    scratch_root / "gnupg",
                )
                for directory in child_dirs:
                    directory.mkdir(parents=True, exist_ok=True)
                try:
                    (scratch_root / "gnupg").chmod(0o700)
                except OSError:
                    pass
                child_env = {
                    **child_env,
                    "TMPDIR": str(scratch_root.resolve()),
                    "HOME": str(scratch_home.resolve()),
                    "XDG_CONFIG_HOME": str((scratch_root / "xdg-config").resolve()),
                    "XDG_CACHE_HOME": str((scratch_root / "xdg-cache").resolve()),
                    "XDG_DATA_HOME": str((scratch_root / "xdg-data").resolve()),
                    "GNUPGHOME": str((scratch_root / "gnupg").resolve()),
                }
            # Start a new process group so a timed-out shell cannot leave
            # grandchildren running after the tool call has failed.
            # Capture to a private file rather than a PIPE. A command may
            # intentionally start a short-lived local server in the
            # background; that child can inherit stdout after the shell exits,
            # which would make ``communicate()`` wait for EOF and report a
            # false timeout. Waiting on the shell PID itself preserves the
            # timeout contract while still collecting all output afterwards.
            # Hide ProgramGen's own checkout from the candidate command: a
            # candidate tool that walks upwards for a project-root marker must
            # find nothing above its task directory.
            shell_argv = (
                # Do not invoke a login shell: host /etc/profile.d scripts
                # can create SSH/GPG files or start background work outside
                # the task contract before the model command runs.
                ["bash", "-c", command]
            )
            with tempfile.TemporaryFile(mode="w+b") as output_file:
                proc = subprocess.Popen(
                    shell_argv,
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=child_env,
                )
                try:
                    proc.wait(timeout=limit)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    proc.wait()
                    output_file.seek(0)
                    output = output_file.read().decode("utf-8", errors="replace")[-20000:]
                    return f"{output}\n[timeout after {limit}s]", True
                output_file.seek(0)
                output = output_file.read().decode("utf-8", errors="replace")[-20000:]
            return f"{output}\n[exit={proc.returncode}]", proc.returncode != 0
        if canonical == "Glob":
            base = _resolve_path(root, _path_value(payload, "path") or ".", allowed_roots)
            pattern = str(payload.get("pattern") or "*")
            matches = sorted(
                str(path.relative_to(root)) for path in base.glob(pattern) if path.exists()
            )
            return "\n".join(matches[:2000]), False
        if canonical == "Grep":
            base = _resolve_path(root, _path_value(payload, "path") or ".", allowed_roots)
            pattern = str(payload.get("pattern") or "")
            if not pattern:
                raise ValueError("pattern must be non-empty")
            glob = str(payload.get("glob") or "")
            if shutil.which("rg") is None:
                expression = re.compile(pattern)
                paths = [base] if base.is_file() else base.rglob(glob or "*")
                matches = []
                for path in paths:
                    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
                        continue
                    raw = path.read_bytes()
                    if b"\0" in raw:
                        continue
                    for number, line in enumerate(
                        raw.decode("utf-8", errors="replace").splitlines(), 1
                    ):
                        if expression.search(line):
                            matches.append(f"{path}:{number}:{line}")
                            if len(matches) >= 2000:
                                return "\n".join(matches)[-20000:], False
                return "\n".join(matches)[-20000:], False
            cmd = ["rg", "--line-number", "--no-heading", "--color", "never"]
            if glob:
                cmd.extend(["--glob", glob])
            cmd.extend([pattern, str(base)])
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                timeout=max(1, timeout_seconds),
                check=False,
            )
            return (proc.stdout or "")[-20000:], proc.returncode not in (0, 1)
        if canonical == "LS":
            base = _resolve_path(root, _path_value(payload, "path") or ".", allowed_roots)
            return "\n".join(
                sorted(path.name + ("/" if path.is_dir() else "") for path in base.iterdir())
            ), False
    except subprocess.TimeoutExpired:
        return f"tool timed out after {timeout_seconds}s", True
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}", True
    return "unsupported tool", True


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(parts)


def _tool_calls(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    calls: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = block.get("name")
        if not name:
            continue
        value = block.get("input")
        calls.append(
            {
                "id": str(block.get("id") or f"direct-tool-{len(calls)}"),
                "name": str(name),
                "input": value if isinstance(value, dict) else {},
            }
        )
    return calls


def _response_payload(data: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    content = data.get("content")
    stop = str(data.get("stop_reason") or "")
    if isinstance(content, list):
        if not content:
            raise ValueError("gateway returned an empty Messages content list")
        for block in content:
            if not isinstance(block, dict) or block.get("type") not in {
                "text",
                "tool_use",
                # Valid Anthropic Messages responses may contain reasoning
                # blocks before the final text/tool block.  They are retained
                # in the conversation but do not become user-visible output.
                "thinking",
                "redacted_thinking",
            }:
                raise ValueError("gateway returned a malformed Messages content block")
            if block.get("type") == "tool_use":
                if not str(block.get("name") or "").strip():
                    raise ValueError("tool_use block is missing a tool name")
                if not isinstance(block.get("input"), dict):
                    raise ValueError("tool_use input must be a JSON object")
            elif block.get("type") == "text" and not str(block.get("text") or "").strip():
                raise ValueError("text block must contain non-empty text")
        if not any(block.get("type") in {"text", "tool_use"} for block in content):
            raise ValueError("Messages response has no final text or tool call")
        return content, stop
    # Be tolerant of gateways that return an OpenAI-shaped response even on
    # the Anthropic endpoint.  Tool calls are converted to Anthropic blocks.
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        if not isinstance(message, dict):
            raise ValueError("gateway returned a malformed OpenAI message")
        blocks: list[dict[str, Any]] = []
        if message.get("content"):
            blocks.append({"type": "text", "text": str(message["content"])})
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                raise ValueError("OpenAI tool call must be an object")
            function = call.get("function") if isinstance(call, dict) else {}
            if isinstance(function, dict):
                if not str(function.get("name") or "").strip():
                    raise ValueError("OpenAI tool call is missing a function name")
                raw_arguments = function.get("arguments")
                if isinstance(raw_arguments, dict):
                    arguments = raw_arguments
                else:
                    try:
                        arguments = json.loads(raw_arguments or "{}")
                    except (TypeError, json.JSONDecodeError) as exc:
                        raise ValueError("OpenAI tool arguments were not valid JSON") from exc
                if not isinstance(arguments, dict):
                    raise ValueError("OpenAI tool arguments must be a JSON object")
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id"),
                        "name": function.get("name"),
                        "input": arguments,
                    }
                )
        if not blocks:
            raise ValueError("gateway returned an empty OpenAI message")
        return blocks, stop or str(choices[0].get("finish_reason") or "")
    raise ValueError("gateway response did not contain Messages content or choices")


def _read_idle_limit() -> float:
    value = float(os.environ.get("PROGRAMGEN_DIRECT_READ_IDLE_TIMEOUT_SECONDS", "300"))
    if not isfinite(value) or value <= 0:
        raise ValueError("direct Messages read idle timeout must be positive and finite")
    return value


class _MessagesProtocolError(ValueError):
    def __init__(self, message: str, response: dict):
        super().__init__(message)
        self.response = response
        self.streamed = False


class _MessagesStreamError(RuntimeError):
    def __init__(self, detail: Any):
        super().__init__(f"gateway Messages stream error: {detail}")
        self.detail = detail


def _read_message_stream(response: Any, deadline: float) -> dict[str, Any]:
    """Assemble a complete Messages SSE response before exposing any tools."""
    state: dict[str, Any] = {"blocks": {}, "partial_inputs": {}, "complete": False}
    try:
        message = _assemble_message_stream(response, deadline, state)
        if message.get("stop_reason") not in {
            "max_tokens",
            "length",
            "model_context_window_exceeded",
        }:
            _response_payload(message)
        return message
    except Exception as exc:
        snapshot = dict(state.get("message") or {})
        snapshot["content"] = [dict(block) for block in state["blocks"].values()]
        for block, index in zip(snapshot["content"], state["blocks"], strict=False):
            if index in state["partial_inputs"]:
                block["input"] = state["partial_inputs"][index]
        if isinstance(exc, (ValueError, KeyError, TypeError)):
            failure = _MessagesProtocolError(str(exc), snapshot)
            failure.streamed = True
            failure.response_complete = state["complete"]
            raise failure from exc
        # A disconnected/error stream may report partial cumulative usage. Keep
        # exactly that observation; never treat its content as an executable turn.
        exc.response = snapshot
        exc.response_complete = state["complete"]
        raise


def _assemble_message_stream(
    response: Any, deadline: float, state: dict[str, Any]
) -> dict[str, Any]:
    message: dict[str, Any] | None = None
    blocks = state["blocks"]
    partial_inputs = state["partial_inputs"]
    closed: set[int] = set()
    lines: list[str] = []
    event_name = ""
    idle_limit = _read_idle_limit()
    # urllib's timeout applies to an individual blocking socket read, rather
    # than the whole streamed response. Bound silence separately from the
    # agent's longer session budget, and refresh the remaining wall deadline
    # before each read so a stalled stream cannot overrun it.
    transport = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("direct Messages stream deadline exceeded")
        if transport is not None:
            transport.settimeout(min(idle_limit, remaining))
        try:
            raw = response.readline()
        except TimeoutError as exc:
            raise TimeoutError(
                f"direct Messages stream read timed out (idle limit {idle_limit:g}s)"
            ) from exc
        if not raw:
            raise RuntimeError("gateway Messages stream disconnected before message_stop")
        line = raw.decode("utf-8").rstrip("\r\n")
        if line:
            field, _, value = line.partition(":")
            if field == "data":
                lines.append(value.removeprefix(" "))
            elif field == "event":
                event_name = value.strip()
            continue
        if not lines:
            event_name = ""
            continue
        event = json.loads("\n".join(lines))
        lines.clear()
        kind = event.get("type", event_name)
        event_name = ""
        if kind == "error":
            raise _MessagesStreamError(event.get("error", event))
        if kind == "ping":
            continue
        if kind == "message_start":
            if message is not None:
                raise ValueError("duplicate Messages message_start")
            message = dict(event["message"])
            message["usage"] = dict(message.get("usage") or {})
            state["message"] = message
            continue
        if kind not in {
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        }:
            continue  # Protocol allows additional event types.
        if message is None:
            raise ValueError("Messages stream event before message_start")
        if kind == "content_block_start":
            index = event["index"]
            if index in blocks:
                raise ValueError("duplicate Messages content block")
            blocks[index] = dict(event["content_block"])
        elif kind in {"content_block_delta", "content_block_stop"}:
            index = event["index"]
            if index not in blocks or index in closed:
                raise ValueError("Messages delta/stop outside an open block")
            if kind == "content_block_stop":
                closed.add(index)
                continue
            delta = event["delta"]
            dtype = delta.get("type")
            if dtype == "input_json_delta":
                if blocks[index].get("type") != "tool_use":
                    raise ValueError("tool input delta outside tool_use block")
                partial_inputs[index] = partial_inputs.get(index, "") + delta["partial_json"]
            else:
                field = {
                    "text_delta": "text",
                    "thinking_delta": "thinking",
                    "signature_delta": "signature",
                }.get(dtype)
                if field:
                    blocks[index][field] = blocks[index].get(field, "") + delta[field]
        elif kind == "message_delta":
            message.update(event.get("delta") or {})
            # Message-delta usage is cumulative, not an increment.
            message["usage"].update(event.get("usage") or {})
        elif kind == "message_stop":
            if set(blocks) != closed or not message.get("stop_reason"):
                raise ValueError("incomplete Messages stream at message_stop")
            state["complete"] = True
            truncated = message["stop_reason"] in {
                "max_tokens",
                "length",
                "model_context_window_exceeded",
            }
            for index, value in partial_inputs.items():
                # The caller retries truncated responses before parsing tools.
                try:
                    blocks[index]["input"] = value if truncated else json.loads(value)
                except json.JSONDecodeError as exc:
                    # Preserve malformed bytes for diagnosis, never execute them.
                    blocks[index]["input"] = value
                    message["content"] = list(blocks.values())
                    raise _MessagesProtocolError(
                        f"invalid Messages tool JSON: {exc}", message
                    ) from exc
            message["content"] = [
                blocks[index]
                for index in sorted(blocks)
                if blocks[index].get("type") != "text"
                or str(blocks[index].get("text") or "").strip()
            ]
            return message


def _read_message_json(response: Any, deadline: float) -> dict[str, Any]:
    """Read the complete HTTP body with both idle and shared wall-time bounds."""
    parts = []
    idle_limit = _read_idle_limit()
    transport = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    read = getattr(response, "read1", response.read)
    try:
        while not getattr(response, "isclosed", lambda: False)():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("direct Messages JSON deadline exceeded")
            if transport is not None:
                transport.settimeout(min(idle_limit, remaining))
            part = read(65536)
            if not part:
                break
            parts.append(part)
        raw = b"".join(parts)
        if time.monotonic() >= deadline:
            raise TimeoutError("direct Messages JSON deadline exceeded")
        length = response.headers.get("Content-Length")
        if length is not None and len(raw) != int(length):
            raise ConnectionError("gateway Messages JSON body disconnected before Content-Length")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("gateway returned a non-object response")
        return data
    except Exception as exc:
        exc.response = {"raw_body": b"".join(parts).decode("utf-8", errors="replace")}
        exc.response_complete = False
        raise


def _is_upstream_database_busy(status: int, detail: Any) -> bool:
    """Recognize the provider's structured SQLite error, including proxy wraps."""
    if status not in {403, 500}:
        return False
    value = detail
    for _ in range(8):
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str):
            if len(value) > 16384:
                return False
            text = re.sub(
                r"^(?:direct messages request failed:\s*)?http " + str(status) + r":\s*",
                "",
                value.strip(),
                flags=re.I,
            )
            try:
                value = json.loads(text)
            except (ValueError, TypeError):
                try:
                    value = ast.literal_eval(text)
                except (ValueError, SyntaxError, TypeError, RecursionError):
                    return False
            continue
        if not isinstance(value, dict):
            return False
        error = value.get("error") or value
        if not isinstance(error, dict):
            return False
        kind = str(error.get("type") or "").lower()
        message = error.get("message")
        if kind == "new_api_error" and isinstance(message, str):
            lowered = message.lower()
            return (
                bool(re.match(r"^database is locked\b", lowered))
                and "sqlite_busy" in lowered
                and not any(
                    marker in lowered
                    for marker in (
                        "permission denied",
                        "access denied",
                        "forbidden",
                        "invalid api key",
                        "unauthorized",
                        "authentication",
                    )
                )
            )
        if kind not in {"", "none", "error"}:
            return False
        value = message
    return False


class _MessagesHTTPError(RuntimeError):
    def __init__(self, status: int, detail: Any, retry_after: str | None = None):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail
        self.upstream_database_busy = _is_upstream_database_busy(status, detail)
        # The upstream 524 body requests 120s of backoff when its gateway
        # does not forward a Retry-After header. Keep the session budget intact.
        fallback_retry_after = (
            120.0 if status == 524 else 5.0 if self.upstream_database_busy else 0.0
        )
        try:
            self.retry_after = max(0.0, float(retry_after or fallback_retry_after))
        except ValueError:
            self.retry_after = fallback_retry_after


def _request_messages_once(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    from repo2rlenv.pipelines.recipes.programgen.transport import dispatch

    return dispatch(_send_messages_once, url, headers, payload, timeout)


def _send_messages_once(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0, timeout)
    request = urllib.request.Request(
        validate_service_url(url),
        data=json.dumps({"stream": True, **payload}).encode("utf-8"),
        method="POST",
    )
    for name, value in headers.items():
        request.add_unredirected_header(name, value)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("direct Messages request deadline exceeded")
        with urllib.request.urlopen(
            request, timeout=min(remaining, _read_idle_limit())
        ) as response:
            if "text/event-stream" in response.headers.get("Content-Type", "").lower():
                return _read_message_stream(response, deadline)
            data = _read_message_json(response, deadline)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body)
        except json.JSONDecodeError:
            detail = body[:500]
        raise _MessagesHTTPError(
            exc.code, detail, exc.headers.get("Retry-After") if exc.headers else None
        ) from exc
    if data.get("type") == "error" or isinstance(data.get("error"), dict):
        failure = _MessagesStreamError(data.get("error") or data)
        failure.response = data
        failure.response_complete = True
        raise failure
    if payload.get("stream") is False:
        choices = data.get("choices")
        stop = data.get("stop_reason") or (
            choices[0].get("finish_reason")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict)
            else None
        )
        if not stop:
            raise _MessagesProtocolError(
                "incomplete Messages JSON response: missing stop reason", data
            )
    return data


def _retryable_messages_error(exc: Exception) -> bool:
    if isinstance(exc, _MessagesStreamError) and isinstance(exc.detail, dict):  # noqa: SIM102
        if exc.detail.get("type") == "new_api_error" and re.fullmatch(
            r"(?:The model service is temporarily unavailable\. Please try again later\."
            r"|The upstream stream ended before the response was complete\.)"
            r"(?: \(request id: [^()\r\n]{1,200}\))?",
            str(exc.detail.get("message") or ""),
        ):
            return True
    if isinstance(exc, _MessagesHTTPError):
        return exc.status in {408, 429, 500, 502, 503, 504, 524} or exc.upstream_database_busy
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return True
    text = str(exc).lower()
    return isinstance(exc, RuntimeError) and any(
        marker in text
        for marker in (
            "stream disconnected before message_stop",
            "connection error",
            "connection reset",
            "ratelimiterror",
            "rate_limit_error",
            "overloaded_error",
            "litellm.timeout",
            "internalservererror",
            "api_connection_error",
        )
    )


def _post_messages(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    # A failed stream has exposed no tools to the caller. Retry the identical
    # conversation within the session deadline, keeping the task's routing key.
    deadline = time.monotonic() + max(0, timeout)
    failures = []
    request_payload = payload
    for attempt in range(9):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("direct Messages request deadline exceeded")
            data = _request_messages_once(url, headers, request_payload, remaining)
            data["transport_stream"] = request_payload.get("stream", True)
            if attempt:
                data["transport_retries"] = attempt
                data["transport_errors"] = failures
            return data
        except Exception as exc:
            failure = {
                "attempt": attempt + 1,
                "error": str(exc),
                "stream": request_payload.get("stream", True),
            }
            if isinstance(getattr(exc, "response", None), dict):
                failure.update(
                    response=exc.response,
                    response_complete=getattr(exc, "response_complete", False),
                )
            failures.append(failure)
            exc.transport_errors = failures
            fallback = (
                isinstance(exc, _MessagesProtocolError)
                and exc.streamed
                and request_payload.get("stream", True)
            )
            if attempt == 8 or not (fallback or _retryable_messages_error(exc)):
                raise
            if fallback:
                # Reject the malformed SSE in full. Only a fresh, complete JSON
                # response may expose tools; this uses the same nine attempts.
                request_payload = {**payload, "stream": False}
            delay = max(
                getattr(exc, "retry_after", 0),
                min(30.0, 2**attempt) * random.uniform(0.8, 1.2),
            )
            if deadline - time.monotonic() <= delay:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable Messages retry state")


def run_direct_session(
    *,
    prompt: str,
    cwd: Path,
    log_path: Path,
    config: Any,
    manifest_path: Path | None = None,
    max_turns: int | None = None,
    tools: Iterable[str] | None = None,
    read_paths: tuple[str, ...] | None = None,
    completion_check: Any = None,
) -> dict[str, Any]:
    """Run a bounded session; an optional read-only completion check returns feedback."""
    from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
        current_delivery,
        preserve_previous,
    )

    delivery = current_delivery()

    env = dict(os.environ)
    base_url = getattr(config, "api_base_url", None) or env.get("ANTHROPIC_BASE_URL")
    model = str(getattr(config, "model", None) or env.get("ANTHROPIC_MODEL") or "")
    if not base_url:
        return {"success": False, "output": "", "error": "missing ANTHROPIC_BASE_URL"}
    try:
        url = endpoint_url(base_url)
    except ValueError as exc:
        return {"success": False, "output": "", "error": str(exc)}
    selected = list(tools if tools is not None else _TOOL_NAMES)
    selected = [
        _TOOL_ALIASES.get(str(name).strip().lower(), str(name).strip()) for name in selected
    ]
    selected = [name for name in selected if name in _TOOL_NAMES]
    specs = _tool_specs(selected)
    task_roots = _task_workspace_roots(cwd, manifest_path)
    task_root = task_roots[0] if task_roots else None
    scratch_root = task_root / ".agent-tmp" if task_root is not None else None
    if scratch_root is not None:
        scratch_root.mkdir(parents=True, exist_ok=True)
    allowed_roots = _session_workspace_roots(cwd, manifest_path)
    timeout = max(1, int(getattr(config, "timeout_seconds", 60) or 60))
    turns = max(1, int(max_turns or getattr(config, "max_turns", 20) or 20))
    max_tokens = max(256, int(env.get("PROGRAMGEN_DIRECT_MAX_TOKENS", "8192")))
    max_token_ceiling = max(
        max_tokens, int(env.get("PROGRAMGEN_DIRECT_MAX_TOKENS_CEILING", "32768"))
    )
    thinking_budget = agent_setting(config, "thinking_budget_tokens")
    if thinking_budget is not None:
        thinking_budget = int(thinking_budget)
        if thinking_budget < 0:
            raise ValueError("thinking_budget_tokens must be non-negative")
        if thinking_budget:
            max_tokens = max(max_tokens, thinking_budget + 1024)
            max_token_ceiling = max(max_token_ceiling, max_tokens)
    response_budget = delivery.response_budget if delivery is not None else None
    if response_budget is not None:
        # A later part need not repeat already-observed truncations. This is an
        # initial allocation, always bounded by this session's existing ceiling.
        max_tokens = min(max_token_ceiling, max(max_tokens, response_budget.max_tokens))
    # Every turn (and every transport retry) of this task carries the same
    # routing key, so the gateway keeps the task on one backend's prefix cache.
    headers = _headers(config, env, routing_key=routing_key_for(cwd))
    # Unlike Claude Code, the Messages API has no implicit project/workspace
    # context.  Give custom models an explicit root and artifact contract so
    # they do not scan the host checkout (or spend the whole deadline reading)
    # before writing the required JSON artifact.
    session_prompt = prompt
    if manifest_path is not None and not (delivery is not None and delivery.response_only):
        session_prompt = (
            "You are operating through Program-Gen's bounded direct Messages "
            "runner. Treat the following directory as the repository root: "
            f"{cwd.resolve()}."
            + (
                f" The bounded task directories are {', '.join(str(root) for root in task_roots)}; "
                "paths under those directories may be used for the required artifact and the gold "
                "executable. Use $TMPDIR (a private task-local scratch directory) "
                "for temporary files. Do not access paths outside the bounded task directories."
                if task_root is not None
                else " Do not access, scan, or change any path outside that root "
                "or the artifact directory explicitly named below."
            )
            + " Use relative repository paths for inspection. If an artifact target "
            "is requested, write a valid artifact as soon as the evidence is "
            "sufficient; do not spend all turns browsing.\n\n"
            f"Required artifact target: {manifest_path.resolve()}\n\n"
            f"TASK:\n{prompt}"
        )
    messages: list[dict[str, Any]] = [{"role": "user", "content": session_prompt}]
    if delivery is not None:
        messages[0]["content"] += (
            f"\n\nBounded delivery: at most {turns} responses and {timeout}s in this session. "
            "Reserve the final two responses for delivery and mechanical corrections. "
            + delivery.instruction
        )
        if delivery.response_only:
            messages[0]["content"] += (
                "\nUse at most one tool call per response. Each tool input must be one JSON object; "
                "never concatenate objects or request parallel reads. Wait for its result before another call."
            )
    output_parts: list[str] = []
    records: list[dict[str, Any]] = []
    started = time.monotonic()
    deadline = started + timeout
    error: str | None = None
    usage_total: dict[str, int] = {}
    total_cost_usd: float | None = None
    turns_completed = 0
    nudge_sent = False
    protocol_failures = 0
    final_response_requested = False
    stream = getattr(config, "stream", True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    preserve_previous(log_path)
    with log_path.open("w", encoding="utf-8") as log:

        def record_usage(data):
            nonlocal total_cost_usd
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            for key, value in usage.items():
                try:
                    number = int(value or 0)
                except (TypeError, ValueError):
                    continue
                usage_total[key] = usage_total.get(key, 0) + number
            raw_cost = data.get("total_cost_usd", data.get("cost_usd"))
            if raw_cost is not None:
                try:
                    total_cost_usd = (total_cost_usd or 0.0) + float(raw_cost)
                except (TypeError, ValueError):
                    total_cost_usd = None
            return usage

        def record_transport_failures(failures):
            for failure in failures:
                usage = record_usage(failure.get("response") or {})
                record = {
                    **failure,
                    "type": "direct_transport_error",
                    "turn": turn + 1,
                    "usage": usage,
                }
                records.append(record)
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()

        for turn in range(turns):
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                error = f"direct Messages session timed out after {timeout}s"
                break
            remaining = max(1, ceil(remaining_seconds))
            finishing = delivery is not None and (
                final_response_requested
                or turn >= max(0, turns - 2)
                or remaining_seconds <= min(120, timeout / 10)
            )
            if finishing:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Delivery checkpoint: {turns - turn} responses and {remaining}s remain. "
                            "Stop broad inspection. Deliver the complete requested result now, preserving "
                            "all issues, exclusions and uncertainty; do not invent evidence to finish. "
                            + delivery.instruction
                        ),
                    }
                )
            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "messages": messages,
            }
            if not stream:
                payload["stream"] = False
            if specs:
                payload["tools"] = specs
                if delivery is not None and delivery.response_only:
                    payload["tool_choice"] = (
                        {"type": "none"}
                        if finishing
                        else {"type": "auto", "disable_parallel_tool_use": True}
                    )
            if thinking_budget is not None:
                payload["thinking"] = (
                    {"type": "disabled"}
                    if thinking_budget == 0
                    else {"type": "enabled", "budget_tokens": thinking_budget}
                )
            if getattr(config, "effort", None) is not None:
                payload["output_config"] = {"effort": config.effort}
            if getattr(config, "prompt_cache", False):
                payload["cache_control"] = {"type": "ephemeral"}
            try:
                data = _post_messages(url, headers, payload, deadline - time.monotonic())
            except Exception as exc:
                error = (
                    f"direct Messages session timed out after {timeout}s"
                    if isinstance(exc, TimeoutError) and time.monotonic() >= deadline
                    else f"direct Messages request failed: {exc}"
                )
                record = {
                    "type": "direct_error",
                    "turn": turn + 1,
                    "error": error,
                    "cause": str(exc),
                }
                if failures := getattr(exc, "transport_errors", None):
                    record_transport_failures(failures)
                    record["transport_errors"] = failures
                records.append(record)
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
                break
            if data.get("transport_stream") is False:
                stream = False
            record_transport_failures(data.get("transport_errors", []))
            usage = record_usage(data)
            if data.get("transport_retries"):
                record = {
                    "type": "direct_transport_recovered",
                    "turn": turn + 1,
                    "retries": data["transport_retries"],
                    "errors": data.get("transport_errors", []),
                }
                records.append(record)
                log.write(json.dumps(record) + "\n")
                log.flush()
            turns_completed += 1
            raw_stop = data.get("stop_reason")
            if raw_stop is None and isinstance(data.get("choices"), list) and data["choices"]:
                raw_stop = data["choices"][0].get("finish_reason")
            if raw_stop in {"max_tokens", "length"}:
                retrying = max_tokens < max_token_ceiling and turn + 1 < turns
                raw_content = data.get("content")
                partial_text = (
                    _content_text(
                        [
                            block
                            for block in raw_content
                            if isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                        ]
                    )
                    if isinstance(raw_content, list)
                    else ""
                )
                final_response = (
                    not retrying
                    and delivery is not None
                    and delivery.response_only
                    and not final_response_requested
                    and turn + 1 < turns
                    and bool(partial_text)
                    and all(
                        isinstance(block, dict)
                        and block.get("type") in {"text", "thinking", "redacted_thinking"}
                        for block in raw_content
                    )
                )
                record = {
                    "type": "direct_truncated",
                    "turn": turn + 1,
                    "stop_reason": raw_stop,
                    "max_tokens": max_tokens,
                    "usage": usage,
                    "response": data,
                    "retrying": retrying or final_response,
                    "final_response_requested": final_response,
                }
                records.append(record)
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
                log.flush()
                # A cut-off tool block may be incomplete. Retry the unchanged
                # request with a larger budget; never execute any partial call
                # or append the incomplete assistant turn to message history.
                if retrying:
                    max_tokens = min(max_token_ceiling, max_tokens * 2)
                    if response_budget is not None:
                        response_budget.max_tokens = max(response_budget.max_tokens, max_tokens)
                    continue
                if final_response:
                    # Keep the completed textual analysis as context, without
                    # executing or reconstructing any truncated tool call. One
                    # final structured reply uses the existing remaining turns,
                    # deadline and token ceiling instead of restarting analysis.
                    output_parts.append(partial_text)
                    messages.append(
                        {"role": "assistant", "content": [{"type": "text", "text": partial_text}]}
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your response reached its output limit. Stop analysis and source inspection. "
                                "Return the requested complete JSON object now, with concise reasons. "
                                "Preserve every actionable issue, exclusion and uncertainty from the preceding analysis. "
                                "Do not repeat that analysis or call tools. " + delivery.instruction
                            ),
                        }
                    )
                    final_response_requested = True
                    continue
                error = f"direct Messages response truncated at max_tokens={max_tokens}; response budget exhausted"
                break
            if raw_stop == "model_context_window_exceeded":
                error = "direct Messages context window exhausted"
                break
            try:
                content, stop_reason = _response_payload(data)
            except Exception as exc:
                error = f"direct Messages response invalid: {exc}"
                protocol_failures += 1
                retrying = delivery is not None and protocol_failures <= 2 and turn + 1 < turns
                record = {
                    "type": "direct_error",
                    "turn": turn + 1,
                    "error": error,
                    "failure_kind": "protocol-invalid",
                    "response": data,
                    "retrying": retrying,
                }
                records.append(record)
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
                log.flush()
                if retrying:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous response was rejected before any tool execution: "
                                + str(exc)
                                + ". Correct the JSON encoding; use complete objects and escape "
                                "quotes/backslashes/newlines. Send only one tool call per response with a single "
                                "JSON object as input; never concatenate several objects. "
                                + delivery.instruction
                            ),
                        }
                    )
                    error = None
                    continue
                break
            assistant = {"role": "assistant", "content": content}
            messages.append(assistant)
            record = {
                "type": "direct_assistant",
                "turn": turn + 1,
                "stop_reason": stop_reason,
                "max_tokens": max_tokens,
                "usage": usage,
                "content": content,
                "transport_stream": stream,
            }
            records.append(record)
            log.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            log.flush()
            output_parts.append(_content_text(content))
            calls = _tool_calls(content)
            if not calls:
                if completion_check is not None or delivery is not None:
                    feedback = completion_check() if completion_check is not None else None
                    if not feedback and delivery is not None:
                        feedback = delivery.validate("\n".join(output_parts))
                    if feedback:
                        remaining_seconds = deadline - time.monotonic()
                        retrying = turn + 1 < turns and remaining_seconds > 0
                        record = {
                            "type": "direct_completion_rejected",
                            "turn": turn + 1,
                            "feedback": feedback,
                            "remaining_turns": turns - turn - 1,
                            "remaining_seconds": max(0, remaining_seconds),
                            "retrying": retrying,
                        }
                        records.append(record)
                        log.write(json.dumps(record, ensure_ascii=False) + "\n")
                        log.flush()
                        if retrying:
                            messages.append({"role": "user", "content": feedback})
                            continue
                        error = (
                            f"direct Messages session timed out after {timeout}s"
                            if remaining_seconds <= 0
                            else f"direct Messages agent reached max_turns={turns}"
                        )
                    break
                # A custom model may acknowledge the task in text without
                # creating the required artifact.  Give it one explicit
                # recovery turn instead of treating that as a successful
                # session; the caller still validates the artifact contract.
                if (
                    manifest_path is not None
                    and not (delivery is not None and delivery.response_only)
                    and not manifest_path.exists()
                    and not nudge_sent
                    and turn + 1 < turns
                ):
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "The required artifact has not been written. "
                                f"Use the Write tool now to create exactly "
                                f"{manifest_path.resolve()} with valid JSON, "
                                "then reply briefly. Do not browse further."
                            ),
                        }
                    )
                    nudge_sent = True
                    continue
                break
            results: list[dict[str, Any]] = []
            for call in calls:
                # HTTP generation and earlier calls in this response consume
                # the same session deadline. Do not reuse the pre-HTTP budget,
                # or truncate a long build/test command at an unrelated 60s.
                tool_remaining = deadline - time.monotonic()
                if tool_remaining <= 0:
                    error = f"direct Messages session timed out after {timeout}s"
                    break
                tool_budget = max(1, int(tool_remaining))
                canonical_tool = _TOOL_ALIASES.get(
                    str(call["name"]).strip().lower(), str(call["name"]).strip()
                )
                if canonical_tool != "Bash":
                    tool_budget = min(60, tool_budget)
                if canonical_tool not in _TOOL_NAMES:
                    result, failed = f"unknown tool: {call['name']}", True
                elif canonical_tool not in selected or (finishing and delivery.response_only):
                    result, failed = (
                        "Tool unavailable for this response; deliver the requested final result.",
                        True,
                    )
                else:
                    result, failed = _execute_tool(
                        call["name"],
                        call["input"],
                        root=cwd.resolve(),
                        allowed_roots=allowed_roots,
                        read_paths=read_paths,
                        timeout_seconds=tool_budget,
                        scratch_root=scratch_root,
                    )
                item: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": call["id"],
                    "content": result,
                }
                if failed:
                    item["is_error"] = True
                    if "outside the agent workspace" in result.lower():
                        item["content"] += (
                            "\nThis tool request was rejected without execution. "
                            "Retry within the bounded task directories. For "
                            "missing-file tests, use a nonexistent path under "
                            "$TMPDIR or the current task directory instead of "
                            "a host-global path."
                        )
                results.append(item)
                tool_record = {
                    "type": "direct_tool_result",
                    "turn": turn + 1,
                    "tool": call["name"],
                    "tool_use_id": call["id"],
                    "is_error": failed,
                }
                records.append(tool_record)
                log.write(json.dumps(tool_record, ensure_ascii=False) + "\n")
                if failed and _fatal_tool_failure(call["name"], result):
                    error = f"direct tool {call['name']} failed: {result}"
                    break
            if error:
                break
            messages.append({"role": "user", "content": results})
            if delivery is not None and manifest_path is not None and turn + 1 == turns:
                feedback = delivery.validate("\n".join(output_parts))
                if not feedback and (completion_check is None or not completion_check()):
                    # A complete, mechanically checked artifact on the last turn
                    # does not need an extra acknowledgement response.
                    break
                log.write(
                    json.dumps(
                        {
                            "type": "direct_completion_rejected",
                            "turn": turn + 1,
                            "feedback": feedback,
                            "retrying": False,
                        }
                    )
                    + "\n"
                )
            if (
                manifest_path is not None
                and not (delivery is not None and delivery.response_only)
                and not manifest_path.exists()
                and not nudge_sent
                and turn + 1 >= 2
                and turn + 1 < turns
            ):
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Progress checkpoint: the required artifact is still "
                            "missing. Write it now before making another read "
                            f"call: {manifest_path.resolve()}"
                        ),
                    }
                )
                nudge_sent = True
        else:
            error = f"direct Messages agent reached max_turns={turns}"
    if error is None and turns_completed >= turns and records:
        last_content = records[-1].get("content", [])
        if _tool_calls(last_content):
            error = f"direct Messages agent reached max_turns={turns}"
    if error is None and time.monotonic() > deadline:
        error = f"direct Messages session timed out after {timeout}s"
    return {
        "success": error is None,
        "output": "\n".join(part for part in output_parts if part),
        "error": error,
        "records": records,
        "model": model,
        "usage": usage_total,
        "total_cost_usd": total_cost_usd,
        "turns_completed": turns_completed,
    }


def check_direct_health(*, cwd: Path, log_path: Path, config: Any) -> dict[str, Any]:
    result = run_direct_session(
        prompt="Reply with exactly: programgen-sdk-ok",
        cwd=cwd,
        log_path=log_path,
        config=config,
        max_turns=1,
        tools=(),
    )
    output = str(result.get("output") or "")
    passed = bool(result.get("success")) and output.strip() == "programgen-sdk-ok"
    return {
        "passed": passed,
        "model": result.get("model") or getattr(config, "model", None),
        "output": output,
        "error": None
        if passed
        else result.get("error") or "direct health check did not return expected token",
    }


def read_scope_decision(event: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
    """Return a Claude Code PreToolUse decision for one scoped read."""

    tool_name = str(event.get("tool_name") or "")
    if tool_name not in {"Read", "Grep"}:
        return _decision("deny", f"{tool_name or 'unknown tool'} is not allowed for this review")

    tool_input = event.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    path_key = "file_path" if tool_name == "Read" else "path"
    raw_path = tool_input.get(path_key)
    if not raw_path:
        return _decision("deny", f"{tool_name} requires an explicit capability source path")

    base = Path(str(scope.get("cwd") or event.get("cwd") or ".")).resolve()
    candidate = _resolve_tool_path(Path(str(raw_path)), Path(str(event.get("cwd") or base)))
    allowed = {
        _resolve_tool_path(Path(str(path)), base)
        for path in scope.get("allowed_paths", [])
        if str(path).strip()
    }
    if candidate not in allowed:
        return _decision("deny", f"{tool_name} is limited to the current capability source files")
    return _decision("allow", "capability source path is allowed")


def _resolve_tool_path(path: Path, base: Path) -> Path:
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _decision(value: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": value,
            "permissionDecisionReason": reason,
        }
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce ProgramGen agent read scope")
    parser.add_argument("--scope", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        scope = json.loads(args.scope.read_text(encoding="utf-8"))
        event = json.load(sys.stdin)
        if not isinstance(scope, dict) or not isinstance(event, dict):
            raise ValueError("scope and hook input must be JSON objects")
        decision = read_scope_decision(event, scope)
    except Exception as exc:
        decision = _decision("deny", f"ProgramGen read-scope guard failed: {exc}")
    sys.stdout.write(json.dumps(decision, separators=(",", ":")) + "\n")
    return 0
