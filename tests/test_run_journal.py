"""Runtime-pipeline journal: what a resumed run skips, retries and refuses."""

from __future__ import annotations

import json
import shutil

import pytest

from repo2rlenv.pipelines._run_journal import (
    SCHEMA,
    CandidateJournal,
    JournalMismatchError,
    fingerprint,
    journal_path,
)
from repo2rlenv.spec.input import LLMSpec
from repo2rlenv.spec.options import CommitRuntimeOptions, PRRuntimeOptions


class _Bootstrap:
    ref = "a" * 40
    image_digest = "sha256:" + "0" * 64


def _fingerprint(llm=None, test_cmds=("pytest",), **options):
    return fingerprint(
        repo="owner/repo",
        bootstrap=_Bootstrap(),
        test_cmds=list(test_cmds),
        options=PRRuntimeOptions(**options),
        instruction_llm=llm,
    )


@pytest.fixture
def out(tmp_path):
    return tmp_path / "dataset"


def _run(out, outcomes, *, resume=False, retry_skipped=False, run_fingerprint=None):
    """Drive a journal the way the pipelines do; return (journal, processed, skip_reasons).

    `outcomes` maps a candidate to "emit", a skip reason, or an exception to raise
    while it is being processed.
    """
    out.mkdir(exist_ok=True)
    journal = CandidateJournal(
        out,
        "pr_runtime",
        run_fingerprint or _fingerprint(),
        resume=resume,
        retry_skipped=retry_skipped,
    )
    skip_reasons: dict[str, int] = {}
    processed = []
    for cid in journal.walk(list(outcomes), str, skip_reasons):
        processed.append(cid)
        outcome = outcomes[cid]
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "emit":
            task = out / f"task-{cid}"
            (task / "tests").mkdir(parents=True, exist_ok=True)
            for path, text in [
                (task / "task.toml", 'version = "1.0"\n'),
                (task / "instruction.md", f"Fix {cid}.\n"),
                (task / "tests" / "test.sh", "exit 0\n"),
            ]:
                path.write_text(text)
                path.chmod(0o644)
            journal.emitted(task.name)
        else:
            skip_reasons[outcome] = skip_reasons.get(outcome, 0) + 1
    return journal, processed, skip_reasons


def _journal(out):
    return json.loads(journal_path(out).read_text())


def test_journal_lives_beside_the_output_and_records_each_outcome(out):
    _run(out, {"a": "emit", "b": "no_fail_to_pass", "c": "infra_error"})

    assert journal_path(out) == out.parent / "dataset.journal.json"
    assert not list(out.glob("*.json"))
    record = _journal(out)
    assert (record["schema"], record["schema_version"]) == (SCHEMA, 1)
    assert record["fingerprint"]["repo_revision"] == "a" * 40
    assert record["candidates"]["a"]["bundle_hash"].startswith("sha256:")
    assert record["candidates"]["b"] == {"outcome": "skip", "reason": "no_fail_to_pass"}
    assert record["candidates"]["c"] == {"outcome": "error", "reason": "infra_error"}


def test_resume_keeps_emitted_and_skipped_candidates_and_retries_errors(out):
    outcomes = {"a": "emit", "b": "no_fail_to_pass", "c": "infra_error"}
    _run(out, outcomes)

    journal, processed, skip_reasons = _run(out, outcomes, resume=True)

    assert processed == ["c"]
    assert (journal.resumed, journal.resumed_emitted) == (2, 1)
    # The summary covers both runs.
    assert skip_reasons == {"no_fail_to_pass": 1, "infra_error": 1}


def test_a_missing_or_modified_emitted_bundle_is_generated_again(out):
    outcomes = {"a": "emit", "b": "emit", "c": "emit"}
    _run(out, outcomes)
    shutil.rmtree(out / "task-a")
    (out / "task-b" / "tests" / "test.sh").write_text("exit 0  # tampered\n")

    _, processed, _ = _run(out, outcomes, resume=True)

    assert processed == ["a", "b"]


def test_an_interrupted_candidate_is_processed_again(out):
    with pytest.raises(KeyboardInterrupt):
        _run(out, {"a": "emit", "b": KeyboardInterrupt(), "c": "emit"})
    # The journal on disk is whole and holds only the settled candidate.
    assert list(_journal(out)["candidates"]) == ["a"]

    _, processed, _ = _run(out, {"a": "emit", "b": "emit", "c": "emit"}, resume=True)
    assert processed == ["b", "c"]


def test_a_no_op_resume_processes_nothing_and_keeps_the_journal(out):
    outcomes = {"a": "emit", "b": "no_test_patch"}
    _run(out, outcomes)
    before = _journal(out)

    journal, processed, skip_reasons = _run(out, outcomes, resume=True)

    assert processed == []
    assert journal.resumed == 2
    assert skip_reasons == {"no_test_patch": 1}
    assert _journal(out) == before


def test_retry_skipped_reruns_skips_but_not_verified_tasks(out):
    outcomes = {"a": "emit", "b": "no_fail_to_pass"}
    _run(out, outcomes)

    _, processed, _ = _run(out, outcomes, resume=True, retry_skipped=True)

    assert processed == ["b"]
    with pytest.raises(ValueError, match="only applies to a resumed run"):
        CandidateJournal(out, "pr_runtime", _fingerprint(), resume=False, retry_skipped=True)


@pytest.mark.parametrize(
    "changed, field",
    [
        (_fingerprint(min_fail_to_pass=2), "options.min_fail_to_pass"),
        (_fingerprint(test_cmds=["pytest -x"]), "test_cmds"),
        (_fingerprint(llm=LLMSpec(provider="openai", model="m")), "instruction_llm"),
        ({**_fingerprint(), "repo_revision": "b" * 40}, "repo_revision"),
        ({**_fingerprint(), "image_digest": "sha256:" + "1" * 64}, "image_digest"),
    ],
)
def test_an_incompatible_resume_is_refused_with_the_changed_fields(out, changed, field):
    _run(out, {"a": "emit"})

    with pytest.raises(JournalMismatchError, match=rf"cannot resume: {field} changed"):
        CandidateJournal(out, "pr_runtime", changed, resume=True)
    with pytest.raises(JournalMismatchError, match="pipeline changed"):
        CandidateJournal(out, "commit_runtime", _fingerprint(), resume=True)


def test_selection_windows_and_limits_are_not_fingerprinted(out):
    _run(out, {"a": "emit"}, run_fingerprint=_fingerprint(limit=1))

    widened = _fingerprint(limit=5, since="2026-01-01", until="2026-12-01")
    _, processed, _ = _run(out, {"a": "emit", "b": "emit"}, resume=True, run_fingerprint=widened)

    assert processed == ["b"]


def test_the_instruction_model_counts_only_when_it_writes_the_instruction():
    def commit_fingerprint(model, synthesize):
        options = CommitRuntimeOptions(synthesize_with_llm=synthesize)
        llm = LLMSpec(provider="openai", model=model)
        return fingerprint(
            repo="owner/repo",
            bootstrap=_Bootstrap(),
            test_cmds=["pytest"],
            options=options,
            instruction_llm=llm if options.synthesize_with_llm else None,
        )

    assert commit_fingerprint("a", True) != commit_fingerprint("b", True)
    assert commit_fingerprint("a", False) == commit_fingerprint("b", False)


def test_without_resume_a_run_starts_a_new_journal(out):
    _run(out, {"a": "emit"})
    _, processed, _ = _run(out, {"b": "emit"})
    assert processed == ["b"]
    assert list(_journal(out)["candidates"]) == ["b"]


def test_resume_without_a_journal_starts_a_new_one(out):
    _, processed, _ = _run(out, {"a": "emit"}, resume=True)
    assert processed == ["a"]


def test_a_journal_of_another_schema_is_refused(out):
    out.mkdir()
    journal_path(out).write_text(json.dumps({"schema": SCHEMA, "schema_version": 99}))
    with pytest.raises(JournalMismatchError, match="not a journal this version can resume"):
        CandidateJournal(out, "pr_runtime", _fingerprint(), resume=True)
