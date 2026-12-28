"""The complete v1 wire vocabulary, shared with the collector. No free text."""

PIPELINES = (
    "pr_diff",
    "pr_runtime",
    "commit_runtime",
    "code_instruct",
    "equivalence_tests",
    "cve_patches",
    "trajectory_to_env",
    "swe_smith",
    "swe_gen",
    "swe_next",
    "r2e",
    "r2e_gym",
    "cli_gym",
    "endless_terminals",
    "scaler",
    "swe_flow",
    "skill2env",
    "seta_seed2synth",
    "seta_evol",
    "tmax",
    "terminalworld",
    "dataarc",
    "programgen",
    "frontiersmith",
    "codemidas",
    "tasksmith",
    "tasksmith_batch",
)
TOOLS = ("validate", "quality", "bootstrap", "push")
COUNTS = ("0", "1", "2-5", "6-20", "21-100", "101+", "unknown")
DURATIONS = ("<10s", "10-59s", "1-9m", "10-59m", "1h+")
FIELDS = {
    "operation": PIPELINES + TOOLS,
    "interface": ("cli", "python"),
    "release": ("0.9.9", "0.10.0", "0.10.1", "other"),
    "python": ("3.12", "3.13", "3.14", "other"),
    "platform": ("linux", "macos", "windows", "other"),
    "source": (
        "repository",
        "pr",
        "task",
        "seeds",
        "skills",
        "recording",
        "trajectory",
        "family",
        "unknown",
    ),
    "backend": ("modal", "daytona", "hf-jobs", "local", "e2b", "runloop", "unknown"),
    "compute": ("cpu", "gpu", "unknown"),
    "author": ("pi", "opencode", "unknown"),
    "top_skip": (
        "no_test_patch",
        "no_fail_to_pass",
        "diff_fetch_failed",
        "empty_source_patch",
        "empty_diff",
        "too_many_files",
        "other",
        "unknown",
    ),
    "outcome": ("emitted", "empty", "completed", "nonzero", "error", "cancelled"),
    "duration": DURATIONS,
    "candidates": COUNTS,
    "outputs": COUNTS,
    "yield_band": ("zero", "under_25", "25_to_49", "50_to_74", "75_to_99", "all", "unknown"),
}
MAX_BYTES = 512


def valid(event: object) -> bool:
    """Reject, rather than retain or echo, unknown keys, types and values."""
    if not (
        type(event) is dict
        and event.keys() == FIELDS.keys()
        and all(
            type(event[key]) is str and event[key] in choices for key, choices in FIELDS.items()
        )
    ):
        return False
    if event["outcome"] in ("emitted", "empty"):
        return (
            event["operation"] in PIPELINES
            and event["outputs"] != "unknown"
            and (event["outcome"] == "empty") == (event["outputs"] == "0")
        )
    return all(
        event[key] == "unknown" for key in ("candidates", "outputs", "yield_band", "top_skip")
    )
