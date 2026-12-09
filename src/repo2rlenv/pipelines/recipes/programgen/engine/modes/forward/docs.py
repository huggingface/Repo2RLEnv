# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated modes forward docs."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import repo2rlenv.pipelines.recipes.programgen.engine.agent as agent_runner
from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    RetryableAgentInterruption,
    raise_for_retryable_agent_failure,
    raise_for_retryable_agent_response,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent.client import check_claude_sdk_health
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import StageState
from repo2rlenv.pipelines.recipes.programgen.engine.models import (
    CapabilityDoc,
    CreateConfig,
    ProjectProfile,
    RepoRef,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.base import SpecArtifacts
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_rendering import (
    SUBMISSION_CONSTRAINTS,
    _assemble_compact_document,
    _assemble_document,
    _capability_key,
    _directory_tree,
    _reconstruction_contract,
    _sanitize_document,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_review import (
    _REQUIRED_SECTIONS,
    _api_appendix,
    _capability_content,
    _component_evidence,
    _critic_agent,
    _extract_json,
    _public_import_paths,
    _read_json_dict,
    _render_component,
    _repair_capability_agent,
    _review_binding,
    _safe,
    _write_capability_checkpoint,
    ensure_document_contract,
)


def generate_document(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    profile: ProjectProfile,
    repo_profile,  # programgen.modes.forward.test_adapters.RepoProfile
    tests=None,  # programgen.modes.base.TestArtifacts
    repo_env=None,  # pg_core.RepoEnv
) -> SpecArtifacts:
    state.start("forward_docs")
    agent_enabled = bool(getattr(config.forward_docs, "use_agent", True)) and bool(
        config.agent.run_agent
    )
    resume_agent = config.resume and _has_agent_docs_checkpoint(state.root / "forward")
    use_agent = agent_enabled and (resume_agent or _agent_healthy(config, state, repo_path))
    if agent_enabled and not use_agent:
        raise RetryableAgentInterruption(
            "agent-authored forward documentation is required but the agent is unavailable"
        )
    # P1: an LLM "documentation architect" derives a semantic capability outline
    # and maps components onto it. Falls back to module-path
    # grouping when the agent is unavailable or the outline is unusable.
    capabilities = None
    if use_agent and getattr(config.forward_docs, "use_llm_ability_outline", True):
        readme_text = _read_readme(repo_path)
        outline = _ability_outline_agent(config, state, repo_path, ref, repo_profile, readme_text)
        if outline:
            capabilities = _map_components_to_abilities(
                outline, repo_profile, config.forward_docs.max_capabilities
            )
    if not capabilities:
        capabilities = _partition_capabilities(repo_profile, config.forward_docs.max_capabilities)
    # Derive the prose allowance before asking any writer to produce text.  The
    # deterministic API appendix is non-negotiable, so capability prose must
    # consume only the remaining document budget.  Store it on the capability
    # object rather than widening the writer callback signature; a few callers
    # (and older plugins) monkeypatch that callback with the historical arity.
    prose_budget = derive_prose_budget(
        repo_profile,
        capabilities,
        _configured_max_document_words(config),
        repo_env=repo_env,
        profile=profile,
    )
    for capability in capabilities:
        capability._prose_budget = prose_budget  # type: ignore[attr-defined]
    unit_tests = list((tests.test_manifest if tests else {}).get("unit_test", []))
    runtime_deps = list(getattr(repo_env, "runtime_dependencies", []) or [])

    overview = _overview(config, state, repo_path, ref, profile, repo_profile, use_agent)
    if use_agent:
        _generate_capability_docs(config, state, repo_path, capabilities, overview, repo_profile)
        source = "claude-code-sdk"
    else:
        for cap in capabilities:
            _deterministic_capability_prose(cap)
        source = "deterministic"

    spec = _finalize_document_spec(
        config,
        state,
        ref,
        profile,
        repo_path,
        repo_env,
        runtime_deps,
        overview,
        capabilities,
        unit_tests,
        repo_profile,
        source,
        finish_stage=True,
    )
    return spec


def _generate_capability_docs(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    capabilities: list[CapabilityDoc],
    overview: str,
    repo_profile,
) -> None:
    if not capabilities:
        return
    workers = min(
        len(capabilities),
        max(1, int(getattr(config.forward_docs, "capability_workers", 1))),
    )

    def run_one(index: int) -> None:
        _draft_critic_repair(
            config,
            state,
            repo_path,
            capabilities[index],
            overview,
            repo_profile,
            list(capabilities[:index]),
        )

    if workers == 1:
        for index in range(len(capabilities)):
            run_one(index)
        return

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="programgen-capability"
    ) as executor:
        futures = []
        for index in range(len(capabilities)):
            context = copy_context()
            futures.append(executor.submit(context.run, run_one, index))
        for future in futures:
            future.result()


def _finalize_document_spec(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    profile: ProjectProfile,
    repo_path: Path,
    repo_env,
    runtime_deps: list[str],
    overview: str,
    capabilities: list[CapabilityDoc],
    unit_tests: list,
    repo_profile,
    source: str,
    *,
    finish_stage: bool,
    repair: dict | None = None,
) -> SpecArtifacts:
    document = _assemble_document(
        ref,
        profile,
        repo_path,
        repo_env,
        runtime_deps,
        overview,
        capabilities,
        unit_tests,
        repo_profile,
    )
    document = _sanitize_document(document)
    document, coverage, appended = ensure_document_contract(document, repo_profile)
    max_words = _configured_max_document_words(config)
    pool = "standard"
    pool_reason = None
    if max_words > 0 and len(document.split()) > max_words:
        document = _assemble_compact_document(
            ref,
            profile,
            repo_path,
            repo_env,
            runtime_deps,
            overview,
            capabilities,
            unit_tests,
            repo_profile,
            max_words=max_words,
        )
        document = _sanitize_document(document)
        document, coverage, compact_appended = ensure_document_contract(document, repo_profile)
        appended = appended or compact_appended
        if len(document.split()) > max_words:
            # A document whose deterministic contract cannot fit is a hard
            # task, not a reason to destroy evidence or retry an agent forever.
            # Keep the complete safe-compacted document and let downstream
            # filters use the explicit pool tag.
            pool = "hard"
            pool_reason = "document-contract-exceeds-budget"
    if appended and source.startswith("claude-code-sdk") and "api-appendix" not in source:
        source += "+api-appendix"

    forward_dir = state.root / "forward"
    forward_dir.mkdir(parents=True, exist_ok=True)
    (forward_dir / "document.md").write_text(document)
    structure = {
        "source": source,
        "extraction": getattr(repo_profile, "extraction", "heuristic"),
        "capabilities": [c.capability for c in capabilities],
        "word_count": len(document.split()),
        "max_word_count": max_words,
        "length_ok": max_words <= 0 or len(document.split()) <= max_words,
        "pool": pool,
        "pool_reason": pool_reason,
        "sections_present": [s for s in _REQUIRED_SECTIONS if s in document],
        "coverage": coverage,
    }
    if repair:
        structure["repair"] = repair
    state.write_json("forward/docs_manifest.json", structure)
    if finish_stage:
        state.finish(
            "forward_docs",
            {
                "source": source,
                "covered": coverage["covered"],
                "words": structure["word_count"],
            },
        )
    spec = SpecArtifacts(document=document, capability_docs=capabilities)
    spec.docs_manifest = structure
    return spec


def _configured_max_document_words(config) -> int:
    """Return the configured document cap; zero explicitly disables it."""
    raw = getattr(getattr(config, "forward_docs", None), "max_document_words", 12000)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 12000


def derive_prose_budget(
    repo_profile,
    capabilities,
    max_words: int,
    *,
    repo_env=None,
    profile=None,
) -> int:
    """Compute the per-capability prose budget from the final document cap.

    API signatures/imports and fixed safety sections are rendered
    deterministically.  Writers receive only the remaining words, preventing a
    fixed 1,200-word prompt from making the document mathematically impossible
    before generation starts.  A disabled (zero) cap intentionally gives the
    writer an unbounded budget, represented by ``0`` for prompt rendering.
    """
    try:
        cap = int(max_words)
    except (TypeError, ValueError):
        cap = 12000
    if cap <= 0:
        return 0
    capability_count = len(capabilities or [])
    if capability_count == 0:
        return 0
    appendix = _api_appendix(
        repo_profile,
        [c.import_path for c in getattr(repo_profile, "components", [])],
    )
    # Estimate the fixed contract using the actual repository language and the
    # persisted execution-side Python install contract.  The previous
    # ``unknown`` profile selected the native branch and systematically
    # under-counted Python provision/runtime commands.
    contract_profile = profile or ProjectProfile(
        language=str(getattr(repo_profile, "language", "unknown") or "unknown"),
        build_system="unknown",
    )
    contract_env = repo_env
    if contract_env is None and str(getattr(contract_profile, "language", "")).lower() == "python":
        contract_env = type("_ContractEnv", (), {"test_command": []})()
    contract_text = _reconstruction_contract(
        contract_profile,
        contract_env,
        repo_profile,
    )
    fixed = (
        len(SUBMISSION_CONSTRAINTS.split())
        + len(contract_text.split())
        + len(
            [
                "##",
                "Project",
                "Overview",
                "##",
                "Environment",
                "&",
                "Project",
                "Structure",
                "##",
                "API",
                "Usage",
                "Guide",
                "##",
                "Detailed",
                "Implementation",
                "Nodes",
            ]
        )
    )
    remaining = cap - len(appendix.split()) - fixed
    return max(0, remaining // capability_count)


def repair_document(
    config: CreateConfig,
    state: StageState,
    ref: RepoRef,
    repo_path: Path,
    profile: ProjectProfile,
    repo_profile,
    previous: SpecArtifacts,
    repair_report: dict,
    tests=None,
    repo_env=None,
) -> SpecArtifacts:
    """Repair only quality-gate targets while reusing existing capability files."""
    capabilities = list(previous.capability_docs or [])
    if not capabilities:
        raise RetryableAgentInterruption(
            "targeted documentation repair requires existing capability artifacts"
        )
    # Recompute the allowance on every repair attempt.  Configuration can be
    # changed between attempts and capability composition may differ after a
    # resumed/partially completed run; carrying the old per-capability value
    # would let repair prompts exceed the current document contract.
    prose_budget = derive_prose_budget(
        repo_profile,
        capabilities,
        _configured_max_document_words(config),
        repo_env=repo_env,
        profile=profile,
    )
    for capability in capabilities:
        capability._prose_budget = prose_budget  # type: ignore[attr-defined]
    overview_data = _read_json_dict(state.root / "forward" / "overview.json") or {}
    overview = str(overview_data.get("overview") or "").strip()
    if not overview:
        overview = _document_section(
            previous.document or "",
            "## Project Overview",
            "## Environment & Project Structure",
        )
    targets, global_issues = _quality_repair_targets(repair_report, capabilities)
    repaired: list[str] = []
    for cap in capabilities:
        issues = targets.get(cap.capability) or []
        if not issues:
            continue
        manifest_path = state.root / "forward" / f"cap_{_safe(cap.capability)}.json"
        prose, impl = _repair_capability_agent(
            config,
            state,
            repo_path,
            cap,
            cap.final,
            cap.draft,
            _component_evidence(getattr(cap, "_components", [])),
            issues,
            log_suffix="quality_repair",
        )
        review = {
            "status": "quality-repaired",
            "resolved_issue_ids": [str(issue.get("id") or "") for issue in issues],
        }
        _write_capability_checkpoint(manifest_path, prose, impl, review)
        cap.final = prose
        cap.draft = impl
        cap.critic_notes = json.dumps(review, sort_keys=True)
        cap.coverage_ok = True
        repaired.append(cap.capability)

    unit_tests = list((tests.test_manifest if tests else {}).get("unit_test", []))
    runtime_deps = list(getattr(repo_env, "runtime_dependencies", []) or [])
    source = str((previous.docs_manifest or {}).get("source") or "claude-code-sdk")
    if repaired and source.startswith("claude-code-sdk"):
        source = "claude-code-sdk+targeted-repair"
    return _finalize_document_spec(
        config,
        state,
        ref,
        profile,
        repo_path,
        repo_env,
        runtime_deps,
        overview,
        capabilities,
        unit_tests,
        repo_profile,
        source,
        finish_stage=False,
        repair={
            "targeted_capabilities": repaired,
            "reused_capabilities": [
                cap.capability for cap in capabilities if cap.capability not in repaired
            ],
            "global_issues": global_issues,
        },
    )


def _document_section(document: str, start: str, end: str) -> str:
    if start not in document:
        return ""
    body = document.split(start, 1)[1]
    if end in body:
        body = body.split(end, 1)[0]
    return body.strip()


def _quality_repair_targets(
    report: dict,
    capabilities: list[CapabilityDoc],
) -> tuple[dict[str, list[dict]], list[dict]]:
    """Map actionable source leaks to capabilities and retain global gate details."""
    targets: dict[str, list[dict]] = {}
    global_issues: list[dict] = []
    component_index: dict[str, str] = {}
    leaf_index: dict[str, set[str]] = {}
    for cap in capabilities:
        for component in getattr(cap, "_components", []):
            paths = {component.import_path, *_public_import_paths(component)}
            for path in paths:
                component_index[path] = cap.capability
                leaf = re.split(r"[.:/]+", path)[-1]
                if leaf:
                    leaf_index.setdefault(leaf, set()).add(cap.capability)

    def locate(path: str) -> str | None:
        if path in component_index:
            return component_index[path]
        matches = leaf_index.get(re.split(r"[.:/]+", path)[-1], set())
        return next(iter(matches)) if len(matches) == 1 else None

    leak = report.get("leak_scan") if isinstance(report.get("leak_scan"), dict) else {}
    for index, finding in enumerate(leak.get("findings") or [], start=1):
        if not isinstance(finding, dict):
            continue
        component = str(finding.get("component") or "")
        capability = locate(component)
        issue = {
            "id": f"quality-leak-{index}",
            "type": "leak",
            "target": "api_guide",
            "evidence_ids": [component] if component else [],
            "message": (
                f"Quality gate detected verbatim source leakage for {component or 'a component'}."
            ),
            "required_change": (
                "Paraphrase the leaked implementation detail while preserving its behavioral contract."
            ),
        }
        if capability:
            targets.setdefault(capability, []).append(issue)
        else:
            global_issues.append(issue)

    for field in (
        "missing_direct",
        "missing_core_indirect",
        "missing_symbols",
        "missing_public_imports",
        "missing_instruction_imports",
    ):
        values = [str(value) for value in report.get(field) or []]
        if not values:
            continue
        global_issues.append(
            {
                "type": "deterministic-contract",
                "field": field,
                "values": values,
                "mapped_capabilities": sorted(
                    {capability for value in values if (capability := locate(value))}
                ),
            }
        )

    document = report.get("document") if isinstance(report.get("document"), dict) else {}
    if document.get("missing_sections"):
        global_issues.append(
            {
                "type": "document-structure",
                "missing_sections": list(document.get("missing_sections") or []),
            }
        )
    # Only under-min length is repairable prose work. Over-budget docs stay
    # hard-tagged and training-eligible; agent repair cannot shrink the
    # deterministic contract below its finite floor.
    too_short = False
    if "meets_min_words" in document:
        too_short = not bool(document.get("meets_min_words"))
    else:
        try:
            too_short = int(document.get("word_count") or 0) < int(document.get("min_words") or 0)
        except (TypeError, ValueError):
            too_short = False
    if too_short:
        global_issues.append({"type": "document-length"})
    if bool(document.get("critic_leak")):
        global_issues.append({"type": "critic-note-leak"})
    if not bool(report.get("doc_source_ok", True)):
        global_issues.append({"type": "document-source"})
    return targets, global_issues


def _has_agent_docs_checkpoint(forward_dir: Path) -> bool:
    return (
        (forward_dir / "ability_outline.json").is_file()
        or (forward_dir / "overview.json").is_file()
        or any(forward_dir.glob("cap_*.json"))
    )


def _partition_capabilities(repo_profile, max_capabilities: int) -> list[CapabilityDoc]:
    """Group documented (direct + core-indirect) components by their module/file
    path so distinct modules become distinct capabilities (no single-bucket
    collapse)."""
    groups: dict[str, list] = {}
    for comp in repo_profile.components:
        if comp.classification == "non-core-indirect":
            continue
        key = _capability_key(comp.import_path)
        groups.setdefault(key, []).append(comp)
    caps = [
        CapabilityDoc(capability=key, components=[c.import_path for c in comps])
        for key, comps in sorted(groups.items())
    ]
    if len(caps) > max_capabilities:
        head, tail = caps[: max_capabilities - 1], caps[max_capabilities - 1 :]
        merged = CapabilityDoc(
            capability="additional",
            components=[c for cap in tail for c in cap.components],
        )
        caps = [*head, merged]
    by_path = {c.import_path: c for c in repo_profile.components}
    for cap in caps:
        cap._components = [by_path[p] for p in cap.components if p in by_path]  # type: ignore[attr-defined]
    return caps


def _ability_outline_agent(
    config, state, repo_path, ref, repo_profile, readme
) -> list[tuple[str, str]]:
    """Derive an ordered semantic capability outline via an LLM 'documentation
    architect'. Returns [(phrase, description), ...] or [] on
    failure (caller falls back to module-path grouping)."""
    manifest_path = state.root / "forward" / "ability_outline.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if config.resume:
        recovered = _outline_from_manifest(_read_json_dict(manifest_path))
        if recovered:
            return recovered
    tested = sorted({re.split(r"[.:/]+", c.import_path)[-1] for c in repo_profile.components})
    structure = _directory_tree(repo_path, max_entries=60)
    prompt = _ability_outline_prompt(ref, readme, structure, tested, manifest_path)
    try:
        result = agent_runner.run_agent_session(
            prompt=prompt,
            cwd=repo_path,
            log_path=state.logs_dir / "forward_ability_outline.jsonl",
            config=config.agent,
            manifest_path=manifest_path,
        )
        raise_for_retryable_agent_response(result)
        data = None
        if result.success and manifest_path.exists():
            try:
                data = json.loads(manifest_path.read_text())
            except json.JSONDecodeError:
                data = None
        if data is None and getattr(result, "output", None):
            data = _extract_json(result.output)
        return _outline_from_manifest(data)
    except RetryableAgentInterruption:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        state.log("forward_ability_outline_error.log", str(exc))
        return []


def _outline_from_manifest(data: dict | None) -> list[tuple[str, str]]:
    caps = (data or {}).get("capabilities") if isinstance(data, dict) else None
    out: list[tuple[str, str]] = []
    for item in caps or []:
        if isinstance(item, (list, tuple)) and item:
            phrase = str(item[0]).strip()
            desc = str(item[1]).strip() if len(item) > 1 else ""
        elif isinstance(item, dict):
            phrase = str(item.get("capability") or item.get("name") or "").strip()
            desc = str(item.get("description") or "").strip()
        else:
            continue
        if phrase:
            out.append((phrase, desc))
    return out


def _ability_outline_prompt(ref, readme, structure, tested_symbols, manifest_path) -> str:
    listed = ", ".join(tested_symbols[:60])
    return (
        "You are a documentation architect for software repositories.\n"
        "Your job is to derive an ordered repository capability outline from partial "
        "evidence: README content, repository structure, and unit-test traced symbols. "
        "The output will be used to plan structured documentation.\n"
        "Return strict JSON only. No markdown fences. No extra prose.\n\n"
        'JSON schema:\n{"capabilities": [["short capability phrase", "clear 1-2 sentence description"], ...]}\n\n'
        "Example output:\n"
        '{"capabilities": [["Client authentication and connection setup", '
        '"Initialize the client, authenticate requests, and establish reusable sessions."], '
        '["Key-value read and write operations", '
        '"Create, update, fetch, and delete stored values through the core storage APIs."]]}\n\n'
        f"Repository: {ref.owner}/{ref.name}\n"
        f"README:\n```text\n{readme[:4000]}\n```\n\n"
        f"Repository structure:\n```text\n{structure}\n```\n\n"
        f"Unique tested symbols:\n{listed}\n\n"
        "Group the tested symbols into 2-10 coherent, non-overlapping capabilities "
        "ordered from foundational to advanced. Each capability is a feature/workflow, "
        f"not a single function. Write the JSON to {manifest_path} (you may also print it)."
    )


def _map_components_to_abilities(outline, repo_profile, max_capabilities) -> list[CapabilityDoc]:
    """Assign each documented component to the best-matching semantic ability by
    word overlap between the component's leaf/module name and the ability phrase+
    description. Unmatched components go to a trailing 'Additional components'
    capability so nothing is dropped."""

    def toks(s: str) -> set[str]:
        return {w for w in re.split(r"[^a-z0-9]+", s.lower()) if len(w) > 2}

    abilities = [(phrase, desc, toks(phrase + " " + desc)) for phrase, desc in outline][
        :max_capabilities
    ]
    if not abilities:
        return []
    buckets: dict[int, list] = {i: [] for i in range(len(abilities))}
    leftover: list = []
    for comp in repo_profile.components:
        if comp.classification == "non-core-indirect":
            continue
        leaf = re.split(r"[.:/]+", comp.import_path)[-1]
        module = (comp.metadata or {}).get("module", "")
        ctoks = toks(leaf) | toks(module) | toks(comp.io_behavior or "")
        best_i, best_score = -1, 0
        for i, (_p, _d, atoks) in enumerate(abilities):
            score = len(ctoks & atoks)
            if score > best_score:
                best_i, best_score = i, score
        if best_i >= 0:
            buckets[best_i].append(comp)
        else:
            leftover.append(comp)
    caps: list[CapabilityDoc] = []
    for i, (phrase, desc, _t) in enumerate(abilities):
        comps = buckets[i]
        if not comps:
            continue
        cap = CapabilityDoc(
            capability=phrase,
            description=desc,
            components=[c.import_path for c in comps],
        )
        cap._components = comps  # type: ignore[attr-defined]
        caps.append(cap)
    if leftover:
        cap = CapabilityDoc(
            capability="Additional components",
            description="Remaining test-exercised components not grouped above.",
            components=[c.import_path for c in leftover],
        )
        cap._components = leftover  # type: ignore[attr-defined]
        caps.append(cap)
    return caps


def _draft_critic_repair(
    config: CreateConfig,
    state: StageState,
    repo_path: Path,
    cap: CapabilityDoc,
    overview: str,
    repo_profile,
    completed: list[CapabilityDoc] | None = None,
) -> None:
    components = getattr(cap, "_components", [])
    evidence = _component_evidence(components)
    review_rounds = max(0, int(getattr(config.forward_docs, "divide_conquer_iters", 1)))
    manifest_path = state.root / "forward" / f"cap_{_safe(cap.capability)}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    # P2: dedup context -- titles + symbols of already-written capabilities.
    prev_ctx = _previous_docs_context(completed or [])

    checkpoint = _read_json_dict(manifest_path) if config.resume else None
    prose, impl = _capability_content(checkpoint)
    review = (checkpoint or {}).get("_review") or {}
    if not isinstance(review, dict):
        review = {}
    review_status = str(review.get("status") or "")
    if review_status and review.get("input_sha256") != _review_binding(
        config, repo_path, cap, prose, impl, evidence
    ):
        review_status = ""  # Reuse the draft, but re-review changed or unbound content.

    if not prose:
        prompt = _capability_prompt(
            cap.capability,
            cap.description,
            overview,
            evidence,
            manifest_path,
            prev_ctx,
            prose_budget=getattr(cap, "_prose_budget", 0),
        )
        try:
            data = _run_capability_session(
                config,
                state,
                repo_path,
                manifest_path,
                prompt,
                f"forward_cap_{_safe(cap.capability)}_writer.jsonl",
            )
            prose, impl = _capability_content(data)
            if prose:
                _write_capability_checkpoint(
                    manifest_path,
                    prose,
                    impl,
                    {"status": "draft", "issues": []},
                )
        except RetryableAgentInterruption:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            state.log(f"forward_cap_{_safe(cap.capability)}_error.log", str(exc))
    if not prose:
        raise RetryableAgentInterruption(
            f"agent produced no usable documentation for capability: {cap.capability}"
        )

    should_review = bool(getattr(config.forward_docs, "use_llm_critic", True)) and (
        review_rounds > 0
    )
    completed_reviews = {"sufficient", "repaired", "quality-repaired"}
    if should_review and review_status not in completed_reviews:
        critic = _critic_agent(
            config,
            state,
            repo_path,
            cap,
            prose,
            impl,
            evidence,
        )
        if critic is None:
            raise RetryableAgentInterruption(
                f"agent produced no usable critic result for capability: {cap.capability}"
            )
        issues = list(critic.get("issues") or [])
        if critic.get("sufficient"):
            review = {"status": "sufficient", "issues": []}
        else:
            if not issues:
                raise RetryableAgentInterruption(
                    f"critic rejected capability without actionable issues: {cap.capability}"
                )
            prose, impl = _repair_capability_agent(
                config,
                state,
                repo_path,
                cap,
                prose,
                impl,
                evidence,
                issues,
                log_suffix="repair",
            )
            review = {
                "status": "repaired",
                "resolved_issue_ids": [str(issue.get("id") or "") for issue in issues],
            }
    elif review_status not in completed_reviews:
        review = {"status": "writer-only", "issues": []}

    if not prose:
        raise RetryableAgentInterruption(
            f"agent produced no usable documentation for capability: {cap.capability}"
        )
    review["input_sha256"] = _review_binding(config, repo_path, cap, prose, impl, evidence)
    _write_capability_checkpoint(manifest_path, prose, impl, review)
    cap.final = prose  # API Usage Guide body for this capability
    cap.draft = impl  # Implementation Nodes body (reused field; internal only)
    cap.critic_notes = json.dumps(review, sort_keys=True)
    cap.coverage_ok = bool(prose)


def _run_capability_session(
    config,
    state,
    repo_path: Path,
    manifest_path: Path,
    prompt: str,
    log_name: str,
) -> dict:
    import hashlib

    from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
        delivery_contract,
        preserve_previous,
    )
    from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.document_review import (
        _JSON_SESSION_ATTEMPTS,
        _JSON_SESSION_RETRY_NOTE,
    )

    before = manifest_path.read_text() if manifest_path.is_file() else None
    stem, _dot, suffix = log_name.rpartition(".")
    problem = "No usable capability JSON."
    for attempt in range(_JSON_SESSION_ATTEMPTS):
        attempt_log = (
            log_name if attempt == 0 else f"{stem or log_name}_retry{attempt}.{suffix or 'jsonl'}"
        )
        attempt_prompt = prompt
        if attempt:
            attempt_prompt += (
                f"\n\n{_JSON_SESSION_RETRY_NOTE}\n"
                f"Previous writer problem: {problem}\n"
                f"Inspect {manifest_path} and repair its JSON serialization. "
                "Preserve the complete authored api_guide and implementation_nodes; "
                "do not truncate content or replace either field with a placeholder. "
                "Write one valid JSON object to that path or return it as your final message."
            )

        def completion(text):
            data = _read_json_dict(manifest_path)
            changed = manifest_path.is_file() and manifest_path.read_text() != before
            if not changed or not _capability_content(data)[0]:
                data = _extract_json(text)
            if isinstance(data, dict) and _capability_content(data)[0]:
                return None
            return (
                f"The capability JSON in {manifest_path} is missing, unchanged, malformed or empty. "
                "Write one valid object with the complete api_guide and implementation_nodes. "
                "Preserve the authored content, repairing its serialization rather than truncating it."
            )

        preserve_previous(state.logs_dir / attempt_log)
        with delivery_contract(
            completion,
            instruction=f"Write complete capability JSON to {manifest_path}; reserve turns for validation feedback.",
        ):
            result = agent_runner.run_agent_session(
                prompt=attempt_prompt,
                cwd=repo_path,
                log_path=state.logs_dir / attempt_log,
                config=config.agent,
                manifest_path=manifest_path,
            )
        raise_for_retryable_agent_response(result)
        data = None
        raw = manifest_path.read_bytes() if manifest_path.is_file() else None
        after = raw.decode() if raw is not None else None
        problem = "The writer did not update the manifest or return a usable JSON object."
        if result.success and after is not None and (before is None or after != before):
            data = _read_json_dict(manifest_path)
            if data is None:
                try:
                    json.loads(after)
                    problem = "The capability manifest must be a JSON object."
                except json.JSONDecodeError as exc:
                    problem = str(exc)
                # Preserve the existing narrowly scoped Markdown compatibility.
                # Normal critic and coverage checks still run after adoption.
                markdown = after.strip()
                if markdown.startswith(("# ", "## ", "### ")) and len(markdown) >= 32:
                    data = {
                        "api_guide": markdown,
                        "implementation_nodes": "",
                        "_serialization": "markdown-compat",
                    }
        if data is None and getattr(result, "output", None):
            data = _extract_json(result.output)
        if isinstance(data, dict):
            prose = data.get("api_guide") or data.get("document")
            if (
                isinstance(prose, str)
                and prose.strip()
                and isinstance(data.get("implementation_nodes", ""), str)
            ):
                return data
            problem = "A nonempty api_guide and string implementation_nodes are required."
        # Keep rejected authored content before the next Write replaces it.
        # Content-addressed names also preserve evidence across resume attempts.
        state.logs_dir.mkdir(parents=True, exist_ok=True)
        snapshot = None
        if raw is not None:
            digest = hashlib.sha256(raw).hexdigest()
            snapshot = state.logs_dir / f"{log_name}.rejected-manifest.{digest}.txt"
            snapshot.write_bytes(raw)
        (state.logs_dir / f"{attempt_log}.rejected.json").write_text(
            json.dumps(
                {
                    "problem": problem,
                    "manifest_snapshot": str(snapshot) if snapshot else None,
                    "output": getattr(result, "output", None),
                    "error": getattr(result, "error", None),
                },
                indent=2,
            )
        )
    raise RetryableAgentInterruption(
        "agent produced no usable documentation for capability manifest: "
        f"{manifest_path.name} after {_JSON_SESSION_ATTEMPTS} attempts: {problem}"
    )


def _previous_docs_context(completed: list[CapabilityDoc]) -> str:
    """A compact summary (titles + component names) of already-written capabilities,
    so the agent avoids heavy overlap."""
    if not completed:
        return ""
    lines = []
    for c in completed:
        names = ", ".join(re.split(r"[.:/]+", p)[-1] for p in c.components[:8])
        lines.append(f"- {c.capability}: {names}")
    return "\n".join(lines)


def _deterministic_capability_prose(cap: CapabilityDoc) -> None:
    components = getattr(cap, "_components", [])
    guide: list[str] = []
    for comp in components:
        guide.append(_render_component(comp))
    nodes = [
        f"This capability covers {len(components)} component(s): "
        + ", ".join(f"`{c.import_path}`" for c in components)
        + ". Re-implement each to match the signatures and behavior above so the "
        "original tests pass."
    ]
    cap.final = "\n\n".join(guide).strip()
    cap.draft = "\n\n".join(nodes).strip()
    cap.coverage_ok = True


def _overview(config, state, repo_path, ref, profile, repo_profile, use_agent) -> str:
    readme = _read_readme(repo_path)
    if use_agent:
        agent_overview = _agent_overview(config, state, repo_path, ref, profile, readme)
        if agent_overview:
            return agent_overview
        raise RetryableAgentInterruption(
            "agent produced no usable project overview for forward documentation"
        )
    summary = _first_paragraph(readme) if readme else f"{ref.name} ({profile.language} project)."
    caps = sorted(
        {_capability_key(c.import_path) for c in repo_profile.direct + repo_profile.core_indirect}
    )
    cap_line = (" Major capabilities: " + ", ".join(caps) + ".") if caps else ""
    return (
        f"**{ref.name}** is a {profile.language} project (build system: {profile.build_system}). "
        f"{summary}{cap_line}"
    )


def _agent_overview(config, state, repo_path, ref, profile, readme) -> str:
    manifest_path = state.root / "forward" / "overview.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if config.resume:
        recovered = _read_json_dict(manifest_path)
        if recovered and recovered.get("overview"):
            return str(recovered["overview"]).strip()
    prompt = (
        f"Write a 120-350 word Project Overview for the {profile.language} repository "
        f"'{ref.owner}/{ref.name}'. Explain its purpose, scope, primary functionality, "
        "and high-level architecture/major components, as documentation opening prose "
        "(NOT analysis notes, NOT a changelog). Use Read/Grep to inspect the repo. "
        f'Write JSON to {manifest_path} as {{"overview": "<prose>"}}.'
    )
    try:
        result = agent_runner.run_agent_session(
            prompt=prompt,
            cwd=repo_path,
            log_path=state.logs_dir / "forward_overview.jsonl",
            config=config.agent,
            manifest_path=manifest_path,
        )
        raise_for_retryable_agent_response(result)
        data = None
        if result.success and manifest_path.exists():
            try:
                data = json.loads(manifest_path.read_text())
            except json.JSONDecodeError:
                data = None
        if data is None and getattr(result, "output", None):
            data = _extract_json(result.output)
        if data and data.get("overview"):
            return str(data["overview"]).strip()
    except RetryableAgentInterruption:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        state.log("forward_overview_error.log", str(exc))
    return ""


def _capability_prompt(
    capability,
    description,
    overview,
    evidence,
    manifest_path,
    previous_ctx="",
    prose_budget: int | None = None,
) -> str:
    desc_line = f"Capability description: {description}\n" if description else ""
    prev_block = (
        f"\nPreviously documented capabilities (avoid heavy overlap with these):\n{previous_ctx}\n"
        if previous_ctx
        else ""
    )
    if prose_budget is None:
        # Direct callers that do not participate in generation retain the
        # concise guidance; generation passes an explicit derived value.  Do
        # not retain a stale numeric cap here: callers that omit the optional
        # argument must not silently reintroduce the old fixed 1,200-word
        # budget that the document-level knob is meant to replace.
        api_target = "target 300-700 words"
        impl_target = "target 100-250 words"
        content_budget = (
            "Keep the combined authored content near 500-900 words and never above 1,200 words."
        )
    elif prose_budget > 0:
        api_target = f"target at most {max(1, prose_budget * 3 // 4):,} words"
        impl_target = f"target at most {max(1, prose_budget // 4):,} words"
        content_budget = f"Keep the combined authored content at or below {prose_budget:,} words."
    else:
        api_target = "target 300-700 words"
        impl_target = "target 100-250 words"
        content_budget = (
            "There is no configured document cap; keep the combined authored content concise."
        )
    return (
        "You are writing documentation for ONE capability of a repository so another "
        "engineer can re-implement it from scratch and pass the original tests.\n\n"
        f"Repository overview:\n{overview}\n\n"
        f"Capability: {capability}\n"
        f"{desc_line}"
        f"Verified repository evidence (JSON):\n{evidence}\n"
        f"{prev_block}\nProduce TWO compact markdown bodies:\n"
        f"1. api_guide ({api_target}): explain the capability purpose, how the "
        "components relate in realistic workflows, state changes, ordering, defaults, "
        "edge cases, and non-obvious test-sensitive behavior.\n"
        f"2. implementation_nodes ({impl_target}): give concise functional "
        "constraints and at most one usage example of no more than 15 lines.\n\n"
        "Exact imports, signatures, parameters, returns, raised errors, and literal error "
        "strings are rendered automatically from the repository profile. Do NOT repeat "
        "that API reference, the repository overview, or describe files one by one. "
        f"{content_budget} "
        "Prefer precise, testable information over tutorials or background. Rules: "
        "documentation prose only; no critic/repair/meta-analysis and no full source "
        "implementations."
        " The listed deterministic fields are authoritative, while their semantic coverage "
        "is intentionally incomplete. Inspect the repository only when that evidence leaves "
        "a material semantic ambiguity; do not repeat deterministic extraction work.\n\n"
        f'Write JSON to {manifest_path}: {{"api_guide": "<markdown>", '
        '"implementation_nodes": "<markdown>"}}.'
    )


def _read_readme(repo_path: Path) -> str:
    for name in ("README.md", "README.rst", "README.txt", "README"):
        p = repo_path / name
        if p.exists():
            return p.read_text(encoding="utf-8", errors="replace")
    return ""


def _first_paragraph(text: str) -> str:
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#") or s.startswith("!") or s.startswith("["):
            continue
        if not s:
            if out:
                break
            continue
        out.append(s)
        if len(out) >= 6:
            break
    return " ".join(out) if out else "(no description available)"


def _agent_healthy(config: CreateConfig, state: StageState, repo_path: Path) -> bool:
    try:
        health = check_claude_sdk_health(
            cwd=repo_path,
            log_path=state.logs_dir / "forward_docs_health.jsonl",
            config=config.agent,
        )
        if not health.get("passed"):
            raise_for_retryable_agent_failure(health.get("error"))
        return bool(health.get("passed"))
    except RetryableAgentInterruption:
        raise
    except Exception:
        return False
