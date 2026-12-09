# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Bounded Linux workers with explicit ownership and cancellation."""

from __future__ import annotations

import ctypes
import multiprocessing
import os
import signal
import threading
import time
from multiprocessing.connection import wait


def _worker(send, parent, function, candidate):
    os.setsid()
    # A killed controller must not leave a model session running indefinitely.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
        os._exit(125)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        send.send(function(candidate))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    finally:
        send.close()


def bounded_results(function, candidates, workers, *, started=None, cleanup=None):
    """Yield completed candidate/record pairs, never queue undispatched jobs.

    Fork only from the controller, before any candidate starts SDK threads.
    Each child creates its own SDK and process group. Interrupt cleanup first
    requests ordinary finally blocks, then bounds shutdown of stuck children.
    """
    context = multiprocessing.get_context("fork")
    pending = iter(candidates)
    active = {}
    owned = set()
    exhausted = False
    original_term = None
    if threading.current_thread() is threading.main_thread():
        original_term = signal.getsignal(signal.SIGTERM)

        def interrupt(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, interrupt)
    try:
        while active or not exhausted:
            while not exhausted and len(active) < workers:
                try:
                    candidate = next(pending)
                except StopIteration:
                    exhausted = True
                    break
                receive, send = context.Pipe(duplex=False)
                process = context.Process(
                    target=_worker, args=(send, os.getpid(), function, candidate)
                )
                process.start()
                owned.add(process.pid)
                send.close()
                active[receive] = (process, candidate)
                if started:
                    started(candidate)
            for receive in wait(active, timeout=0.1) if active else ():
                process, candidate = active[receive]
                try:
                    record = receive.recv()
                except EOFError:
                    record = {
                        "status": "failed",
                        "expected_rejection": False,
                        "failure_kind": "worker-exited",
                        "error": "Task worker exited without a result",
                    }
                process.join(timeout=1)
                if process.is_alive():
                    # Sending a result must be the worker's final operation.
                    process.kill()
                    process.join(timeout=5)
                receive.close()
                del active[receive]
                yield candidate, record
    finally:
        if original_term is not None:
            signal.signal(signal.SIGTERM, original_term)
        for process, _candidate in active.values():
            if process.is_alive():
                try:
                    os.killpg(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 5
        for process, _candidate in active.values():
            process.join(timeout=max(0, deadline - time.monotonic()))
            if process.is_alive():
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.kill()
                process.join(timeout=5)
        for receive in active:
            receive.close()
        if cleanup:
            cleanup(owned)
