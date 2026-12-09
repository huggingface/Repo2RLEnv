# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Run a declared framework and normalize its own reports for the existing grader.

This standard-library-only runner is embedded in generated commands. It never
changes the task's scoring policy or generation-time denominator.
"""

from __future__ import annotations

import glob
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def junit_results(paths: list[str]) -> dict:
    outcomes = {}
    for name in sorted(paths):
        path = Path(name)
        data = path.read_bytes()
        if len(data) > 32 * 1024 * 1024 or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise ValueError("unsafe or oversized JUnit report")
        tree = ET.fromstring(data)
        for case in tree.iter("testcase"):
            identity = (
                path.as_posix()
                + "::"
                + (case.get("classname") or "")
                + "::"
                + (case.get("name") or "")
            )
            if not case.get("name") or identity in outcomes:
                raise ValueError("missing or duplicate JUnit test identity: " + identity)
            outcome = (
                "error"
                if case.find("error") is not None
                else "failed"
                if case.find("failure") is not None
                else "skipped"
                if case.find("skipped") is not None
                else "passed"
            )
            outcomes[identity] = outcome
    if not outcomes:
        raise ValueError("no framework test cases in JUnit reports")
    return {
        "outcomes": outcomes,
        "passed": sum(value == "passed" for value in outcomes.values()),
        "failed": sum(value == "failed" for value in outcomes.values()),
        "errors": sum(value == "error" for value in outcomes.values()),
        "skipped": sum(value == "skipped" for value in outcomes.values()),
    }


def main(settings: dict) -> int:
    # Old reports from dependency provisioning must never masquerade as this run.
    for pattern in settings["reports"]:
        for name in glob.glob(pattern, recursive=True):
            path = Path(name)
            if path.is_symlink():
                raise ValueError("report paths must not be symlinks")
            path.unlink()
    capture = settings["format"] == "mocha-json"
    process = subprocess.run(
        settings["command"], check=False, capture_output=capture, text=True, encoding="utf-8"
    )
    if capture:
        print(process.stdout, end="", flush=True)
        print(process.stderr, end="", file=sys.stderr, flush=True)
    paths = [name for pattern in settings["reports"] for name in glob.glob(pattern, recursive=True)]
    try:
        result = mocha_results(process.stdout) if capture else junit_results(paths)
    except (OSError, ValueError, ET.ParseError) as error:
        print(
            "[programgen-report] " + json.dumps({"valid": False, "reason": str(error)}), flush=True
        )
        print("0 passed, 0 failed, 1 errors", flush=True)
        return 2
    # A compiler/dependency error cannot be hidden by a stale or partial report.
    if process.returncode not in (0, 1) or (
        process.returncode and not result["failed"] + result["errors"]
    ):
        print(
            "[programgen-report] "
            + json.dumps(
                {"valid": False, "reason": "framework exited without corresponding test outcomes"}
            ),
            flush=True,
        )
        print("0 passed, 0 failed, 1 errors", flush=True)
        return 2
    print(
        "[programgen-report] " + json.dumps({"valid": True, **result}, sort_keys=True), flush=True
    )
    print(
        f"{result['passed']} passed, {result['failed']} failed, {result['errors']} errors",
        flush=True,
    )
    return (
        process.returncode
        if process.returncode
        else (1 if result["errors"] or result["failed"] else 0)
    )


def mocha_results(text: str) -> dict:
    decoder = json.JSONDecoder()
    data = None
    for match in __import__("re").finditer(r"\{\s*\"stats\"\s*:", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("stats"), dict):
            data = value
    if data is None:
        raise ValueError("Mocha did not emit its JSON report")
    outcomes = {}
    for key, status in (("passes", "passed"), ("failures", "failed"), ("pending", "skipped")):
        for case in data.get(key, []):
            identity = (
                str(case.get("file") or "")
                + "::"
                + str(case.get("fullTitle") or case.get("title") or "")
            )
            if identity in outcomes or not identity.partition("::")[2]:
                raise ValueError("missing or duplicate Mocha test identity")
            outcomes[identity] = status
    if not outcomes or data["stats"].get("tests") != len(outcomes):
        raise ValueError("incomplete Mocha report")
    return {
        "outcomes": outcomes,
        "passed": sum(value == "passed" for value in outcomes.values()),
        "failed": sum(value == "failed" for value in outcomes.values()),
        "errors": 0,
        "skipped": sum(value == "skipped" for value in outcomes.values()),
    }


if __name__ == "__main__":
    raise SystemExit(main(json.loads(sys.argv[1])))
