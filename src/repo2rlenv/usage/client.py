"""One optional, bounded, credential-free report per controller invocation."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from bisect import bisect_right
from contextvars import ContextVar
from functools import wraps
from http.client import HTTPSConnection

from repo2rlenv import __version__
from repo2rlenv.usage.schema import COUNTS, DURATIONS, FIELDS, MAX_BYTES, PIPELINES, TOOLS, valid

# Never accept a destination from the environment or project config.
_HOST = "fineenvs-repo2rlenv-usage.hf.space"
_BLOCKERS = (
    "CI",
    "PYTEST_CURRENT_TEST",
    "REPO2RLENV_REMOTE_WORKER",
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
    "HF_HUB_DISABLE_TELEMETRY",
    "DO_NOT_TRACK",
    "DISABLE_TELEMETRY",
)
_cli = ContextVar("usage_cli", default=False)
_disabled = ContextVar("usage_disabled", default=False)
_current = ContextVar[dict[str, str] | None]("usage_run", default=None)
_in_flight = threading.BoundedSemaphore(2)


def enabled() -> bool:
    return (
        not _disabled.get()
        and os.environ.get("REPO2RLENV_USAGE", "1") == "1"
        and not any(os.environ.get(key) for key in _BLOCKERS)
        and all(os.environ.get(key, "0") == "0" for key in ("RANK", "LOCAL_RANK", "SLURM_PROCID"))
    )


def show_usage(args) -> int:
    """Inspect the effective setting and entire vocabulary without sending anything."""
    status = "enabled" if enabled() else "disabled"
    endpoint = f"https://{_HOST}/v1/count"
    if args.json:
        print(json.dumps({"status": status, "endpoint": endpoint, "fields": FIELDS}))
    else:
        print(f"Usage reporting: {status}")
        print(f"Endpoint: {endpoint}")
        print("On by default. Set REPO2RLENV_USAGE=0 to disable. No request was sent.")
        for key, values in FIELDS.items():
            print(f"  {key}: {', '.join(values)}")
    return 0


def _post(data: bytes) -> None:
    # No Hub credentials, .netrc, redirects, proxy settings or custom user agent.
    try:
        with contextlib.suppress(Exception):
            with contextlib.closing(HTTPSConnection(_HOST, timeout=1)) as conn:
                conn.request("POST", "/v1/count", data, {"Content-Type": "application/json"})
                conn.getresponse().close()
    finally:
        _in_flight.release()


def _send(event: dict[str, str]) -> None:
    if not enabled() or not valid(event):
        return
    data = json.dumps(event, separators=(",", ":")).encode("ascii")
    if len(data) > MAX_BYTES or not _in_flight.acquire(blocking=False):
        return
    try:
        thread = threading.Thread(target=_post, args=(data,), daemon=True)
        thread.start()
    except Exception:
        _in_flight.release()
        return
    # A short CLI command may exit before the TLS handshake completes. Bound
    # the total wait even when DNS hangs or the collector is waking up.
    if _cli.get():
        thread.join(timeout=1.0)


def worker_backend(provider: str) -> None:
    """Record only the worker type that the controller actually selected."""
    current = _current.get()
    if current is not None and provider in ("modal", "daytona", "hf-jobs"):
        current["backend"] = provider


def _count(value: int) -> str:
    return COUNTS[bisect_right((1, 2, 6, 21, 101), value)]


def _result(event: dict[str, str], candidates: int, outputs: int) -> None:
    event["outcome"] = "emitted" if outputs else "empty"
    event["candidates"] = _count(candidates)
    event["outputs"] = _count(outputs)
    # Some recipes can produce several outputs per input, and resumed batches
    # may include earlier work. Never treat that ratio as acceptance.
    if 0 <= outputs <= candidates and candidates > 0:
        event["yield_band"] = (
            "zero"
            if outputs == 0
            else "all"
            if outputs == candidates
            else ("under_25", "25_to_49", "50_to_74", "75_to_99")[4 * outputs // candidates]
        )


@contextlib.contextmanager
def _measure(operation: str):
    if not enabled() or _current.get() is not None:
        yield None
        return
    if _cli.get():
        with contextlib.suppress(Exception):
            if sys.stderr.isatty():
                print(
                    "Repo2RLEnv sends a usage report. Set REPO2RLENV_USAGE=0 to opt out. "
                    "Run 'repo2rlenv usage' for details.",
                    file=sys.stderr,
                )
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    event = {
        "operation": operation,
        "interface": "cli" if _cli.get() else "python",
        "release": __version__ if __version__ in FIELDS["release"] else "other",
        "python": python if python in FIELDS["python"] else "other",
        "platform": {"win32": "windows", "darwin": "macos", "linux": "linux"}.get(
            sys.platform, "other"
        ),
        "source": "unknown",
        "backend": "unknown",
        "author": "unknown",
        "compute": "unknown",
        "top_skip": "unknown",
        "outcome": "completed",
        "candidates": "unknown",
        "outputs": "unknown",
        "yield_band": "unknown",
    }
    token = _current.set(event)
    started = time.monotonic()
    try:
        yield event
    except BaseException as exc:
        event["outcome"] = "cancelled" if isinstance(exc, KeyboardInterrupt) else "error"
        raise
    finally:
        _current.reset(token)
        with contextlib.suppress(Exception):
            event["duration"] = DURATIONS[
                bisect_right((10, 60, 600, 3600), time.monotonic() - started)
            ]
            _send(event)


def generation(run):
    """Cover the public Python API and CLI without instrumenting inner attempts."""

    @wraps(run)
    def wrapped(self, *args, **kwargs):
        if not enabled() or _current.get() is not None:
            return run(self, *args, **kwargs)
        try:
            spec = self.input
            recipe = spec.pipeline.recipe
            operation = spec.pipeline.name.value if recipe == "native" else recipe
            private = (
                getattr(spec.repo, "access", None) == "private"
                or getattr(getattr(spec, "output", None), "visibility", None) == "private"
            )
        except Exception:
            return run(self, *args, **kwargs)
        if operation not in PIPELINES or private:
            return run(self, *args, **kwargs)
        with _measure(operation) as event:
            if event is not None:
                with contextlib.suppress(Exception):
                    kind = getattr(spec.source, "kind", None)
                    if kind in FIELDS["source"]:
                        event["source"] = kind
                    if spec.sandbox.provider == "harbor":
                        event["backend"] = spec.sandbox.harbor_provider
                        event["compute"] = "gpu" if spec.sandbox.gpu else "cpu"
            result = run(self, *args, **kwargs)
            if event is not None:
                with contextlib.suppress(Exception):
                    _result(event, result.candidates, result.emitted)
                    if result.skip_reasons:
                        reason = max(result.skip_reasons, key=result.skip_reasons.get)
                        event["top_skip"] = reason if reason in FIELDS["top_skip"] else "other"
            return result

    return wrapped


def tasksmith(run):
    @wraps(run)
    def wrapped(self, *args, **kwargs):
        with _measure("tasksmith") as event:
            if event is not None:
                with contextlib.suppress(Exception):
                    event.update(source="pr", backend=self.options.provider)
                    event["author"] = self.options.author_runtime
                    event["compute"] = "gpu" if self.options.gpus else "cpu"
            report = run(self, *args, **kwargs)
            if event is not None:
                with contextlib.suppress(Exception):
                    _result(event, report["inputs"], report["generated"])
            return report

    return wrapped


def dispatch(args) -> int:
    """Never report discovery, credentials, help, metadata or individual grading calls."""
    token = _cli.set(True)
    disabled = _disabled.set(
        _disabled.get()
        or getattr(args, "no_telemetry", False)
        or getattr(args, "private", False)
        or getattr(args, "access", None) == "private"
        or getattr(args, "visibility", None) == "private"
        or getattr(args, "image_visibility", None) == "private"
    )
    try:
        if (
            args.command not in TOOLS
            or getattr(args, "quality_action", None) == "show"
            or getattr(args, "check_auth", False)
        ):
            return args.func(args)
        with _measure(args.command) as event:
            code = args.func(args)
            if event is not None and code:
                event["outcome"] = "nonzero"
            return code
    finally:
        _disabled.reset(disabled)
        _cli.reset(token)


def tasksmith_batch(run):
    @wraps(run)
    def wrapped(*args, **kwargs):
        with _measure("tasksmith_batch") as event:
            report = run(*args, **kwargs)
            if event is not None:
                event["source"] = "pr"
                with contextlib.suppress(Exception):
                    _result(
                        event,
                        len(report["candidates"]),
                        report["new_verified"] + report["generated_unverified"],
                    )
            return report

    return wrapped
