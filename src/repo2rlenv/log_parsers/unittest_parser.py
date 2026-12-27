"""`python -m unittest` / Django test-runner output parser.

unittest's verbose runner prints one line per test, with the status after an
ellipsis:

    test_add (tests.test_math.MathTests.test_add) ... ok
    test_broken (tests.test_math.MathTests.test_broken) ... FAIL
    test_error (tests.test_math.MathTests.test_error) ... ERROR
    test_skipped (tests.test_math.MathTests.test_skipped) ... skipped 'later'

Three shapes need care:

  * A test with a docstring prints the name, then the docstring and the
    status on the NEXT line, because `getDescription` joins them with a
    newline. The status therefore belongs to the name printed just above.
  * A subtest failure is reported on its own indented line carrying the
    parameters (`... (i=2) ... FAIL`), while the parent test's line ends
    after the ellipsis with no status at all. Subtests are recorded under
    the parent's identity, and the worst status wins, because the repaired
    run prints only `parent ... ok`: keeping the parameters would leave
    FAIL_TO_PASS with a name that never appears again. Named subtests add a
    message before their parameters (`[edge case] (value=(1, 2))`), so the
    whole suffix is matched loosely and discarded.
  * A test that writes to the terminal, e.g. a log message, puts its output
    after the ellipsis, and the status ends up alone on a later line. It
    belongs to the test that was still running.

Test names are canonicalized to the dotted id you could re-run, so the key
is stable across Python versions: 3.11+ prints the full path inside the
parentheses, older versions print only the class path with the method name
outside.

`expected failure` counts as PASSED and `unexpected success` as FAILED,
matching unittest's own verdict (`wasSuccessful()`), so the F2P/P2P sets
agree with the suite's exit code.

Django's runner (`manage.py test -v 2`) delegates to unittest's
TextTestRunner, so this parses its output too.

Released under Apache-2.0.
"""

from __future__ import annotations

import re

from repo2rlenv.log_parsers.pytest_parser import TestStatus

# `test_add (pkg.mod.Class.test_add)` plus any subtest description, e.g.
# ` [edge case] (i=2)` or ` (value=(1, 2))`, which is matched but not kept.
_NAME_RE = re.compile(
    r"^(?P<method>[^\s()]+) \((?P<dotted>[\w.]+)\)(?: .+)?$",
)
# Bare test header printed by `TextTestRunner.startTest` (always module.Class).
_HEADER_RE = re.compile(r"^(?P<method>[^\s()]+) \((?P<dotted>\w+(?:\.\w+)+)\)$")

_STATUS_WORDS: dict[str, TestStatus] = {
    "ok": "PASSED",
    "FAIL": "FAILED",
    "ERROR": "ERROR",
    "expected failure": "PASSED",
    "unexpected success": "FAILED",
}

# Failure blocks below the run repeat each name: `FAIL: test_x (pkg.Class.test_x)`.
_BLOCK_RE = re.compile(r"^(?P<status>FAIL|ERROR):\s+(?P<name>.+?)\s*$")
# The rules around the failure blocks and above the `Ran N tests` footer.
_SEPARATORS = ("=" * 70, "-" * 70)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# Worst status wins when a test reports more than once, i.e. a parent whose
# subtests each report separately.
_RANK: dict[TestStatus, int] = {"SKIPPED": 0, "PASSED": 1, "FAILED": 2, "ERROR": 3}


def _canonical(method: str, dotted: str) -> str:
    """Return the dotted id, e.g. `tests.test_math.MathTests.test_add`.

    3.11+ prints the full path inside the parentheses; older versions print
    the class path there and the method name outside.
    """
    return dotted if dotted.endswith(f".{method}") else f"{dotted}.{method}"


def _record(out: dict[str, TestStatus], name: str, status: TestStatus) -> None:
    if name in out and _RANK[out[name]] >= _RANK[status]:
        return
    out[name] = status


def _status_for(tail: str) -> TestStatus | None:
    """Map the text after the ellipsis to a status, or None when unknown."""
    text = tail.strip()
    if not text:
        # A parent test whose subtests report separately.
        return None
    if text == "skipped" or (text.startswith("skipped") and text[7] in (" ", "\t", "'", '"')):
        return "SKIPPED"
    return _STATUS_WORDS.get(text)


def _split_result(stripped: str) -> tuple[str, str, str]:
    """Split `<head> ... <status>` in linear time, tolerating ` ... ` inside skip reasons."""
    head, sep, tail = stripped.rpartition(" ... ")
    if sep and _status_for(tail) is None:
        idx = stripped.rfind(" ... skipped")
        if idx >= 0:
            cand_tail = stripped[idx + 5 :]
            if _status_for(cand_tail) == "SKIPPED":
                return stripped[:idx], " ... ", cand_tail
    return head, sep, tail


def _starts_next_header(rest: str) -> bool:
    first = rest.partition(" ... ")[0]
    if first.endswith(" ..."):
        first = first[:-4]
    return _HEADER_RE.match(first) is not None


def _unwrap_concatenated(stripped: str, claimed: str | None) -> tuple[str, str | None]:
    """Skip `<prev> ... ` prefixes left by Python < 3.11 failing subtests."""
    while " ... " in stripped:
        if claimed is not None:
            # A docstring itself may contain ` ... ` before TextTestRunner's ` ... `.
            search = 0
            next_rest: str | None = None
            while (idx := stripped.find(" ... ", search)) >= 0:
                cand = stripped[idx + 5 :]
                if _starts_next_header(cand):
                    next_rest = cand
                    break
                search = idx + 4
            if next_rest is None:
                break
            stripped = next_rest
            claimed = None
            continue
        left, _, rest = stripped.partition(" ... ")
        if not _NAME_RE.match(left) or not _starts_next_header(rest):
            break
        stripped = rest
    return stripped, claimed


def parse_unittest(log: str) -> dict[str, TestStatus]:
    """Return {test_name -> status} parsed from unittest/Django output.

    Lines that are neither a result line nor a failure-block header are
    ignored, so tracebacks and the `Ran N tests` footer contribute nothing.
    """
    out: dict[str, TestStatus] = {}
    if not log:
        return out

    # A name printed without a status is only claimed by the very next line.
    pending: str | None = None
    # The test whose line has no status yet, because of output or subtests.
    running: str | None = None
    for raw in log.split("\n"):
        if "\x1b" in raw:
            raw = _ANSI_RE.sub("", raw)
        line = raw.rstrip()
        claimed, pending = pending, None
        stripped = line.strip()
        if not stripped:
            continue

        stripped, claimed = _unwrap_concatenated(stripped, claimed)

        # A named subtest message or skip reason may itself contain ` ... `.
        head, sep, tail = _split_result(stripped)
        if sep:
            m = _NAME_RE.match(head)
            # `<docstring> ... ok` belongs to the name on the previous line.
            name = _canonical(m["method"], m["dotted"]) if m else claimed
            if name is not None:
                status = _status_for(tail)
                if status is not None:
                    _record(out, name, status)
                running = name if status is None else None
            continue

        if stripped.endswith(" ..."):
            # Parent of subtests (`test_x (pkg.C.test_x) ... `) or a docstring
            # test whose first output started with a newline (`Doc. ... \n...`).
            m = _NAME_RE.match(stripped.removesuffix(" ..."))
            name = _canonical(m["method"], m["dotted"]) if m else claimed
            if name is not None:
                running = name
            continue

        if running is not None:
            status = _status_for(stripped)
            if status is not None:
                # Keep the test open: it may have printed this word itself.
                _record(out, running, status)
                continue
            if stripped.startswith(_SEPARATORS):
                running = None

        m = _NAME_RE.match(stripped)
        if m:
            pending = _canonical(m["method"], m["dotted"])
            running = None
            continue

        m = _BLOCK_RE.match(line)
        if m:
            name = _NAME_RE.match(m["name"])
            if name:
                key = _canonical(name["method"], name["dotted"])
                _record(out, key, _STATUS_WORDS[m["status"]])

    return out
