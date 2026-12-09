# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Run Go's full suite with raw events and a consumer-compatible test summary.

The denominator is completed top-level tests/examples, keyed by package and name.
Subtests are checked for completion but are not added again to their parent count.
This standalone standard-library runner is embedded in the generated command.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterable


def summarize_events(lines: Iterable[str], return_code: int) -> dict:
    started: set[tuple[str, str]] = set()
    outcomes: dict[tuple[str, str], str] = {}
    packages: set[str] = set()
    package_outcomes: dict[str, str] = {}
    invalid = False
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            invalid = True
            continue
        if not isinstance(event, dict):
            invalid = True
            continue
        package, name, action = event.get("Package"), event.get("Test", ""), event.get("Action")
        if (
            not isinstance(package, str)
            or not package
            or not isinstance(name, str)
            or not isinstance(action, str)
        ):
            invalid = True
            continue
        packages.add(package)
        if package in package_outcomes:
            invalid = True
        if action in {"pass", "fail", "skip"}:
            if name:
                key = (package, name)
                if key not in started or key in outcomes:
                    invalid = True
                outcomes[key] = action
            else:
                package_outcomes[package] = action
        elif action == "run" and name:
            key = (package, name)
            if key in started:
                invalid = True
            started.add(key)
        elif action not in {"start", "output", "pause", "cont"}:
            invalid = True
    roots = {key: value for key, value in outcomes.items() if "/" not in key[1]}
    for (package, name), outcome in outcomes.items():
        parent = (package, name.split("/", 1)[0])
        if parent not in roots or (outcome == "fail" and roots[parent] != "fail"):
            invalid = True
    for package, status in package_outcomes.items():
        failed = any(p == package and value == "fail" for (p, _), value in roots.items())
        if (status == "fail") != failed:
            invalid = True
        if status == "skip" and any(p == package for p, _ in roots):
            invalid = True
    passed = sum(value == "pass" for value in roots.values())
    failed = sum(value == "fail" for value in roots.values())
    complete = (
        not invalid
        and bool(packages)
        and packages == set(package_outcomes)
        and started == set(outcomes)
        and return_code == (1 if failed else 0)
    )
    return {
        "passed": passed if complete else 0,
        "failed": failed if complete else 0,
        "errors": 0 if complete else 1,
        "complete": complete,
        "top_level_outcomes": {
            package + "::" + name: value for (package, name), value in sorted(roots.items())
        },
        "skipped": sum(value == "skip" for value in roots.values()),
        "nested_outcomes": len(outcomes) - len(roots),
    }


def main(command: list[str] | None = None) -> int:
    process = subprocess.Popen(
        command or ["go", "test", "-json", "./..."],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    lines = []
    assert process.stdout is not None
    for line in process.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
    return_code = process.wait()
    result = summarize_events(lines, return_code)
    print("[programgen-go] " + json.dumps(result, sort_keys=True), flush=True)
    print(
        f"{result['passed']} passed, {result['failed']} failed, {result['errors']} errors",
        flush=True,
    )
    return return_code if result["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
