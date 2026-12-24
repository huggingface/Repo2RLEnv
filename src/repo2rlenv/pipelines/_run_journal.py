"""Per-candidate journal for the runtime pipelines, so an interrupted run can resume.

`pr_runtime` and `commit_runtime` spend minutes of sandbox time (and, for
`commit_runtime`, an LLM call) on each candidate. The journal is a JSON record
beside the output directory (`<out>.journal.json`), rewritten atomically after
every settled candidate. It holds the run's fingerprint and each candidate's
outcome: an emitted task with its bundle hash, a skip with its reason, or an error.

With `resume`, a candidate is not processed again if it was skipped, or if it was
emitted and its task directory, directly inside the output directory, still has
the recorded bundle hash. Errors and the candidate in progress when the run
stopped are retried; `retry_skipped` also retries skips (for example
`no_fail_to_pass` on a flaky repository). A resume whose fingerprint differs is
refused with the changed fields. The fingerprint keeps the revision and image
digest as they are and only a digest of every other input, since the repository
URL, endpoints and test commands can carry tokens.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from repo2rlenv.emitter.bundle import inspect_bundle
from repo2rlenv.execution.lifecycle import save_record

logger = logging.getLogger(__name__)

SCHEMA = "repo2rlenv.runtime-journal"
SCHEMA_VERSION = 1

# Outcomes that say nothing about the candidate itself, so resume retries them.
ERROR_REASONS = frozenset({"infra_error", "candidate_error", "diff_fetch_failed"})

# Options left out of the fingerprint: candidate selection, and resume behaviour.
UNFINGERPRINTED_OPTIONS = frozenset(
    {"limit", "since", "until", "clone_depth", "resume", "retry_skipped"}
)

# Fingerprint fields written as they are: they can't hold a credential, and the
# revision is what a user needs to resume after the branch has moved.
PLAIN_FIELDS = frozenset({"repo_revision", "image_digest"})

T = TypeVar("T")


class JournalMismatchError(ValueError):
    """The existing journal can't be resumed with this run's settings."""


def journal_path(out_dir: Path) -> Path:
    return out_dir.with_name(f"{out_dir.name}.journal.json")


def _llm_fingerprint(llm: Any) -> dict[str, Any]:
    if llm is None:
        return dict.fromkeys(("provider", "model", "endpoint", "fallback"))
    return {
        "provider": llm.provider,
        "model": llm.model,
        "endpoint": llm.endpoint,
        "fallback": _llm_fingerprint(llm.fallback) if llm.fallback is not None else None,
    }


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def fingerprint(
    *,
    repo: str,
    org: str,
    bootstrap: Any,
    test_cmds: list[str],
    options: Any,
    instruction_llm: Any,
) -> dict[str, str]:
    """The inputs a recorded outcome depends on, by field name.

    A resume with any of them changed is refused, naming the fields. All but
    `PLAIN_FIELDS` are digests, so a token in the repository URL, an endpoint or a
    test command never reaches the journal. `instruction_llm` is the model that
    writes the instruction, or None when it doesn't come from a model.
    """
    inputs = {
        "repo": repo,
        "org": org,
        "repo_revision": bootstrap.ref,
        "image_digest": bootstrap.image_digest,
        "test_cmds": list(test_cmds),
        "options": options.model_dump(mode="json", exclude=set(UNFINGERPRINTED_OPTIONS)),
        "instruction_llm": _llm_fingerprint(instruction_llm),
    }
    fields: dict[str, Any] = {}
    for name, value in inputs.items():
        if isinstance(value, dict):
            fields.update({f"{name}.{key}": item for key, item in value.items()})
        else:
            fields[name] = value
    return {n: v if n in PLAIN_FIELDS else _digest(v) for n, v in fields.items()}


def _is_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("outcome") == "skip":
        return isinstance(entry.get("reason"), str)
    return entry.get("outcome") in {"emit", "error"}


def _changed_fields(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    return sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))


def open_journal(
    pipeline: Any, out_dir: Path, *, test_cmds: list[str], instruction_llm: Any
) -> CandidateJournal:
    """The journal for a runtime pipeline instance (`pr_runtime`, `commit_runtime`)."""
    options = pipeline.options
    run_fingerprint = fingerprint(
        repo=pipeline.input.repo.url,
        org=pipeline.input.output.org,
        bootstrap=pipeline.bootstrap,
        test_cmds=test_cmds,
        options=options,
        instruction_llm=instruction_llm,
    )
    return CandidateJournal(
        out_dir,
        pipeline.name.value,
        run_fingerprint,
        resume=options.resume,
        retry_skipped=options.retry_skipped,
    )


def export_candidates(out_dir: Path, pipeline: str, candidates: dict) -> None:
    """Publish only this invocation's settled candidates, separately from resume state."""
    save_record(
        out_dir.with_name(f"{out_dir.name}.candidates.json"),
        {
            "schema": "repo2rlenv.runtime-candidates",
            "schema_version": 1,
            "pipeline": pipeline,
            "candidates": candidates,
        },
    )


class CandidateJournal:
    """Records each candidate's outcome as it settles; skips settled ones on resume."""

    def __init__(
        self,
        out_dir: Path,
        pipeline: str,
        run_fingerprint: dict[str, Any],
        *,
        resume: bool,
        retry_skipped: bool = False,
    ) -> None:
        if retry_skipped and not resume:
            raise ValueError("retry_skipped only applies to a resumed run (--resume)")
        self.out_dir = out_dir
        self.path = journal_path(out_dir)
        self.resume = resume
        self.retry_skipped = retry_skipped
        self.results: dict[str, dict] = {}
        self.resumed = 0
        self.resumed_emitted = 0
        self._emitted_task: str | None = None
        self.record: dict[str, Any] = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "pipeline": pipeline,
            "fingerprint": run_fingerprint,
            "candidates": {},
        }
        if resume and self.path.exists():
            self._load()
        elif resume:
            logger.info("no journal at %s; starting a new run", self.path)

    def _load(self) -> None:
        try:
            previous = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            previous = None
        if (
            not isinstance(previous, dict)
            or previous.get("schema") != SCHEMA
            or previous.get("schema_version") != SCHEMA_VERSION
            or not isinstance(previous.get("fingerprint"), dict)
            or not isinstance(previous.get("candidates"), dict)
            or not all(map(_is_entry, previous["candidates"].values()))
        ):
            raise JournalMismatchError(
                f"{self.path} is not a journal this version can resume; "
                "run without --resume to start over"
            )
        changed = []
        if previous.get("pipeline") != self.record["pipeline"]:
            changed.append("pipeline")
        changed += _changed_fields(previous["fingerprint"], self.record["fingerprint"])
        if changed:
            hint = ""
            if "repo_revision" in changed:
                hint = (
                    f" It covers revision {previous['fingerprint'].get('repo_revision')} (--ref)."
                )
            raise JournalMismatchError(
                f"cannot resume: {', '.join(changed)} changed since {self.path} was written.{hint} "
                "Resume with the original settings, or run without --resume to start over."
            )
        self.record["candidates"] = previous["candidates"]

    def _reusable(self, cid: str, entry: dict[str, Any] | None) -> bool:
        if entry is None or entry["outcome"] == "error":
            return False
        if entry["outcome"] == "skip":
            return not self.retry_skipped
        task = self._task_dir(entry.get("task"))
        if task is None:
            logger.info(
                "%s: not reusing %r: not a directory in %s", cid, entry.get("task"), self.out_dir
            )
            return False
        try:
            current = inspect_bundle(task)["bundle_hash"]
        except (OSError, ValueError) as exc:
            logger.info("%s: regenerating %s (%s)", cid, entry["task"], exc)
            return False
        if entry.get("bundle_hash") != current:
            logger.info("%s: regenerating %s (task changed since emission)", cid, entry["task"])
            return False
        return True

    def _task_dir(self, name: Any) -> Path | None:
        """`out_dir/name` if it is a real directory directly inside the output directory.

        An absolute path, a traversal or a symlink never counts as an emitted task.
        """
        task = self._child(name)
        return task if task and task.is_dir() and not task.is_symlink() else None

    def _child(self, name: Any) -> Path | None:
        if not isinstance(name, str) or name in {"", ".", ".."} or Path(name).name != name:
            return None
        return self.out_dir / name

    def _preserve_previous(self, expected_name: str) -> None:
        """Move stale output aside without following links or deleting user edits.

        Only use the candidate's independently computed destination. A journal
        entry must never choose which directory to move.
        """
        task = self._child(expected_name)
        if task is None:
            raise JournalMismatchError("expected a direct child of the task output directory")
        if not task.is_symlink() and not task.exists():
            return
        backup = Path(
            tempfile.mkdtemp(prefix=f".{self.out_dir.name}.previous-", dir=self.out_dir.parent)
        )
        task.rename(backup / task.name)
        logger.info("preserved previous %s under %s", task.name, backup)

    def emitted(self, task_name: str) -> None:
        """Mark the candidate being processed as written to `task_name`."""
        self._emitted_task = task_name

    def _settle(self, cid: str, before: dict[str, int], skip_reasons: dict[str, int]) -> None:
        if self._emitted_task is not None:
            try:
                bundle_hash = inspect_bundle(self.out_dir / self._emitted_task)["bundle_hash"]
            except (OSError, ValueError) as exc:
                # Recorded without a hash: a resumed run can't verify it, so redoes it.
                logger.warning("%s: can't hash %s: %s", cid, self._emitted_task, exc)
                bundle_hash = None
            entry = {"outcome": "emit", "task": self._emitted_task, "bundle_hash": bundle_hash}
        else:
            grown = [r for r, n in skip_reasons.items() if n > before.get(r, 0)]
            if len(grown) != 1:
                logger.debug("%s: no single outcome recorded; not settling it", cid)
                return
            outcome = "error" if grown[0] in ERROR_REASONS else "skip"
            entry = {"outcome": outcome, "reason": grown[0]}
        self.results[cid] = entry
        self.record["candidates"][cid] = entry
        save_record(self.path, self.record)

    def export(self) -> None:
        export_candidates(self.out_dir, self.record["pipeline"], self.results)

    def walk(
        self,
        candidates: Iterable[T],
        key: Callable[[T], str],
        skip_reasons: dict[str, int],
        *,
        task_name: Callable[[T], str],
    ) -> Iterator[T]:
        """Yield the candidates still to process and record each one's outcome.

        A candidate settles when the caller asks for the next one: it was emitted
        if `emitted()` was called, otherwise its outcome is the `skip_reasons`
        count that grew. A candidate interrupted by an exception that leaves the
        loop is not recorded, so a resumed run processes it again. Settled
        candidates are not yielded; their reasons are added to `skip_reasons`.
        """
        save_record(self.path, self.record)
        for candidate in candidates:
            cid = key(candidate)
            expected = task_name(candidate)
            entry = self.record["candidates"].get(cid)
            if entry and entry["outcome"] == "emit" and entry.get("task") != expected:
                entry = None
            if self._reusable(cid, entry):
                self.results[cid] = {**entry, "resumed": True}
                self.resumed += 1
                if entry["outcome"] == "emit":
                    self.resumed_emitted += 1
                else:
                    skip_reasons[entry["reason"]] = skip_reasons.get(entry["reason"], 0) + 1
                continue
            if self.resume:
                self._preserve_previous(expected)
            before = dict(skip_reasons)
            self._emitted_task = None
            yield candidate
            self._settle(cid, before, skip_reasons)
        if self.resumed:
            logger.info(
                "resumed %d settled candidates from %s (%d emitted)",
                self.resumed,
                self.path,
                self.resumed_emitted,
            )
