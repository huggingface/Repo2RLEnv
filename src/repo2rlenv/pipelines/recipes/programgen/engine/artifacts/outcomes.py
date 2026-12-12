# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Operational failure diagnosis shared by the two construction modes."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass

from repo2rlenv.pipelines.recipes.programgen.engine.agent.direct import _is_upstream_database_busy

POLICY_VERSION = "programgen-operational-diagnosis-v2"


@dataclass(frozen=True)
class FailureDiagnosis:
    phase: str
    scope: str
    kind: str
    evidence: tuple[str, ...]
    output_sha256: str
    retry_hint: str = "manual"
    policy_version: str = POLICY_VERSION

    def to_dict(self):
        return asdict(self)


def diagnose_failure(text: str, *, phase: str, failure_kind: str = "") -> FailureDiagnosis:
    digest = hashlib.sha256(text.encode()).hexdigest()
    kind = failure_kind.lower().replace("_", "-")
    # Established measured/quality decisions cannot be reversed by incidental
    # log strings (including assertions that deliberately exercise failures).
    if kind in {
        "quality-gate-rejection",
        "quality-rejection",
        "selection-gate-failed",
        "measured-test-count-below-threshold",
        "no-runnable-tests",
        "candidate-build-failed",
    }:
        return FailureDiagnosis(phase, "candidate", kind, (), digest)
    patterns = []
    if phase in {"provision", "container-build", "container-start"}:
        patterns.extend(
            [
                (
                    "backend",
                    "storage-exhausted",
                    r"no space left on device|disk quota exceeded|ENOSPC",
                ),
                (
                    "backend",
                    "storage-unavailable",
                    r"read-only file system|input/output error",
                ),
                (
                    "backend",
                    "container-daemon-unavailable",
                    r"cannot connect to the docker daemon|error during connect:|failed to dial.*containerd",
                ),
                (
                    "backend",
                    "container-cache-missing",
                    r"(?:content digest|parent snapshot|snapshot).*(?:not found|does not exist)|failed to get layer.*not found",
                ),
                (
                    "source",
                    "package-index-unavailable",
                    r"(?:HTTPSConnectionPool|Retrying).*?(?:pypi|pythonhosted)|temporary failure.*name resolution",
                ),
            ]
        )
    if phase == "generation" and not text.lstrip().lower().startswith("direct tool "):
        database_status = re.match(
            r"^direct messages request failed: HTTP (403|500):", text.lstrip(), re.I
        )
        if database_status and _is_upstream_database_busy(int(database_status[1]), text):
            return FailureDiagnosis(
                phase,
                "service",
                "generation-service-unavailable",
                (text.strip()[:1000],),
                digest,
                "after_health",
            )
        patterns.extend(
            [
                (
                    "service",
                    "generation-service-unavailable",
                    r"HTTP (?:429|502|503|504|524)\b|overloaded_error|rate_limit_error|agent-api-unavailable|llm-api-unavailable",
                ),
            ]
        )
    for scope, diagnosed, pattern in patterns:
        evidence = tuple(
            line.strip()[:1000] for line in text.splitlines() if re.search(pattern, line, re.I)
        )[-5:]
        if evidence:
            return FailureDiagnosis(phase, scope, diagnosed, evidence, digest, "after_health")
    if phase == "provision":
        for diagnosed, pattern in (
            (
                "native-prerequisite-missing",
                r"fatal error:.*(?:\.h|\.hpp).*No such file|pg_config executable not found",
            ),
            ("python-prerequisite-missing", r"ModuleNotFoundError: No module named"),
            (
                "dependency-version-unavailable",
                r"No matching distribution found|Could not find a version that satisfies",
            ),
            ("dependency-conflict", r"ResolutionImpossible|conflicting dependencies"),
        ):
            evidence = tuple(
                line.strip()[:1000] for line in text.splitlines() if re.search(pattern, line, re.I)
            )[-5:]
            if evidence:
                return FailureDiagnosis(phase, "internal", diagnosed, evidence, digest)
    return FailureDiagnosis(
        phase,
        "internal",
        kind or "unclassified-failure",
        tuple(text.splitlines()[-3:]),
        digest,
    )
