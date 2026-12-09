# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated execution runtime."""

from __future__ import annotations

import ast
import configparser
import hashlib
import json
import re
import shlex
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from repo2rlenv.pipelines.recipes.programgen.engine.models import ProjectProfile, RuntimeConfig


def missing_docker_build_object(text: str) -> bool:
    return bool(
        re.search(
            r'(?:unable to find image\s+["\']?sha256:|no such image:\s*sha256:|'
            r"notfound:\s*content digest\s+sha256:)[0-9a-f]{12,64}",
            str(text),
            re.IGNORECASE,
        )
    )


OWNER_LABEL = "programgen.owner"


OWNER = "programgen"


CANDIDATE_LABEL = "programgen.candidate"

# Set on generator-owned containers, never on images inherited by consumers.
EXECUTION_LABEL = "programgen.execution"


_CPU_PERIOD = 100_000


def docker_memory_from_k8s(value: Any) -> str | None:
    """Translate ``16Gi`` / ``512Mi`` / ``8G`` / ``8g`` into a Docker memory string."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KkMmGgTt])?(i)?[Bb]?", text)
    if not match:
        return None
    amount, unit, _binary = match.groups()
    number = float(amount)
    if number <= 0:
        return None
    unit = (unit or "").lower()
    if not unit:
        return str(int(number))
    return f"{int(number) if number.is_integer() else number}{unit}"


def docker_cpu_quota_from_k8s(value: Any) -> int | None:
    """Translate ``4`` / ``2.5`` / ``500m`` into a Docker ``--cpu-quota`` value."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(m)?", text)
    if not match:
        return None
    number = float(match.group(1))
    if match.group(2):
        number /= 1000.0
    if number <= 0:
        return None
    return int(number * _CPU_PERIOD)


def docker_build_options(
    *, docker_name: str, runtime: Any = None, apply_limits: bool = True
) -> list[str]:
    """Options to splice into ``docker build`` right after the ``build`` verb."""
    options = [
        "--force-rm",
        "--label",
        f"{OWNER_LABEL}={OWNER}",
        "--label",
        f"{CANDIDATE_LABEL}={docker_name}",
    ]
    if runtime is None or not apply_limits:
        return options
    memory = docker_memory_from_k8s(getattr(runtime, "memory_limit", None))
    if memory:
        options += ["--memory", memory, "--memory-swap", memory]
    quota = docker_cpu_quota_from_k8s(getattr(runtime, "cpu_limit", None))
    if quota:
        options += ["--cpu-period", str(_CPU_PERIOD), "--cpu-quota", str(quota)]
    return options


SUPPORTED_RUNTIME_LANGUAGES = frozenset(
    {"python", "javascript", "typescript", "rust", "go", "java", "c", "cpp", "c++", "mixed"}
)


class RuntimeResolutionError(ValueError):
    def __init__(self, kind: str, reason: str):
        self.kind = kind
        super().__init__(reason)


@dataclass(frozen=True)
class RuntimeManifest:
    schema_version: int
    language: str
    runtime: str
    version: str
    constraint: str | None
    source: str
    toolchain_root: str
    build_profile: dict[str, Any] | None = None
    fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if payload.get("build_profile") is None:
            payload.pop("build_profile", None)
        if not payload["fingerprint"]:
            payload["fingerprint"] = runtime_fingerprint(payload)
        return payload


def resolve_runtime(
    repo_path: Path, profile: ProjectProfile, config: RuntimeConfig
) -> dict[str, Any]:
    language = str(profile.language or "unknown").strip().lower()
    if language == "python":
        constraint, source = _python_constraint(repo_path)
        for lock_name, lock_constraint in _locked_python_constraints(repo_path):
            constraint = ",".join(filter(None, (constraint, lock_constraint)))
            source += ";" + lock_name
        preferred, preferred_source = _declared_python_versions(repo_path)
        supported = config.python_versions
        if preferred:
            choices = tuple(
                version
                for version in preferred
                if any(version.split(".")[:2] == item.split(".")[:2] for item in supported)
            )
            if not choices and preferred_source == ".python-version":
                raise RuntimeResolutionError(
                    "unsupported-runtime",
                    f"{preferred_source} requests {preferred}; supported versions: {supported}",
                )
            if choices:
                try:
                    _select_python_version(constraint, choices)
                except RuntimeResolutionError:
                    if preferred_source == ".python-version":
                        raise
                else:
                    supported = choices
                    source += ";" + preferred_source
        version = _select_python_version(constraint, supported)
        runtime = "python"
    elif language in {"javascript", "typescript"}:
        constraint, source = _node_constraint(repo_path)
        version = _select_node_version(constraint, config.node_versions)
        for filename in (".nvmrc", ".node-version"):
            declaration = repo_path / filename
            if declaration.is_file():
                requested = declaration.read_text().strip().lstrip("v")
                if re.fullmatch(r"\d+(?:\.\d+){0,2}", requested):
                    _select_node_version(requested, config.node_versions)
                    if constraint:
                        _select_node_version(constraint, (requested,))
                    version, source = requested, source + ";" + filename
                    break
        runtime = "node"
    elif language == "java":
        if not config.java_versions:
            raise RuntimeResolutionError(
                "unsupported-runtime", "runtime matrix has no Java versions"
            )
        constraint, source = _java_constraint(repo_path)
        version = constraint or config.java_versions[0]
        if version not in config.java_versions or not re.fullmatch(r"\d+", version):
            raise RuntimeResolutionError(
                "unsupported-runtime", f"unsupported Java version: {version}"
            )
        runtime = "java"
    elif language == "rust":
        version, source = _rust_toolchain(repo_path, config.rust_toolchain)
        if not _rust_channel_supported(version):
            raise RuntimeResolutionError(
                "unsupported-runtime",
                f"unsupported Rust toolchain for portable task images: {version}",
            )
        constraint = version
        runtime = "rust"
    elif language == "go":
        constraint, source = _go_constraint(repo_path)
        version = constraint or config.go_toolchain
        runtime = "go"
    elif language in {"c", "cpp", "c++", "mixed"}:
        constraint, source, version, runtime = None, "system", "system", "native"
    else:
        raise RuntimeResolutionError(
            "unsupported-language", f"unsupported runtime language: {language}"
        )

    manifest = RuntimeManifest(
        schema_version=2,
        language="cpp" if language == "c++" else language,
        runtime=runtime,
        version=version,
        constraint=constraint,
        source=source,
        toolchain_root=str(config.toolchain_root),
        build_profile=(
            native_build_profile(language, profile.build_system)
            if language in {"c", "cpp", "c++", "mixed"}
            else None
        ),
    )
    return manifest.to_dict()


def native_build_profile(language: str, build_system: str = "unknown") -> dict[str, Any]:
    """Return an explicit, language-specific native build/test contract.

    C and C++ intentionally do not share compiler/standard assumptions: this
    metadata is consumed by the env, reference builder, and task manifest so a
    C++-only failure is not misclassified as a C (or Rust/Go) runtime failure.
    """
    profile = _native_language_profile(language)
    if build_system == "autotools":
        # configure negotiates the project's dialect and extensions, including
        # bundled libraries. Strict Make defaults can break those feature checks.
        profile.update(
            standard="configure-selected",
            make_variables=["CC=gcc", "CXX=g++"],
            cmake_flags=[],
            meson_flags=[],
        )
    return profile


def _native_language_profile(language: str) -> dict[str, Any]:
    normalized = str(language).lower()
    if normalized == "mixed":
        return {
            "name": "mixed-native",
            "compiler": "g++",
            "linker": "g++",
            "c_compiler": "gcc",
            "cxx_compiler": "g++",
            "mixed": True,
            "standard": "c11+c++17",
            "cmake_flags": [
                "-DCMAKE_C_STANDARD=11",
                "-DCMAKE_C_EXTENSIONS=OFF",
                "-DCMAKE_CXX_STANDARD=17",
                "-DCMAKE_CXX_EXTENSIONS=OFF",
            ],
            "make_variables": [
                "CC=gcc",
                "CFLAGS=-std=c11 -Wno-error",
                "CXX=g++",
                "CXXFLAGS=-std=c++17 -Wno-error",
            ],
            "meson_flags": ["-Dc_std=c11", "-Dcpp_std=c++17"],
            "build_timeout_seconds": 1200,
            "test_timeout_seconds": 900,
            "failure_kinds": [
                "c-compile",
                "c-link",
                "c-runtime",
                "c-test-timeout",
                "cpp-compile",
                "cpp-link",
                "cpp-runtime",
                "cpp-test-timeout",
            ],
        }
    normalized = "cpp" if normalized in {"cpp", "c++"} else "c"
    if normalized == "c":
        return {
            "name": "c-native",
            "compiler": "gcc",
            "linker": "gcc",
            # C and C++ each keep their own compiler: a single `compiler` value
            # driving both CC and CXX breaks every mixed-language build.
            "c_compiler": "gcc",
            "cxx_compiler": "g++",
            "mixed": False,
            "standard": "c11",
            "cmake_flags": ["-DCMAKE_C_STANDARD=11", "-DCMAKE_C_EXTENSIONS=OFF"],
            "make_variables": ["CC=gcc", "CFLAGS=-std=c11 -Wno-error"],
            "meson_flags": ["-Dc_std=c11"],
            "build_timeout_seconds": 1200,
            "test_timeout_seconds": 900,
            "failure_kinds": ["c-compile", "c-link", "c-runtime", "c-test-timeout"],
        }
    return {
        "name": "cpp-native",
        "compiler": "g++",
        "linker": "g++",
        "c_compiler": "gcc",
        "cxx_compiler": "g++",
        "mixed": False,
        "standard": "c++17",
        "cmake_flags": ["-DCMAKE_CXX_STANDARD=17", "-DCMAKE_CXX_EXTENSIONS=OFF"],
        "make_variables": ["CXX=g++", "CXXFLAGS=-std=c++17 -Wno-error"],
        "meson_flags": ["-Dcpp_std=c++17"],
        "build_timeout_seconds": 1200,
        "test_timeout_seconds": 900,
        "failure_kinds": ["cpp-compile", "cpp-link", "cpp-runtime", "cpp-test-timeout"],
    }


def runtime_base_image(
    manifest: dict[str, Any] | None,
    *,
    fallback: str = "ubuntu:22.04",
) -> str:
    manifest = manifest or {}
    runtime = str(manifest.get("runtime") or "")
    version = str(manifest.get("version") or "")
    constraint = str(manifest.get("constraint") or "")
    if runtime == "python" and version:
        return f"python:{version}-slim-bookworm"
    if runtime == "node" and version:
        return f"node:{version}-bookworm-slim"
    if runtime == "rust":
        if version == "stable":
            return "rust:bookworm"
        if _numeric_version(version):
            return f"rust:{version}-bookworm"
        # nightly/beta images live under rustlang/rust; runtime setup installs
        # the exact channel through rustup on top of the stable base anyway.
        return "rust:bookworm"
    if runtime == "go":
        requested = version if _numeric_version(version) else constraint
        tag = requested if _numeric_version(requested) else ""
        # Older Go releases predate Bookworm. Keep the requested toolchain,
        # using the distro published for that tag rather than inventing one.
        if tag and Version(tag) < Version("1.21"):
            return f"golang:{tag}"
        return f"golang:{tag}-bookworm" if tag else "golang:bookworm"
    if runtime == "java" and version:
        return f"maven:3.9-eclipse-temurin-{version}"
    return fallback


def python_runtime_executable(
    manifest: dict[str, Any] | None,
    *,
    workspace_root: Path | None = None,
) -> Path | None:
    """Return the installed UV Python matching a resolved runtime manifest."""

    manifest = manifest or {}
    if str(manifest.get("runtime") or "") != "python":
        return None
    requested = str(manifest.get("version") or "").strip()
    raw_root = str(manifest.get("toolchain_root") or "").strip()
    if not requested or not raw_root:
        return None
    try:
        requested_version = Version(requested)
    except ValueError:
        return None
    if len(requested_version.release) < 2:
        return None

    toolchain_root = Path(raw_root).expanduser()
    if not toolchain_root.is_absolute():
        toolchain_root = (workspace_root or Path.cwd()).expanduser().resolve() / toolchain_root
    python_root = toolchain_root / "python"
    executable_name = f"python{requested_version.release[0]}.{requested_version.release[1]}"
    matches: list[tuple[Version, Path]] = []
    for installation in python_root.glob("cpython-*"):
        match = re.match(
            r"^cpython-(\d+(?:\.\d+){1,2})-",
            installation.name,
        )
        if match is None:
            continue
        installed_version = Version(match.group(1))
        requested_parts = requested_version.release
        if installed_version.release[: len(requested_parts)] != requested_parts:
            continue
        executable = installation / "bin" / executable_name
        if executable.is_file():
            matches.append((installed_version, executable))
    if not matches:
        return None
    return max(matches, key=lambda item: item[0])[1]


def _numeric_version(value: str) -> bool:
    return bool(value) and all(part.isdigit() for part in value.split("."))


_RUST_CHANNEL = re.compile(r"(?:stable|beta|nightly|\d+\.\d+(?:\.\d+)?)(?:-\d{4}-\d{2}-\d{2})?")


def _rust_channel_supported(value: str) -> bool:
    """stable, beta, nightly, dated channels and numeric versions install via rustup."""
    return bool(value) and _RUST_CHANNEL.fullmatch(value.strip()) is not None


def runtime_fingerprint(manifest: dict[str, Any]) -> str:
    payload = {key: value for key, value in manifest.items() if key != "fingerprint"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def runtime_setup_command(
    manifest: dict[str, Any] | None,
    *,
    toolchain_root: Path,
    scratch_root: Path,
) -> str:
    if not manifest:
        return "true"
    runtime = str(manifest.get("runtime") or "")
    version = str(manifest.get("version") or "")
    tools = shlex.quote(str(toolchain_root))
    scratch = shlex.quote(str(scratch_root))
    if runtime == "python":
        requested = shlex.quote(version)
        return f"""mkdir -p {tools}/python {scratch}
rm -rf {scratch}/uv {scratch}/venv
mkdir -p {scratch}/uv
python3 -m pip install -q --target {scratch}/uv uv
export PYTHONPATH={scratch}/uv${{PYTHONPATH:+:${{PYTHONPATH}}}}
export UV_PYTHON_INSTALL_DIR={tools}/python
command -v flock >/dev/null 2>&1 || {{ echo "flock is required to install Python runtimes" >&2; exit 1; }}
exec 8>{tools}/.python-runtime-install.lock
flock -w 1200 8
python3 -m uv python install {requested}
flock -u 8
programgen_python=$(python3 - "$UV_PYTHON_INSTALL_DIR" {requested} <<'PYRUNTIME'
from pathlib import Path
import sys
requested = tuple(map(int, sys.argv[2].split('.')))
matches = []
for installation in Path(sys.argv[1]).glob('cpython-*'):
    try:
        version = tuple(map(int, installation.name.split('-')[1].split('.')))
    except ValueError:
        continue
    executable = installation / 'bin' / ('python' + '.'.join(map(str, requested[:2])))
    if version[:len(requested)] == requested and executable.is_file():
        matches.append((version, str(executable)))
if not matches:
    raise SystemExit('Managed reference Python was not installed')
print(max(matches)[1])
PYRUNTIME
)
python3 -m uv venv --seed --python "$programgen_python" {scratch}/venv
. {scratch}/venv/bin/activate
python3 --version"""
    if runtime == "node":
        requested = shlex.quote(version)
        return f"""mkdir -p {scratch}/node
programgen_node_requested={requested}
programgen_node_current=$(node -p 'process.versions.node' 2>/dev/null || true)
case "$programgen_node_requested" in
  *.*) programgen_node_matches=$([ "$programgen_node_current" = "$programgen_node_requested" ] && echo 1 || echo 0) ;;
  *) programgen_node_matches=$([ "${{programgen_node_current%%.*}}" = "$programgen_node_requested" ] && echo 1 || echo 0) ;;
esac
if [ "$programgen_node_matches" != 1 ]; then
  npm install --silent --prefix {scratch}/node node@$programgen_node_requested
  export PATH={scratch}/node/node_modules/.bin:{scratch}/node/node_modules/node/bin:$PATH
fi
node --version"""
    if runtime == "java":
        return "java -version && mvn --version"
    if runtime == "rust":
        requested = shlex.quote(version or "stable")
        return f"""mkdir -p {tools}/rustup {tools}/cargo {scratch}/cargo
programgen_rust_requested={requested}
export RUSTUP_HOME={tools}/rustup
export CARGO_HOME={scratch}/cargo
export PATH={tools}/cargo/bin:$PATH
programgen_rustup={tools}/cargo/bin/rustup
command -v flock >/dev/null 2>&1 || {{ echo "flock is required to install Rust toolchains" >&2; exit 1; }}
exec 9>{tools}/.rustup-toolchain-install.lock
flock -w 1200 9
if [ ! -x "$programgen_rustup" ]; then
  RUSTUP_HOME={tools}/rustup CARGO_HOME={tools}/cargo \
    curl https://sh.rustup.rs -sSf | \
    RUSTUP_HOME={tools}/rustup CARGO_HOME={tools}/cargo \
    sh -s -- -y --profile minimal --no-modify-path
fi
if ! "$programgen_rustup" toolchain list | grep -Eq "^${{programgen_rust_requested}}(-|[[:space:]])"; then
  RUSTUP_HOME={tools}/rustup CARGO_HOME={tools}/cargo \
    "$programgen_rustup" toolchain install "$programgen_rust_requested" --profile minimal
fi
flock -u 9
export RUSTUP_TOOLCHAIN="$programgen_rust_requested"
cargo --version"""
    if runtime == "go":
        requested = shlex.quote(version)
        return f"""mkdir -p {tools}/go-toolchains {tools}/go-cache {scratch}
unset GOROOT
programgen_go_requested={requested}
if [ "$programgen_go_requested" != "auto" ] && [ -n "$programgen_go_requested" ]; then
  programgen_go_current=$(go version 2>/dev/null | sed -n 's/.* go\\([0-9][0-9.]*\\) .*/\\1/p')
  case "$programgen_go_current" in
    "$programgen_go_requested"|"$programgen_go_requested".*) ;;
    *)
      case "$programgen_go_requested" in
        *.*.*) programgen_go_version="go$programgen_go_requested" ;;
        *)
          programgen_go_version=$(curl --fail --location --retry 3 --silent --show-error 'https://go.dev/dl/?mode=json&include=all' | python3 -c 'import json,sys; r=sys.argv[1]; data=json.load(sys.stdin); print(next(x["version"] for x in data if x.get("stable") and x["version"].startswith("go"+r+".")))' "$programgen_go_requested")
          ;;
      esac
      programgen_go_arch=$(uname -m)
      case "$programgen_go_arch" in
        x86_64) programgen_go_arch=amd64 ;;
        aarch64|arm64) programgen_go_arch=arm64 ;;
        *) echo "unsupported Go architecture: $programgen_go_arch" >&2; exit 1 ;;
      esac
      programgen_go_install={tools}/go-toolchains/$programgen_go_version-linux-$programgen_go_arch
      programgen_go_ready="$programgen_go_install/.programgen-complete"
      if [ ! -x "$programgen_go_install/bin/go" ] || [ ! -f "$programgen_go_ready" ]; then
        command -v flock >/dev/null 2>&1 || {{ echo "flock is required to install Go toolchains" >&2; exit 1; }}
        programgen_go_lock={tools}/go-toolchains/.$programgen_go_version-linux-$programgen_go_arch.lock
        exec 9>"$programgen_go_lock"
        flock -w 1200 9
        if [ ! -x "$programgen_go_install/bin/go" ] || [ ! -f "$programgen_go_ready" ]; then
          programgen_go_tmp=$(mktemp -d {tools}/go-toolchains/.$programgen_go_version-linux-$programgen_go_arch.tmp.XXXXXX)
          programgen_go_archive={scratch}/$programgen_go_version.linux-$programgen_go_arch.tar.gz
          programgen_go_cleanup() {{
            rm -rf "$programgen_go_tmp" "$programgen_go_archive"
          }}
          trap programgen_go_cleanup EXIT
          curl --fail --location --retry 3 --silent --show-error \
            --output "$programgen_go_archive" \
            "https://go.dev/dl/$programgen_go_version.linux-$programgen_go_arch.tar.gz"
          tar -xzf "$programgen_go_archive" -C "$programgen_go_tmp"
          test -x "$programgen_go_tmp/go/bin/go"
          touch "$programgen_go_tmp/go/.programgen-complete"
          rm -rf "$programgen_go_install"
          mv "$programgen_go_tmp/go" "$programgen_go_install"
          programgen_go_cleanup
          trap - EXIT
        fi
        flock -u 9
      fi
      export GOROOT="$programgen_go_install"
      export PATH="$GOROOT/bin:$PATH"
      ;;
  esac
fi
programgen_go_bin=$(readlink -f "$(command -v go)")
export GOROOT="$(go env GOROOT)"
programgen_go_root_bin=$(readlink -f "$GOROOT/bin/go")
if [ "$programgen_go_bin" != "$programgen_go_root_bin" ]; then
  echo "ProgramGen Go toolchain mismatch: go=$programgen_go_bin GOROOT=$GOROOT" >&2
  exit 1
fi
programgen_go_tooldir="$(go env GOTOOLDIR)"
case "$programgen_go_tooldir" in
  "$GOROOT"/pkg/tool/*) ;;
  *) echo "ProgramGen Go tool directory is outside GOROOT: $programgen_go_tooldir" >&2; exit 1 ;;
esac
programgen_go_proxy_compact=$(printf '%s' "${{GOPROXY:-}}" | tr -d '[:space:],|')
if [ -n "${{GOPROXY+x}}" ] && [ -z "$programgen_go_proxy_compact" ]; then
  export GOPROXY="https://proxy.golang.org,direct"
fi
mkdir -p {scratch}/go-path {scratch}/go-mod {scratch}/go-build
export GOPATH={scratch}/go-path
export GOMODCACHE={scratch}/go-mod
export GOCACHE={scratch}/go-build
export GOTOOLCHAIN=local
go version"""

    return "true"


def _python_constraint(repo_path: Path) -> tuple[str | None, str]:
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project") if isinstance(data.get("project"), dict) else {}
        value = str(project.get("requires-python") or "").strip()
        if value:
            return value, "pyproject.toml:project.requires-python"
        tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
        poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}
        dependencies = (
            poetry.get("dependencies") if isinstance(poetry.get("dependencies"), dict) else {}
        )
        poetry_python = dependencies.get("python")
        if isinstance(poetry_python, str) and poetry_python.strip():
            return _poetry_python_specifier(
                poetry_python
            ), "pyproject.toml:tool.poetry.dependencies.python"
    setup_cfg = repo_path / "setup.cfg"
    if setup_cfg.is_file():
        parser = configparser.ConfigParser()
        try:
            parser.read(setup_cfg, encoding="utf-8")
        except (OSError, configparser.Error):
            parser = configparser.ConfigParser()
        if parser.has_option("options", "python_requires"):
            value = parser.get("options", "python_requires").strip()
            if value:
                return value, "setup.cfg:options.python_requires"
    setup_py = repo_path / "setup.py"
    if setup_py.is_file():
        try:
            tree = ast.parse(setup_py.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            tree = None
        if tree is not None:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = _python_setup_call_name(node.func)
                if name not in {"setup", "setuptools.setup"}:
                    continue
                for keyword in node.keywords:
                    if keyword.arg == "python_requires" and isinstance(keyword.value, ast.Constant):
                        value = str(keyword.value.value or "").strip()
                        if value:
                            return value, "setup.py:setup(python_requires)"
    version_file = repo_path / ".python-version"
    if version_file.is_file():
        lines = version_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        value = lines[0] if lines else ""
        match = re.search(r"(\d+\.\d+)", value)
        if match:
            return f"=={match.group(1)}.*", ".python-version"
    return None, "runtime-matrix-default"


def _poetry_python_specifier(value: str) -> str:
    value = value.strip()
    if value == "*":
        return ""
    # Poetry accepts conjunctions separated by spaces as well as commas.
    # Preserve every bound when translating them to PEP 440. A union cannot
    # be represented by a SpecifierSet and remains explicitly unsupported.
    if "|" not in value:
        parts = re.split(r"\s*,\s*|\s+(?=[!<>=~^])", value)
        if len(parts) > 1:
            return ",".join(filter(None, (_poetry_python_specifier(part) for part in parts)))
    match = re.fullmatch(r"([~^])?(\d+)\.(\d+)(?:\.(\d+))?", value)
    if match and match.group(1):
        operator, major, minor, patch = match.groups()
        lower = f"{major}.{minor}" + (f".{patch}" if patch else "")
        upper = (
            f"{int(major) + 1}.0" if operator == "^" and int(major) else f"{major}.{int(minor) + 1}"
        )
        return f">={lower},<{upper}"
    if re.fullmatch(r"\d+\.\d+(?:\.\d+|\.\*)?", value):
        return "==" + value
    return value


def _locked_python_constraints(repo: Path) -> list[tuple[str, str]]:
    values = []
    for name in ("uv.lock", "poetry.lock"):
        path = repo / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            continue
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        value = (
            data.get("requires-python") if name == "uv.lock" else metadata.get("python-versions")
        )
        if isinstance(value, str) and value.strip() not in {"", "*"}:
            normalized = value.strip() if name == "uv.lock" else _poetry_python_specifier(value)
            values.append((name + ":python-constraint", normalized))
    for name in ("Pipfile", "Pipfile.lock"):
        path = repo / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = (
                tomllib.loads(path.read_text())
                if name == "Pipfile"
                else json.loads(path.read_text())
            )
            metadata = data if name == "Pipfile" else data.get("_meta", {})
            requires = metadata.get("requires", {})
            if not isinstance(requires, dict):
                raise ValueError("requires is not a table")
            for key in ("python_version", "python_full_version"):
                if key not in requires:
                    continue
                value = requires[key]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("invalid Python version")
                value = value.strip()
                if re.fullmatch(r"\d+\.\d+", value):
                    normalized = "==" + value + (".*" if key == "python_version" else "")
                elif re.fullmatch(r"\d+\.\d+\.\d+", value):
                    normalized = "==" + value
                else:
                    normalized = str(SpecifierSet(value))
                values.append((name + ":requires." + key, normalized))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeResolutionError(
                "invalid-runtime-constraint", name + ": invalid Python requirement"
            ) from exc
    return values


def _declared_python_versions(repo_path: Path) -> tuple[tuple[str, ...], str]:
    pinned = repo_path / ".python-version"
    if pinned.is_file():
        values = tuple(
            line.strip()
            for line in pinned.read_text(errors="replace").splitlines()
            if re.fullmatch(r"3\.\d+(?:\.\d+)?", line.strip())
        )
        if values:
            return values, ".python-version"
    # Treat literal test matrices as the project's demonstrated compatibility
    # set. Do not evaluate expressions, execute workflows, or guess new images.
    import yaml

    versions = []
    for workflow in sorted((repo_path / ".github/workflows").glob("*")):
        if workflow.suffix not in {".yaml", ".yml"}:
            continue
        try:
            data = yaml.safe_load(workflow.read_text())
        except (OSError, yaml.YAMLError):
            continue
        jobs = data.get("jobs", {}) if isinstance(data, dict) else {}
        if not isinstance(jobs, dict):
            continue
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            strategy = job.get("strategy") or {}
            matrix = strategy.get("matrix") or {} if isinstance(strategy, dict) else {}
            if not isinstance(matrix, dict):
                continue
            for value in (
                matrix.get("python-version", [])
                if isinstance(matrix.get("python-version"), list)
                else []
            ):
                if isinstance(value, str) and re.fullmatch(r"3\.\d+(?:\.\d+)?", value):
                    versions.append(value)
    if versions:
        return tuple(dict.fromkeys(versions)), ".github/workflows:python-version-matrix"
    nox = repo_path / "noxfile.py"
    if nox.is_file():
        try:
            tree = ast.parse(nox.read_text(errors="replace"))
        except (OSError, SyntaxError):
            tree = ast.Module(body=[], type_ignores=[])
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "session"
            ):
                continue
            for keyword in node.keywords:
                if keyword.arg != "python":
                    continue
                try:
                    value = ast.literal_eval(keyword.value)
                except (ValueError, TypeError):
                    continue
                for version in value if isinstance(value, (tuple, list)) else [value]:
                    if isinstance(version, str) and re.fullmatch(r"3\.\d+(?:\.\d+)?", version):
                        versions.append(version)
        if versions:
            return tuple(dict.fromkeys(versions)), "noxfile.py:session.python"
    return (), ""


def _python_setup_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _python_setup_call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _select_python_version(constraint: str | None, versions: tuple[str, ...]) -> str:
    if not versions:
        raise RuntimeResolutionError("unsupported-runtime", "runtime matrix has no Python versions")
    if not constraint:
        return versions[0]
    try:
        specifier = SpecifierSet(constraint)
    except InvalidSpecifier as exc:
        raise RuntimeResolutionError(
            "invalid-runtime-constraint", f"invalid requires-python: {constraint}"
        ) from exc
    exact = re.fullmatch(r"\s*==\s*(\d+\.\d+\.\d+)\s*", constraint)
    if exact:
        pinned = exact.group(1)
        pinned_minor = ".".join(pinned.split(".")[:2])
        if any(".".join(version.split(".")[:2]) == pinned_minor for version in versions):
            return pinned
    for version in versions:
        parts = version.split(".")
        probe = version if len(parts) >= 3 else f"{version}.999999"
        if Version(probe) in specifier:
            return version
    raise RuntimeResolutionError(
        "unsupported-runtime",
        f"requires Python {constraint}; supported versions: {', '.join(versions)}",
    )


def _java_constraint(repo_path: Path) -> tuple[str | None, str]:
    declaration = repo_path / ".java-version"
    if declaration.is_file():
        value = declaration.read_text().strip()
        match = re.fullmatch(r"(?:1\.)?(\d+)(?:\.\d+)*", value)
        if not match:
            raise RuntimeResolutionError("unsupported-runtime", "invalid .java-version declaration")
        return match.group(1), ".java-version"
    pom = repo_path / "pom.xml"
    if pom.is_file():
        import xml.etree.ElementTree as ET

        try:
            tree = ET.fromstring(pom.read_text())
        except ET.ParseError as error:
            raise RuntimeResolutionError(
                "unsupported-runtime", f"invalid pom.xml: {error}"
            ) from error
        properties = {
            node.tag.rsplit("}", 1)[-1]: (node.text or "").strip()
            for parent in tree.iter()
            if parent.tag.rsplit("}", 1)[-1] == "properties"
            for node in parent
        }
        for key in (
            "maven.compiler.release",
            "java.version",
            "maven.compiler.source",
            "maven.compiler.target",
        ):
            value = properties.get(key, "")
            if value.startswith("${") and value.endswith("}"):
                value = properties.get(value[2:-1], "")
            if re.fullmatch(r"(?:1\.)?\d+", value):
                return value.removeprefix("1."), "pom.xml:" + key
        for node in tree.iter():
            if node.tag.rsplit("}", 1)[-1] in {"release", "source", "target"}:
                value = (node.text or "").strip()
                if value.startswith("${") and value.endswith("}"):
                    value = properties.get(value[2:-1], "")
                if re.fullmatch(r"(?:1\.)?\d+", value):
                    return value.removeprefix("1."), "pom.xml:compiler"
    for filename in ("build.gradle.kts", "build.gradle"):
        path = repo_path / filename
        if path.is_file():
            text = path.read_text()
            match = re.search(r"(?:JavaLanguageVersion\.of|jvmToolchain)\s*\(\s*(\d+)\s*\)", text)
            match = match or re.search(
                r"sourceCompatibility\s*=?\s*(?:JavaVersion\.VERSION_|['\"])?(?:1[._])?(\d+)", text
            )
            if match:
                return match.group(1), filename
    return None, "runtime-matrix-default"


def _node_constraint(repo_path: Path) -> tuple[str | None, str]:
    package = repo_path / "package.json"
    if not package.is_file():
        return None, "runtime-matrix-default"
    try:
        data = json.loads(package.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None, "runtime-matrix-default"
    engines = data.get("engines") if isinstance(data.get("engines"), dict) else {}
    value = str(engines.get("node") or "").strip()
    return (value or None), "package.json:engines.node" if value else "runtime-matrix-default"


def _select_node_version(constraint: str | None, versions: tuple[str, ...]) -> str:
    if not versions:
        raise RuntimeResolutionError("unsupported-runtime", "runtime matrix has no Node versions")
    if not constraint:
        return versions[0]
    exact = re.fullmatch(r"v?(\d+\.\d+\.\d+)", constraint.strip())
    if exact:
        pinned = exact.group(1)
        if any(version.split(".", 1)[0] == pinned.split(".", 1)[0] for version in versions):
            return pinned
    alternatives = [part.strip() for part in constraint.split("||") if part.strip()]
    for version in versions:
        major = int(version.split(".", 1)[0])
        if any(_node_major_matches(major, alternative) for alternative in alternatives):
            return version
    raise RuntimeResolutionError(
        "unsupported-runtime",
        f"requires Node {constraint}; supported majors: {', '.join(versions)}",
    )


def _node_major_matches(major: int, constraint: str) -> bool:
    value = constraint.strip().lower()
    if value in {"*", "latest", "lts/*"}:
        return True
    exact = re.fullmatch(r"(?:v)?(\d+)(?:\.x|\.\d+(?:\.\d+)?)?", value)
    if exact:
        return major == int(exact.group(1))
    caret = re.search(r"[~^]\s*(\d+)", value)
    if caret:
        return major == int(caret.group(1))
    hyphen = re.search(r"(\d+)\s*-\s*(\d+)", value)
    if hyphen:
        return int(hyphen.group(1)) <= major <= int(hyphen.group(2))
    comparisons = re.findall(r"([<>]=?)\s*(\d+)", value)
    if comparisons:
        for operator, raw_required in comparisons:
            required = int(raw_required)
            if operator == ">" and not major > required:
                return False
            if operator == ">=" and not major >= required:
                return False
            if operator == "<" and not major < required:
                return False
            if operator == "<=" and not major <= required:
                return False
        return True
    return False


def _rust_toolchain(repo_path: Path, default: str) -> tuple[str, str]:
    toml_path = repo_path / "rust-toolchain.toml"
    if toml_path.is_file():
        try:
            data = tomllib.loads(toml_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        toolchain = data.get("toolchain") if isinstance(data.get("toolchain"), dict) else {}
        channel = str(toolchain.get("channel") or "").strip()
        if channel:
            return channel, "rust-toolchain.toml"
    plain = repo_path / "rust-toolchain"
    if plain.is_file():
        lines = plain.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        channel = lines[0] if lines else ""
        if channel:
            return channel, "rust-toolchain"
    return default, "runtime-matrix-default"


def _go_constraint(repo_path: Path) -> tuple[str | None, str]:
    go_mod = repo_path / "go.mod"
    if go_mod.is_file():
        content = go_mod.read_text(encoding="utf-8", errors="replace")
        toolchain = re.search(r"(?m)^toolchain\s+go(\d+\.\d+\.\d+)", content)
        if toolchain:
            return toolchain.group(1), "go.mod:toolchain"
        match = re.search(r"(?m)^go\s+(\d+\.\d+(?:\.\d+)?)(?=\s|$)", content)
        if match:
            return match.group(1), "go.mod"
    return None, "runtime-matrix-default"
