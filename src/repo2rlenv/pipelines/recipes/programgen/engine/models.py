# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Consolidated models."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def static_result_to_record(result: StaticResult) -> dict[str, Any]:
    return {
        "schema_version": result.schema_version,
        "ref": {
            "owner": result.ref.owner,
            "name": result.ref.name,
            "url": result.ref.url,
            "requested_ref": result.ref.requested_ref,
            "commit": result.ref.commit,
            "default_branch": result.ref.default_branch,
            **(
                {"execution_scope": result.ref.execution_scope}
                if result.ref.execution_scope
                else {}
            ),
        },
        "repo_path": str(result.repo_path),
        "profile": {
            "language": result.profile.language,
            "build_system": result.profile.build_system,
            "docs": [str(path) for path in result.profile.docs],
            "candidate_binaries": list(result.profile.candidate_binaries),
            "difficulty": result.profile.difficulty,
            "reasons": list(result.profile.reasons),
            "source_files": result.profile.source_files,
            "code_lines": result.profile.code_lines,
            "max_depth": result.profile.max_depth,
            "risk_flags": list(result.profile.risk_flags),
        },
        "runtime_manifest": dict(result.runtime_manifest),
        "work_dir": str(result.work_dir),
        "candidate": dict(result.candidate),
        "metadata": {
            str(key): value
            for key, value in result.metadata.items()
            if not str(key).startswith("_")
        },
    }


def static_result_from_record(record: dict[str, Any]) -> StaticResult:
    ref_data = record.get("ref") if isinstance(record.get("ref"), dict) else {}
    profile_data = record.get("profile") if isinstance(record.get("profile"), dict) else {}
    return StaticResult(
        ref=RepoRef(
            owner=str(ref_data.get("owner") or ""),
            name=str(ref_data.get("name") or ""),
            url=str(ref_data.get("url") or ""),
            requested_ref=(
                str(ref_data["requested_ref"])
                if ref_data.get("requested_ref") is not None
                else None
            ),
            commit=str(ref_data.get("commit") or ""),
            execution_scope=str(ref_data.get("execution_scope") or ""),
            default_branch=(
                str(ref_data["default_branch"])
                if ref_data.get("default_branch") is not None
                else None
            ),
        ),
        repo_path=Path(str(record.get("repo_path") or "")),
        profile=ProjectProfile(
            language=str(profile_data.get("language") or "unknown"),
            build_system=str(profile_data.get("build_system") or "unknown"),
            docs=[Path(str(path)) for path in profile_data.get("docs", [])],
            candidate_binaries=[str(item) for item in profile_data.get("candidate_binaries", [])],
            difficulty=str(profile_data.get("difficulty") or "unrated"),
            reasons=[str(item) for item in profile_data.get("reasons", [])],
            source_files=int(profile_data.get("source_files") or 0),
            code_lines=int(profile_data.get("code_lines") or 0),
            max_depth=int(profile_data.get("max_depth") or 0),
            risk_flags=[str(item) for item in profile_data.get("risk_flags", [])],
        ),
        runtime_manifest=(
            dict(record.get("runtime_manifest"))
            if isinstance(record.get("runtime_manifest"), dict)
            else {}
        ),
        work_dir=Path(str(record.get("work_dir") or "")),
        candidate=(
            dict(record.get("candidate")) if isinstance(record.get("candidate"), dict) else {}
        ),
        metadata=(dict(record.get("metadata")) if isinstance(record.get("metadata"), dict) else {}),
        schema_version=int(record.get("schema_version") or 1),
    )


def buildability_result_to_record(result: BuildabilityResult) -> dict[str, Any]:
    return {
        "mode": result.mode,
        "status": result.status,
        "accepted": result.accepted,
        "artifacts": {
            str(key): value
            for key, value in result.artifacts.items()
            if not str(key).startswith("_")
        },
        "reason": result.reason,
        "failure_kind": result.failure_kind,
        "retryable": result.retryable,
        "static": static_result_to_record(result.static),
    }


def buildability_result_from_record(record: dict[str, Any]) -> BuildabilityResult:
    static_data = record.get("static")
    if not isinstance(static_data, dict):
        raise ValueError("buildability record is missing its static result")
    return BuildabilityResult(
        static=static_result_from_record(static_data),
        mode=str(record.get("mode") or ""),
        status=str(record.get("status") or "failed"),
        artifacts=(
            dict(record.get("artifacts")) if isinstance(record.get("artifacts"), dict) else {}
        ),
        reason=(str(record["reason"]) if record.get("reason") is not None else None),
        failure_kind=(
            str(record["failure_kind"]) if record.get("failure_kind") is not None else None
        ),
        retryable=bool(record.get("retryable")),
    )


def buildability_result_for_mode(
    build_record: dict[str, Any],
    mode: str,
) -> BuildabilityResult | None:
    normalized = str(mode or "").strip().lower().replace("-", "_")
    direct = build_record.get("buildability_results")
    if isinstance(direct, dict) and isinstance(direct.get(normalized), dict):
        return buildability_result_from_record(direct[normalized])
    checks = build_record.get("mode_checks")
    check = checks.get(normalized) if isinstance(checks, dict) else None
    nested = check.get("buildability") if isinstance(check, dict) else None
    if isinstance(nested, dict):
        return buildability_result_from_record(nested)
    return None


@dataclass(frozen=True)
class AgentConfig:
    run_agent: bool = True
    model: str = "claude-sonnet-4-6"
    provider: str = "claude"
    provenance_label: str | None = None
    timeout_seconds: int = 3600
    max_turns: int = 20
    tools: tuple[str, ...] | None = None
    tool_read_paths: tuple[str, ...] | None = None
    api_base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    backend: str = "local"
    auth_scheme: str | None = None  # None uses the legacy value or x-api-key.
    auth_token_env: str | None = None
    thinking_budget_tokens: int | None = None
    effort: str | None = None
    prompt_cache: bool = False
    stream: bool = True
    http_user_agent: str | None = None


@dataclass(frozen=True)
class TestConfig:
    source: str = "agent"
    max_iters: int = 5
    coverage_target: float = 0.6
    validate_dummy: bool = True
    strict_assertions: bool = True
    min_tests: int | None = None
    min_agent_tests: int | None = None
    max_tests: int | None = None
    include_existing_tests: bool = True
    programbench_tests_dir: Path | None = None
    official_tests_base_url: str | None = None
    require_agent_tests: bool = True
    sdk_health_check: bool = True
    semantic_review: bool = False  # Legacy diagnostic gates remain independently callable.
    test_timeout_seconds: int | None = None
    test_max_turns: int | None = None
    min_coverage_categories: int = 4
    artifact_root: str | None = None
    prompt_template: str | None = None


@dataclass(frozen=True)
class DocsConfig:
    clean_docs: bool = True
    asset_policy: str = "auto"


@dataclass(frozen=True)
class RuntimeConfig:
    network: str = "build-only"
    backend: str = "docker"
    builder_image: str = "programgen-toolchain:local"
    install_system_packages: bool = True
    toolchain_root: Path = Path("pivot_production/toolchains")
    python_versions: tuple[str, ...] = ("3.10", "3.11", "3.12", "3.13")
    node_versions: tuple[str, ...] = ("20", "18", "22")
    rust_toolchain: str = "stable"
    go_toolchain: str = "auto"
    timeout_seconds: int = 3600
    cpu_limit: str = "4"
    memory_limit: str = "16Gi"
    java_versions: tuple[str, ...] = ("17", "21", "11", "8")


@dataclass(frozen=True)
class ForwardDocsConfig:
    use_agent: bool = True  # use agent-authored overview/capability prose
    divide_conquer_iters: int = 1  # critic -> optional repair rounds after one draft
    capability_workers: int = 1
    max_capabilities: int = 12
    require_core_indirect_coverage: bool = True
    critic_model: str | None = None  # falls back to AgentConfig.model
    critic_max_turns: int = 20
    repair_max_turns: int = 12
    min_document_words: int = 600  # quality gate: minimum instruction length
    max_document_words: int = 12000  # compact standard task instructions
    use_llm_ability_outline: bool = True  # P1: LLM capability outline (else module-path grouping)
    use_llm_critic: bool = True  # P3: LLM critic feedback (else rule-based coverage only)


@dataclass(frozen=True)
class EnvBuilderConfig:
    builder: str = "measured"  # "measured"|"docker" (forward always verifies)
    unit_test_pass_rate_min: float = 0.90  # repo selection gate
    coverage_min: float = 0.50
    min_measured_tests: int = 20  # runtime-collected tests; static discovery is diagnostic only
    max_measured_tests: int = 500  # bound the standard reconstruction test surface
    block_network: bool = True
    blocked_commands: list[str] = field(
        default_factory=lambda: ["pip", "git", "curl", "wget", "clone"]
    )
    base_image: str | None = None
    build_images: bool = False  # actually build inference/eval images during create
    final_image_golden_pass_rate_min: float = 0.90  # closed-book golden gate (build_images)
    repair_agent: bool = True
    repair_attempts: int = 2
    repair_timeout_seconds: int = 300
    recipe_cache_dir: Path = Path(".programgen/environment-recipes")


@dataclass(frozen=True)
class CreateConfig:
    repo: str
    export_org: str = "programgen"
    export_license: str = "NOASSERTION"
    output: Path = Path("tasks")
    output_format: str = "programbench-native"
    mode: str = "reverse"
    native_output: Path = Path("tasks-programbench-native")
    sync_programbench: bool = False
    programbench_dir: Path | None = None
    ref: str | None = None
    binary: str | None = None
    executable: Path | None = None
    state_dir: Path = Path(".programgen")
    force: bool = False
    keep_workdir: bool = False
    allow_trivial: bool = False
    dry_run: bool = False
    resume: bool = False
    verbose: bool = False
    agent: AgentConfig = field(default_factory=AgentConfig)
    tests: TestConfig = field(default_factory=TestConfig)
    docs: DocsConfig = field(default_factory=DocsConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    forward_docs: ForwardDocsConfig = field(default_factory=ForwardDocsConfig)
    env: EnvBuilderConfig = field(default_factory=EnvBuilderConfig)
    precheck_artifact: Path | None = None
    max_repair_attempts: int = 2
    publish_rejected: bool = True


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str
    url: str
    requested_ref: str | None
    commit: str
    default_branch: str | None = None
    execution_scope: str = ""

    @property
    def slug(self) -> str:
        return f"{self.owner}__{self.name}"

    @property
    def commit7(self) -> str:
        return self.commit[:7]

    @property
    def instance_id(self) -> str:
        return f"{self.slug}.{self.commit7}"

    @property
    def docker_name(self) -> str:
        name = self.instance_id.replace("__", "_1776_")
        return f"{name}-{self.execution_scope}" if self.execution_scope else name


@dataclass
class ProjectProfile:
    language: str = "unknown"
    build_system: str = "unknown"
    docs: list[Path] = field(default_factory=list)
    candidate_binaries: list[str] = field(default_factory=list)
    difficulty: str = "unrated"
    reasons: list[str] = field(default_factory=list)
    source_files: int = 0
    code_lines: int = 0
    max_depth: int = 0
    risk_flags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReferenceBuild:
    executable: Path
    sha256: str
    build_script: str
    binary_name: str
    source: str = "built"
    runtime_dependencies: list[str] = field(default_factory=list)
    build_manifest: dict = field(default_factory=dict)


@dataclass(frozen=True)
class StaticResult:
    """Mode-independent repository facts produced once per resolved commit."""

    ref: RepoRef
    repo_path: Path
    profile: ProjectProfile
    runtime_manifest: dict[str, Any]
    work_dir: Path
    candidate: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1


@dataclass(frozen=True)
class BuildabilityResult:
    """The independent buildability decision for one mode."""

    static: StaticResult
    mode: str
    status: str
    artifacts: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    failure_kind: str | None = None
    retryable: bool = False

    @property
    def accepted(self) -> bool:
        return self.status == "passed"


@dataclass(frozen=True)
class PromotionResult:
    """Generated, not-yet-published artifacts for one mode."""

    buildability: BuildabilityResult
    reference: Any
    tests: Any
    spec: Any
    environment: Any
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def mode(self) -> str:
        return self.buildability.mode


@dataclass(frozen=True)
class QualityDecision:
    """A mode policy decision: accepted, repairable, or terminal."""

    status: str
    report: dict[str, Any] = field(default_factory=dict)
    feedback: tuple[str, ...] = ()
    attempt: int = 0

    def __post_init__(self) -> None:
        if self.status not in {"accepted", "repairable", "terminal"}:
            raise ValueError(f"unsupported quality status: {self.status}")

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


@dataclass(frozen=True)
class PublishedTask:
    """The final path and evidence returned by a mode output writer."""

    mode: str
    task_dir: Path
    quality: QualityDecision
    metadata: dict[str, Any] = field(default_factory=dict)

    def record(self) -> dict[str, Any]:
        return {
            "task_id": self.task_dir.name,
            "mode": self.mode,
            "task_dir": str(self.task_dir),
            "status": "promoted" if self.quality.accepted else "rejected",
            "quality": self.quality.report,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class ObservedCommand:
    name: str
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class RepoEnv:
    """An executable environment where the repo's own tests can run."""

    image_tag: str
    workdir: str
    test_command: list[str]
    repo: str
    commit: str
    language: str = "unknown"
    user: str = "root"
    runtime_dependencies: list[str] = field(default_factory=list)
    pypi_name: str | None = None
    provision_command: list[str] = field(default_factory=list)
    runtime_manifest: dict = field(default_factory=dict)
    built: bool = False  # whether image_tag was actually built (vs. spec-only)
    environment_recipe: dict = field(default_factory=dict)


@dataclass
class ComponentProfile:
    """A source unit classified by how the test suite reaches it."""

    name: str
    import_path: str
    classification: str  # "direct" | "core-indirect" | "non-core-indirect"
    public_api: list[str] = field(default_factory=list)  # signatures
    io_behavior: str = ""
    reached_by: list[str] = field(default_factory=list)  # test ids / trace edges
    metadata: dict = field(default_factory=dict)  # kind/params/returns/raises (forward)


@dataclass
class CapabilityDoc:
    capability: str
    components: list[str] = field(default_factory=list)
    draft: str = ""
    critic_notes: str = ""
    final: str = ""
    coverage_ok: bool = False
    description: str = ""  # 1-2 sentence capability description from the outline


@dataclass
class ForwardInstance:
    """Forward instance record."""

    instance_id: str
    document: str
    pypi_name: str | None
    image_url: str
    user: str
    repo: str
    workdir: str
    unit_test: list[str]
    test_patch: str
    test_binary_files: list[str]
    difficulty: str
    test_files: list[str] = field(default_factory=list)  # test file paths
    passed_ptp: list[str] = field(default_factory=list)  # pytest node ids that must pass


LANGUAGE_CANONICAL = {
    "python": "Python",
    "py": "Python",
    "rust": "Rust",
    "go": "Go",
    "golang": "Go",
    "c": "C",
    "c++": "C++",
    "cpp": "C++",
    "javascript": "JavaScript",
    "js": "JavaScript",
    "typescript": "TypeScript",
    "ts": "TypeScript",
}


def _canonical_language_name(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == "cpp":
        return "C++"
    return LANGUAGE_CANONICAL.get(text, str(value or "").strip())


@dataclass(frozen=True)
class SearchConfig:
    query: str
    output: Path = Path("candidates.jsonl")
    limit: int = 20
    language: str | None = None
    token_file: Path | None = None
    api_base: str = "https://api.github.com"


@dataclass(frozen=True)
class ProduceConfig:
    candidates: Path | None = None
    output: Path = Path("tasks")
    promoted: Path = Path("promoted.jsonl")
    work_dir: Path = Path(".programgen/produce")
    mode: str = "forward"
    workers: int = 2
    resume: bool = True
    create: CreateConfig | None = None
    create_configs: dict[str, CreateConfig] = field(default_factory=dict)
    modes: tuple[str, ...] = ()
    hf_inventory: dict[str, Any] = field(default_factory=dict)
    journal: Path | None = None

    @property
    def result_journal(self) -> Path:
        # The old Python API used `promoted` for the complete result journal.
        # CLI configs now keep that journal in work_dir and publish successes only.
        return self.journal or self.promoted

    def __post_init__(self):
        if self.workers < 1:
            raise ValueError("workers must be positive")
