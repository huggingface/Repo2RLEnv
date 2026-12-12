# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Semantic review, exact API coverage and evidence contracts for reconstruction documents."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import replace
from math import ceil
from pathlib import Path

import repo2rlenv.pipelines.recipes.programgen.engine.agent as agent_runner
from repo2rlenv.pipelines.recipes.programgen.engine.agent import (
    RetryableAgentInterruption,
    raise_for_retryable_agent_response,
)
from repo2rlenv.pipelines.recipes.programgen.engine.agent.completion import (
    ResponseBudget,
    delivery_contract,
    preserve_previous,
)
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import (
    atomic_write_json,
    sha256_file,
)
from repo2rlenv.pipelines.recipes.programgen.engine.models import CapabilityDoc, CreateConfig

_REVIEW_TOOLS = ("Read",)


def _read_json_dict(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


# A critic/repair session occasionally ends without the JSON object: the model
# spends every turn on tool calls, or answers in prose. One promotion runs
# dozens of these sessions and a single miss used to fail the whole attempt,
# so re-run the session with an explicit reminder before giving up.
_JSON_SESSION_ATTEMPTS = 3


_JSON_SESSION_RETRY_NOTE = (
    "IMPORTANT: a previous attempt at this exact task ended without the required "
    "JSON object (it ran out of tool turns or replied in prose). Use at most a few "
    "Read/Grep calls this time, then reply with the single strict JSON object as "
    "your final message. Escape newlines, quotes and backslashes inside JSON strings. "
    "The object must satisfy the requested schema. A negative critic decision must "
    "retain every actionable issue; never replace them with an empty issue list."
)


def _run_json_agent_session(
    *,
    config,
    state,
    repo_path: Path,
    prompt: str,
    log_name: str,
    role: str,
    validate=None,
    extract=None,
) -> dict:
    def completion(text):
        data = (extract or _extract_json)(text)
        if isinstance(data, dict) and (validate is None or validate(data)):
            return None
        return (
            f"No usable complete JSON for {role}. Return one object satisfying the requested schema now. "
            "Escape string newlines, quotes and backslashes; preserve every actionable issue and "
            "negative decision already reported. Do not resume broad source inspection."
        )

    stem, _dot, suffix = log_name.rpartition(".")
    response_budget = ResponseBudget()
    timeout = getattr(config, "timeout_seconds", None)
    deadline = (
        time.monotonic() + timeout if isinstance(timeout, (int, float)) and timeout > 0 else None
    )
    for attempt in range(_JSON_SESSION_ATTEMPTS):
        attempt_config = config
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RetryableAgentInterruption(f"shared response budget exhausted for {role}")
            attempt_config = replace(config, timeout_seconds=max(1, ceil(remaining)))
        attempt_log = (
            log_name if attempt == 0 else f"{stem or log_name}_retry{attempt}.{suffix or 'jsonl'}"
        )
        attempt_prompt = prompt if attempt == 0 else f"{prompt}\n\n{_JSON_SESSION_RETRY_NOTE}"
        log_path = state.logs_dir / attempt_log
        preserve_previous(log_path)
        with delivery_contract(
            completion,
            response_only=True,
            response_budget=response_budget,
            instruction="Return the complete requested JSON as your final response. Do not write or edit files; retain all material issues and negative decisions.",
        ):
            result = agent_runner.run_agent_session(
                prompt=attempt_prompt,
                cwd=repo_path,
                log_path=log_path,
                config=attempt_config,
                manifest_path=None,
            )
        raise_for_retryable_agent_response(result)
        data = (extract or _extract_json)(str(getattr(result, "output", "") or ""))
        if isinstance(data, dict) and (validate is None or validate(data)):
            return data
    raise RetryableAgentInterruption(
        f"agent produced no usable JSON response for {role} after {_JSON_SESSION_ATTEMPTS} attempts"
    )


def _review_agent_config(config: CreateConfig, source_paths: tuple[str, ...], *, repair: bool):
    turn_field = "repair_max_turns" if repair else "critic_max_turns"
    role_max_turns = max(1, int(getattr(config.forward_docs, turn_field)))
    max_turns = max(1, min(int(config.agent.max_turns), role_max_turns))
    model = config.agent.model
    if not repair and config.forward_docs.critic_model:
        model = str(config.forward_docs.critic_model)
    return replace(
        config.agent,
        model=model,
        max_turns=max_turns,
        tools=_REVIEW_TOOLS,
        tool_read_paths=source_paths,
    )


def _capability_content(data: dict | None) -> tuple[str, str]:
    data = data or {}
    prose = str(data.get("api_guide") or data.get("document") or "").strip()
    impl = str(data.get("implementation_nodes") or "").strip()
    return prose, impl


def _write_capability_checkpoint(
    manifest_path: Path,
    prose: str,
    impl: str,
    review: dict,
) -> None:
    preserve_previous(manifest_path)
    manifest_path.write_text(
        json.dumps(
            {
                "api_guide": prose,
                "implementation_nodes": impl,
                "_review": review,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )


def _critic_agent(
    config,
    state,
    repo_path,
    cap,
    prose,
    impl,
    evidence,
) -> dict | None:
    """LLM critic: evaluate the current capability draft for
    structural completeness, under-specified APIs, leaked test-specific behavior,
    and whether it is sufficient to reconstruct the capability. Returns
    {"issues": [...], "sufficient": bool} or None on an unusable response; the
    caller treats that response as retryable instead of accepting a fallback."""
    manifest_path = state.root / "forward" / f"critic_{_safe(cap.capability)}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    cap_manifest = state.root / "forward" / f"cap_{_safe(cap.capability)}.json"
    source_paths = _capability_source_paths(getattr(cap, "_components", []))
    binding = _review_binding(config, repo_path, cap, prose, impl, evidence)
    binding_path = manifest_path.with_suffix(".binding.json")
    if config.resume and manifest_path.is_file():
        receipt = _read_json_dict(binding_path) or {}
        current = receipt.get("input_sha256") == binding and receipt.get(
            "response_sha256"
        ) == sha256_file(manifest_path)
        # Minimal compatibility for unprofiled legacy diagnostic API calls.
        # Production policy requires build_images and never accepts this cache.
        if not receipt and not source_paths and not config.env.build_images:
            current = (
                (
                    _capability_content(_read_json_dict(cap_manifest)) == (prose, impl)
                    and manifest_path.stat().st_mtime_ns >= cap_manifest.stat().st_mtime_ns
                )
                if cap_manifest.is_file()
                else False
            )
        recovered = _critic_from_manifest(_read_json_dict(manifest_path))
        if current and recovered is not None:
            return recovered
    agent_config = _review_agent_config(config, source_paths, repair=False)
    source_scope = json.dumps(list(source_paths), ensure_ascii=False)
    prompt = (
        "You are reviewing the authored semantic guidance for one capability. The exact "
        "fields listed in the deterministic evidence are authoritative; that evidence is "
        "intentionally incomplete for state changes, ordering, side effects, and other "
        "runtime semantics. Do not re-verify extracted API facts.\n\n"
        f"Capability: {cap.capability}\n"
        f"Verified repository evidence (JSON; do not ask the draft to repeat it):\n"
        f"{evidence}\n\n"
        f"Current api_guide:\n{prose}\n\n"
        f"Current implementation_nodes:\n{impl}\n\n"
        f"Permitted source files for bounded verification: {source_scope}\n\n"
        "Exact imports, signatures, parameters, returns, and literal errors are added "
        "separately from the deterministic repository profile. Check only the authored "
        "semantic guidance: (1) capability purpose and component relationships; "
        "(2) state changes, ordering, defaults, edge cases, and other non-obvious "
        "test-sensitive behavior; (3) contradictions with the repository; "
        "(4) full source implementation leaks; and (5) vague or tutorial-style prose.\n"
        "Begin with a concrete claim in the draft or a specific semantic gap in the supplied "
        "evidence. Use Read/Grep only when that question cannot be resolved from the supplied "
        "material, and only on the permitted source files. Never inspect tests, patches, "
        "generated artifacts, or unrelated repository areas. Do not reject the draft based "
        "on an unverified suspicion.\n"
        "Do not demand one prose entry per component and do not report deterministic API "
        "coverage as a semantic issue. Return every material issue, but deduplicate and "
        "combine issues with the same required change.\n"
        "Return strict JSON as the final response, with no prose or code fence. Do not write "
        "or edit any file. Use this schema: "
        '{"issues": [{"id": "<stable short id>", "type": "contradiction|omission|'
        'leak|vagueness", "target": "api_guide|implementation_nodes", '
        '"evidence_ids": ["<import path>", ...], "message": "<what is wrong>", '
        '"required_change": "<specific correction>"}, ...], '
        '"sufficient": <true|false>}. sufficient=true only when issues is empty. '
        "If sufficient=false, include every actionable issue in that same object."
    )
    try:
        data = _run_json_agent_session(
            config=agent_config,
            state=state,
            repo_path=repo_path,
            prompt=prompt,
            log_name=f"forward_critic_{_safe(cap.capability)}.jsonl",
            role=f"critic for {cap.capability}",
            validate=lambda value: _critic_from_manifest(value) is not None,
            extract=_extract_critic_json,
        )
        if recovered := _critic_from_manifest(data):
            preserve_previous(manifest_path)
            preserve_previous(binding_path)
            atomic_write_json(manifest_path, recovered)
            atomic_write_json(
                binding_path,
                {"input_sha256": binding, "response_sha256": sha256_file(manifest_path)},
            )
            return recovered
    except RetryableAgentInterruption:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        state.log(f"forward_critic_{_safe(cap.capability)}_error.log", str(exc))
    return None


def _review_binding(config, repo_path, cap, prose, impl, evidence) -> str:
    """Bind review reuse to actual inputs/configuration rather than file mtimes."""
    from repo2rlenv.pipelines.recipes.programgen.engine.config import agent_provenance

    paths = _capability_source_paths(getattr(cap, "_components", []))
    source = {}
    for name in paths:
        path = (repo_path / name).resolve()
        if not path.is_relative_to(repo_path.resolve()):
            raise ValueError(f"capability source escapes repository: {name}")
        source[name] = sha256_file(path) if path.is_file() else None
    agent = _review_agent_config(config, paths, repair=False)
    value = {
        "schema": "programgen.capability-review-binding.v1",
        "capability": cap.capability,
        "components": cap.components,
        "api_guide": prose,
        "implementation_nodes": impl,
        "evidence": evidence,
        "source": source,
        "reviewer": agent_provenance(agent),
        "endpoint": agent.api_base_url or os.getenv("ANTHROPIC_BASE_URL"),
        "auth_scheme": agent.auth_scheme,
        "max_turns": agent.max_turns,
        "timeout_seconds": agent.timeout_seconds,
        "thinking_budget_tokens": agent.thinking_budget_tokens,
        "implementation_sha256": sha256_file(Path(__file__)),
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _critic_from_manifest(data: dict | None) -> dict | None:
    if not isinstance(data, dict) or not {"issues", "sufficient"}.intersection(data):
        return None
    issues = data.get("issues", [])
    if not isinstance(issues, list) or (
        "sufficient" in data and type(data["sufficient"]) is not bool
    ):
        return None
    normalized: list[dict] = []
    for index, issue in enumerate(issues, start=1):
        if isinstance(issue, str):
            message = issue.strip()
            if not message:
                return None
            normalized.append(
                {
                    "id": f"issue-{index}",
                    "type": "semantic",
                    "target": "api_guide",
                    "evidence_ids": [],
                    "message": message,
                    "required_change": message,
                }
            )
            continue
        if not isinstance(issue, dict):
            return None
        message = str(issue.get("message") or "").strip()
        required_change = str(issue.get("required_change") or message).strip()
        if not message and not required_change:
            return None
        evidence_ids = issue.get("evidence_ids") or []
        if not isinstance(evidence_ids, list):
            evidence_ids = [str(evidence_ids)]
        normalized.append(
            {
                "id": str(issue.get("id") or f"issue-{index}"),
                "type": str(issue.get("type") or "semantic"),
                "target": str(issue.get("target") or "api_guide"),
                "evidence_ids": [str(item) for item in evidence_ids if str(item)],
                "message": message or required_change,
                "required_change": required_change or message,
            }
        )
    if not normalized and data.get("sufficient") is not True:
        return None
    return {
        "issues": normalized,
        "sufficient": bool(data.get("sufficient")) and not normalized,
    }


def _extract_critic_json(text: str) -> dict | None:
    """Retain all issues and vetoes in split replies; the last object cannot erase them."""
    for candidate in _json_text_variants(text):
        objects = []
        start = 0
        while (start := candidate.find("{", start)) >= 0:
            try:
                data, length = _LENIENT_JSON_DECODER.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                start += 1
                continue
            # The runner returns all assistant text, including source commentary
            # such as Go's MetaData{}. Only actual critic objects participate in
            # the verdict. Every critic issue/veto still survives later replies.
            if isinstance(data, dict) and {"issues", "sufficient"}.intersection(data):
                objects.append(data)
            start += length
        if not objects or any(
            not isinstance(item, dict)
            or not {"issues", "sufficient"}.intersection(item)
            or not isinstance(item.get("issues", []), list)
            or ("sufficient" in item and type(item["sufficient"]) is not bool)
            for item in objects
        ):
            continue
        issues = []
        for item in objects:
            for issue in item.get("issues", []):
                if issue not in issues:
                    issues.append(issue)
        result = _critic_from_manifest(
            {
                "issues": issues,
                "sufficient": all(item.get("sufficient") is True for item in objects),
            }
        )
        if result is not None:
            return result
    return None


def _repair_capability_agent(
    config,
    state,
    repo_path: Path,
    cap: CapabilityDoc,
    prose: str,
    impl: str,
    evidence: str,
    issues: list[dict],
    *,
    log_suffix: str,
) -> tuple[str, str]:
    draft = json.dumps(
        {"api_guide": prose, "implementation_nodes": impl},
        indent=2,
        ensure_ascii=False,
    )
    issue_text = json.dumps(issues, indent=2, ensure_ascii=False)
    source_paths = _capability_source_paths(getattr(cap, "_components", []))
    agent_config = _review_agent_config(config, source_paths, repair=True)
    source_scope = json.dumps(list(source_paths), ensure_ascii=False)
    prose_budget = int(getattr(cap, "_prose_budget", 0) or 0)
    budget_text = (
        "There is no configured document cap; keep the combined authored content concise."
        if prose_budget <= 0
        else f"Keep the combined authored content at or below {prose_budget:,} words."
    )
    prompt = (
        "You are repairing an EXISTING capability document, not writing a new one. "
        "Use the supplied draft as the source document and preserve every correct passage "
        "that is unrelated to the reviewer feedback.\n\n"
        f"Capability: {cap.capability}\n\n"
        f"Verified repository evidence:\n{evidence}\n\n"
        f"Existing draft:\n{draft}\n\n"
        f"Complete reviewer feedback:\n{issue_text}\n\n"
        f"Permitted source files for bounded verification: {source_scope}\n\n"
        "Resolve every issue while preserving correct, unrelated content. Exact imports, "
        "signatures, parameters, returns, raised errors, and literal error strings are "
        "rendered separately; do not duplicate that API reference. "
        f"{budget_text} Do not include critic/repair notes.\n"
        "The listed deterministic fields are authoritative but intentionally incomplete for "
        "runtime semantics. Use Read/Grep only when a specific reviewer issue cannot be "
        "resolved from the draft and evidence, and only on the permitted source files. Never "
        "inspect tests, patches, generated artifacts, or unrelated repository areas.\n"
        "Return strict JSON as the final response, with no prose or code fence, containing "
        "only api_guide and implementation_nodes. Do not write or edit any file."
    )
    data = _run_json_agent_session(
        config=agent_config,
        state=state,
        repo_path=repo_path,
        prompt=prompt,
        log_name=f"forward_cap_{_safe(cap.capability)}_{log_suffix}.jsonl",
        role=f"repair for {cap.capability}",
        validate=lambda value: bool(_capability_content(value)[0]),
    )
    repaired_prose, repaired_impl = _capability_content(data)
    if not repaired_prose:
        raise RetryableAgentInterruption(
            f"repair produced no usable documentation for capability: {cap.capability}"
        )
    return repaired_prose, repaired_impl


# Models routinely emit two kinds of almost-JSON: raw newlines/tabs inside
# strings (rejected by the strict decoder) and invalid escapes such as ``\)``
# or ``C:\Users`` (a backslash before a character JSON does not escape).
_LENIENT_JSON_DECODER = json.JSONDecoder(strict=False)


_INVALID_JSON_ESCAPE = re.compile(r"\\(?![\"\\/bfnrtu])")


def _json_text_variants(text: str):
    yield text
    repaired = _INVALID_JSON_ESCAPE.sub(r"\\\\", text)
    if repaired != text:
        yield repaired


def _extract_json(text: str) -> dict | None:
    for candidate_text in _json_text_variants(text):
        data = _decode_json_object(candidate_text)
        if data is not None:
            return data
    return None


def _decode_json_object(text: str) -> dict | None:
    decoded: list[tuple[int, int, dict]] = []
    for match in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL):
        candidate = match.group(1).strip()
        try:
            data = _LENIENT_JSON_DECODER.decode(candidate)
            if isinstance(data, dict):
                decoded.append((match.start(), match.end(), data))
        except json.JSONDecodeError:
            pass
    for start, character in enumerate(text):
        if character != "{":
            continue
        try:
            data, length = _LENIENT_JSON_DECODER.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            decoded.append((start, start + length, data))
    if not decoded:
        return None
    return max(decoded, key=lambda item: (item[1], item[1] - item[0]))[2]


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


_REQUIRED_SECTIONS = (
    "## Project Overview",
    "## Environment & Project Structure",
    "## API Usage Guide",
    "## Detailed Implementation Nodes",
)


def verify_coverage(document: str, repo_profile) -> dict:
    missing_direct = [
        component.import_path
        for component in repo_profile.direct
        if not _mentions(document, component)
    ]
    missing_core = [
        component.import_path
        for component in repo_profile.core_indirect
        if not _mentions(document, component)
    ]
    local_leaves = {
        re.split(r"[.:/]+", component.import_path)[-1] for component in repo_profile.components
    }
    symbols = [
        symbol
        for symbol in (getattr(repo_profile, "test_symbols", []) or [])
        if symbol in local_leaves
    ]
    missing_symbols = [symbol for symbol in symbols if symbol not in document]
    symbol_ok = len(symbols) == 0 or len(missing_symbols) <= max(1, len(symbols) // 5)
    public_imports = sorted(
        {path for component in repo_profile.components for path in _public_import_paths(component)}
    )
    missing_public_imports = [
        path for path in public_imports if not _mentions_public_import(document, path)
    ]
    # Report the component identity (rather than a potentially long raw
    # signature) so quality reports and repair targets remain stable across
    # formatting changes in the extracted signature text.
    missing_signatures = sorted(
        {
            str(component.import_path)
            for component in getattr(repo_profile, "components", [])
            if any(
                str(signature).strip() and str(signature).strip() not in document
                for signature in (getattr(component, "public_api", []) or [])
            )
        }
    )

    entries = list(getattr(repo_profile, "test_import_contract", []) or [])
    unresolved_local_imports = sorted(
        {
            str(entry.get("required_import_path") or "")
            for entry in entries
            if entry.get("classification") == "local-unresolved"
        }
        - {""}
    )
    profiled_definitions = {
        str((getattr(component, "metadata", {}) or {}).get("definition_path") or "")
        for component in repo_profile.components
    }
    local_contract_classes = {
        "local-resolved",
        "local-module",
        "local-dynamic",
    }
    profiled_paths = {
        path for component in repo_profile.components for path in _public_import_paths(component)
    }
    missing_profile_imports = sorted(
        {
            str(entry.get("required_import_path") or "")
            for entry in entries
            if entry.get("classification") in local_contract_classes
            and (
                str(entry.get("definition_path") or "") not in profiled_definitions
                or str(entry.get("required_import_path") or "") not in profiled_paths
            )
        }
        - {""}
    )
    missing_instruction_imports = sorted(
        {
            str(entry.get("required_import_path") or "")
            for entry in entries
            if entry.get("classification") in local_contract_classes
            and not _mentions_test_import(document, entry)
        }
        - {""}
    )
    external_imports = sorted(
        {
            str(entry.get("required_import_path") or "")
            for entry in entries
            if entry.get("classification") == "external"
        }
        - {""}
    )
    test_support_imports = sorted(
        {
            str(entry.get("required_import_path") or "")
            for entry in entries
            if entry.get("classification") == "test-support"
        }
        - {""}
    )
    import_contract_ok = not (
        unresolved_local_imports or missing_profile_imports or missing_instruction_imports
    )
    return {
        "covered": (
            not missing_direct
            and not missing_core
            and not missing_public_imports
            and not missing_signatures
            and symbol_ok
            and import_contract_ok
        ),
        "missing_direct": missing_direct,
        "missing_core_indirect": missing_core,
        "missing_symbols": missing_symbols,
        "missing_public_imports": missing_public_imports,
        "missing_signatures": missing_signatures,
        "unresolved_local_imports": unresolved_local_imports,
        "missing_profile_imports": missing_profile_imports,
        "missing_instruction_imports": missing_instruction_imports,
        "external_imports": external_imports,
        "test_support_imports": test_support_imports,
        "test_import_contract_passed": import_contract_ok,
        "test_import_contract_total": len(entries),
        "direct_total": len(repo_profile.direct),
        "symbol_total": len(symbols),
        "public_import_total": len(public_imports),
    }


def ensure_document_contract(document: str, repo_profile) -> tuple[str, dict, bool]:
    """Append the smallest deterministic API appendix needed by the final tests.

    This helper is also used when migrating already-promoted tasks: it preserves
    the authored instruction and only adds components or exact import statements
    required by the final hidden-test payload.
    """
    coverage = verify_coverage(document, repo_profile)
    missing = list(coverage["missing_direct"]) + list(coverage["missing_core_indirect"])
    # A component can be named while one or more extracted public signatures
    # have disappeared (for example after an over-aggressive prose compaction).
    # Include those component paths in the same deterministic appendix repair so
    # signature coverage is restored rather than merely reported.
    missing.extend(coverage.get("missing_signatures", []))
    missing_imports = {
        *coverage["missing_public_imports"],
        *coverage["missing_instruction_imports"],
    }
    for component in repo_profile.components:
        if missing_imports.intersection(_public_import_paths(component)):
            missing.append(component.import_path)
    missing = list(dict.fromkeys(missing))
    if not missing:
        return document, coverage, False
    # A component that already has its own ``#### `path` `` section gets its
    # Signature block rewritten in place; only components without a section
    # go to the appendix. Appending a second copy of every changed section
    # doubled the document on re-export for no information gain.
    repaired, remaining = _replace_component_signatures(document, repo_profile, missing)
    if remaining:
        repaired = repaired.rstrip() + "\n\n" + _api_appendix(repo_profile, remaining) + "\n"
    return repaired, verify_coverage(repaired, repo_profile), True


_SECTION_END = re.compile(r"^(?:#### |## |# )", re.M)


_HEAD_BULLETS = (
    "- **Import Path**:",
    "- **Required Test Import Paths**:",
    "- **Exact Test Import Statements**:",
    "- **Kind**:",
    "- **Signature**:",
)


def _rendered_head(comp) -> str:
    """The metadata head of a rendered component section: import path,
    required/exact test imports, kind and the Signature block. Everything
    after it (Parameters, Raises, Behavior, prose) is task-specific and is
    kept from the existing document."""
    lines = _render_component(comp).split("\n")[2:]  # drop header + blank
    head: list[str] = []
    in_block = False
    fence_open = False
    for line in lines:
        if in_block:
            head.append(line)
            if line.startswith("```"):
                if fence_open:
                    break  # closing fence
                fence_open = True  # opening ```python
            continue
        if line.startswith(_HEAD_BULLETS) or line.startswith("  - "):
            head.append(line)
            if line.startswith("- **Signature**:"):
                in_block = True
            continue
        if line == "" and head and head[-1].startswith("- **Signature**:"):
            head.append(line)
            continue
        break
    return "\n".join(head).rstrip("\n") + "\n"


def _existing_head_end(section: str) -> int:
    """Offset in ``section`` where the metadata head ends (head bullets, their
    sub-items and the Signature code block), so it can be replaced without
    touching Behavior/Raises/prose that follows."""
    pos = 0
    in_block = False
    for line in section.splitlines(keepends=True):
        stripped = line.rstrip("\n")
        if in_block:
            pos += len(line)
            if stripped.startswith("```"):
                in_block = False
            continue
        if stripped.startswith(_HEAD_BULLETS) or stripped.startswith("  - "):
            pos += len(line)
            continue
        if stripped.startswith("```") and section[:pos].rstrip().endswith("- **Signature**:"):
            in_block = True
            pos += len(line)
            continue
        if stripped == "" and section[:pos].rstrip().endswith("- **Signature**:"):
            pos += len(line)
            continue
        break
    return pos


def _replace_component_signatures(
    document: str, repo_profile, paths: list[str]
) -> tuple[str, list[str]]:
    """Rewrite the metadata head (imports, kind, Signature block) of every
    listed component whose ``#### `path` `` section already exists. Returns
    the new document and the paths that had no section (appendix)."""
    by_path = {c.import_path: c for c in repo_profile.components}
    remaining: list[str] = []
    for path in paths:
        comp = by_path.get(path)
        if comp is None:
            continue
        header = f"#### `{path}`"
        start = document.find(header + "\n")
        if start < 0 or (start > 0 and document[start - 1] != "\n"):
            remaining.append(path)
            continue
        body_start = start + len(header) + 1
        tail = _SECTION_END.search(document, body_start)
        end = tail.start() if tail else len(document)
        section = document[body_start:end]
        # skip the blank line that follows the header
        lead = 0
        while lead < len(section) and section[lead] == "\n":
            lead += 1
        head_end = lead + _existing_head_end(section[lead:])
        rest = section[head_end:]
        if rest and not rest.startswith("\n"):
            rest = "\n" + rest
        section = "\n" * max(lead, 1) + _rendered_head(comp) + rest
        document = document[:body_start] + section + document[end:]
    return document, remaining


def _mentions(document: str, comp) -> bool:
    if comp.import_path in document:
        return True
    leaf = re.split(r"[.:/]+", comp.import_path)[-1]
    return bool(leaf) and bool(re.search(rf"\b{re.escape(leaf)}\b", document))


def _public_import_paths(comp) -> list[str]:
    metadata = getattr(comp, "metadata", {}) or {}
    return sorted(
        {
            str(path).strip()
            for path in (metadata.get("public_import_paths") or [])
            if str(path).strip()
        }
    )


def _public_import_statements(comp) -> list[str]:
    metadata = getattr(comp, "metadata", {}) or {}
    explicit = {
        str(statement).strip()
        for statement in (metadata.get("public_import_statements") or [])
        if str(statement).strip()
    }
    if explicit:
        return sorted(explicit)
    return [_public_import_statement(path) for path in _public_import_paths(comp)]


def _public_import_statement(path: str) -> str:
    module, separator, symbol = path.rpartition(".")
    if not separator:
        return path
    return f"from {module} import {symbol}"


def _mentions_public_import(document: str, path: str) -> bool:
    return path in document or _public_import_statement(path) in document


def _mentions_test_import(document: str, entry: dict) -> bool:
    path = str(entry.get("required_import_path") or "").strip()
    statement = str(entry.get("import_statement") or "").strip()
    return bool(path) and path in document and (not statement or statement in document)


def _render_component(comp) -> str:
    md = getattr(comp, "metadata", {}) or {}
    lines = [f"#### `{comp.import_path}`", ""]
    lines.append(f"- **Import Path**: `{_import_hint(comp)}`")
    public_imports = _public_import_paths(comp)
    import_statements = _public_import_statements(comp)
    if public_imports:
        lines.append("- **Required Test Import Paths**:")
        for path in public_imports:
            lines.append(f"  - {path}")
    if import_statements:
        lines.append("- **Exact Test Import Statements**:")
        for statement in import_statements:
            lines.append(f"  - {statement}")
    kind = md.get("kind")
    if kind:
        lines.append(f"- **Kind**: {kind}")
    if comp.public_api:
        lines.append("- **Signature**:")
        lines.append("")
        lang = "" if "::" in comp.import_path else "python"
        lines.append(f"```{lang}".rstrip())
        for sig in comp.public_api:
            lines.append(sig)
        lines.append("```")
    if md.get("params"):
        lines.append(f"- **Parameters**: {md['params']}")
    if md.get("returns"):
        lines.append(f"- **Returns**: {md['returns']}")
    raises = md.get("raises")
    error_strings = md.get("error_strings") or []
    if error_strings:
        lines.append("- **Raises** (implementation must reproduce these exact messages):")
        for s in error_strings:
            lines.append(f"  - `{s}`")
    elif raises:
        lines.append(f"- **Raises**: {raises}")
    if comp.io_behavior:
        lines.append(f"- **Behavior**: {comp.io_behavior}")
    return "\n".join(lines)


def _import_hint(comp) -> str:
    """Render the import path using the language's import syntax when derivable."""
    path = comp.import_path
    md = getattr(comp, "metadata", {}) or {}
    module = md.get("module")
    if "::" in path:  # rust
        return f"use {path};"
    if module and path.startswith(module + "."):
        symbol = path[len(module) + 1 :]
        return f"from {module} import {symbol}"
    return path


def _api_appendix(repo_profile, missing_paths: list[str]) -> str:
    by_path = {c.import_path: c for c in repo_profile.components}
    lines = ["## API Reference (required components)", ""]
    for path in missing_paths:
        comp = by_path.get(path)
        if comp:
            lines.append(_render_component(comp))
            lines.append("")
    return "\n".join(lines).strip()


def _component_evidence(components) -> str:
    """Serialize source-derived facts without asking the agent to reproduce them."""
    facts: list[dict] = []
    for component in components:
        metadata = getattr(component, "metadata", {}) or {}
        fact = {
            "id": component.import_path,
            "classification": component.classification,
            "declared_api": list(component.public_api or []),
            "public_import_paths": _public_import_paths(component),
            "exact_import_statements": _public_import_statements(component),
            "source": {
                key: metadata[key]
                for key in (
                    "kind",
                    "module",
                    "definition_module",
                    "definition_path",
                    "source_file",
                )
                if metadata.get(key) not in (None, "", [])
            },
        }
        error_strings = metadata.get("error_strings") or []
        if error_strings:
            fact["literal_error_strings"] = [str(value) for value in error_strings]
        if component.io_behavior:
            fact["source_docstring_summary"] = component.io_behavior
        if component.reached_by:
            fact["measured_reached_by"] = list(component.reached_by)
        facts.append(fact)
    return json.dumps(
        {
            "schema_version": "programgen.verified-component-evidence.v1",
            "provenance": "deterministic AST/import/runtime-trace extraction",
            "fact_status": "authoritative_for_listed_fields",
            "semantic_coverage": "intentionally_incomplete",
            "components": facts,
        },
        indent=2,
        ensure_ascii=False,
        sort_keys=True,
    )


def _capability_source_paths(components) -> tuple[str, ...]:
    paths: set[str] = set()
    for component in components:
        metadata = getattr(component, "metadata", {}) or {}
        raw_path = str(metadata.get("source_file") or "").strip()
        if not raw_path:
            continue
        path = Path(raw_path)
        if path.is_absolute() or ".." in path.parts:
            continue
        lowered_parts = {part.lower() for part in path.parts}
        if lowered_parts.intersection({".git", "test", "tests"}):
            continue
        name = path.name.lower()
        if name.startswith("test_") or name.endswith(
            ("_test.go", ".test.js", ".test.ts", ".spec.js", ".spec.ts")
        ):
            continue
        paths.add(path.as_posix())
    return tuple(sorted(paths))
