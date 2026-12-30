"""CLI entry point using the shared console and campaign ledger."""

from __future__ import annotations

import argparse
from pathlib import Path

from rich.table import Table
from rich.text import Text

from repo2rlenv.campaigns.budget import BudgetLedger
from repo2rlenv.quality.loop.models import LoopOptions, LoopResult
from repo2rlenv.spec.input import LLMSpec
from repo2rlenv.ui import console
from repo2rlenv.ui.errors import report_error


def model_spec(value: str) -> LLMSpec:
    provider, separator, model = value.partition("/")
    if not separator or not model or provider not in {"openai", "anthropic"}:
        raise argparse.ArgumentTypeError("Use openai/MODEL or anthropic/MODEL")
    return LLMSpec(provider=provider, model=model, timeout_sec=180)


def display(result: LoopResult):
    console.kv(
        {
            "status": result.status,
            "profile": result.profile,
            "task": result.task_path,
            "repairs": result.repairs,
            "accounted": "$" + result.accounted_usd,
            "reserved": "$" + result.reserved_usd,
        },
        title="Harbor quality review",
    )
    if result.review:
        table = Table("Criterion", "Status", "Score / 4", "Finding")
        for name in ("task", "verifier", "leakage"):
            item = getattr(result.review, name)
            table.add_row(name, item.status, str(item.score), Text(item.explanation))
        console.print(table)
    for reason in result.reasons:
        console.print(Text("• " + reason))


def execution_backend(
    task: Path, *, provider: str, wheel: Path | None, worker_receipt: Path | None
):
    """Select from the task's resources before any worker or model dispatch."""
    from repo2rlenv.quality.loop.artifacts import parse_task
    from repo2rlenv.quality.loop.native import validate_native_task

    config = parse_task(task).config
    environments = (config.environment, config.verifier.environment)
    if any(environment and environment.gpus for environment in environments):
        if provider != "modal":
            raise ValueError("GPU quality trials currently require --provider modal")
        if worker_receipt is not None:
            raise ValueError("Native GPU trials do not use --worker-receipt")
        validate_native_task(task)
        return "native-modal"
    if wheel is None:
        raise ValueError(
            "CPU --repair and --run-rollout require --runtime-wheel (build with uv build)"
        )
    return provider


def cmd_quality(args) -> int:
    from repo2rlenv.quality.loop.runner import QualityLoop

    try:
        if args.quality_action == "show":
            path = args.path / "result.json" if args.path.is_dir() else args.path
            result = LoopResult.model_validate_json(path.read_text())
        else:
            if args.env_file:
                from dotenv import load_dotenv

                if not args.env_file.is_file():
                    raise ValueError("--env-file must name an existing credentials file")
                load_dotenv(args.env_file, override=False)
            options = LoopOptions(**{key: getattr(args, key) for key in LoopOptions.model_fields})
            backend = None
            if options.repair or options.run_rollout:
                backend = execution_backend(
                    args.task,
                    provider=args.provider,
                    wheel=args.runtime_wheel,
                    worker_receipt=args.worker_receipt,
                )
            ledger = BudgetLedger(args.campaign / "budget.sqlite3")

            def on_event(event):
                if not args.json:
                    console.print(Text(f"[{event.stage}] {event.message}"))

            loop = QualityLoop(options, args.out, ledger, on_event=on_event)
            if backend == "native-modal":
                from repo2rlenv.quality.loop.native import NativeModalTrials

                loop.remote = NativeModalTrials(args.out, loop.budget, options)
            elif backend is not None:
                from repo2rlenv.quality.loop.remote import RemoteTrials

                loop.remote = RemoteTrials(
                    args.out,
                    loop.budget,
                    options,
                    wheel=args.runtime_wheel,
                    provider=args.provider,
                    worker_receipt=args.worker_receipt,
                    worker_reservation_usd=args.worker_reservation_usd,
                )
            result = loop.run(
                args.task,
                baseline=args.baseline,
                oracle=args.oracle,
                rollout=args.rollout,
                probes=args.probes,
                resume=args.resume,
            )
            # Worker cleanup retains its hold until campaign reconciliation.
            result = result.model_copy(update=loop.budget.totals())
            from repo2rlenv.execution.lifecycle import save_record

            save_record(args.out / "result.json", result.model_dump(mode="json"))
        if args.json:
            console.json(result.model_dump(mode="json"))
        else:
            display(result)
            if result.profile == "evidence-review-v2" and result.review is not None:
                from repo2rlenv.quality.reviewer.cli import display_findings

                display_findings(args.path if args.quality_action == "show" else args.out)
        return 0 if result.status in {"usable", "reviewed"} else 1
    except (ValueError, OSError, RuntimeError) as exc:
        return report_error(exc, json_output=args.json, verbose=getattr(args, "verbose", False))


def cmd_instruction_leaks(args: argparse.Namespace) -> int:
    from repo2rlenv.quality.instruction_leaks import leak_report

    try:
        report = leak_report(args.dataset, show_excerpts=args.show_excerpts)
    except (OSError, ValueError) as exc:
        console.json({"error": str(exc)})
        return 1
    console.json(report)
    return 1 if report["failed"] or report["incomplete"] else 0


def cmd_controls(args: argparse.Namespace) -> int:
    from repo2rlenv.quality.controls import control_report

    try:
        report = control_report(
            args.dataset, args.oracle, args.nop, extra=args.control, targets=args.target
        )
    except (OSError, ValueError) as exc:
        console.json({"error": str(exc)})
        return 1
    console.json(report)
    return 1 if report["failed"] else 0


def cmd_screen(args: argparse.Namespace) -> int:
    from repo2rlenv.quality.screen import screen_report

    try:
        report = screen_report(
            args.dataset,
            args.jobs,
            success_reward=args.success_reward,
            ignore_kwargs=frozenset(args.ignore_kwarg),
        )
    except (OSError, ValueError) as exc:
        console.json({"error": str(exc)})
        return 1
    console.json(report)
    return 0


def add_quality_parser(subparsers):
    parser = subparsers.add_parser(
        "quality", help="Review and repair a Harbor task using rollout evidence"
    )
    actions = parser.add_subparsers(dest="quality_action", required=True)
    from repo2rlenv.quality.reviewer.cli import add_reviewer_parsers

    leaks = actions.add_parser(
        "instruction-leaks",
        help="Report instructions that repeat the reference patch or hidden test names as JSON",
    )
    leaks.add_argument("dataset", type=Path)
    leaks.add_argument(
        "--show-excerpts",
        action="store_true",
        help="Include the matched text, which can reveal the reference patch or a hidden test",
    )
    leaks.set_defaults(func=cmd_instruction_leaks)

    controls = actions.add_parser(
        "controls", help="Check tasks against Harbor control jobs and emit JSON"
    )
    controls.add_argument("dataset", type=Path)
    controls.add_argument("--oracle", required=True, type=Path, help="Harbor oracle job directory")
    controls.add_argument("--nop", required=True, type=Path, help="Harbor nop job directory")
    controls.add_argument(
        "--control",
        action="append",
        nargs=4,
        metavar=("LABEL", "AGENT", "EXPECTED", "JOB"),
        help="Additional control expecting 0, 1 or unresolved, for every task unless targeted (repeatable)",
    )
    controls.add_argument(
        "--target",
        action="append",
        nargs=3,
        metavar=("LABEL", "TASK", "CHECKSUM"),
        help="Apply the additional control LABEL only to this task revision (repeatable)",
    )
    controls.set_defaults(func=cmd_controls)

    screen = actions.add_parser(
        "screen", help="Count solver outcomes in completed Harbor jobs and emit JSON"
    )
    screen.add_argument("dataset", type=Path)
    screen.add_argument("jobs", nargs="+", type=Path, help="Harbor job directories")
    screen.add_argument(
        "--success-reward",
        type=float,
        default=1.0,
        help="Lowest reward counted as solved (default 1)",
    )
    screen.add_argument(
        "--ignore-kwarg",
        action="append",
        default=[],
        metavar="KEY",
        help="Agent kwarg that doesn't distinguish solvers, such as a per-attempt path (repeatable)",
    )
    screen.set_defaults(func=cmd_screen)

    show = actions.add_parser("show", help="Read a completed quality report without paid calls")
    show.add_argument(
        "path", type=Path, help="Result JSON file or run directory containing result.json"
    )
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_quality)
    run = actions.add_parser(
        "run", help="Review existing evidence or run bounded remote validation and repairs"
    )
    run.add_argument("task", type=Path)
    run.add_argument("--campaign", required=True, type=Path)
    run.add_argument("--out", required=True, type=Path)
    run.add_argument(
        "--env-file", type=Path, help="Load credentials without copying them into task artifacts"
    )
    for role in ("baseline", "oracle", "rollout"):
        run.add_argument(
            "--" + role,
            type=Path,
            help="Existing trial receipt, result.json, or single-trial directory",
        )
    run.add_argument(
        "--probes",
        type=Path,
        help="Task-bound JSON manifest of known semantic counterexamples/alternatives",
    )
    defaults = LoopOptions()
    run.add_argument(
        "--profile",
        choices=["practical-generation-v1", "evidence-review-v2"],
        default=defaults.profile,
        help="Opt-in reviewer contract; task rewards are unchanged",
    )
    run.add_argument(
        "--review-guidance",
        default=None,
        help="Optional bounded guidance for evidence-review-v2; included in reviewer identity",
    )
    for name in ("review_model", "repair_model", "escalation_model", "solver_model"):
        run.add_argument(
            "--" + name.replace("_", "-"), type=model_spec, default=getattr(defaults, name)
        )
    for name in (
        "max_repairs",
        "max_read_rounds",
        "max_probes",
        "context_chars",
        "model_tokens",
        "max_turns",
        "solver_tokens",
        "trial_timeout_sec",
        "shared_reservation_wait_sec",
    ):
        run.add_argument("--" + name.replace("_", "-"), type=int, default=getattr(defaults, name))
    for name in ("model_reservation_usd", "solver_reservation_usd", "max_spend_usd"):
        run.add_argument("--" + name.replace("_", "-"), default=getattr(defaults, name))
    run.add_argument("--success-reward", type=float, default=defaults.success_reward)
    run.add_argument(
        "--repair",
        action="store_true",
        help="Author repairs and validate each new revision remotely",
    )
    run.add_argument(
        "--run-rollout",
        action="store_true",
        help="Run missing controls, probes and a blind solver remotely",
    )
    run.add_argument("--provider", choices=["modal", "daytona"], default="modal")
    run.add_argument(
        "--runtime-wheel", type=Path, help="Required for CPU workers; GPU tasks use native Modal"
    )
    run.add_argument(
        "--worker-receipt", type=Path, help="Reuse a running worker; caller owns its cleanup"
    )
    run.add_argument("--worker-reservation-usd", default="3.00")
    run.add_argument("--resume", action="store_true")
    run.add_argument("--json", action="store_true")
    run.set_defaults(func=cmd_quality)
    add_reviewer_parsers(actions)

    coverage = actions.add_parser(
        "step-coverage", help="Audit declared multi-step test coverage as JSON"
    )
    coverage.add_argument("task", type=Path)
    coverage.add_argument("mapping", type=Path, help="JSON requirement and test mapping")
    coverage.add_argument(
        "--results", type=Path, help="JSON outcomes of mandatory requirement tests by step"
    )
    coverage.set_defaults(func=cmd_step_coverage)


def cmd_step_coverage(args: argparse.Namespace) -> int:
    from repo2rlenv.quality.step_coverage import step_coverage

    try:
        report = step_coverage(args.task, args.mapping, results=args.results)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        console.json({"problems": [str(exc)]})
        return 1
    console.json(report)
    return 1 if report["problems"] or report.get("first_failures") else 0
