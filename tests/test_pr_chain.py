"""Local merge history with GitHub's original targets and retargeting events."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from repo2rlenv import github
from repo2rlenv.pipelines.pr_chain import ChainRejected, replay_chain


@pytest.fixture
def stack(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Chain Fixture")
    git("config", "user.email", "chain@example.invalid")
    for number in range(1, 7):
        (tmp_path / f"part{number}.py").write_text("value = 0\n")
    git("add", ".")
    git("commit", "-qm", "base")
    (tmp_path / "tests").mkdir()
    records = {}
    for number in range(1, 7):
        parent = git("rev-parse", "HEAD")
        source = (
            "value = 1\n"
            if number == 1
            else f"import part{number - 1}\nvalue = part{number - 1}.value + 1\n"
        )
        (tmp_path / f"part{number}.py").write_text(source)
        (tmp_path / "tests" / f"test_part{number}.py").write_text(
            f"import part{number}\n\ndef test_part{number}():\n    assert part{number}.value == {number}\n"
        )
        git("add", ".")
        git("commit", "-qm", f"part {number}")
        merge = git("rev-parse", "HEAD")
        records[f"pr{number}"] = {
            "title": f"Fix behavior {number}",
            "body": "A separate request for this round.",
            "url": f"https://github.com/example/project/pull/{number}",
            "mergedAt": "2026-01-01T00:00:00Z",
            "isCrossRepository": False,
            "headRefName": f"branch-{number}",
            "baseRefName": "main",
            "headRefOid": merge,
            "timelineItems": {
                "nodes": [{"previousRefName": f"branch-{number - 1}"}] if number > 1 else []
            },
            "mergeCommit": {"oid": merge, "parents": {"nodes": [{"oid": parent}]}},
        }
    monkeypatch.setattr(
        github, "_run_gh", lambda *args, **kwargs: json.dumps({"data": {"repository": records}})
    )
    return records


def test_replay_preserves_dirty_index_and_uses_sliced_base(tmp_path, stack):
    index = tmp_path / ".git/index"
    (tmp_path / "part1.py").write_text("unrelated edit\n")
    subprocess.run(["git", "add", "part1.py"], cwd=tmp_path, check=True)
    original = index.read_bytes()
    first, second, third = replay_chain(tmp_path, "example", "project", [2, 3, 4])
    assert first.pr.base_sha == stack["pr1"]["mergeCommit"]["oid"]
    assert first.omitted is None
    assert second.omitted == second.patch
    assert "part2.py" in third.omitted and "part3.py" not in third.omitted
    assert "part3.py" in third.solution and "part3.py" not in third.patch
    assert "test_part2.py" in third.cumulative_tests
    assert "test_part2.py" not in third.own_tests
    assert "test_part2.py" not in third.solution
    assert index.read_bytes() == original
    assert (tmp_path / "part1.py").read_text() == "unrelated edit\n"


@pytest.mark.parametrize("numbers", [[1, 3], [2, 1], [1, 1], [1], [1, 2, 3, 4, 5, 6, 7]])
def test_refuse_invalid_order_or_size(tmp_path, stack, numbers):
    with pytest.raises(ChainRejected):
        replay_chain(tmp_path, "example", "project", numbers)


def test_replay_ignores_git_whitespace_settings(tmp_path, stack, monkeypatch):
    expected = replay_chain(tmp_path, "example", "project", [1, 2])
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    for index, (key, value) in enumerate(
        [
            ("apply.whitespace", "error-all"),
            ("apply.ignoreWhitespace", "change"),
            ("diff.noprefix", "true"),
        ]
    ):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)
    assert replay_chain(tmp_path, "example", "project", [1, 2]) == expected


def test_missing_parent(tmp_path, stack):
    stack["pr2"]["mergeCommit"]["parents"]["nodes"] = []
    with pytest.raises(ChainRejected, match="missing merge parent"):
        replay_chain(tmp_path, "example", "project", [1, 2])


def test_adjacent_merges_are_insufficient(tmp_path, stack):
    stack["pr2"]["timelineItems"]["nodes"] = []
    with pytest.raises(ChainRejected, match="consecutive"):
        replay_chain(tmp_path, "example", "project", [1, 2])


def test_conflict_only_without_predecessor(tmp_path, stack):
    (tmp_path / "part6.py").write_text("value = 7\n")
    (tmp_path / "tests/test_part6.py").write_text("def test_next(): pass\n")
    subprocess.run(["git", "commit", "-qam", "edit existing"], cwd=tmp_path, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    stack["pr7"] = {
        **stack["pr6"],
        "timelineItems": {"nodes": [{"previousRefName": "branch-6"}]},
        "mergeCommit": {
            "oid": head,
            "parents": {"nodes": [{"oid": stack["pr6"]["mergeCommit"]["oid"]}]},
        },
    }
    with pytest.raises(ChainRejected, match="conflict"):
        replay_chain(tmp_path, "example", "project", [6, 7])


def _log(statuses):
    output = "\n".join(
        f"tests/test_part{i}.py::test_part{i} {status}" for i, status in enumerate(statuses, 1)
    )
    return (
        f"R2E_REBUILD_STATUS=ok\nR2E_START_TEST_OUTPUT\n{output}\n"
        f"R2E_END_TEST_OUTPUT\nR2E_TEST_EXIT_CODE={int('FAILED' in statuses)}\n"
    )


def _runtime(monkeypatch, tmp_path, scenario="dependent"):

    from repo2rlenv.pipelines import pr_runtime_chain
    from repo2rlenv.pipelines.pr_runtime_validate import ValidationOutcome
    from repo2rlenv.spec.options import PRChainOptions
    from tests.test_pipeline_pr_runtime import _make_pipeline

    pipeline = _make_pipeline(False)
    pipeline.options.chain = PRChainOptions(checkout=tmp_path, numbers=[1, 2])

    class Sandbox:
        def cleanup(self):
            pass

    monkeypatch.setattr(pipeline, "_start_validation_sandbox", Sandbox)

    def validate(**kwargs):
        count = kwargs["test_patch"].count("diff --git")
        pre = ["PASSED"] * (count - 1) + ["FAILED"]
        post = ["PASSED"] * count
        if count > 1 and f"part{count}.py" in kwargs["pre_patch"]:
            pre[-2] = "FAILED"
            if scenario == "independent":
                pre[-1] = "PASSED"
            elif scenario == "missing":
                pre.pop()
            elif scenario == "fixture":
                pre[-1] = "ERROR"
        if count == 3 and scenario == "regression":
            post[0] = "FAILED"
        return ValidationOutcome(
            status="verified", pre_log=_log(pre), post_log=_log(post), test_cmds=["pytest -v"]
        )

    monkeypatch.setattr(pr_runtime_chain, "validate_pr", validate)
    return pipeline


def test_reject_duplicate_ids_even_when_results_agree():
    from repo2rlenv.pipelines.pr_runtime_chain import _statuses

    log = _log(["PASSED", "PASSED"]).replace("part2", "part1")
    with pytest.raises(ChainRejected, match="duplicate pytest ID"):
        _statuses(log, ["pytest -v"], "python", reference=True)


def test_pair_emits_per_step_assets(tmp_path, stack, monkeypatch):
    import tomllib

    pipeline = _runtime(monkeypatch, tmp_path)
    out = tmp_path / "out"
    result = pipeline.run(out)
    assert result.emitted == 1
    task = next(out.glob("*/task.toml")).parent
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["multi_step_reward_strategy"] == "final"
    assert len(config["steps"]) == 2
    metadata = config["metadata"]["repo2env"]["pr_runtime"]
    assert metadata["base_commit"] == stack["pr1"]["mergeCommit"]["parents"]["nodes"][0]["oid"]
    assert metadata["rounds"][1]["omission_failures"] == ["tests/test_part2.py::test_part2"]
    second = task / "steps/round-2"
    assert json.loads((second / "tests/p2p.json").read_text()) == [
        "tests/test_part1.py::test_part1"
    ]
    assert json.loads((second / "tests/f2p.json").read_text()) == [
        "tests/test_part2.py::test_part2"
    ]
    assert "diff --git a/part1.py" not in (second / "solution/patch.diff").read_text()


@pytest.mark.parametrize("scenario", ["independent", "missing", "fixture"])
def test_reject_inconclusive_or_independent_pair(tmp_path, stack, monkeypatch, scenario):
    pipeline = _runtime(monkeypatch, tmp_path, scenario)
    result = pipeline.run(tmp_path / "out")
    assert result.skipped == 1 and not result.emitted
    report = json.loads((tmp_path / "out.candidates.json").read_text())
    entry = report["candidates"]["chain:1-2"]
    assert entry["outcome"] == "skip"
    assert entry["rejections"][0]["pr"] == 2


def test_partial_chain_report(tmp_path, stack, monkeypatch):
    pipeline = _runtime(monkeypatch, tmp_path, "regression")
    pipeline.options.chain.numbers = [1, 2, 3]
    assert pipeline.run(tmp_path / "out").emitted == 1
    report = json.loads((tmp_path / "out.candidates.json").read_text())
    entry = report["candidates"]["chain:1-2-3"]
    assert entry["task"].endswith("pr1-2")
    assert entry["rounds"] == [1, 2]
    assert len(entry["chain_sha256"]) == 64
    assert entry["rejections"] == [
        {
            "stage": "validation",
            "pr": 3,
            "reason": "validation_failed",
            "detail": "inconclusive runtime control",
        }
    ]


def test_late_regression(tmp_path, stack, monkeypatch):
    from repo2rlenv.pipelines.pr_runtime_chain import _build_chain

    pipeline = _runtime(monkeypatch, tmp_path, "regression")
    rounds = replay_chain(tmp_path, "example", "project", [1, 2, 3])
    task = _build_chain(pipeline, rounds, None, [])
    assert len(task.steps) == 2
    assert task.name.endswith("pr1-2")
    assert task.repo2env["pr_runtime"]["split_keys"] == ["huggingface/trl#1", "huggingface/trl#2"]


def test_six_steps_apply_to_one_workspace(tmp_path, stack, monkeypatch):
    from repo2rlenv.pipelines.pr_runtime_chain import _build_chain

    pipeline = _runtime(monkeypatch, tmp_path)
    rounds = replay_chain(tmp_path, "example", "project", list(range(1, 7)))
    task = _build_chain(pipeline, rounds, None, [])
    workspace = tmp_path / "work"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(workspace), rounds[0].pr.base_sha],
        cwd=tmp_path,
        check=True,
    )
    for i, step in enumerate(task.steps, 1):
        subprocess.run(
            ["git", "apply", "-"], input=step.oracle_diff, cwd=workspace, text=True, check=True
        )
        assert len(json.loads(step.aux_files["tests/p2p.json"])) == i - 1
    assert (
        subprocess.check_output(
            [sys.executable, "-c", "import part6;print(part6.value)"], cwd=workspace, text=True
        ).strip()
        == "6"
    )


def test_gap_keeps_valid_prefix(tmp_path, stack, monkeypatch):
    pipeline = _runtime(monkeypatch, tmp_path)
    pipeline.options.chain.numbers = [1, 2, 4]
    out = tmp_path / "out"
    assert pipeline.run(out).emitted == 1
    assert next(out.glob("*/task.toml")).parent.name.endswith("pr1-2")
    entry = json.loads((tmp_path / "out.candidates.json").read_text())["candidates"]["chain:1-2-4"]
    assert entry["rejections"][0]["stage"] == "replay"
    assert entry["rejections"][0]["pr"] == 4


@pytest.mark.parametrize("replace_previous", [True, False])
def test_reusing_a_hidden_file(tmp_path, stack, monkeypatch, replace_previous):
    pipeline = _runtime(monkeypatch, tmp_path)
    path = tmp_path / "tests/test_part6.py"
    earlier = path.read_text()
    path.write_text(("" if replace_previous else earlier) + "\n\ndef test_another(): pass\n")
    (tmp_path / "extra.py").write_text("import part6\nvalue=part6.value\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "more tests"], cwd=tmp_path, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    stack["pr7"] = {
        **stack["pr6"],
        "timelineItems": {"nodes": [{"previousRefName": "branch-6"}]},
        "mergeCommit": {
            "oid": head,
            "parents": {"nodes": [{"oid": stack["pr6"]["mergeCommit"]["oid"]}]},
        },
    }
    pipeline.options.chain.numbers = [6, 7]
    from repo2rlenv.pipelines import pr_runtime_chain

    def build(_pipeline, rounds, _sandbox, _rejections):
        assert "def test_part6" in rounds[1].cumulative_tests
        assert "def test_another" in rounds[1].cumulative_tests
        _rejections.append(
            pr_runtime_chain._rejection("validation", 7, ChainRejected("reached validation"))
        )
        raise ChainRejected("reached validation")

    monkeypatch.setattr(pr_runtime_chain, "_build_chain", build)
    result = pipeline.run(tmp_path / "out")
    expected = "prior hidden test edited" if replace_previous else "reached validation"
    assert result.skip_reasons == {expected: 1}


def test_chain_error_records_type_and_propagates(tmp_path, stack, monkeypatch):
    pipeline = _runtime(monkeypatch, tmp_path)

    def unavailable():
        raise RuntimeError("private command output")

    monkeypatch.setattr(pipeline, "_start_validation_sandbox", unavailable)
    with pytest.raises(RuntimeError, match="private command output"):
        pipeline.run(tmp_path / "out")
    report = json.loads((tmp_path / "out.candidates.json").read_text())
    assert report["candidates"]["chain:1-2"] == {
        "outcome": "error",
        "reason": "chain_error",
        "detail": "RuntimeError",
        "rejections": [],
    }
