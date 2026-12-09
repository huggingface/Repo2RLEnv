# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated inventory."""

from __future__ import annotations

import json
import shlex
from collections.abc import Iterable
from datetime import datetime, timezone  # noqa: F401
from pathlib import Path
from typing import Any

from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import jsonable as _jsonable
from repo2rlenv.pipelines.recipes.programgen.engine.execution.state import read_jsonl as _read_jsonl
from repo2rlenv.pipelines.recipes.programgen.engine.models import LANGUAGE_CANONICAL

_SEARCH_FIRST_CREATED_YEAR = 2008


_SEARCH_QUERIES_PER_BATCH = 2


_SEARCH_PAGES_PER_QUERY = 3


def _accepted_records_from_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for item in _read_jsonl(path):
        try:
            buildable = buildable_inventory_record_to_promote_result(item)
        except ValueError:
            continue
        if buildable is not None and _record_has_executable_payload(buildable):
            records.append(buildable)
            continue
        mode_checks = item.get("mode_checks")
        forward = mode_checks.get("forward") if isinstance(mode_checks, dict) else None
        if (
            item.get("accepted") is True
            and isinstance(forward, dict)
            and forward.get("status") == "passed"
        ):
            records.append(item)
    return records


def _merge_full_inventory(path: Path, records: Iterable[dict[str, Any]]) -> int:
    existing = _load_full_inventory(path)
    by_key: dict[str, dict[str, Any]] = {str(_record_key(item)): item for item in existing}
    for record in records:
        mode_checks = record.get("mode_checks")
        forward = mode_checks.get("forward") if isinstance(mode_checks, dict) else None
        if not _record_has_executable_payload(record) and not (
            record.get("accepted") is True
            and isinstance(forward, dict)
            and forward.get("status") == "passed"
        ):
            continue
        key = str(_record_key(record))
        previous = by_key.get(key)
        if previous is None or _record_merge_key(record) > _record_merge_key(previous):
            by_key[key] = record
    merged = sorted(
        by_key.values(),
        key=lambda item: (_record_language(item), _record_sort_key(item)),
        reverse=True,
    )
    _write_inventory_jsonl(path, merged)
    return len(merged)


def _load_full_inventory(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records = _accepted_records_from_jsonl(path)
    by_key: dict[str, dict[str, Any]] = {}
    for record in records:
        key = str(_record_key(record))
        previous = by_key.get(key)
        if previous is None or _record_merge_key(record) > _record_merge_key(previous):
            by_key[key] = record
    return list(by_key.values())


def _write_inventory_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(_jsonable(record), sort_keys=True) + "\n")


def _record_has_executable_payload(record: dict[str, Any]) -> bool:
    if record.get("accepted") is not True:
        return False
    executable = str(record.get("executable") or "").strip()
    if not executable:
        return False
    executable_path = Path(executable)
    if not executable_path.exists() or not executable_path.is_file():
        return False
    for dep in record.get("runtime_dependencies") or []:
        if not (executable_path.parent / str(dep)).exists():
            return False
    return True


def _record_key(record: dict[str, Any]) -> str:
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    return str(record.get("key") or candidate.get("candidate_key") or _candidate_key(candidate))


def _record_repo_key(record: dict[str, Any]) -> str | None:
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else record
    source = (
        candidate.get("source_candidate")
        if isinstance(candidate.get("source_candidate"), dict)
        else {}
    )
    full_name = (
        candidate.get("full_name")
        or candidate.get("repo_key")
        or record.get("full_name")
        or record.get("repo_key")
        or source.get("repo_key")
        or source.get("full_name")
    )
    return str(full_name).strip().lower() if full_name else None


def _record_language(record: dict[str, Any]) -> str:
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    source = (
        candidate.get("source_candidate")
        if isinstance(candidate.get("source_candidate"), dict)
        else {}
    )
    return _language_key(
        record.get("language")
        or candidate.get("language")
        or source.get("source_language")
        or source.get("language")
        or record.get("source_language")
    )


def _record_merge_key(record: dict[str, Any]) -> tuple[Any, ...]:
    checks = record.get("mode_checks") if isinstance(record.get("mode_checks"), dict) else {}
    resolved_checks = sum(
        1
        for check in checks.values()
        if isinstance(check, dict) and str(check.get("status") or "") in {"passed", "failed"}
    )
    return (
        *_record_sort_key(record),
        int(record.get("schema_version") or 0),
        resolved_checks,
        str(record.get("built_at") or ""),
    )


def _record_sort_key(record: dict[str, Any]) -> tuple[float, int, str]:
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    source = (
        candidate.get("source_candidate")
        if isinstance(candidate.get("source_candidate"), dict)
        else {}
    )
    score = source.get("overall_score") or candidate.get("score") or record.get("score") or 0.0
    stars = source.get("stars") or candidate.get("stars") or 0
    return (float(score), int(stars), _record_key(record))


def _language_targets_dict(targets: tuple[tuple[str, int], ...]) -> dict[str, int]:
    return {_language_key(lang): int(count) for lang, count in targets}


def _language_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    canonical = LANGUAGE_CANONICAL.get(text, str(value or "").strip())
    if canonical == "C++":
        return "cpp"
    return canonical.lower()


def buildable_inventory_record_to_promote_result(
    record: dict[str, Any],
) -> dict[str, Any] | None:
    if record.get("accepted") is not True or not record.get("executable"):
        return None
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    if not candidate:
        candidate = candidate_bank_record_to_build_candidate(record)
    key = str(
        record.get("key")
        or record.get("_inventory_key")
        or candidate.get("candidate_key")
        or _candidate_key(candidate)
    )
    executable = str(record.get("executable") or "").strip()
    if not executable:
        raise ValueError(f"buildable inventory record {key} missing executable")
    static_result = (
        record.get("static_result") if isinstance(record.get("static_result"), dict) else {}
    )
    static_profile = (
        static_result.get("profile") if isinstance(static_result.get("profile"), dict) else {}
    )
    runtime_manifest = (
        record.get("runtime_manifest") if isinstance(record.get("runtime_manifest"), dict) else {}
    )
    return {
        "accepted": True,
        "key": key,
        "candidate": candidate,
        "commit": record.get("commit") or candidate.get("commit"),
        "language": (
            record.get("language")
            or static_profile.get("language")
            or runtime_manifest.get("language")
            or candidate.get("language")
        ),
        "executable": executable,
        "executable_sha256": record.get("executable_sha256"),
        "binary": record.get("binary"),
        "binary_name": record.get("binary_name") or record.get("binary"),
        "build_log": record.get("build_log"),
        "build_manifest": record.get("build_manifest"),
        "build_system": record.get("build_system"),
        "runtime_dependencies": record.get("runtime_dependencies") or [],
        "schema_version": record.get("schema_version"),
        "built_at": record.get("built_at"),
        "runtime_manifest": record.get("runtime_manifest"),
        "mode_checks": record.get("mode_checks"),
        "executable_kind": record.get("executable_kind")
        or (record.get("build_manifest") or {}).get("executable_kind"),
        "smoke": record.get("smoke"),
        "stage": "buildable-inventory",
    }


def candidate_bank_record_to_build_candidate(record: dict[str, Any]) -> dict[str, Any]:
    repo_key = str(record.get("repo_key") or record.get("full_name") or "").strip().strip("/")
    if "/" not in repo_key:
        raise ValueError("candidate record missing repo_key/full_name")
    owner, name = repo_key.split("/", 1)
    owner = owner.strip()
    name = name.strip()
    if not owner or not name:
        raise ValueError("candidate repo_key must be owner/name")
    commit = str(record.get("commit_sha") or record.get("commit") or "").strip().lower()
    if not commit:
        raise ValueError(f"candidate {repo_key} missing commit_sha")
    clone_url = str(record.get("clone_url") or f"https://github.com/{repo_key}.git")
    html_url = str(record.get("html_url") or f"https://github.com/{repo_key}")
    binary = _select_binary_from_record(record, name)
    return {
        "candidate_key": f"{repo_key.lower()}@{commit[:12]}",
        "full_name": repo_key,
        "owner": owner,
        "name": name,
        "html_url": html_url,
        "clone_url": clone_url,
        "default_branch": record.get("default_branch"),
        "commit": commit,
        "language": record.get("source_language") or record.get("language"),
        "tier": record.get("tier"),
        "score": record.get("overall_score") or record.get("score"),
        "artifact_type": record.get("artifact_type"),
        "binary": binary,
        "source_candidate": record,
        **{
            key: record[key]
            for key in (
                "taxonomy_hint",
                "source_screen",
                "profile",
                "repository_features",
                "repository_screen",
            )
            if key in record
        },
    }


def _select_binary_from_record(record: dict[str, Any], repo_name: str) -> str | None:
    packages = record.get("package_names") if isinstance(record.get("package_names"), dict) else {}
    candidates: list[str] = []
    for key in ("binary", "cli"):
        value = packages.get(key, []) if isinstance(packages, dict) else []
        if isinstance(value, list):
            candidates.extend(str(item) for item in value if str(item).strip())
    likely = (
        record.get("likely_commands") if isinstance(record.get("likely_commands"), dict) else {}
    )
    for command in likely.get("smoke", []) if isinstance(likely, dict) else []:
        parsed = _first_command_token(str(command))
        if parsed:
            candidates.append(parsed)
    ranked = _rank_binary_candidates(list(dict.fromkeys(candidates)), repo_name)
    return ranked[0] if ranked else None


def _first_command_token(command: str) -> str | None:
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if not parts:
        return None
    token = Path(parts[0]).name
    if token in {"cargo", "go", "make", "node", "npm", "npx", "python", "python3"}:
        return None
    if token.startswith("-"):
        return None
    return token or None


def _rank_binary_candidates(candidates: list[str], repo_name: str) -> list[str]:
    normalized_repo = _target_name(repo_name).lower()

    def rank(target: str) -> tuple[int, int, str]:
        name = _target_name(target).lower()
        if normalized_repo and name == normalized_repo:
            return (0, len(target), target)
        if name in {"cli", "cmd", "main"}:
            return (10, len(target), target)
        return (20, len(target), target)

    return sorted([item for item in candidates if item.strip()], key=rank)


def _target_name(target: str) -> str:
    text = str(target).strip().strip("/")
    if not text or text == ".":
        return text
    return text.split("/")[-1]


def _candidate_key(candidate: dict[str, Any]) -> str:
    explicit = candidate.get("candidate_key")
    if explicit:
        return str(explicit)
    full_name = str(candidate.get("full_name") or "repo").lower()
    commit = str(candidate.get("commit") or "unknown").lower()
    return f"{full_name}@{commit[:12]}"
