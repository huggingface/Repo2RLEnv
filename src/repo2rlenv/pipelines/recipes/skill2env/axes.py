# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Modified for Repo2RLEnv. Only the planner-pool path is used.
"""Sampling axes for skill-grounded task generation.

Archetype, primary-verifier-pattern, and persona labels form an OPEN
vocabulary. The catalogs below are examples shipped to the planner agent,
which proposes a ranked per-workflow ``axis_pool`` of combos (and may coin new
labels). Sample once per workflow and keep the selection fixed during repair.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence

ARCHETYPE_EXAMPLES: Mapping[str, str] = {
    "repair_debug": "diagnose and fix defects in an existing system until behavior is correct",
    "build_to_spec": "build a new artifact, service, or program that satisfies a precise spec",
    "repo_change": "resolve an issue or implement a scoped feature in an existing real repository while preserving its behavior and tests",
    "system_build_repair": "build, compile, install, or repair a system or toolchain under realistic dependency and runtime constraints",
    "service_runtime": "implement or debug a service, CLI, daemon, or protocol including process lifecycle, concurrency, and error paths",
    "interactive_qa": "exercise an existing browser or interactive application through realistic headless flows and verify observable behavior",
    "operate_configure": "configure, deploy, migrate, or operate a seeded local system until it reaches a required state",
    "audit_report": "inspect evidence to diagnose root causes or assess explicit criteria and produce structured findings without necessarily changing the system",
    "transform_convert": "convert data or documents between formats without losing meaning",
    "edit_preserve": "modify an existing document, media, data, or design artifact while preserving unaffected content and fidelity",
    "author_to_constraints": "author a document, design, or artifact satisfying hard constraints",
    "optimize_metric": "improve a measurable metric without breaking functional correctness",
    "data_query": "query or analyze seeded data with reproducible statistics, modeling, or forecasting and report checkable results",
    "investigate_synthesize": "research a seeded local corpus and synthesize a cited, checkable report",
    "plan_decide": "produce a decision memo or deck from messy inputs under reconciliation constraints",
    "harden_secure": "find and fix security weaknesses while keeping behavior intact",
    "author_tests": "write tests, fuzzers, or analysis rules that catch planted defects",
    "creative_build": "build a game, visual, or interactive artifact verified by headless simulation",
}

PRIMARY_VERIFIER_PATTERN_EXAMPLES: Mapping[str, str] = {
    "exact_state": "assert final files, persisted state, and cross-file invariants directly",
    "metric_threshold": "measure a deterministic metric against a documented threshold",
    "protocol_conformance": "exercise schemas, transitions, and error paths against local fixtures",
    "differential_equivalence": "compare behavior against a private reference oracle over many inputs",
    "adversarial_corpus": "ship planted positives and negatives; verify both directions",
    "behavioral_simulation": "drive a program, browser, or interactive artifact headlessly over deterministic scripted inputs and assert its behavior",
    "regression_suite": "ship an executable test suite the solution must make pass without breaking planted guards",
    "rendered_artifact": "render a document, media, or UI artifact and assert its content, geometry, metadata, and fidelity",
    "evidence_traceability": "verify claims and findings trace to seeded sources and cover planted evidence",
    "metamorphic_invariants": "exercise many inputs and assert round-trip, idempotence, monotonicity, or relation-preserving properties",
}

PERSONA_EXAMPLES: Mapping[str, str] = {
    "software_engineer": "an engineer who builds, maintains, and debugs software systems",
    "platform_engineer": "an engineer who develops internal platforms, tooling, and integrations",
    "site_reliability_engineer": "an engineer who operates reliable production services",
    "quality_engineer": "an engineer who designs tests and validates product behavior",
    "performance_engineer": "an engineer who measures and improves system performance",
    "data_engineer": "an engineer who builds and maintains data pipelines and transformations",
    "data_analyst": "an analyst who answers operational and business questions from data",
    "security_engineer": "an engineer who finds and remediates security weaknesses",
    "security_auditor": "an auditor who evaluates systems against security controls",
    "product_designer": "a designer who creates usable visual and interactive artifacts",
    "document_specialist": "a specialist who creates and transforms structured documents",
    "technical_writer": "a writer who produces precise technical documentation",
    "researcher": "a researcher who synthesizes evidence into defensible findings",
    "product_manager": "a manager who turns evidence and constraints into product decisions",
    "executive": "an executive who makes strategic decisions from concise evidence",
    "growth_marketer": "a marketer who measures and improves acquisition or conversion",
    "game_developer": "a developer who builds and tests interactive game systems",
    "compliance_officer": "an officer who evaluates policy and regulatory conformance",
    "support_engineer": "an engineer who reproduces and resolves customer problems",
}

# Complexity is the expected number of tool-calling turns (one shell command or
# file edit per turn) a competent terminal agent needs from the pristine state.
COMPLEXITY_TURNS: Mapping[str, str] = {
    "easy": "3-5",
    "medium": "5-10",
    "hard": "10-20",
    "complex": "20+",
}
COMPLEXITIES = tuple(COMPLEXITY_TURNS)
_COMPLEXITY_WEIGHTS = (2, 3, 3, 2)


def complexity_turns(level: str) -> str | None:
    """Expected solution-turn range for a complexity level, or None if unknown."""
    return COMPLEXITY_TURNS.get(level)


def complexity_label(level: str) -> str:
    """Human-readable tag such as ``hard (solvable in 10-20 turns)``; unknown levels pass through."""
    turns = complexity_turns(level)
    return f"{level} (solvable in {turns} turns)" if turns else level


TONES = ("first_person_ask", "imperative_brief", "ticket_snippet", "example_driven")
EXPERTISE_LEVELS = ("novice", "practitioner", "expert")


def sample_axes(
    axis_pool: Sequence[dict[str, str]],
    *,
    rng: random.Random,
) -> dict[str, str]:
    """Use NVIDIA's rank weights on combinations validated by the planner schema."""
    if not axis_pool:
        raise ValueError("Skill2Env requires a non-empty planner axis pool")
    primary = rng.choices(axis_pool, weights=range(len(axis_pool), 0, -1), k=1)[0]
    complexity = rng.choices(COMPLEXITIES, weights=_COMPLEXITY_WEIGHTS, k=1)[0]
    return {
        **primary,
        "complexity": complexity_label(complexity),
        "tone": rng.choices(TONES, weights=(5, 4, 2, 3), k=1)[0],
        "expertise": rng.choices(EXPERTISE_LEVELS, weights=(2, 6, 2), k=1)[0],
    }
