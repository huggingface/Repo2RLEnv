"""Offline tests (no Docker, no LLM): replaying a trajectory, mining repair candidates, config."""

from __future__ import annotations

import pytest

from repo2rlenv.pipelines.trajectory.families.repair import Repair
from repo2rlenv.pipelines.trajectory.trajectory import Trajectory, VirtualFilesystem


def tool_step(step_id, tool, arguments, output, is_error=False):
    result = {"source_call_id": f"call{step_id}", "content": output}
    if is_error:
        result["extra"] = {"is_error": True}
    return {
        "step_id": step_id,
        "source": "agent",
        "message": "",
        "tool_calls": [
            {"tool_call_id": f"call{step_id}", "function_name": tool, "arguments": arguments}
        ],
        "observation": {"results": [result]},
    }


WRITE_BUGGY_CODE = tool_step(
    2, "Write", {"file_path": "/app/calc.py", "content": "def add(a, b):\n    return a - b\n"}, "ok"
)
WRITE_TEST = tool_step(
    3,
    "Write",
    {
        "file_path": "/app/test_calc.py",
        "content": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    },
    "ok",
)
RUN_TESTS_FAILING = tool_step(
    4,
    "Bash",
    {"command": "cd /app && python -m pytest -q"},
    "Exit code 1\nFAILED test_calc.py::test_add - assert -1 == 3",
    is_error=True,
)
FIX_CODE = tool_step(
    5, "Edit", {"file_path": "/app/calc.py", "old_string": "a - b", "new_string": "a + b"}, "ok"
)
RUN_TESTS_PASSING = tool_step(6, "Bash", {"command": "cd /app && python -m pytest -q"}, "1 passed")
USER_REQUEST = {
    "step_id": 1,
    "source": "user",
    "message": "<environment_context>cwd</environment_context>Write add()",
}


def trajectory(*steps):
    return Trajectory(
        {"schema_version": "ATIF-v1.7", "session_id": "demo", "steps": [USER_REQUEST, *steps]}
    )


def test_replay_gives_files_before_each_command():
    runs, filesystem = trajectory(
        WRITE_BUGGY_CODE, WRITE_TEST, RUN_TESTS_FAILING, FIX_CODE, RUN_TESTS_PASSING
    ).replay()
    assert [run.exit_code for run in runs] == [1, 0]
    assert runs[0].files_before["/app/calc.py"].endswith("a - b\n")
    assert filesystem.files["/app/calc.py"].endswith("a + b\n")


def test_user_messages_drop_injected_context():
    assert trajectory().user_messages() == [(1, "Write add()")]


def test_apply_patch_resolves_relative_paths():
    filesystem = VirtualFilesystem({"/work/a.py": "x = 1\ny = 2\n"})
    filesystem.apply_patch(
        "*** Begin Patch\n*** Update File: a.py\n@@\n-x = 1\n+x = 10\n y = 2\n*** End Patch",
        "/work",
    )
    assert filesystem.files["/work/a.py"] == "x = 10\ny = 2\n"


def test_repair_uses_patch_context_to_distinguish_identical_lines():
    subtract = "def subtract(a, b):\n    return a - b\n\n"
    before = subtract + "def add(a, b):\n    return a - b\n"
    patch = (
        "*** Begin Patch\n*** Update File: calc.py\n@@ def add(a, b):\n"
        "-    return a - b\n+    return a + b\n*** End Patch"
    )
    trace = trajectory(
        tool_step(2, "Write", {"file_path": "/app/calc.py", "content": before}, "ok"),
        WRITE_TEST,
        RUN_TESTS_FAILING,
        tool_step(5, "apply_patch", {"raw": patch}, "ok"),
        RUN_TESTS_PASSING,
    )
    repair = Repair()
    (candidate,) = repair.find_candidates(trace)
    solution = repair.task_files(candidate)["solution/files/calc.py"]
    assert solution == subtract + "def add(a, b):\n    return a + b\n"


@pytest.mark.parametrize("context", ["def missing():", "def second():"])
def test_patch_context_cannot_match_an_earlier_block(context):
    fs = VirtualFilesystem(
        {"/app/a.py": "def first():\n    return 1\n\ndef second():\n    return 2\n"}
    )
    fs.apply_patch(
        f"*** Begin Patch\n*** Update File: a.py\n@@ {context}\n"
        "-    return 1\n+    return 3\n*** End Patch",
        "/app",
    )
    assert "/app/a.py" not in fs.files
    assert fs.lost_files == {"/app/a.py"}


@pytest.mark.parametrize("header", ["@@ ", "@@   ", "@@ \t", "@@ \r"])
@pytest.mark.parametrize("gap", ["", "\n"])
def test_blank_patch_context_keeps_the_first_match(header, gap):
    second = gap + "def second():\n    return 1\n"
    fs = VirtualFilesystem({"/app/a.py": "def first():\n    return 1\n" + second})
    fs.apply_patch(
        f"*** Begin Patch\n*** Update File: a.py\n{header}\n"
        "-    return 1\n+    return 2\n*** End Patch",
        "/app",
    )
    assert not fs.lost_files
    assert fs.files["/app/a.py"] == "def first():\n    return 2\n" + second


@pytest.mark.parametrize("suffix", ["  ", "\r"])
def test_patch_context_ignores_trailing_whitespace_before_exact_match(suffix):
    outer = "def outer():\n    def foo():\n        pass\n    x = 1\n\n"
    fs = VirtualFilesystem({"/app/a.py": outer + "def foo():\n    x = 1\n"})
    fs.apply_patch(
        f"*** Begin Patch\n*** Update File: a.py\n@@ def foo():{suffix}\n"
        "-    x = 1\n+    x = 2\n*** End Patch",
        "/app",
    )
    assert fs.files["/app/a.py"] == outer + "def foo():\n    x = 2\n"


@pytest.mark.parametrize(
    ("fmt", "rows"),
    [
        ("codex", [{"type": "session_meta", "payload": {"cwd": r"C:\work\app"}}]),
        (
            "claude-code",
            [
                {"type": "user", "cwd": r"D:\other", "isSidechain": True},
                {"type": "user", "cwd": r"C:\work\app", "message": {"content": "Fix the test"}},
            ],
        ),
    ],
)
def test_session_import_keeps_the_starting_directory(tmp_path, fmt, rows):
    import json

    from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions

    session = tmp_path / "example.jsonl"
    session.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    [path] = convert_sessions(session, fmt, tmp_path, limit=None)
    trace = Trajectory.load(path)
    trace.steps.append(tool_step(2, "Write", {"file_path": r"src\calc.py", "content": "ok"}, "ok"))
    assert trace.replay()[1].files == {"/c/work/app/src/calc.py": "ok"}


def codex_exec_rows(source, result, call_id="a"):
    # Minimized from mucahitrtn/repro-agent-traces-claude-codex (cecb3bb).
    # Replace the command, IDs and output. Keep the two input_text blocks.
    import json

    call = {"type": "custom_tool_call", "name": "exec", "call_id": call_id, "input": source}
    blocks = [
        {"type": "input_text", "text": "Wall time: 0.1 seconds\nOutput:\n"},
        {"type": "input_text", "text": json.dumps(result)},
    ]
    reply = {"type": "custom_tool_call_output", "call_id": call_id, "output": blocks}
    return [{"type": "response_item", "payload": p} for p in (call, reply)]


def test_codex_matches_literal_exec_results_by_id():
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    a, failed = codex_exec_rows(
        'text(await tools.exec_command({cmd:"pytest",yield_time_ms:1000}))',
        {"exit_code": 1, "output": "FAILED"},
    )
    b, passed = codex_exec_rows(
        r'text(await tools.exec_command({cmd:`echo \`ok\`\npwd`, login:false, workdir:"/app"}))',
        {"exit_code": 0, "output": "ok\n/app"},
        "b",
    )
    rows = [a, b, passed, failed]
    trace = Trajectory(codex_to_atif(rows, "rollout.jsonl"))
    [first, second], _ = trace.replay()
    assert (first.command, first.exit_code) == ("pytest", 1)
    assert first.output.endswith("FAILED")
    assert (second.command, second.cwd, second.exit_code) == ("echo `ok`\npwd", "/app", 0)
    assert trace.data["extra"]["orphan_results"] == 0

    # A per-command workdir must not move the next relative patch.
    trace.data["extra"]["cwd"] = "/repo"
    trace.steps.append(
        tool_step(
            2,
            "apply_patch",
            {"raw": "*** Begin Patch\n*** Add File: a.py\n+x\n*** End Patch"},
            "ok",
        )
    )
    assert trace.replay()[1].files == {"/repo/a.py": "x\n"}

    duplicate = Trajectory(codex_to_atif([*rows, failed], "rollout.jsonl"))
    assert [run.command for run in duplicate.replay()[0]] == [second.command]


@pytest.mark.parametrize(
    "argument",
    [
        "cmd: dynamic",
        "cmd: `echo " + "\\" + "\r\nnext`",
        'cmd: "pytest", yield_time_ms: -1',
        "cmd: `pytest ${name}`",
        r"cmd: `echo \\${name}`",
        r"cmd: `echo \x41`",
        'cmd: "pytest" + suffix',
        'cmd: "pytest", workdir: dir',
        'cmd: "pytest", cmd: "other"',
        'cmd: "pytest", login: 1',
        'cmd: "pytest", sandbox_permissions: "require_escalated"',
        'cmd: "pytest"})); text(await tools.exec_command({cmd: "other"',
    ],
)
def test_codex_keeps_unsupported_exec_opaque(argument):
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    source = "text(await tools.exec_command({" + argument + "}))"
    rows = codex_exec_rows(source, {"exit_code": 0, "output": "ok"})
    trace = Trajectory(codex_to_atif(rows, "rollout.jsonl"))
    assert trace.replay()[0] == []
    assert trace.steps[0]["tool_calls"][0]["arguments"] == {"raw": source}


@pytest.mark.parametrize(
    "result",
    [
        {"session_id": 123, "exit_code": 0, "output": "still running"},
        {"exit_code": False, "output": "ok"},
        {"exit_code": 0, "output": None},
    ],
)
def test_codex_requires_a_completed_exec_result(result):
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    rows = codex_exec_rows('text(await tools.exec_command({cmd:"pytest"}))', result)
    assert Trajectory(codex_to_atif(rows, "rollout.jsonl")).replay()[0] == []


def test_codex_wrapped_checks_can_form_a_repair():
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    def check(step_id, code):
        result = {"exit_code": code, "output": "FAILED" if code else "1 passed"}
        rows = codex_exec_rows('text(await tools.exec_command({cmd:"pytest"}))', result)
        [step] = codex_to_atif(rows, "rollout.jsonl")["steps"]
        return {**step, "step_id": step_id}

    trace = trajectory(WRITE_BUGGY_CODE, WRITE_TEST, check(4, 1), FIX_CODE, check(6, 0))
    trace.data["extra"] = {"cwd": "/app"}
    [candidate] = Repair().find_candidates(trace)
    assert candidate.changed_files == ["calc.py"]


def test_codex_sibling_forks_keep_distinct_ids_in_the_same_directory():
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    for child_id in ("fork-a", "fork-b"):
        rows = [
            {"type": "session_meta", "payload": {"id": child_id, "cwd": "/repo"}},
            {"type": "session_meta", "payload": {"id": "parent", "cwd": "/repo"}},
        ]
        assert codex_to_atif(rows, "rollout.jsonl")["session_id"] == child_id


def test_codex_nested_fork_keeps_instructions_without_inheriting_cwd():
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    rows = [
        {"type": "session_meta", "payload": {"id": "child"}},
        {"type": "session_meta", "payload": {"id": "parent", "cwd": "/parent"}},
        {"type": "turn_context", "payload": {"model": "example"}},
        {
            "type": "session_meta",
            "payload": {"id": "root", "cwd": "/root", "base_instructions": {"text": "Run tests"}},
        },
    ]
    trace = codex_to_atif(rows, "fork.jsonl")
    assert trace["session_id"] == "child"
    assert trace["extra"]["cwd"] is None
    assert [(step["source"], step["message"]) for step in trace["steps"]] == [
        ("system", "Run tests")
    ]


def test_codex_fork_keeps_its_own_starting_directory_and_session_id():
    from repo2rlenv.pipelines.trajectory.adapters import codex_to_atif

    rows = [
        {"type": "session_meta", "payload": {"id": "child", "cwd": "/child"}},
        {"type": "session_meta", "payload": {"id": "parent", "cwd": "/parent"}},
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "call_id": "patch",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Add File: calc.py\n+x = 1\n*** End Patch",
            },
        },
    ]
    trace = Trajectory(codex_to_atif(rows, "fork.jsonl"))
    assert trace.replay()[1].files == {"/child/calc.py": "x = 1\n"}
    assert trace.session_id == "child"


def test_windows_relative_paths_keep_the_drive_across_commands():
    trace = trajectory(
        tool_step(2, "Write", {"file_path": r".\src\calc.py", "content": "before\n"}, "ok"),
        tool_step(3, "PowerShell", {"command": r"cd .\src; pytest"}, "Exit code 1"),
        tool_step(
            4,
            "apply_patch",
            {
                "raw": "*** Begin Patch\n*** Update File: calc.py\n@@\n-before\n+after\n*** End Patch"
            },
            "ok",
        ),
        tool_step(
            5, "powershell", {"workdir": r"..\..\..\tests", "command": "pytest"}, "Exit code 0"
        ),
    )
    trace.data["extra"] = {"cwd": r"C:\work"}
    runs, fs = trace.replay()
    assert [run.cwd for run in runs] == ["/c/work/src", "/c/tests"]
    assert fs.files == {"/c/work/src/calc.py": "after\n"}
    assert not fs.lost_files


def test_posix_filenames_can_contain_a_backslash():
    trace = trajectory(tool_step(2, "Write", {"file_path": r"a\b", "content": "file"}, "ok"))
    trace.data["extra"] = {"cwd": "/app"}
    assert trace.replay()[1].files == {r"/app/a\b": "file"}


def test_windows_drive_paths_and_powershell_replay():
    traj = Trajectory(
        {
            "schema_version": "ATIF-v1.7",
            "session_id": "win-demo",
            "extra": {"cwd": r"C:\work\app"},
            "steps": [
                USER_REQUEST,
                tool_step(
                    2,
                    "Write",
                    {
                        "file_path": r"C:\work\app\calc.py",
                        "content": "def add(a, b):\n    return a - b\n",
                    },
                    "ok",
                ),
                tool_step(
                    3,
                    "Write",
                    {
                        "file_path": r"C:\work\app\test_calc.py",
                        "content": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
                    },
                    "ok",
                ),
                tool_step(
                    4,
                    "PowerShell",
                    {"command": "python -m pytest -q"},
                    "Exit code 1\nFAILED test_calc.py::test_add - assert -1 == 3",
                    is_error=True,
                ),
                tool_step(
                    5,
                    "apply_patch",
                    {
                        "workdir": r"C:\work\app",
                        "raw": "*** Begin Patch\n*** Update File: calc.py\n@@\n-    return a - b\n+    return a + b\n*** End Patch",
                    },
                    "ok",
                ),
                tool_step(
                    6,
                    "PowerShell",
                    {"command": "python -m pytest -q"},
                    "Exit code 0\n1 passed",
                ),
                tool_step(
                    7,
                    "Write",
                    {"file_path": r"D:\other\file.txt", "content": "separate drive\n"},
                    "ok",
                ),
            ],
        }
    )
    runs, filesystem = traj.replay()
    assert [run.cwd for run in runs] == ["/c/work/app", "/c/work/app"]
    assert [run.exit_code for run in runs] == [1, 0]
    assert "/c/work/app/calc.py" in filesystem.files
    assert "a + b" in filesystem.files["/c/work/app/calc.py"]
    assert "/d/other/file.txt" in filesystem.files
    (candidate,) = Repair().find_candidates(traj)
    assert candidate.project_root == "/c/work/app"
    assert candidate.changed_files == ["calc.py"]


def test_repair_finds_the_failing_then_passing_check():
    (candidate,) = Repair().find_candidates(
        trajectory(WRITE_BUGGY_CODE, WRITE_TEST, RUN_TESTS_FAILING, FIX_CODE, RUN_TESTS_PASSING)
    )
    assert candidate.project_root == "/app" and candidate.changed_files == ["calc.py"]
    assert "a + b" in candidate.files_at_success["calc.py"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Edit", {"file_path": "/app/calc.py", "old_string": "a - b", "new_string": "a + b"}),
        ("Write", {"file_path": "/app/calc.py", "content": "replacement"}),
        ("apply_patch", {"input": "*** Begin Patch\n*** Delete File: /app/calc.py\n*** End Patch"}),
    ],
)
def test_failed_file_tools_do_not_create_a_repair(tool, args):
    rejected = tool_step(5, tool, args, "Permission denied", is_error=True)
    trace = trajectory(WRITE_BUGGY_CODE, WRITE_TEST, RUN_TESTS_FAILING, rejected, RUN_TESTS_PASSING)

    runs, _ = trace.replay()
    assert [run.exit_code for run in runs] == [1, 0]
    assert runs[1].files_before == runs[0].files_before
    assert Repair().find_candidates(trace) == []


@pytest.mark.parametrize("extra", [None, {"is_error": False}, {"is_error": "false"}, "opaque"])
def test_replay_skips_only_the_failed_call_in_a_step(extra):
    step = tool_step(2, "Write", {"path": "/a", "content": "a"}, "denied", is_error=True)
    other = tool_step(3, "Write", {"path": "/b", "content": "b"}, "ok")
    step["tool_calls"].extend(other["tool_calls"])
    # Results can arrive in a different order from the calls.
    result = other["observation"]["results"][0]
    result["extra"] = extra
    step["observation"]["results"].insert(0, result)

    assert trajectory(step).replay()[1].files == {"/b": "b"}


@pytest.mark.parametrize("lost_before", [False, True])
def test_repair_rejects_apparent_deletion_or_addition_of_a_lost_file(lost_before):
    # The edit refers to content missing from the recording.
    edit = {"file_path": "/app/lib/helper.py", "old_string": "unseen", "new_string": "new"}
    write = {"file_path": "/app/lib/helper.py", "content": "known"}
    before, after = ("Write", write), ("Edit", edit)
    if lost_before:
        before, after = after, before
    trace = trajectory(
        WRITE_BUGGY_CODE,
        tool_step(3, *before, "ok"),
        RUN_TESTS_FAILING,
        FIX_CODE,
        tool_step(6, *after, "ok"),
        {**RUN_TESTS_PASSING, "step_id": 7},
    )
    assert Repair().find_candidates(trace) == []


@pytest.mark.parametrize("lost_path", ["/app/obsolete.py", "/other/obsolete.py"])
def test_repair_keeps_explicit_deletion_after_unreconstructed_edit(lost_path):
    patch = "*** Begin Patch\n*** Delete File: /app/obsolete.py\n*** End Patch"
    trace = trajectory(
        WRITE_BUGGY_CODE,
        tool_step(3, "Write", {"file_path": "/app/obsolete.py", "content": "old"}, "ok"),
        RUN_TESTS_FAILING,
        FIX_CODE,
        tool_step(6, "Edit", {"file_path": lost_path, "old_string": "a", "new_string": "b"}, "ok"),
        tool_step(7, "apply_patch", {"input": patch}, "ok"),
        {**RUN_TESTS_PASSING, "step_id": 8},
    )
    (candidate,) = Repair().find_candidates(trace)
    assert candidate.changed_files == ["calc.py", "obsolete.py"]


def test_repair_keeps_a_move_that_restores_a_lost_destination():
    edit = {"file_path": "/app/calc.py", "old_string": "unseen", "new_string": "x"}
    replacement = {
        "file_path": "/app/replacement.py",
        "content": "def add(a, b):\n    return a - b\n",
    }
    patch = (
        "*** Begin Patch\n*** Update File: replacement.py\n*** Move to: calc.py\n"
        "@@\n-    return a - b\n+    return a + b\n*** End Patch"
    )
    trace = trajectory(
        WRITE_BUGGY_CODE,
        WRITE_TEST,
        RUN_TESTS_FAILING,
        tool_step(5, "Edit", edit, "ok"),
        tool_step(6, "Write", replacement, "ok"),
        tool_step(7, "apply_patch", {"input": patch}, "ok"),
        {**RUN_TESTS_PASSING, "step_id": 8},
    )
    runs, fs = trace.replay()
    assert "/app/replacement.py" not in fs.files
    assert "/app/calc.py" not in runs[-1].lost_files
    (candidate,) = Repair().find_candidates(trace)
    assert candidate.changed_files == ["calc.py"]
    assert "a + b" in candidate.files_at_success["calc.py"]


@pytest.mark.parametrize("other_exit", [0, 1])
def test_repair_ignores_checks_in_another_working_directory(other_exit):
    other = tool_step(
        6,
        "exec_command",
        {"cmd": "python -m pytest -q", "workdir": "/other"},
        f"Process exited with code {other_exit}",
    )
    steps = [WRITE_BUGGY_CODE, RUN_TESTS_FAILING, FIX_CODE, other]
    assert not Repair().find_candidates(trajectory(*steps))

    # Neither a pass nor a new failure elsewhere should hide the real rerun.
    rerun = tool_step(7, "Bash", {"command": "cd /app/./ && python -m pytest -q"}, "1 passed")
    [candidate] = Repair().find_candidates(trajectory(*steps, rerun))
    assert (candidate.failing_run.step_id, candidate.passing_run.step_id) == (4, 7)


def test_repair_ignores_fixes_that_only_change_tests():
    weaken_test = tool_step(
        5,
        "Edit",
        {"file_path": "/app/test_calc.py", "old_string": "== 3", "new_string": "== -1"},
        "ok",
    )
    assert (
        Repair().find_candidates(
            trajectory(
                WRITE_BUGGY_CODE, WRITE_TEST, RUN_TESTS_FAILING, weaken_test, RUN_TESTS_PASSING
            )
        )
        == []
    )


def test_trajectory_source_runs_natively():
    from repo2rlenv.spec.input import GenerationInput, TrajectorySource
    from repo2rlenv.spec.options import parse_options

    config = GenerationInput.model_validate(
        {
            "source": {"kind": "trajectory", "path": "trajectories", "format": "codex"},
            "pipeline": {"name": "trajectory_to_env"},
            "output": {"destination": "out", "org": "local", "dataset_name": "smoke"},
        }
    )
    assert isinstance(config.source, TrajectorySource) and config.repo is None
    assert parse_options("trajectory_to_env", {"families": "repair,qa"}).families == [
        "repair",
        "qa",
    ]


def test_options_configure_llm_and_docker(tmp_path, monkeypatch):
    from repo2rlenv.pipelines.trajectory import docker, llm
    from repo2rlenv.pipelines.trajectory.pipeline import TrajectoryPipeline
    from repo2rlenv.spec.input import GenerationInput
    from repo2rlenv.spec.options import parse_options

    for name in ("SPEC", "MODEL", "MAX_OUTPUT_TOKENS", "REASONING_EFFORT", "CACHE_DIR"):
        monkeypatch.setattr(llm, name, getattr(llm, name))
    for name in ("PLATFORM", "CONTAINER_MEMORY"):
        monkeypatch.setattr(docker, name, getattr(docker, name))
    config = GenerationInput.model_validate(
        {
            "source": {"kind": "trajectory", "path": str(tmp_path)},
            "pipeline": {"name": "trajectory_to_env"},
            "llm": {"provider": "huggingface", "model": "org/model:provider"},
            "output": {"destination": "out", "org": "local", "dataset_name": "smoke"},
        }
    )
    options = parse_options(
        "trajectory_to_env",
        {
            "max_llm_tokens": "48000",
            "reasoning_effort": "low",
            "llm_cache_dir": str(tmp_path / "cache"),
            "platform": "native",
            "container_memory": "2g",
        },
    )
    TrajectoryPipeline(config, options)
    assert (llm.MODEL, llm.MAX_OUTPUT_TOKENS, llm.REASONING_EFFORT) == (
        "huggingface/org/model:provider",
        48000,
        "low",
    )
    assert tmp_path / "cache" == llm.CACHE_DIR
    assert (docker.PLATFORM, docker.CONTAINER_MEMORY) == ("native", "2g")


def test_llm_spend_cap_stops_new_calls(tmp_path, monkeypatch):
    import pytest
    from pydantic import BaseModel

    from repo2rlenv.llm import LLMResponse
    from repo2rlenv.pipelines.trajectory import llm
    from repo2rlenv.spec.input import LLMSpec

    class Answer(BaseModel):
        n: int

    for name in ("SPEC", "MODEL", "CACHE_DIR", "BUDGET_USD", "SPENT_USD"):
        monkeypatch.setattr(llm, name, getattr(llm, name))
    calls = []

    def complete(spec, **kwargs):
        calls.append(kwargs)
        return LLMResponse(content='{"n": 1}', usage=None, cost_usd=0.06)

    monkeypatch.setattr(llm, "complete", complete)
    llm.configure(LLMSpec(provider="x", model="y"), cache_dir=tmp_path, budget_usd=0.1)

    llm.ask("s", "first", Answer)
    llm.ask("s", "second", Answer)  # $0.06 spent, still under $0.10
    assert llm.ask("s", "first", Answer).n == 1  # cached: free, allowed past the cap
    with pytest.raises(llm.BudgetExceeded):
        llm.ask("s", "third", Answer)
    assert len(calls) == 2 and llm.spent_usd() == pytest.approx(0.12)


def test_spend_option_defaults_to_5_and_zero_is_unlimited():
    from repo2rlenv.spec.options import parse_options

    assert parse_options("trajectory_to_env", {}).max_llm_spend_usd == 5.0
    assert parse_options("trajectory_to_env", {"max_llm_spend_usd": "0"}).max_llm_spend_usd is None


@pytest.mark.parametrize(
    ("fmt", "row"),
    [
        ("claude-code", {"type": "user", "message": {"content": "hello"}}),
        (
            "codex",
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "hello"},
            },
        ),
        ("pi", {"type": "message", "message": {"role": "user", "content": "hello"}}),
    ],
)
def test_non_object_rows_do_not_abort_session_conversion(tmp_path, fmt, row):
    import json

    from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions

    message = json.dumps(row) + "\n"
    bad_rows = 'null\n[]\n"text"\n42\nfalse\n'
    (tmp_path / "a.jsonl").write_text(bad_rows + message, encoding="utf-8")
    (tmp_path / "b.jsonl").write_text(message, encoding="utf-8")

    first, second = convert_sessions(tmp_path, fmt, tmp_path, None)
    for path, count in [(first, 5), (second, 0)]:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["extra"]["unparsed_lines"] == count
        assert data["steps"][0]["message"] == "hello"


def test_compressed_session_discovery_and_replay(tmp_path):
    import json

    from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions

    zstd = pytest.importorskip("compression.zstd")
    logs = tmp_path / "logs"
    logs.mkdir()
    compressed = logs / "a.jsonl.zst"
    rows = [
        {"type": "message", "role": "user", "content": "检查测试"},
        {
            "type": "function_call",
            "call_id": "t1",
            "name": "exec_command",
            "arguments": {"cmd": "pytest"},
        },
        {"type": "function_call_output", "call_id": "t1", "output": "Process exited with code 1"},
    ]
    data = b"null\n" + b"".join(
        (json.dumps({"type": "response_item", "payload": p}, ensure_ascii=False) + "\n").encode()
        for p in rows
    )
    (logs / "a.jsonl.tmp").write_bytes(data)
    compressed.write_bytes(zstd.compress(data))
    (logs / "b.jsonl").write_bytes(data)
    (logs / "c.jsonl.zst").write_bytes(zstd.compress(data))

    first, second = convert_sessions(tmp_path, "codex", tmp_path, limit=2)
    packed, plain = Trajectory.load(first), Trajectory.load(second)
    assert packed.source == str(compressed.resolve())
    assert plain.source == str((logs / "b.jsonl").resolve())
    assert packed.steps == plain.steps
    assert packed.user_messages() == [(1, "检查测试")]
    assert packed.data["extra"]["unparsed_lines"] == 1
    runs, _ = packed.replay()
    assert [(run.command, run.exit_code) for run in runs] == [("pytest", 1)]


def test_compressed_session_limit_and_truncation(tmp_path, monkeypatch):
    from repo2rlenv.pipelines.trajectory import adapters
    from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions

    zstd = pytest.importorskip("compression.zstd")
    data = b'{"type":"user","message":{"content":"hello"}}\n'
    monkeypatch.setattr(adapters, "MAX_DECOMPRESSED_BYTES", len(data))
    session = tmp_path / "a.jsonl.zst"
    session.write_bytes(zstd.compress(data))
    [path] = convert_sessions(session, "claude-code", tmp_path, None)
    assert Trajectory.load(path).user_messages() == [(1, "hello")]

    session.write_bytes(zstd.compress(data) + zstd.compress(b"x"))
    (tmp_path / "b.jsonl.zst").write_bytes(zstd.compress(data)[:-1])
    (tmp_path / "c.jsonl.zst").write_bytes(b"not a Zstandard frame")
    (tmp_path / "d.jsonl").write_bytes(data)
    oversized, truncated, invalid, good = convert_sessions(tmp_path, "claude-code", tmp_path, None)
    with pytest.raises(ValueError, match="exceeds"):
        Trajectory.load(oversized)
    with pytest.raises(ValueError, match="Zstandard"):
        Trajectory.load(truncated)
    with pytest.raises(ValueError, match="Zstandard"):
        Trajectory.load(invalid)
    assert Trajectory.load(good).user_messages() == [(1, "hello")]


def test_compressed_session_without_zstd_explains_how_to_proceed(tmp_path, monkeypatch):
    import sys

    from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions

    monkeypatch.setitem(sys.modules, "compression", None)
    session = tmp_path / "missing.jsonl.zst"
    session.write_bytes(b"")
    [path] = convert_sessions(session, "codex", tmp_path, None)
    with pytest.raises(ValueError, match=r"Python 3\.14.*decompress"):
        Trajectory.load(path)


def test_session_logs_convert_without_the_locale_encoding(tmp_path):
    """Windows decodes default-encoding text I/O as cp1252, which rejects most UTF-8 session logs.

    `-X warn_default_encoding` makes every such call visible on any OS, so this fails on Linux too.
    """
    import json
    import subprocess
    import sys

    message = "rename ← to → and keep the ✅"
    session = tmp_path / "sessions" / "session.jsonl"
    session.parent.mkdir()
    row = {"type": "user", "sessionId": "s", "message": {"role": "user", "content": message}}
    session.write_text(json.dumps(row) + "\n", encoding="utf-8")
    converted = tmp_path / "atif"
    converted.mkdir()
    script = (
        "import json, sys, warnings\n"
        "from pathlib import Path\n"
        "from repo2rlenv.pipelines.trajectory.pipeline import convert_sessions, find_trajectories\n"
        "from repo2rlenv.pipelines.trajectory.trajectory import Trajectory\n"
        "warnings.simplefilter('error', EncodingWarning)\n"
        "convert_sessions(Path(sys.argv[1]), 'claude-code', Path(sys.argv[2]), None)\n"
        "[path] = find_trajectories(Path(sys.argv[2]))\n"
        "print(json.dumps(Trajectory.load(path).user_messages()[0][1]))\n"
    )
    result = subprocess.run(
        [sys.executable, "-X", "warn_default_encoding", "-c", script, session.parent, converted],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == message


def test_trajectory_host_text_io_names_an_encoding():
    """Every host-side text read, write and text-mode subprocess in the package names an encoding.

    `assets/` is skipped: those scripts run inside the Linux task image.
    """
    import ast
    from pathlib import Path

    import repo2rlenv.pipelines.trajectory as package

    root = Path(package.__file__).parent
    offenders = []
    for path in sorted(root.rglob("*.py")):
        if "assets" in path.relative_to(root).parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            keywords = {keyword.arg for keyword in node.keywords}
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("read_text", "write_text"):
                text_io = True
            elif isinstance(func, ast.Name) and func.id == "open":
                mode = node.args[1] if len(node.args) > 1 else None
                mode = next((k.value for k in node.keywords if k.arg == "mode"), mode)
                text_io = not (isinstance(mode, ast.Constant) and "b" in str(mode.value))
            else:
                text_io = bool(keywords & {"text", "universal_newlines"})
            if text_io and "encoding" not in keywords:
                offenders.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    assert offenders == [], f'add encoding="utf-8" to: {offenders}'
