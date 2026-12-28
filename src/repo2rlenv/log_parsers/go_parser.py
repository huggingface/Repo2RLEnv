"""Go test JSON events, with a legacy verbose-text fallback.

New tasks use ``go test -json`` and key tests as ``package::test``. Build
failures are scoped to the package reported by Go, not every absent test.
See https://pkg.go.dev/cmd/test2json for the event contract.

Legacy verbose output uses marker lines:

    === RUN   TestParseConfig
        ... test body output ...
    --- PASS: TestParseConfig (0.00s)
    === RUN   TestBrokenInput
    --- FAIL: TestBrokenInput (0.01s)
        parse_test.go:42: expected 5, got 6
    === RUN   TestSkippedForNow
    --- SKIP: TestSkippedForNow (0.00s)
        only_on_linux.go:11: skipping on darwin
    PASS
    ok      github.com/foo/bar    0.013s

For subtests, the indentation increases:

    --- PASS: TestParse (0.00s)
        --- PASS: TestParse/valid_input (0.00s)
        --- FAIL: TestParse/invalid_input (0.00s)

We treat the leading `---` line as the source of truth — its status keyword
is the test's outcome, regardless of indentation depth. The test name is
the second token (`TestName/subname` for subtests). A later passing line
cannot overwrite a failure, including failures in repeated `-count=N` runs.

Released under Apache-2.0.
"""

from __future__ import annotations

import json
import re

from repo2rlenv.log_parsers.pytest_parser import TestStatus, _record_worst

# `---     PASS: TestName (0.00s)` with optional leading whitespace for subtests.
# Status keyword captured as PASS/FAIL/SKIP; we map those to the canonical
# PASSED/FAILED/SKIPPED via _STATUS_MAP.
_GO_TEST_RE = re.compile(
    r"^\s*---\s+(?P<status>PASS|FAIL|SKIP):\s+(?P<name>\S+)",
)

_STATUS_MAP: dict[str, TestStatus] = {
    "PASS": "PASSED",
    "FAIL": "FAILED",
    "SKIP": "SKIPPED",
}


def _is_go_benchmark(name: str) -> bool:
    """True for Go Benchmark* functions, which never emit test-level pass events."""
    return name == "Benchmark" or (name.startswith("Benchmark") and not name[9].islower())


def _find_go_parent(test: str, active: set[str], max_len: int) -> str | None:
    """Return the deepest active ``/``-prefix ancestor of ``test``, if any."""
    if not active or "/" not in test:
        return None
    bound = max(len(name) for name in active) if len(active) <= 16 else max_len
    idx = test.rfind("/", 0, min(len(test), bound + 1))
    while idx != -1:
        prefix = test[:idx]
        if prefix in active:
            return prefix
        idx = test.rfind("/", 0, idx)
    return None


def _go_ancestors(test: str, parents: dict[str, str | None]) -> set[str]:
    ancestors: set[str] = set()
    cur = parents.get(test)
    while cur is not None:
        ancestors.add(cur)
        cur = parents.get(cur)
    return ancestors


def _discard_paused(
    pkg_paused: dict[str | None, set[str]],
    parent: str | None,
    test: str,
) -> None:
    bucket = pkg_paused.get(parent)
    if bucket is not None:
        bucket.discard(test)
        if not bucket:
            del pkg_paused[parent]


def _has_open_paused_peer(
    bucket: str | None,
    parents: dict[str, str | None],
    paused: dict[str | None, set[str]],
    resumed: set[str],
) -> bool:
    if paused.get(bucket):
        return True
    cur = bucket
    while cur is not None:
        parent = parents.get(cur)
        if cur in resumed and paused.get(parent):
            return True
        cur = parent
    return False


def _certain_unfinished(
    running: set[str],
    parents: dict[str, str | None],
    failed_peers: set[str] | None = None,
) -> set[str]:
    """Running tests guaranteed to lie on the crashing call chain.

    Uses recorded parent links (not string prefixes alone, since Go subtest
    names may contain ``/``) and concurrent ``failed_peers`` that may have
    terminated the test process via a direct panic. Returns the full chain
    when one test/subtest chain is running, or only common ancestors of all
    possible crash endpoints that are still in ``running``.
    """
    if not running:
        return set()
    peers = failed_peers or set()
    candidates = running | peers
    has_descendant: set[str] = set()
    for node in candidates:
        cur = parents.get(node)
        while cur is not None and cur not in has_descendant:
            has_descendant.add(cur)
            cur = parents.get(cur)
    endpoints = (candidates - has_descendant) | peers
    it = iter(endpoints)
    first = next(it)
    chain: list[str] = []
    cur: str | None = first
    while cur is not None:
        chain.append(cur)
        cur = parents.get(cur)
    chain.reverse()
    memo: dict[str, int] = {name: i for i, name in enumerate(chain)}
    limit = len(chain)
    for endpoint in it:
        trail: list[str] = []
        cur = endpoint
        while cur is not None and cur not in memo:
            trail.append(cur)
            cur = parents.get(cur)
        hit = memo[cur] if cur is not None else -1
        for name in trail:
            memo[name] = hit
        limit = min(limit, hit + 1)
        if limit == 0:
            return set()
    return {name for name in chain[:limit] if name in running}


def parse_go_test(log: str) -> dict[str, TestStatus]:
    """Parse Go JSON events as ``package::test``, or legacy verbose text.

    A package with explicit build-failure evidence gets a package-level ERROR.
    A package failure with unfinished running tests (e.g. fatal runtime error,
    timeout, goroutine panic, or os.Exit) marks the unambiguous crashing chain
    FAILED without blaming paused or unrelated parallel tests. Output events
    are never parsed as test results. Keep this implementation in sync with
    the standalone task verifier.
    """
    out: dict[str, TestStatus] = {}
    legacy: dict[str, TestStatus] = {}
    structured = False
    build_errors: set[str] = set()
    package_failures: set[str] = set()
    active: dict[str, set[str]] = {}
    max_active_len: dict[str, int] = {}
    parents: dict[str, dict[str, str | None]] = {}
    paused: dict[str, dict[str | None, set[str]]] = {}
    resumed: dict[str, set[str]] = {}
    failed_peers: dict[str, dict[str | None, set[str]]] = {}
    for raw in log.split("\n"):
        try:
            event = json.loads(raw) if raw.startswith("{") else None
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            m = _GO_TEST_RE.match(raw)
            if m:
                _record_worst(legacy, m.group("name"), _STATUS_MAP[m.group("status")])
            continue
        package, action, test = event.get("Package"), event.get("Action"), event.get("Test")
        if not isinstance(package, str) or not package or "::" in package:
            continue
        if not isinstance(action, str):
            continue
        structured = True
        if isinstance(test, str) and test:
            status = _STATUS_MAP.get(action.upper())
            if status:
                _record_worst(out, f"{package}::{test}", status)
                pkg_parents = parents.get(package, {})
                parent = pkg_parents.get(test)
                pkg_resumed = resumed.get(package)
                was_resumed = bool(pkg_resumed and test in pkg_resumed)
                if pkg_resumed is not None:
                    pkg_resumed.discard(test)
                pkg_paused = paused.get(package)
                if pkg_paused is not None:
                    _discard_paused(pkg_paused, parent, test)
                pkg_active = active.get(package)
                if pkg_active is not None:
                    pkg_active.discard(test)
                    if not pkg_active:
                        max_active_len[package] = 0
                if status == "FAILED":
                    has_active_peer = bool(
                        pkg_active and not pkg_active.issubset(_go_ancestors(test, pkg_parents))
                    )
                    has_paused_peer = was_resumed and bool(pkg_paused and pkg_paused.get(parent))
                    if has_active_peer or has_paused_peer:
                        failed_peers.setdefault(package, {}).setdefault(parent, set()).add(test)
                pkg_failed = failed_peers.get(package)
                if pkg_failed:
                    paused_map = pkg_paused or {}
                    resumed_set = pkg_resumed or set()
                    for bucket in list(pkg_failed):
                        if _has_open_paused_peer(bucket, pkg_parents, paused_map, resumed_set):
                            continue
                        if bucket is None:
                            can_clear = not pkg_active
                        else:
                            allowed = _go_ancestors(bucket, pkg_parents)
                            allowed.add(bucket)
                            can_clear = not pkg_active or pkg_active.issubset(allowed)
                        if can_clear:
                            del pkg_failed[bucket]
                    if not pkg_failed:
                        del failed_peers[package]
            elif action == "run" and not _is_go_benchmark(test):
                pkg_parents = parents.setdefault(package, {})
                if test in pkg_parents and package in paused:
                    _discard_paused(paused[package], pkg_parents[test], test)
                if package in resumed:
                    resumed[package].discard(test)
                pkg_active = active.setdefault(package, set())
                pkg_parents[test] = _find_go_parent(
                    test, pkg_active, max_active_len.get(package, 0)
                )
                pkg_active.add(test)
                if len(test) > max_active_len.get(package, 0):
                    max_active_len[package] = len(test)
            elif action == "cont" and not _is_go_benchmark(test):
                pkg_active = active.setdefault(package, set())
                pkg_parents = parents.setdefault(package, {})
                if test not in pkg_parents:
                    pkg_parents[test] = _find_go_parent(
                        test, pkg_active, max_active_len.get(package, 0)
                    )
                if package in paused:
                    _discard_paused(paused[package], pkg_parents[test], test)
                pkg_active.add(test)
                resumed.setdefault(package, set()).add(test)
                if len(test) > max_active_len.get(package, 0):
                    max_active_len[package] = len(test)
            elif action == "pause" and not _is_go_benchmark(test):
                pkg_active = active.get(package)
                if pkg_active is not None:
                    pkg_active.discard(test)
                    if not pkg_active:
                        max_active_len[package] = 0
                if package in resumed:
                    resumed[package].discard(test)
                parent = parents.get(package, {}).get(test)
                paused.setdefault(package, {}).setdefault(parent, set()).add(test)
            elif action == "bench":
                pkg_active = active.get(package)
                if pkg_active is not None:
                    pkg_active.discard(test)
                    if not pkg_active:
                        max_active_len[package] = 0
                if package in resumed:
                    resumed[package].discard(test)
                if package in paused:
                    _discard_paused(paused[package], parents.get(package, {}).get(test), test)
        elif not test:
            if action == "fail":
                package_failures.add(package)
                if isinstance(event.get("FailedBuild"), str) and event["FailedBuild"]:
                    build_errors.add(package)
                running = active.pop(package, None)
                max_active_len.pop(package, None)
                pkg_parents = parents.pop(package, {})
                paused.pop(package, None)
                resumed.pop(package, None)
                pkg_failed = failed_peers.pop(package, None)
                if running:
                    peers: set[str] = set()
                    if pkg_failed:
                        for bucket_peers in pkg_failed.values():
                            peers.update(bucket_peers)
                    certain = _certain_unfinished(running, pkg_parents, peers)
                    for name in certain:
                        _record_worst(out, f"{package}::{name}", "FAILED")
                    for name in running - certain:
                        # An ambiguous parallel crash leaves an earlier pass
                        # from a repeated run unverified without blaming it.
                        key = f"{package}::{name}"
                        if out.get(key) in ("PASSED", "SKIPPED"):
                            del out[key]
            elif action in ("start", "pass", "skip"):
                active.pop(package, None)
                max_active_len.pop(package, None)
                parents.pop(package, None)
                paused.pop(package, None)
                resumed.pop(package, None)
                failed_peers.pop(package, None)
            # Go before FailedBuild was introduced reports this exact package
            # summary in an output event, followed by the package's fail event.
            elif action == "output" and event.get("Output") == f"FAIL\t{package} [build failed]\n":
                build_errors.add(package)
    if not structured:
        return legacy
    for package in build_errors & package_failures:
        out[package] = "ERROR"
        # A repeated command that passed once then failed to build must not
        # retain a passing result from the earlier run.
        for name in out:
            if name.startswith(package + "::"):
                _record_worst(out, name, "ERROR")
    return out
