"""Jest output parser.

Jest's default reporter prints per-test status lines using Unicode glyphs:

    PASS  src/foo.test.ts
      Foo
        ✓ returns 200 (4 ms)
        ✕ returns 500 (1 ms)

    FAIL  src/bar.test.ts
      Bar > nested describe
        ✓ does the thing (12 ms)
        ○ skipped tagged xit
        ✎ todo write me

    Tests:       2 failed, 4 passed, 1 skipped, 7 total

We reconstruct the qualified test name from the surrounding `describe` /
file scope by tracking indentation:

    file      = "src/foo.test.ts"
    describe  = ["Foo"]
    test_name = "src/foo.test.ts > Foo > returns 200"

This is enough to compute FAIL_TO_PASS / PASS_TO_PASS because the same name
appears in both pre- and post-fix runs of `validate_pr`.

Glyph legend:
  ✓ / √ / "PASS"  → PASSED
  ✕ / × / "FAIL"  → FAILED
  ○ / "skipped"   → SKIPPED
  ✎ / "todo"      → SKIPPED

Mocha's spec reporter has its own shape, detected by its `N passing (Xms)`
epilogue or its log-symbols check mark, and parsed separately:

    API
      ✔ suite-level test
      GET /users
        ✔ returns 200 (OK)
        1) fails hard
        - pending test

There is no file header, suites nest by indentation, failures are numbered and
pending tests carry a dash, so names come out as `API > GET /users > ...`. The
epilogue repeats each failure's title as a numbered block, which is skipped:
a later `✔` line means a second `mocha` run has started in the same log.

Vitest (3+) is detected by its ` RUN  vX.Y.Z` / ` Test Files` markers and read
from `--reporter=verbose`, which prints one fully qualified line per test:

     ✓ src/foo.test.ts > Foo > returns 200 1ms
     × |unit| src/foo.test.ts > Foo > returns 500 3ms

The name is kept as printed, minus the duration and retry/heap/note suffixes.
Vitest's default reporter collapses fully passing files to one summary line,
so its per-test lines are ignored: a test would vanish from the log as soon as
a patch fixed the rest of its file. Vitest also colors output whenever TERM is
unset, as in a non-TTY `docker exec`, so escape codes are stripped first.

Released under Apache-2.0.
"""

from __future__ import annotations

import re

from repo2rlenv.log_parsers.pytest_parser import TestStatus, _record_worst

# File header: `PASS src/foo.test.ts (123 ms)` or `FAIL src/foo.test.ts`.
# Captures the file path so we can prefix it onto test names.
# With color, the label is padded (` FAIL `), leaving one leading space.
# With `projects`, a `displayName` sits between the label and the path
# (`PASS unit src/foo.test.ts`). Extensions follow jest's default testMatch.
_JEST_FILE_RE = re.compile(
    r"^ ?(?:PASS|FAIL)\s+(?:\S+\s+)*?(?P<path>\S+\.[mc]?[jt]sx?)(?=\s|$)",
)
# Same header, searched across the log to tell jest from mocha.
_JEST_FILE_MARKER_RE = re.compile(_JEST_FILE_RE.pattern, re.MULTILINE)

# Per-test glyph line. Indented arbitrarily; the glyph is the discriminator.
# Captures the visible name (everything after the glyph + space, minus the
# trailing ` (NN ms)` timing).
_JEST_TEST_RE = re.compile(
    r"^(?P<indent>\s*)(?P<glyph>✓|√|✕|×|✗|○|◯|✎)\s+(?P<name>.+?)(?:\s+\(\d+(?:\.\d+)?\s*m?s\))?$",
)

_GLYPH_STATUS: dict[str, TestStatus] = {
    "✓": "PASSED",
    "√": "PASSED",
    "✕": "FAILED",
    "×": "FAILED",
    "✗": "FAILED",
    "○": "SKIPPED",
    "◯": "SKIPPED",
    "✎": "SKIPPED",
}

# jest puts the status word before the title of a test it did not run:
# `○ skipped returns 500`, `✎ todo write me`. Titles of tests that ran are kept.
_JEST_NOT_RUN_RE = re.compile(r"^(?:skipped|todo)(?::\s*|\s+)")

# Terminal escape codes (colors), stripped before any matching.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# ` RUN  v5.0.1 /repo` starts a vitest run; ` Test Files  1 passed (1)` ends it.
_VITEST_MARKER_RE = re.compile(r"^\s*(?:RUN\s+v\d+\.\d+|Test Files\s+\d)", re.MULTILINE)

# A `--reporter=verbose` test line. The optional project label is `|unit| `
# without color and ` unit  ` with it. Suffixes follow vitest's
# getTestCaseSuffix: duration, retries, repeats, heap usage, skip note.
# Verbose lines have one leading space. Ignore the default reporter's deeper
# indentation: a title like "keeps values > 0" is not a file and test name.
_VITEST_TEST_RE = re.compile(
    r"^ ?(?P<glyph>[✓×↓□]) (?:\|(?P<project>[^|]+)\| | (?P<label>\S+(?: \S+)*)  )?"
    r"(?P<name>\S.*? > .+?)(?P<duration> \d{1,9}ms)?"
    r"(?: \(retry x\d{1,9}\))?(?: \(repeat x\d{1,9}\))?(?: \d{1,9} MB heap used)?(?: \[[^\[\]]*\])?$"
)

# Mocha's spec reporter. `Base.symbols.ok` is log-symbols' ✔ on modern mocha
# and √ on Windows; mocha 7 and older printed ✓. Failures are `N) title` and
# pending tests `- title`, both indented under their suite.
# ✔ is log-symbols' check mark, which jest never prints; √ is ambiguous (both
# use it on Windows), so a √-only log is recognized by mocha's epilogue.
_MOCHA_MARKER_RE = re.compile(r"^\s*(?:\d+ passing \(|✔ )", re.MULTILINE)
_MOCHA_EPILOGUE_RE = re.compile(r"^\s*\d+ passing \(")
_MOCHA_PENDING_RE = re.compile(r"^\s*\d+ pending\b")
_MOCHA_FAILING_RE = re.compile(r"^\s*(?P<count>\d+) failing\b")
_MOCHA_TEST_RE = re.compile(
    r"^(?P<indent>\s*)(?:(?P<passed>[✔✓√])|(?P<failed>\d+\))|(?P<pending>-))\s"
    r"(?P<name>\S.*?)(?:\s\(\d{1,9}\s?ms\))?$"
)


def _parse_mocha(log: str) -> dict[str, TestStatus]:
    """Return {test_name -> status} parsed from mocha's spec reporter."""
    out: dict[str, TestStatus] = {}
    # Suite titles by the indent they were printed at; deeper entries are
    # dropped once a shallower line appears.
    suites: list[tuple[int, str]] = []
    in_epilogue = False
    in_failure_body = False
    failures_left = 0
    next_failure = 1

    for raw in log.split("\n"):
        line = raw.rstrip()
        stripped = line.lstrip()
        if not stripped:
            continue
        indent = len(line) - len(stripped)

        if not (in_epilogue and failures_left > 0) and _MOCHA_EPILOGUE_RE.match(line):
            suites = []
            in_epilogue = True
            in_failure_body = False
            failures_left = 0
            next_failure = 1
            continue

        if in_epilogue:
            if not in_failure_body:
                if _MOCHA_PENDING_RE.match(line):
                    continue
                failing = _MOCHA_FAILING_RE.match(line)
                if failing:
                    # The epilogue repeats exactly this many failures, numbered
                    # from 1 at indent 2, each above its stack trace.
                    failures_left = int(failing.group("count"))
                    next_failure = 1
                    continue
                if failures_left == 0:
                    # Summary had no failure blocks; this line starts the next run.
                    in_epilogue = False
            if in_epilogue and failures_left > 0:
                # Ignore error/diff/stack lines until the next expected failure
                # header arrives at indent 2.
                m = _MOCHA_TEST_RE.match(line)
                if m and indent == 2 and m.group("failed") == f"{next_failure})":
                    failures_left -= 1
                    next_failure += 1
                    in_failure_body = True
                    suites = []
                continue
            if in_epilogue and in_failure_body:
                # Inside the final failure block's body. Only a spec-reporter
                # suite chain (even indents stepping by 2 from indent 2) or a
                # root-level test at indent 2 can begin a subsequent mocha run.
                expected_indent = suites[-1][0] + 2 if suites else 2
                m = _MOCHA_TEST_RE.match(line)
                if m:
                    valid_restart = (indent in (2, expected_indent)) and (
                        not m.group("failed") or m.group("failed") == "1)"
                    )
                    if valid_restart:
                        in_epilogue = False
                        in_failure_body = False
                    else:
                        suites = []
                        continue
                else:
                    if indent >= 2 and indent % 2 == 0 and indent <= expected_indent:
                        suites = [(i, t) for i, t in suites if i < indent]
                        suites.append((indent, stripped))
                    else:
                        suites = []
                    continue

        m = _MOCHA_TEST_RE.match(line)
        if m:
            status: TestStatus = (
                "PASSED" if m.group("passed") else ("FAILED" if m.group("failed") else "SKIPPED")
            )
            describes = [title for ind, title in suites if ind < indent]
            _record_worst(out, " > ".join([*describes, m.group("name")]), status)
            continue

        # Suite headers are the only other indented lines in the listing.
        if indent >= 2:
            suites = [(i, t) for i, t in suites if i < indent]
            suites.append((indent, stripped))

    return out


_VITEST_STATUS: dict[str, TestStatus] = {
    "✓": "PASSED",
    "×": "FAILED",
    "↓": "SKIPPED",
    "□": "SKIPPED",
}


def _parse_vitest(log: str) -> dict[str, TestStatus]:
    out: dict[str, TestStatus] = {}
    for raw in log.split("\n"):
        m = _VITEST_TEST_RE.match(raw.rstrip())
        if not m:
            continue
        glyph = m.group("glyph")
        name = m.group("name")
        # Only finished tests print a duration; keep a skipped title's own "5ms".
        if glyph in "↓□" and m.group("duration"):
            name += m.group("duration")
        project = m.group("project") or m.group("label")
        _record_worst(out, f"|{project}| {name}" if project else name, _VITEST_STATUS[glyph])
    return out


def parse_jest(log: str) -> dict[str, TestStatus]:
    """Return {test_name -> status} parsed from Jest / Mocha / Vitest output.

    Test names are qualified with their file path and describe chain so
    parametrized tests (`> case-1`) and same-name tests across files stay
    distinct. Lines that don't match a file header or a test glyph are
    skipped — they're describe-block headers, expectation errors, summary
    output, etc.
    """
    out: dict[str, TestStatus] = {}
    if not log:
        return out
    log = _ANSI_RE.sub("", log)
    if _VITEST_MARKER_RE.search(log):
        return _parse_vitest(log)
    # A file header means jest: it prints one per suite, mocha never does.
    if _MOCHA_MARKER_RE.search(log) and not _JEST_FILE_MARKER_RE.search(log):
        return _parse_mocha(log)

    current_file: str | None = None
    # describe stack indexed by indent depth (in characters). On a new test
    # line at indent N, the prefix is every entry with indent < N.
    describe_stack: list[tuple[int, str]] = []
    # Track the most recent test indent since the last suite header. Until
    # another test appears, consecutive suite headers can descend further.
    last_test_indent: int | None = None

    for raw in log.split("\n"):
        line = raw.rstrip()
        if not line:
            continue

        # File header — resets describe stack
        m = _JEST_FILE_RE.match(line)
        if m:
            current_file = m.group("path")
            describe_stack = []
            last_test_indent = None
            continue

        # Test line
        m = _JEST_TEST_RE.match(line)
        if m:
            indent = len(m.group("indent"))
            status = _GLYPH_STATUS[m.group("glyph")]
            name = m.group("name").strip()
            if status == "SKIPPED":
                name = _JEST_NOT_RUN_RE.sub("", name)
            # Anything in describe_stack with indent strictly less than the
            # test's indent is an enclosing describe block
            describes = [entry for ind, entry in describe_stack if ind < indent]
            parts = ([current_file] if current_file else []) + describes + [name]
            test_name = " > ".join(parts)
            _record_worst(out, test_name, status)
            last_test_indent = indent
            continue

        # Possibly a describe-block header line. Heuristic: non-empty line
        # whose indent is at most the most recent test's indent, AND it
        # doesn't start with a known runner-output token (PASS/FAIL/Tests/
        # error markers). If we don't have a test indent yet, any line that
        # follows a file header is a candidate describe.
        stripped = line.lstrip()
        if not stripped:
            continue
        if stripped.startswith(("Tests:", "Test Suites:", "Snapshots:", "Time:", "Ran all")):
            continue
        if stripped.startswith(("●", "→", "✗:")):
            # error or failure summary block
            continue
        indent_here = len(line) - len(stripped)
        # Only treat as describe if it sits at or above the current test indent:
        # jest prints a nested describe at the indent of the direct tests before it
        # (or there's no test seen yet but a file is in scope)
        if current_file and (last_test_indent is None or indent_here <= last_test_indent):
            # Drop any describes at >= this indent (we descended out of them)
            describe_stack = [(i, d) for i, d in describe_stack if i < indent_here]
            describe_stack.append((indent_here, stripped))
            last_test_indent = None

    return out
