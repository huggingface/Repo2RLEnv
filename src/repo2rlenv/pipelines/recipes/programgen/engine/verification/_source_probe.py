# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Read-only task-image probe. Executed verbatim; standard library only, Python 3.10+."""

from __future__ import annotations

import base64
import bisect
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import PurePosixPath as Path

SOURCE = {
    ".py",
    ".pyx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hpp",
    ".so",
    ".pyd",
    ".node",
    ".class",
    ".pyc",
}
NON_CODE = {
    "test",
    "tests",
    "testing",
    "fixtures",
    "__fixtures__",
    "testdata",
    "doc",
    "docs",
    "example",
    "examples",
}
FOREIGN = {"node_modules", "vendor", "_vendor", ".venv", "venv", "third_party", "third-party"}
SKIP = ("/proc", "/sys", "/dev")
METADATA = {
    "METADATA",
    "PKG-INFO",
    "vendor.txt",
    "package.json",
    "go.mod",
    "modules.txt",
    "Cargo.toml",
    "pom.xml",
    "pom.properties",
}
ARCHIVES = (
    ".zip",
    ".whl",
    ".egg",
    ".jar",
    ".tar.gz",
    ".tgz",
    ".tar",
    ".crate",
    ".tar.xz",
    ".tar.bz2",
    ".txz",
    ".tbz2",
)
MAX_FILE = 4 * 1024 * 1024
MAX_BYTES = 256 * 1024 * 1024


class LimitReached(Exception):
    pass


def normalized(ecosystem, name):
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "python" else name


class Probe:
    def __init__(self, payload):
        self.inventory = payload["inventory"]
        self.deadline = time.monotonic() + max(0, min(120, payload["budget_seconds"]))
        self.identities = {
            (i["ecosystem"], normalized(i["ecosystem"], i["name"]))
            for i in self.inventory.get("identities", [])
        }
        self.owned = {
            (i["ecosystem"], normalized(i["ecosystem"], i["name"]))
            for i in self.inventory.get("identities", [])
            if i.get("ownership", "declared") == "declared"
        }
        self.public = set(self.inventory.get("public_sha256", []))
        self.fingerprints = {}
        for row in self.inventory.get("files", []):
            self.fingerprints.setdefault(row["size"], []).append(row)
        self.expected = {r["path"] for rows in self.fingerprints.values() for r in rows}
        self.source_bytes = sum(size * len(rows) for size, rows in self.fingerprints.items())
        self.artifacts = {r["size"]: r["sha256"] for r in self.inventory.get("artifacts", [])}
        self.matches = {}
        self.found = set()
        self.report = {
            "schema_version": "programgen.target-source-audit.v1",
            "passed": True,
            "complete": bool(self.inventory.get("complete")),
            "findings": [],
            "warnings": list(self.inventory.get("warnings", []))[:50],
            "coverage": {
                "roots": payload["roots"],
                "excluded": list(SKIP),
                "files": 0,
                "archives": 0,
                "bytes_read": 0,
                "unreadable": 0,
                "oversized": 0,
                "archive_suffixes": ARCHIVES,
                "opaque_cache_archives": True,
                "source_inventory_scope": self.inventory.get("scope"),
            },
            "runtime": {
                "uid": os.getuid(),
                "gid": os.getgid(),
                "executable": sys.executable,
                "prefix": sys.prefix,
                "base_prefix": sys.base_prefix,
                "sys_path": sys.path,
                "cwd": os.getcwd(),
                "python_version": sys.version,
                "tools": [],
            },
        }

    def warn(self, message):
        self.report["complete"] = False
        if len(self.report["warnings"]) < 50 and message not in self.report["warnings"]:
            self.report["warnings"].append(message)

    def tick(self):
        if time.monotonic() >= self.deadline:
            raise LimitReached("120-second scan budget exhausted")
        if self.report["coverage"]["bytes_read"] > MAX_BYTES:
            raise LimitReached("scan byte limit reached")

    def finding(self, strength, kind, path, **evidence):
        key = (strength, kind, path)
        if key in self.found:
            return
        self.found.add(key)
        if strength == "weak" and len(self.report["findings"]) >= 150:
            self.warn("finding report limit reached")
            return
        if len(self.report["findings"]) >= 200:
            self.warn("finding report limit reached")
            return  # At least 50 confirmed findings are already retained.
        self.report["findings"].append(dict(strength=strength, kind=kind, path=path, **evidence))
        if strength == "strong":
            self.report["passed"] = False
            # Preserve confirmed findings even if a later filesystem read hangs
            # and the controller has to terminate this container.
            self.emit()

    def emit(self):
        print(json.dumps(self.report, sort_keys=True), flush=True)

    def read(self, name, reader, size):
        self.tick()
        limit = 64 * 1024 * 1024 if size in self.artifacts else MAX_FILE
        if size > limit:
            self.report["coverage"]["oversized"] += 1
            self.warn("oversized files skipped")
            return None
        try:
            raw = reader(name, limit + 1)
            self.report["coverage"]["bytes_read"] += len(raw)
            self.tick()
            return raw if len(raw) <= limit else None
        except (OSError, ValueError, EOFError, zipfile.BadZipFile, tarfile.TarError):
            self.report["coverage"]["unreadable"] += 1
            self.warn("unreadable files or archive members skipped")
            return None

    def fingerprint(self, name, raw):
        digest = hashlib.sha256(raw).hexdigest()
        if digest in self.public:
            return
        if self.artifacts.get(len(raw)) == digest:
            self.finding("strong", "known-target-artifact", name, sha256=digest)
        for row in self.fingerprints.get(len(raw), []):
            if digest == row["sha256"]:
                # A full collection must share its original relative layout;
                # isolated common snippets cannot establish target ownership.
                if name.endswith("/" + row["path"]) and not any(
                    p in NON_CODE for p in Path(name).parts
                ):
                    root = name[: -len(row["path"])]
                    self.matches.setdefault(root, set()).add(row["path"])
                self.finding("weak", "source-fingerprint", name, source=row["path"], sha256=digest)
        if self.inventory.get("complete") and self.source_bytes >= 2048:
            for root, matches in self.matches.items():
                if self.expected and matches == self.expected:
                    self.finding(
                        "strong",
                        "complete-target-source-collection",
                        root,
                        files=len(self.expected),
                        bytes=self.source_bytes,
                    )

    def inspect_tree(self, files, reader, label="", archive=False):
        """Same ownership checks for disk and bounded virtual archive entries."""
        names = sorted(files)

        def read(name):
            return self.read(name, reader, files.get(name, 0)) if name in files else None

        def implementation(root, selected=None):
            prefix = root.rstrip("/") + "/"
            candidates = (
                selected if selected is not None else names[bisect.bisect_left(names, prefix) :]
            )
            for name in candidates:
                self.tick()
                if selected is None and not name.startswith(prefix):
                    break
                relative = name[len(prefix) :] if name.startswith(prefix) else name
                parts = Path(relative).parts
                if (
                    not parts
                    or parts[0] in NON_CODE
                    or any(
                        p in (NON_CODE - {"example", "examples", "doc", "docs"}) | FOREIGN
                        for p in parts[:-1]
                    )
                ):
                    continue
                p = Path(name)
                if p.suffix.lower() not in SOURCE or p.name in {
                    "setup.py",
                    "conftest.py",
                    "build.rs",
                    "version.py",
                    "_version.py",
                    "__version__.py",
                }:
                    continue
                raw = read(name)
                if (
                    raw
                    and len(raw.strip()) >= 32
                    and hashlib.sha256(raw).hexdigest() not in self.public
                ):
                    return label + name
            return None

        def target(ecosystem, identity, name, root, selected=None, trusted=True):
            if (ecosystem, normalized(ecosystem, identity)) not in self.identities:
                return
            code = implementation(root, selected)
            fixture = any(p in NON_CODE for p in Path(name).parts)
            strong = bool(
                code
                and trusted
                and not fixture
                and (ecosystem, normalized(ecosystem, identity)) in self.owned
            )
            self.finding(
                "strong" if strong else "weak",
                "target-package",
                label + name,
                identity={"ecosystem": ecosystem, "name": identity},
                implementation=code,
                reason="package metadata and readable implementation"
                if strong
                else "identity without unambiguous implementation ownership",
            )

        for name in names:
            self.tick()
            p = Path(name)
            if files[name] in self.fingerprints or files[name] in self.artifacts:
                raw = read(name)
                if raw is not None:
                    self.fingerprint(label + name, raw)
            if p.name not in METADATA:
                continue
            raw = read(name)
            if raw is None:
                continue
            text = raw.decode("utf-8", errors="replace")
            parent = str(p.parent)
            try:
                if p.name in {"METADATA", "PKG-INFO"}:
                    identity = re.search(r"(?m)^Name:\s*(\S+)\s*$", text)
                    if (
                        not identity
                        or ("python", normalized("python", identity[1])) not in self.identities
                    ):
                        continue
                    base = str(p.parent.parent)
                    record = read(parent + "/RECORD")
                    selected = None
                    trusted = p.parent.name.endswith((".dist-info", ".egg-info"))
                    if record:
                        selected = [
                            str(Path(base) / r[0])
                            for r in csv.reader(io.StringIO(record.decode(errors="replace")))
                            if r and ".." not in Path(r[0]).parts
                        ]
                    else:
                        top = read(parent + "/top_level.txt")
                        modules = top.decode(errors="replace").split() if top else []
                        selected = [
                            n
                            for n in names
                            if any(
                                n.startswith(base + "/" + m + "/") or n == base + "/" + m + ".py"
                                for m in modules
                            )
                        ]
                        if not selected and archive and p.name == "PKG-INFO":
                            base, selected, trusted = parent, None, True
                    target("python", identity[1], name, base, selected=selected, trusted=trusted)
                elif p.name == "vendor.txt":
                    for identity in re.findall(r"(?m)^\s*([\w.-]+)\s*==", text):
                        if ("python", normalized("python", identity)) in self.identities:
                            directory = parent + "/" + identity.replace("-", "_")
                            selected = [
                                n
                                for n in names
                                if n.startswith(directory + "/") or n == directory + ".py"
                            ]
                            target(
                                "python",
                                identity,
                                name,
                                parent,
                                selected,
                                trusted=p.parent.name in {"_vendor", "vendor"},
                            )
                elif p.name == "package.json":
                    identity = json.loads(text).get("name")
                    if isinstance(identity, str):
                        # A package.json embedded in a dependency's fixture is
                        # not an installed package declaration.
                        target(
                            "npm",
                            identity,
                            name,
                            parent,
                            trusted=archive
                            or p.parent.parent.name == "node_modules"
                            or (
                                p.parent.parent.name.startswith("@")
                                and p.parent.parent.parent.name == "node_modules"
                            )
                            or any(x in {"vendor", "_vendor"} for x in p.parts),
                        )
                elif p.name == "go.mod":
                    match = re.search(r"(?m)^\s*module\s+(\S+)", text)
                    if match:
                        target("go", match[1].strip('"'), name, parent)
                elif p.name == "modules.txt" and p.parent.name == "vendor":
                    for identity in re.findall(r"(?m)^# ([^\s]+) v\S+", text):
                        target("go", identity, name, parent + "/" + identity)
                elif p.name == "Cargo.toml":
                    section = re.search(r"(?ms)^\[package\]\s*$(.*?)(?=^\[|\Z)", text)
                    match = (
                        re.search(r"""(?m)^\s*name\s*=\s*["']([^"']+)["']""", section[1])
                        if section
                        else None
                    )
                    if match:
                        target("cargo", match[1], name, parent)
                elif p.name == "pom.properties":
                    props = dict(re.findall(r"(?m)^\s*(groupId|artifactId)\s*=\s*(\S+)\s*$", text))
                    if len(props) == 2:
                        target(
                            "maven",
                            props["groupId"] + ":" + props["artifactId"],
                            name,
                            "/",
                            trusted=archive,
                        )
                elif p.name == "pom.xml":
                    xml = ET.fromstring(text)
                    group = xml.findtext("{*}groupId") or xml.findtext("{*}parent/{*}groupId")
                    artifact = xml.findtext("{*}artifactId")
                    if group and artifact and "${" not in group + artifact:
                        target("maven", group + ":" + artifact, name, parent)
            except (ValueError, AttributeError, ET.ParseError, csv.Error):
                self.warn("unparsed package metadata: " + label + name)

    def archive(self, name):
        self.tick()
        self.report["coverage"]["archives"] += 1
        if self.report["coverage"]["archives"] > 200:
            raise LimitReached("archive count limit reached")
        try:
            if os.stat(name).st_size > 64 * 1024 * 1024:
                self.warn("oversized archive skipped: " + name)
                return
            is_zip = zipfile.is_zipfile(name)
            with zipfile.ZipFile(name) if is_zip else tarfile.open(name, "r:*") as archive:
                entries = {}
                total = 0
                members = archive.infolist() if is_zip else archive
                for member in members:
                    self.tick()
                    filename = member.filename if is_zip else member.name
                    parts = Path(filename).parts
                    if not parts or ".." in parts or filename.startswith("/"):
                        self.warn("unsafe archive member names skipped")
                        continue
                    if (
                        stat.S_ISLNK(member.external_attr >> 16)
                        if is_zip
                        else member.issym() or member.islnk()
                    ):
                        self.warn("archive links skipped: " + name)
                        continue
                    if member.is_dir() if is_zip else not member.isfile():
                        continue  # Never extract or follow archive links.
                    size = member.file_size if is_zip else member.size
                    total += size
                    if len(entries) >= 20000 or total > 64 * 1024 * 1024:
                        self.warn("oversized archive skipped: " + name)
                        break
                    entries["/" + filename.lstrip("./")] = (member, size)

                def read(key, limit):
                    with (
                        archive.open(entries[key][0])
                        if is_zip
                        else archive.extractfile(entries[key][0])
                    ) as stream:
                        return stream.read(limit)

                self.inspect_tree(
                    {k: v[1] for k, v in entries.items()}, read, name + "!", archive=True
                )
        except (OSError, ValueError, EOFError, zipfile.BadZipFile, tarfile.TarError):
            self.warn("unreadable archive: " + name)

    def walk(self):
        pending = list(reversed(self.report["coverage"]["roots"]))
        seen = set()
        files, archives = {}, []
        # Reserve time to inspect the files already found on very large images.
        walk_deadline = (time.monotonic() + self.deadline) / 2
        while pending:
            self.tick()
            if time.monotonic() >= walk_deadline or self.report["coverage"]["files"] > 250000:
                self.warn("filesystem traversal limit reached; inspecting partial inventory")
                break
            directory = pending.pop()
            real = os.path.realpath(directory)
            if any(real == p or real.startswith(p + "/") for p in SKIP):
                continue
            try:
                info = os.stat(directory)
                key = (info.st_dev, info.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                with os.scandir(directory) as entries:
                    for entry in entries:
                        self.tick()
                        if (
                            time.monotonic() >= walk_deadline
                            or self.report["coverage"]["files"] > 250000
                        ):
                            self.warn(
                                "filesystem traversal limit reached; inspecting partial inventory"
                            )
                            return files, archives
                        try:
                            info = entry.stat(follow_symlinks=True)
                            if stat.S_ISDIR(info.st_mode):
                                pending.append(entry.path)
                            elif stat.S_ISREG(info.st_mode):
                                self.report["coverage"]["files"] += 1
                                files[entry.path] = info.st_size
                                if entry.name.endswith(ARCHIVES):
                                    archives.append(entry.path)
                                elif entry.name.endswith(".body") or any(
                                    p in {".cache", "_cacache", ".npm"}
                                    for p in Path(entry.path).parts
                                ):
                                    # pip HTTP cache and npm content-addressed cache
                                    # files often have no archive extension.
                                    with open(entry.path, "rb") as stream:
                                        magic = stream.read(4)
                                    self.report["coverage"]["bytes_read"] += len(magic)
                                    if magic.startswith((b"PK\x03\x04", b"\x1f\x8b")):
                                        archives.append(entry.path)
                        except OSError:
                            self.report["coverage"]["unreadable"] += 1
                            self.warn("unreadable filesystem entries skipped")
            except OSError:
                self.report["coverage"]["unreadable"] += 1
                self.warn("unreadable directories skipped")
        return files, archives

    def run(self):
        try:

            def read(name, limit):
                # O_NONBLOCK avoids FIFO/device substitution via symlinks.
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    return (
                        stream.read(limit)
                        if stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
                        else b""
                    )

            files, archives = self.walk()
            self.inspect_tree(files, read)
            for name in archives:
                self.archive(name)
            for tool, arguments in [
                ("python3", ["--version"]),
                ("pip", ["--version"]),
                ("node", ["--version"]),
                ("go", ["version"]),
                ("cargo", ["--version"]),
                ("java", ["-version"]),
                ("cc", ["--version"]),
            ]:
                self.tick()
                executable = shutil.which(tool)
                if executable:
                    row = {
                        "name": tool,
                        "path": executable,
                        "realpath": os.path.realpath(executable),
                    }
                    try:
                        result = subprocess.run(
                            [executable, *arguments],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                            timeout=min(2, max(0.01, self.deadline - time.monotonic())),
                        )
                        row.update(
                            returncode=result.returncode,
                            version=(result.stdout + result.stderr)[:2048],
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        row["error"] = type(exc).__name__
                    self.report["runtime"]["tools"].append(row)
        except LimitReached as exc:
            self.warn(str(exc))
        self.emit()


if __name__ == "__main__":
    Probe(json.loads(zlib.decompress(base64.b64decode("".join(sys.argv[1:]))))).run()
