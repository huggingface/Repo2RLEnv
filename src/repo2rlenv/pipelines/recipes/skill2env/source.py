"""Read reviewed skill documents as data. Never follow links or run bundled code."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path

from repo2rlenv.spec.input import SkillSource

_MAX_ENTRY = 64 * 1024
_MAX_REFERENCES = 24 * 1024
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|(?:sk-(?:proj-)?|gh[pousr]_|hf_)[A-Za-z0-9_-]{24,}"
)


def _inside(root: Path, relative: str) -> Path:
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        raise ValueError("Use a relative skill path inside the selected directory")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("Skill documents cannot be symbolic links")
    return current


def _text(path: Path, limit: int) -> str:
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Expected a bounded, regular skill document")
    content = path.read_text(encoding="utf-8")
    if not content.strip() or "\x00" in content or _SECRET.search(content):
        raise ValueError("Empty, binary or potentially sensitive skill document")
    return content


def _licenses(root: Path) -> dict[str, str]:
    """NVIDIA's optional SkillHub inventory. Retain the declared license per document."""
    index = _inside(root, "skillhub_source_licenses.csv")
    if not index.exists():
        return {}
    if not index.is_file() or index.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Invalid SkillHub license inventory")
    with index.open(encoding="utf-8-sig", newline="") as stream:
        records = {}
        for row in csv.DictReader(stream):
            key = row["local_path"].removeprefix("SkillHub/")
            license_id = row["license"]
            if not re.fullmatch(r"[A-Za-z0-9. ()+_-]{1,256}", license_id):
                raise ValueError("Invalid license name in SkillHub inventory")
            if key in records and license_id != records[key]:
                raise ValueError("Conflicting SkillHub licenses")
            records[key] = license_id
        return records


def load_skills(source: SkillSource, *, limit: int) -> list[dict]:
    """Return the entry document and a bounded set of adjacent Markdown references."""
    root = source.path.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("The skills source must be a directory")
    licenses = _licenses(root)
    if source.include:
        entries = [_inside(root, name) for name in source.include]
    else:
        entries = sorted(root.rglob("SKILL.md"))
    seeds = []
    seen = set()
    for path in entries:
        if path.is_dir():
            path /= "SKILL.md"
        key = path.relative_to(root).as_posix()
        if path.name != "SKILL.md":
            raise ValueError("Each selection must name a skill folder or SKILL.md")
        entry = _text(_inside(root, key), _MAX_ENTRY)
        content_id = hashlib.sha256(entry.encode()).hexdigest()
        if content_id in seen:
            continue
        seen.add(content_id)
        documents = {"SKILL.md": entry}
        remaining = _MAX_REFERENCES
        for ref in sorted(path.parent.glob("references/*.md")):
            ref = _inside(root, ref.relative_to(root).as_posix())
            if not ref.is_file() or ref.stat().st_size > remaining:
                continue
            documents[ref.relative_to(path.parent).as_posix()] = _text(ref, remaining)
            remaining -= ref.stat().st_size
            if len(documents) >= 9:
                break
        digest = hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()
        seeds.append(
            {
                "source": "skill-sha256:" + digest,
                "title": "Skill " + digest[:12],
                "content_license": licenses.get(key, "NOASSERTION"),
                "documents": documents,
            }
        )
        if len(seeds) >= limit:
            break
    if not seeds:
        raise ValueError("No SKILL.md documents found")
    return seeds
