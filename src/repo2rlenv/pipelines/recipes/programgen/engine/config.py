# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
from __future__ import annotations

"""Create configuration parsing and agent provenance. No execution side effects."""

import math  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402

# ---- config.py ----
import tomllib  # noqa: E402
import warnings  # noqa: E402
from dataclasses import replace  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from repo2rlenv.pipelines.recipes.programgen.engine.models import (  # noqa: E402
    AgentConfig,
    CreateConfig,
    DocsConfig,
    EnvBuilderConfig,
    ForwardDocsConfig,
    ProduceConfig,
    RuntimeConfig,
    SearchConfig,
    TestConfig,
)
from repo2rlenv.pipelines.recipes.programgen.engine.resources import configured_resource_path  # noqa: E402


def agent_provenance(config: AgentConfig) -> dict[str, Any]:
    provider = str(config.provider or "claude").strip().lower()
    backend = str(config.backend or "local").strip().lower().replace("_", "-")
    endpoint = config.api_base_url or os.getenv("ANTHROPIC_BASE_URL")
    direct = (
        bool(endpoint)
        and bool(str(config.model or "").strip())
        and not str(config.model).strip().lower().startswith(("claude-", "sonnet", "opus", "haiku"))
    )
    return {
        "provider": provider,
        "model": config.model,
        "backend": backend,
        "runner": "direct-messages" if direct or provider == "plugin:repo2rlenv" else "sdk",
        "api_profile": "anthropic-messages",
    }


def public_agent_metadata(record: dict) -> dict:
    """Extract publishable agent and health fields, including from saved runs."""
    result = {}
    for section, fields in (
        ("agent_provenance", ("provider", "model", "backend", "runner", "api_profile")),
        ("sdk_health_check", ("passed", "skipped", "model")),
    ):
        value = record.get(section)
        if isinstance(value, dict):
            result[section] = {
                key: value[key]
                for key in fields
                if key in value
                and isinstance(value[key], bool if key in ("passed", "skipped") else str)
            }
        elif section in record:
            result[section] = None
    return result


DEFAULT_CONFIG_FILES = (
    Path("programgen.toml"),
    Path(".programgen/config.toml"),
)

_CONFIG_KEYS = {
    "create": "allow_trivial binary dry_run executable force keep_workdir max_repair_attempts mode native_output output output_format programbench_dir publish_rejected ref repo resume state_dir sync_programbench verbose",
    "agent": "api_base_url api_key auth_scheme auth_token_env http_user_agent thinking_budget_tokens max_turns model provenance_label provider run_agent timeout_seconds",
    "tests": "artifact_root coverage_target include_existing_tests max_iters max_tests min_agent_tests min_coverage_categories min_tests official_tests_base_url programbench_tests_dir prompt_template require_agent_tests sdk_health_check semantic_review source strict_assertions test_max_turns test_timeout_seconds validate_dummy",
    "docs": (
        "asset_policy clean_docs capability_workers critic_max_turns critic_model "
        "divide_conquer_iters max_capabilities max_document_words min_document_words "
        "repair_max_turns require_core_indirect_coverage use_agent use_llm_ability_outline use_llm_critic"
    ),
    "env": "base_image block_network blocked_commands build_images builder coverage_min final_image_golden_pass_rate_min max_measured_tests min_measured_tests unit_test_pass_rate_min repair_agent repair_attempts repair_timeout_seconds recipe_cache_dir",
    "runtime": "backend builder_image cpu_limit cpu_request install_system_packages memory_limit memory_request network push_image state_dir timeout_seconds",
    "runtime_matrix": "go node python rust java toolchain_root",
    "agent_backend": "api_key api_profile auth_scheme auth_token_env base_url http_user_agent litellm_base_url local_repo_path mode mount_repo_path thinking_budget_tokens",
    "search": "query output limit language token_file api_base",
    "produce": "candidates output promoted work_dir create_config create_configs mode modes workers resume",
    "production": "work_dir modes resume preserve_existing on_existing_overage",
    "mining": "enabled candidate_inventory hf_inventory",
    "promote": "output output_format native_output build_concurrency promote_concurrency dynamic_concurrency max_build_concurrency max_promote_concurrency progress_interval_seconds progress_stdout progress_jsonl retry_failed",
    "retention": "cleanup_promoted_state cleanup_terminal_failed_state cleanup_failed_output cleanup_agent_runs cleanup_docker_task_images min_free_disk_gib",
}


def _validate_config_keys(data: dict[str, Any]) -> None:
    for name in data:
        if name not in _CONFIG_KEYS:
            raise ValueError(f"unsupported configuration table [{name}]")
        unknown = set(_table(data, name)) - set(_CONFIG_KEYS[name].split())
        if unknown:
            raise ValueError(
                f"unsupported configuration fields in [{name}]: {', '.join(sorted(unknown))}"
            )
    _validate_scalar_values(data)
    profile = _table(data, "agent_backend").get("api_profile", "anthropic-messages")
    if profile != "anthropic-messages":
        raise ValueError("agent_backend.api_profile must be 'anthropic-messages'")
    runtime = _table(data, "runtime")
    if runtime.get("push_image", False) is not False:
        raise ValueError("runtime.push_image must be false for local Docker execution")
    requests = set(runtime) & {"cpu_request", "memory_request"}
    if requests:
        warnings.warn(
            "Local Docker uses cpu_limit/memory_limit; ignored legacy scheduler requests: "
            + ", ".join(sorted(requests)),
            UserWarning,
            stacklevel=2,
        )
    retired = set(_table(data, "agent_backend")) & {"local_repo_path", "mount_repo_path"}
    if retired:
        warnings.warn(
            "Local agents use task paths directly; ignored legacy path mappings: "
            + ", ".join(sorted(retired)),
            UserWarning,
            stacklevel=2,
        )
    if _table(data, "create").get("sync_programbench"):
        warnings.warn(
            "Automatic ProgramBench checkout synchronization was removed; use the native output directly.",
            UserWarning,
            stacklevel=2,
        )


def _validate_scalar_values(data: dict[str, Any]) -> None:
    """Reject coercions before constructing effective configuration objects."""
    from repo2rlenv.pipelines.recipes.programgen.engine.execution.runtime import (
        docker_cpu_quota_from_k8s,
        docker_memory_from_k8s,
    )

    booleans = set(
        [
            "allow_trivial",
            "dry_run",
            "force",
            "keep_workdir",
            "publish_rejected",
            "resume",
            "sync_programbench",
            "verbose",
            "run_agent",
            "validate_dummy",
            "strict_assertions",
            "include_existing_tests",
            "require_agent_tests",
            "sdk_health_check",
            "semantic_review",
            "clean_docs",
            "install_system_packages",
            "push_image",
            "use_agent",
            "require_core_indirect_coverage",
            "use_llm_ability_outline",
            "use_llm_critic",
            "block_network",
            "build_images",
            "repair_agent",
            "enabled",
            "dynamic_concurrency",
            "progress_stdout",
            "retry_failed",
            "preserve_existing",
            "cleanup_promoted_state",
            "cleanup_terminal_failed_state",
            "cleanup_failed_output",
            "cleanup_agent_runs",
            "cleanup_docker_task_images",
        ]
    )
    positive = set(
        [
            "timeout_seconds",
            "max_turns",
            "max_iters",
            "min_tests",
            "min_agent_tests",
            "max_tests",
            "test_timeout_seconds",
            "test_max_turns",
            "min_coverage_categories",
            "capability_workers",
            "max_capabilities",
            "critic_max_turns",
            "repair_max_turns",
            "min_document_words",
            "max_document_words",
            "min_measured_tests",
            "repair_timeout_seconds",
            "workers",
            "limit",
            "build_concurrency",
            "promote_concurrency",
            "max_build_concurrency",
            "max_promote_concurrency",
            "progress_interval_seconds",
        ]
    )
    nonnegative = set(
        [
            "max_repair_attempts",
            "thinking_budget_tokens",
            "divide_conquer_iters",
            "max_measured_tests",
            "repair_attempts",
        ]
    )
    fractions = set(
        [
            "coverage_target",
            "unit_test_pass_rate_min",
            "coverage_min",
            "final_image_golden_pass_rate_min",
        ]
    )
    # Zero explicitly disables the specification cap; it is not a timeout.
    positive.discard("max_document_words")
    nonnegative.add("max_document_words")
    for table, fields in data.items():
        for key, value in fields.items():
            field = f"{table}.{key}"
            if key in booleans and type(value) is not bool:
                raise ValueError(f"{field} must be a TOML boolean (true or false, without quotes)")
            if key in positive | nonnegative:
                minimum = 1 if key in positive else 0
                if type(value) is not int or value < minimum:
                    raise ValueError(f"{field} must be an integer >= {minimum}")
            if key in fractions:  # noqa: SIM102
                if (
                    type(value) not in (float, int)
                    or not math.isfinite(value)
                    or not 0 <= value <= 1
                ):
                    raise ValueError(f"{field} must be a number between 0 and 1")
            if key in {"cpu_limit", "cpu_request", "min_free_disk_gib"}:
                try:
                    numeric = (
                        float(value[:-1]) / 1000
                        if isinstance(value, str)
                        and value.endswith("m")
                        and key != "min_free_disk_gib"
                        else float(value)
                    )
                except (ValueError, TypeError):
                    numeric = float("nan")
                if type(value) is bool or not math.isfinite(numeric) or numeric <= 0:
                    raise ValueError(f"{field} must be a positive number")
                if key == "cpu_limit" and not docker_cpu_quota_from_k8s(value):
                    raise ValueError(f"{field} is below the supported CPU quota resolution")
            if key in {"memory_limit", "memory_request"}:
                try:
                    size = docker_memory_from_k8s(value)
                    match = re.fullmatch(r"([0-9.]+)([kmgt]?)", size or "")
                    number = (
                        float(match[1]) * 1024 ** ("kmgt".index(match[2]) + 1 if match[2] else 0)
                        if match
                        else 0
                    )
                except (ValueError, OverflowError):
                    number = 0
                if not math.isfinite(number) or number <= 0:
                    raise ValueError(f"{field} must be a positive memory size, for example '4g'")
                if key == "memory_limit" and number < 6 * 1024**2:
                    raise ValueError(f"{field} must be at least Docker's minimum of 6Mi")
    for table, lower, upper in (
        ("env", "min_measured_tests", "max_measured_tests"),
        ("docs", "min_document_words", "max_document_words"),
        ("tests", "min_tests", "max_tests"),
    ):
        values = _table(data, table)
        if values.get(upper) and lower in values and values[upper] < values[lower]:
            raise ValueError(f"{table}.{upper} must be >= {table}.{lower}")
    if _table(data, "search").get("limit", 20) > 100:
        raise ValueError("search.limit must be <= 100")


def load_create_config(
    *,
    repo: str | None = None,
    output: Path | None = None,
    config_path: Path | None = None,
    ref: str | None = None,
    binary: str | None = None,
    executable: Path | None = None,
    output_format: str | None = None,
    native_output: Path | None = None,
    mode: str | None = None,
    sync_programbench: bool = False,
    programbench_dir: Path | None = None,
    min_tests: int | None = None,
    no_agent: bool = False,
    force: bool = False,
    resume: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
) -> CreateConfig:
    data = _load_config_file(config_path)
    _validate_config_keys(data)
    create = _table(data, "create")
    agent = _table(data, "agent")
    agent_backend = _table(data, "agent_backend")
    tests = _table(data, "tests")
    docs = _table(data, "docs")
    runtime = _table(data, "runtime")
    runtime_matrix = _table(data, "runtime_matrix")
    env = _table(data, "env")
    resolved_mode = _normalize_mode(mode or _get("mode", create, default="reverse"))
    reverse = resolved_mode == "reverse"

    resolved_repo = repo or _get("repo", create, default=None)
    if not resolved_repo:
        raise ValueError("programgen create requires --repo or [create].repo in the config file")
    resolved_dry_run = dry_run or bool(_get("dry_run", create, default=False))
    resolved_resume = resume or bool(_get("resume", create, default=False))
    resolved_verbose = verbose or bool(_get("verbose", create, default=False))
    state_dir = Path(_get("state_dir", runtime, create, default=".programgen"))
    min_measured_tests = max(1, int(_get("min_measured_tests", env, default=20)))
    # The measured-test budget is meant to be raised by hand as models improve,
    # so the knob has to read literally: 0 switches the cap off, N is the cap.
    # Lifting a written 0 to the floor would narrow every suite to that floor.
    raw_max_measured_tests = int(_get("max_measured_tests", env, default=500))
    max_measured_tests = (
        max(raw_max_measured_tests, min_measured_tests) if raw_max_measured_tests > 0 else 0
    )
    resolved_max_repair_attempts = max(
        0,
        int(_get("max_repair_attempts", create, default=1)),
    )
    return CreateConfig(
        repo=str(resolved_repo),
        output=output or Path(_get("output", create, default="tasks")),
        output_format=_normalize_output_format(
            output_format or _get("output_format", create, default="harbor")
        ),
        mode=resolved_mode,
        native_output=native_output
        or Path(_get("native_output", create, default="tasks-programbench-native")),
        sync_programbench=sync_programbench
        or bool(_get("sync_programbench", create, default=False)),
        programbench_dir=programbench_dir
        or _optional_path(_get("programbench_dir", create, default=None)),
        ref=ref or _get("ref", create, default=None),
        binary=binary or _get("binary", create, default=None),
        executable=executable or _optional_path(_get("executable", create, default=None)),
        state_dir=state_dir,
        force=force or bool(_get("force", create, default=False)),
        keep_workdir=bool(_get("keep_workdir", create, default=False)),
        allow_trivial=bool(_get("allow_trivial", create, default=False)),
        dry_run=resolved_dry_run,
        resume=resolved_resume,
        verbose=resolved_verbose,
        max_repair_attempts=resolved_max_repair_attempts,
        publish_rejected=bool(_get("publish_rejected", create, default=False)),
        agent=AgentConfig(
            run_agent=bool(_get("run_agent", agent, default=True))
            and not resolved_dry_run
            and not no_agent,
            model=str(_get("model", agent, default="claude-sonnet-4-6")),
            provider=str(_get("provider", agent, default="claude")),
            provenance_label=_optional_str(_get("provenance_label", agent, default=None)),
            # Preserve the historical backend-table precedence for local
            # endpoint/auth settings; new configurations can use [agent] alone.
            api_base_url=_optional_str(
                _get(
                    "base_url",
                    agent_backend,
                    default=_get(
                        "litellm_base_url",
                        agent_backend,
                        default=_get("api_base_url", agent, default=None),
                    ),
                )
            ),
            api_key=_optional_str(
                _get(
                    "api_key",
                    agent_backend,
                    default=_get("api_key", agent, default=None),
                )
            ),
            timeout_seconds=int(_get("timeout_seconds", agent, default=5400)),
            max_turns=int(_get("max_turns", agent, default=80)),
            backend=_normalize_agent_backend(_get("mode", agent_backend, default="local")),
            auth_scheme=str(_get("auth_scheme", agent_backend, agent, default="x-api-key")),
            auth_token_env=_optional_str(
                _get("auth_token_env", agent_backend, agent, default=None)
            ),
            thinking_budget_tokens=_optional_int(
                _get("thinking_budget_tokens", agent_backend, agent, default=None)
            ),
            http_user_agent=_optional_str(
                _get("http_user_agent", agent_backend, agent, default=None)
            ),
        ),
        tests=TestConfig(
            source=_normalize_test_source(
                _get("source", tests, default="agent" if reverse else "repo")
            ),
            max_iters=int(_get("max_iters", tests, default=4)),
            coverage_target=float(_get("coverage_target", tests, default=0.6)),
            validate_dummy=bool(_get("validate_dummy", tests, default=reverse)),
            strict_assertions=bool(_get("strict_assertions", tests, default=reverse)),
            min_tests=min_tests
            if min_tests is not None
            else _optional_int(_get("min_tests", tests, default=200 if reverse else None)),
            min_agent_tests=_optional_int(
                _get("min_agent_tests", tests, default=200 if reverse else None)
            ),
            max_tests=_optional_int(_get("max_tests", tests, default=None)),
            include_existing_tests=bool(_get("include_existing_tests", tests, default=True)),
            programbench_tests_dir=_optional_path(
                _get("programbench_tests_dir", tests, default=None)
            ),
            official_tests_base_url=_get("official_tests_base_url", tests, default=None),
            require_agent_tests=bool(_get("require_agent_tests", tests, default=reverse)),
            sdk_health_check=bool(_get("sdk_health_check", tests, default=True)),
            semantic_review=bool(_get("semantic_review", tests, default=False)),
            test_timeout_seconds=_optional_int(
                _get(
                    "test_timeout_seconds",
                    tests,
                    default=5400 if reverse and "timeout_seconds" not in agent else None,
                )
            ),
            test_max_turns=_optional_int(_get("test_max_turns", tests, default=None)),
            min_coverage_categories=int(
                _get("min_coverage_categories", tests, default=8 if reverse else 4)
            ),
            artifact_root=_optional_str(_get("artifact_root", tests, default=None)),
            prompt_template=_optional_str(_get("prompt_template", tests, default=None)),
        ),
        docs=DocsConfig(
            clean_docs=bool(_get("clean_docs", docs, default=True)),
            asset_policy=str(_get("asset_policy", docs, default="auto")),
        ),
        runtime=RuntimeConfig(
            network=str(_get("network", runtime, default="build-only")),
            backend=_normalize_runtime_backend(_get("backend", runtime, default="docker")),
            builder_image=str(
                _get("builder_image", runtime, default=RuntimeConfig().builder_image)
            ),
            install_system_packages=bool(_get("install_system_packages", runtime, default=False)),
            toolchain_root=Path(
                str(
                    _get(
                        "toolchain_root",
                        runtime_matrix,
                        default=".programgen/toolchains",
                    )
                )
            ),
            python_versions=tuple(
                str(item)
                for item in _get(
                    "python",
                    runtime_matrix,
                    default=["3.10", "3.11", "3.12", "3.13"],
                )
            ),
            node_versions=tuple(
                str(item) for item in _get("node", runtime_matrix, default=["20", "18", "22"])
            ),
            rust_toolchain=str(_get("rust", runtime_matrix, default="stable")),
            go_toolchain=str(_get("go", runtime_matrix, default="auto")),
            java_versions=tuple(
                str(value)
                for value in _get("java", runtime_matrix, default=["17", "21", "11", "8"])
            ),
            timeout_seconds=int(_get("timeout_seconds", runtime, default=3600)),
            cpu_limit=str(_get("cpu_limit", runtime, default="4")),
            memory_limit=str(_get("memory_limit", runtime, default="16Gi")),
        ),
        forward_docs=ForwardDocsConfig(
            use_agent=bool(_get("use_agent", docs, default=True)),
            divide_conquer_iters=int(_get("divide_conquer_iters", docs, default=1)),
            capability_workers=max(1, int(_get("capability_workers", docs, default=4))),
            max_capabilities=int(_get("max_capabilities", docs, default=12)),
            require_core_indirect_coverage=bool(
                _get("require_core_indirect_coverage", docs, default=True)
            ),
            critic_model=_get("critic_model", docs, default=None),
            critic_max_turns=max(1, int(_get("critic_max_turns", docs, default=20))),
            repair_max_turns=max(1, int(_get("repair_max_turns", docs, default=12))),
            min_document_words=int(_get("min_document_words", docs, default=600)),
            # Zero is an explicit operator setting meaning "no upper bound";
            # do not silently replace it with the minimum document size.  A
            # positive cap remains at least the configured quality floor.
            max_document_words=(lambda raw, minimum: 0 if raw == 0 else max(raw, minimum))(
                int(_get("max_document_words", docs, default=12000)),
                int(_get("min_document_words", docs, default=600)),
            ),
            use_llm_ability_outline=bool(_get("use_llm_ability_outline", docs, default=True)),
            use_llm_critic=bool(_get("use_llm_critic", docs, default=True)),
        ),
        env=EnvBuilderConfig(
            builder=str(_get("builder", env, default="auto" if reverse else "measured")),
            unit_test_pass_rate_min=float(_get("unit_test_pass_rate_min", env, default=0.90)),
            coverage_min=float(_get("coverage_min", env, default=0.50)),
            min_measured_tests=min_measured_tests,
            max_measured_tests=max_measured_tests,
            block_network=bool(_get("block_network", env, default=True)),
            blocked_commands=list(
                _get(
                    "blocked_commands",
                    env,
                    default=["pip", "git", "curl", "wget", "clone"],
                )
            ),
            base_image=_get("base_image", env, default=None),
            build_images=bool(_get("build_images", env, default=not reverse)),
            final_image_golden_pass_rate_min=float(
                _get("final_image_golden_pass_rate_min", env, default=0.90)
            ),
            repair_agent=bool(_get("repair_agent", env, default=True)),
            repair_attempts=int(_get("repair_attempts", env, default=2)),
            repair_timeout_seconds=int(_get("repair_timeout_seconds", env, default=300)),
            recipe_cache_dir=Path(
                _get("recipe_cache_dir", env, default=".programgen/environment-recipes")
            ),
        ),
    )


def _load_config_file(config_path: Path | None) -> dict[str, Any]:
    if config_path is not None and not config_path.is_file():
        raise FileNotFoundError(config_path)
    candidates = [config_path] if config_path else list(DEFAULT_CONFIG_FILES)
    for path in candidates:
        if path and path.exists():
            with path.open("rb") as f:
                return tomllib.load(f)
    return {}


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"[{key}] must be a table")
    return value


def _get(key: str, *tables: dict[str, Any], default: Any) -> Any:
    for table in tables:
        if key in table:
            return table[key]
    return default


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _optional_path(value: Any) -> Path | None:
    return None if value is None else configured_resource_path(value)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _normalize_test_source(value: Any) -> str:
    source = str(value).strip().lower().replace("-", "_")
    if source == "programbench":
        return "programbench_replay"
    return source


def _normalize_output_format(value: Any) -> str:
    output_format = str(value).strip().lower().replace("_", "-")
    allowed = {"programbench-native", "harbor", "both"}
    if output_format not in allowed:
        raise ValueError(f"output_format must be one of {sorted(allowed)}, got {value!r}")
    return output_format


def _normalize_mode(value: Any) -> str:
    mode = str(value).strip().lower()
    if mode not in {"reverse", "forward"}:
        raise ValueError(f"unsupported task mode: {value!r}")
    return mode


def _normalize_runtime_backend(value: Any) -> str:
    from repo2rlenv.pipelines.recipes.programgen.engine.execution import normalize_execution_backend

    return normalize_execution_backend(str(value))


def _normalize_agent_backend(value: Any) -> str:
    backend = str(value).strip().lower().replace("_", "-")
    allowed = {"local"}
    if backend not in allowed:
        raise ValueError(f"agent_backend.mode must be one of {sorted(allowed)}, got {value!r}")
    return backend


def normalize_mode(value: Any) -> str:
    """Return a canonical mode name; benchmark names are not mode aliases."""
    return _normalize_mode(value)


def load_search_config(config_path: Path, *, token_file: Path | None = None) -> SearchConfig:
    data = _load_config_file(config_path)
    _validate_config_keys(data)
    search = _table(data, "search")
    if not search.get("query"):
        raise ValueError("search requires [search].query")
    base = config_path.resolve().parent
    return SearchConfig(
        query=str(search["query"]),
        output=_relative_path(search.get("output", "candidates.jsonl"), base),
        limit=max(1, min(100, int(search.get("limit", 20)))),
        language=_optional_str(search.get("language")),
        token_file=_relative_path(token_file or search["token_file"], base)
        if token_file or search.get("token_file")
        else None,
        api_base=str(search.get("api_base", "https://api.github.com")).rstrip("/"),
    )


def _relative_path(value: Any, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _legacy_produce_options(data: dict[str, Any], production: dict[str, Any]):
    """Keep retired orchestration settings and HF-input compatibility together."""
    mining = _table(data, "mining")
    promote = _table(data, "promote")
    candidates = production.get("candidates") or mining.get("candidate_inventory")
    hf = _table(mining, "hf_inventory")
    unknown_hf = set(hf) - {
        "repo_id",
        "version",
        "revision",
        "token_env",
        "token",
        "modes",
        "shard_ids",
    }
    if unknown_hf:
        raise ValueError(f"unsupported [mining.hf_inventory] fields: {sorted(unknown_hf)}")
    if mining.get("enabled"):
        raise ValueError("inline mining is unsupported; run programgen search before produce")
    if promote.get("dynamic_concurrency"):
        raise ValueError("dynamic concurrency is unsupported; set [produce].workers")
    retired = [f"promote.{key}" for key in promote if key.startswith("progress_")]
    retired += [f"retention.{key}" for key in _table(data, "retention")]
    retired += [
        f"production.{key}"
        for key in ("preserve_existing", "on_existing_overage")
        if key in production
    ]
    if "retry_failed" in promote:
        retired.append("promote.retry_failed")
    if retired:
        warnings.warn(
            "Legacy orchestration settings are not applied by local produce: "
            + ", ".join(retired)
            + ". Resume verifies published payloads and retries unsuccessful candidates; state is retained.",
            UserWarning,
            stacklevel=2,
        )
    bounds = [
        int(promote[key])
        for key in (
            "build_concurrency",
            "promote_concurrency",
            "max_build_concurrency",
            "max_promote_concurrency",
        )
        if key in promote
    ]
    return candidates, hf, promote, bounds


def load_produce_config(config_path: Path) -> ProduceConfig:
    data = _load_config_file(config_path)
    _validate_config_keys(data)
    modern = "produce" in data
    production = _table(data, "produce" if modern else "production")
    base = config_path.resolve().parent if modern else Path.cwd()
    candidates, hf, promote, legacy_bounds = _legacy_produce_options(data, production)
    if not candidates and not hf:
        raise ValueError("produce requires candidates or [mining.hf_inventory]")
    modes = tuple(_normalize_mode(m) for m in production.get("modes", ()))
    preset_paths = production.get("create_configs", {})
    if not isinstance(preset_paths, dict):
        raise ValueError("[produce].create_configs must map each mode to a preset path")
    if preset_paths and production.get("create_config"):
        raise ValueError("use create_config for one mode or create_configs for per-mode presets")
    presets = {}
    for key, value in preset_paths.items():
        normalized = _normalize_mode(key)
        if normalized in presets:
            raise ValueError(f"duplicate create_configs mode alias: {key}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"create_configs.{key} requires a preset path")
        preset_path = _relative_path(value, config_path.resolve().parent)
        preset = load_create_config(repo="inventory/candidate", config_path=preset_path)
        if preset.mode != normalized:
            raise ValueError(
                f"create_configs.{key}: {preset_path} declares mode {normalize_mode(preset.mode)}"
            )
        presets[normalized] = preset
    mode = _normalize_mode(
        production.get("mode")
        or (
            modes[0]
            if modes
            else _table(data, "create").get("mode") or next(iter(presets), "forward")
        )
    )
    create_path = (
        _relative_path(production["create_config"], config_path.resolve().parent)
        if production.get("create_config")
        else config_path
    )
    if presets:
        if mode not in presets:
            raise ValueError(
                f"missing create_configs preset for default mode {normalize_mode(mode)}"
            )
        create = presets[mode]
    else:
        create = load_create_config(
            repo="inventory/candidate",
            config_path=create_path,
            mode=None if production.get("create_config") else mode,
        )
        if create.mode != mode:
            raise ValueError(
                f"produce mode {normalize_mode(mode)} does not match create_config mode {normalize_mode(create.mode)}"
            )
        if modern and not production.get("create_config"):
            # A shared user file supplies credentials/model and optional overrides.
            # Each candidate still receives its own mode's quality defaults.
            presets = {
                name: load_create_config(
                    repo="inventory/candidate", config_path=config_path, mode=name
                )
                for name in ("reverse", "forward")
            }
    if promote.get("output_format"):
        create = replace(create, output_format=_normalize_output_format(promote["output_format"]))
    if promote.get("native_output"):
        create = replace(create, native_output=_relative_path(promote["native_output"], base))
    output = _relative_path(production.get("output", promote.get("output", create.output)), base)
    work = _relative_path(production.get("work_dir", ".programgen/produce"), base)
    workers = int(production.get("workers", min(legacy_bounds) if legacy_bounds else 2))
    if legacy_bounds:
        warnings.warn(
            f"Legacy build/promote concurrency is combined into one global workers={workers} limit.",
            UserWarning,
            stacklevel=2,
        )
    return ProduceConfig(
        candidates=_relative_path(candidates, base) if candidates else None,
        output=output,
        promoted=_relative_path(production["promoted"], base)
        if production.get("promoted")
        else output / "promoted.jsonl",
        journal=work / "results.jsonl",
        work_dir=work,
        mode=mode,
        modes=modes,
        workers=workers,
        resume=bool(production.get("resume", True)),
        create=replace(create, repo="", output=output, state_dir=work),
        create_configs={
            key: replace(value, repo="", output=output, state_dir=work)
            for key, value in presets.items()
        },
        hf_inventory=hf,
    )
