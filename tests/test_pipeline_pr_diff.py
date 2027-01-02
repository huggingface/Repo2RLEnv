"""Tests for `pipelines.pr_diff` — instruction-text construction.

Focus is on the v0.8.3 Arc 1 optimization: broaden the info-leak strip
so PR descriptions don't hint at the patch the agent is supposed to
produce. We strip:

  - Closes / Fixes / Resolves #N  (including multi like "Closes #1, #2")
  - See / Refs / Follow-up to #N
  - Markdown issue links `[#N](url)`
  - Bare github.com /pull/, /issues/, /commit/ URLs
  - Trailer lines (Co-authored-by, Signed-off-by, Reviewed-by, Acked-by)
  - Squash-merge "(#N)" suffix in the title
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from repo2rlenv.github import PullRequestSummary
from repo2rlenv.pipelines.pr_diff import (
    _build_instruction,
    _harbor_content_hash,
    _pr_diff_aux_files,
    _quality_filter,
    _strip_info_leak,
    build_pr_diff_environment_dockerfile,
    build_pr_diff_eval_script,
    migrate_pr_diff_task,
)
from repo2rlenv.spec.options import PRDiffOptions


def _pr(*, title: str = "Fix the bug", body: str = "") -> PullRequestSummary:
    """Build a minimal PullRequestSummary stub."""
    return PullRequestSummary(
        number=1,
        title=title,
        body=body,
        state="closed",
        merged_at="2026-01-01T00:00:00Z",
        base_ref="main",
        base_sha="0" * 40,
        head_sha="1" * 40,
        is_draft=False,
        url="https://github.com/example/repo/pull/1",
        changed_files=["a.py"],
    )


# ---------------------------------------------------------------------------
# _strip_info_leak
# ---------------------------------------------------------------------------


def test_strips_closes_fixes_resolves() -> None:
    out = _strip_info_leak("Fix it.  Closes #42")
    assert "Closes" not in out
    assert "#42" not in out
    assert "Fix it" in out


def test_strips_multi_closes() -> None:
    out = _strip_info_leak("rolls up everything. Fixes #1, #2, #3 — and that's all.")
    assert "#1" not in out and "#2" not in out and "#3" not in out
    assert "Fixes" not in out
    assert "rolls up everything" in out


def test_strips_see_refs_follow_up() -> None:
    cases = [
        "See #99",
        "Refs #99",
        "ref #99",
        "see also #99",
        "Follow-up to #99",
        "follow up to #99",
    ]
    for c in cases:
        out = _strip_info_leak(f"Context. {c}. Done.")
        assert "#99" not in out, f"failed to strip {c!r} → {out!r}"


def test_strips_markdown_issue_link() -> None:
    out = _strip_info_leak("Background in [#1234](https://github.com/x/y/issues/1234).")
    assert "#1234" not in out
    assert "https://github.com" not in out
    assert "Background in" in out


def test_strips_bare_github_pull_url() -> None:
    cases = [
        "https://github.com/foo/bar/pull/42",
        "https://github.com/foo/bar/issues/42",
        "https://github.com/foo/bar/commit/abc123def456",
    ]
    for url in cases:
        out = _strip_info_leak(f"See {url} for details.")
        assert "github.com" not in out, f"failed for {url}"


def test_strips_trailer_lines() -> None:
    body = (
        "The real bug is in the parser.\n"
        "\n"
        "Co-authored-by: Someone Else <e@example.com>\n"
        "Signed-off-by: Approver <a@example.com>\n"
        "Reviewed-by: Reviewer <r@example.com>\n"
    )
    out = _strip_info_leak(body)
    assert "Co-authored-by" not in out
    assert "Signed-off-by" not in out
    assert "Reviewed-by" not in out
    assert "The real bug is in the parser" in out


def test_keeps_legitimate_text() -> None:
    body = (
        "Users report that `Choice('a','b').convert('c')` raises.\n"
        "It should raise BadParameter not a plain ValueError."
    )
    # No leak patterns → body should pass through verbatim (modulo trailing trim)
    out = _strip_info_leak(body)
    assert out == body


def test_squeezes_whitespace_after_strip() -> None:
    body = "Useful text.\n\n\n\nMore useful text."
    out = _strip_info_leak(body)
    # Triple+ blank lines collapse to a single blank line
    assert "\n\n\n" not in out


# ---------------------------------------------------------------------------
# _build_instruction
# ---------------------------------------------------------------------------


def test_squash_suffix_stripped_from_title() -> None:
    pr = _pr(title="Fix the bug (#1234)", body="")
    instr = _build_instruction(pr)
    assert "**Title:** Fix the bug\n" in instr
    assert "(#1234)" not in instr


def test_title_drops_parenthesized_closes_marker() -> None:
    """Real-world title from stretchr/testify#1888:
    "assert: fix NotSubset error messages using %#v instead of %q (fixes #1800)"
    """
    pr = _pr(
        title="assert: fix NotSubset error messages using %#v instead of %q (fixes #1800)",
        body="",
    )
    instr = _build_instruction(pr)
    assert "fixes #1800" not in instr
    assert "#1800" not in instr
    assert "assert: fix NotSubset" in instr


def test_strips_redirect_github_url() -> None:
    """Dependabot release notes commonly embed `https://redirect.github.com/...` —
    these still leak the answer.
    """
    body = "Pulls in github-script fixes via https://redirect.github.com/x/y/pull/1929 — done."
    out = _strip_info_leak(body)
    assert "redirect.github.com" not in out
    assert "pull/1929" not in out


def test_strips_closes_with_markdown_issue_link() -> None:
    """`Closes [#1234](url)` — the markdown-link form of a Closes/Fixes ref.

    Before the fix, _CLOSES_RE only handled bare `Closes #N`, so the
    markdown-link form left the `Closes ` keyword orphaned in the output.
    """
    body = "Background prose. Closes [#1234](https://github.com/x/y/issues/1234). More."
    out = _strip_info_leak(body)
    assert "Closes" not in out
    assert "#1234" not in out
    assert "github.com" not in out
    assert "Background prose" in out
    assert "More." in out


def test_strips_multi_closes_with_markdown_links() -> None:
    """`Fixes [#1](url), [#2](url)` — closes-list of markdown-link refs."""
    body = (
        "Refactors the parser. "
        "Fixes [#1](https://github.com/x/y/issues/1), [#2](https://github.com/x/y/issues/2). End."
    )
    out = _strip_info_leak(body)
    assert "Fixes" not in out
    assert "#1" not in out and "#2" not in out
    assert "github.com" not in out
    assert "Refactors the parser" in out


def test_strips_descriptive_markdown_gh_link() -> None:
    """`[some descriptive text](https://github.com/x/y/pull/N)` — markdown link
    whose link-text isn't `[#N]` but whose URL still leaks the answer.

    Before the fix, the bare-URL regex stripped the URL but left orphaned
    `[some descriptive text]()` brackets behind.
    """
    body = (
        "There's a deep discussion in "
        "[my detailed analysis](https://github.com/x/y/pull/1234) you should read."
    )
    out = _strip_info_leak(body)
    assert "github.com" not in out
    assert "pull/1234" not in out
    # No orphaned empty markdown brackets
    assert "[" not in out and "]()" not in out
    assert "There's a deep discussion in" in out


def test_strips_see_with_markdown_issue_link() -> None:
    body = "Context here. See [#42](https://github.com/x/y/issues/42)."
    out = _strip_info_leak(body)
    assert "See" not in out
    assert "#42" not in out
    assert "Context here." in out


def test_empty_body_emits_placeholder() -> None:
    pr = _pr(title="No description here", body="")
    instr = _build_instruction(pr)
    assert "(no description provided in source PR)" in instr


_TEMPLATE_COMMENT = """<!--
Before opening a PR, open a ticket describing the issue.

fixes #<issue number>
-->
"""


def test_strips_pr_template_comments() -> None:
    out = _strip_info_leak(f"{_TEMPLATE_COMMENT}\nThe pager hangs.\n\n<!-- one --> <!-- two -->")
    assert out == "The pager hangs."


def test_pr_with_only_template_comments_has_no_description() -> None:
    pr = _pr(title="Merge stable into main", body=_TEMPLATE_COMMENT)
    assert "(no description provided in source PR)" in _build_instruction(pr)

    diff = "diff --git a/a.py b/a.py\n@@ -1,2 +1,2 @@\n-a\n-b\n+c\n+d\n"
    assert _quality_filter(pr, diff, PRDiffOptions()) == "instruction_too_thin"


def test_body_only_links_collapses_to_placeholder() -> None:
    """If the body is just a closes-link and nothing else, we still emit
    the placeholder rather than an empty Description section."""
    pr = _pr(title="Trivial", body="Closes #99")
    instr = _build_instruction(pr)
    assert "(no description provided in source PR)" in instr


def test_full_instruction_shape() -> None:
    pr = _pr(
        title="Fix Choice.convert to raise BadParameter",
        body=(
            "The current implementation raises ValueError. "
            "Closes #1234. See https://github.com/pallets/click/issues/1234 for context."
        ),
    )
    instr = _build_instruction(pr)
    assert "# Issue" in instr
    assert "Fix Choice.convert" in instr
    assert "Closes #1234" not in instr
    assert "github.com" not in instr
    assert "## Task" in instr
    # New harbor-runnable task — agent edits files directly; verifier captures
    # changes via git diff and scores them with SWE-RL-style similarity.
    assert "Edit files in place" in instr
    assert "diff-similarity" in instr


# ---------------------------------------------------------------------------
# build_pr_diff_environment_dockerfile + build_pr_diff_eval_script
# ---------------------------------------------------------------------------


def test_dockerfile_starts_from_python_slim() -> None:
    df = build_pr_diff_environment_dockerfile(
        repo_url="https://github.com/pallets/click.git",
        base_commit="abc1234567890",
    )
    assert "FROM python:3.12-slim" in df
    assert "apt-get install" in df and "git" in df
    assert "git clone --filter=blob:none https://github.com/pallets/click.git /workspace" in df
    assert "git reset --hard abc1234567890" in df


def test_dockerfile_does_not_contain_the_oracle() -> None:
    """The oracle must NOT be baked into the agent's image — it ships as a
    tests/ aux file Harbor delivers only at verify time. Baking it let the
    agent read /verifier/oracle.patch and `git apply` it for a free 1.0."""
    import base64

    oracle = "diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-old\n+secret_fix\n"
    df = build_pr_diff_environment_dockerfile(
        repo_url="https://github.com/x/y.git",
        base_commit="deadbeef",
    )
    # Neither the oracle text nor its base64 encoding appears in the image.
    assert "secret_fix" not in df
    assert base64.b64encode(oracle.encode()).decode() not in df
    # No /verifier bakes at all.
    assert "/verifier/" not in df
    assert "base64 -d" not in df


def test_aux_files_ship_verifier_oracle_instruction() -> None:
    """The verifier, oracle, and instruction ride in tests/ (verify-time only)."""
    aux = _pr_diff_aux_files(oracle_diff="diff --git a/x b/x\n+fix\n", instruction="# Issue\ndo it")
    assert set(aux) == {
        "tests/verifier.py",
        "tests/capture.py",
        "tests/oracle.patch",
        "tests/instruction.md",
    }
    assert aux["tests/oracle.patch"] == "diff --git a/x b/x\n+fix\n"
    assert "def main" in aux["tests/verifier.py"]


def test_eval_script_shebang_and_paths() -> None:
    es = build_pr_diff_eval_script(base_commit="abc1234567890")
    assert es.startswith("#!/bin/bash")
    assert 'python3 -I "$SCRIPT_DIR/capture.py" /workspace abc1234567890' in es
    assert '"$CAPTURE_DIR/predicted.patch"' in es
    # The verifier + oracle come from tests/ ($SCRIPT_DIR), not the image.
    assert 'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"' in es
    assert '"$SCRIPT_DIR/verifier.py"' in es
    assert '"$SCRIPT_DIR/oracle.patch"' in es
    assert '"$SCRIPT_DIR/instruction.md"' in es
    # The old baked location must be gone (but /logs/verifier/ stays).
    assert "/verifier/verifier.py" not in es
    assert "/verifier/oracle.patch" not in es


def test_eval_script_clears_stale_reward_files() -> None:
    """A tampering agent must not be able to pre-write reward.txt and have it
    stand — the script drops any reward file before the verifier runs."""
    es = build_pr_diff_eval_script(base_commit="abc")
    assert (
        "rm -f /logs/verifier/reward.txt /logs/verifier/reward.json "
        "/logs/verifier/reward-details.json"
    ) in es


@pytest.mark.skipif(os.name == "nt", reason="The emitted verifier runs in a Linux sandbox")
@pytest.mark.parametrize("apply_oracle", [False, True], ids=["no-op", "oracle"])
def test_verify_time_assets_grade_edits_and_remove_forged_rewards(tmp_path: Path, apply_oracle):
    """Execute the emitted shell and real verifier with only paths relocated."""
    workspace = tmp_path / "repo"
    workspace.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True, check=True
        ).stdout

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = workspace / "answer.py"
    source.write_text("answer = 1\n", encoding="utf-8")
    git("add", "answer.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    source.write_text("answer = 2\n", encoding="utf-8")
    oracle = git("diff", "HEAD")
    if not apply_oracle:
        git("checkout", "--", "answer.py")

    rewards = tmp_path / "rewards"
    rewards.mkdir()
    for name, content in (("reward.txt", "1"), ("reward.json", '{"reward": 1}')):
        (rewards / name).write_text(content, encoding="utf-8")
    for name, content in _pr_diff_aux_files(oracle_diff=oracle, instruction="Fix answer").items():
        target = tmp_path / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(content.replace("/logs/verifier", str(rewards)), encoding="utf-8")
    script = build_pr_diff_eval_script(base_commit=base)
    for original, relocated in (
        ("/workspace", workspace),
        ("/logs/verifier", rewards),
        ("/tmp/predicted.patch", tmp_path / "predicted.patch"),
    ):
        script = script.replace(original, shlex.quote(str(relocated)))
    script_path = tmp_path / "tests/test.sh"
    script_path.write_text(script, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("R2E_")}
    env.update(ANTHROPIC_API_KEY="", GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))
    result = subprocess.run(
        ["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Harbor reads reward.json before reward.txt; a forged JSON must not survive.
    assert not (rewards / "reward.json").exists()
    details = json.loads((rewards / "reward-details.json").read_text(encoding="utf-8"))
    if apply_oracle:
        # Ungraded: no reward file either, so Harbor reports VERIFIER_FAILED.
        assert not (rewards / "reward.txt").exists()
        assert details["evaluation_status"] == "ungraded"
        assert details["eval_trustworthy"] is False
        assert details["judge_status"] == "no_api_key"
        assert details["diagnostic_similarity"] == 1.0
        assert (rewards / "predicted.patch").read_text() == oracle
    else:
        assert (rewards / "reward.txt").read_text() == "0.000000\n"
        assert details["evaluation_status"] == "graded"
        assert details["judge_status"] == "empty_predicted"


def test_eval_script_exits_zero() -> None:
    """Verifier writes reward.txt; bash exit code is moot."""
    es = build_pr_diff_eval_script(base_commit="abc")
    assert "exit 0" in es


def test_dockerfile_supports_private_repo_build_arg() -> None:
    """The emitted Dockerfile clones via an optional GITHUB_TOKEN build arg
    so private repos work at consumer build time, then scrubs the remote so
    the token never persists in git config inside the image."""
    df = build_pr_diff_environment_dockerfile(
        repo_url="https://github.com/myorg/private-repo.git",
        base_commit="abc123",
    )
    # Build arg declared, empty default (public repos need no arg).
    assert "ARG GITHUB_TOKEN=" in df
    # Authed clone uses the x-access-token form when the arg is set.
    assert 'x-access-token:"${GITHUB_TOKEN}"@github.com/myorg/private-repo.git' in df
    # Public fallback clone is the clean URL.
    assert "git clone --filter=blob:none https://github.com/myorg/private-repo.git" in df
    # Remote is reset to the clean URL so the token can't leak via git config.
    assert "remote set-url origin https://github.com/myorg/private-repo.git" in df
    # The token itself must never appear literally baked anywhere.
    assert "ghp_" not in df


def test_verifier_source_is_stdlib_only() -> None:
    """The verifier ships to a bare python:3.12-slim container — nothing but stdlib may be imported."""
    import ast
    import sys

    from repo2rlenv.pipelines.pr_diff import _verifier_source

    tree = ast.parse(_verifier_source())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    non_stdlib = sorted(imported - sys.stdlib_module_names)
    assert non_stdlib == [], f"verifier imports non-stdlib modules: {non_stdlib}"


# ---------------------------------------------------------------------------
# migrate_pr_diff_task — repair for tasks emitted before #145
# ---------------------------------------------------------------------------


def _write_old_style_pr_diff_task(
    task_dir: Path,
    *,
    repo_url: str = "https://github.com/x/y.git",
    base_commit: str = "deadbeef1234",
    oracle_diff: str = "diff --git a/x b/x\n+fix\n",
    instruction: str | bytes = "# Issue\ndo it",
    content_hash: str | None = None,
    clone_layout: str = "set_url",
    baked_instruction: str | bytes | None = None,
) -> None:
    """Reconstruct a pre-#145 emitted task: the pattern from #144/#155, not the
    real old builder (removed) — just enough surface for migrate_pr_diff_task
    to detect and repair: the baked-oracle Dockerfile marker, the old test.sh
    shim, and the task.toml fields the migration reads.

    ``clone_layout`` picks how the Dockerfile clones: ``"set_url"`` (clone, then
    ``remote set-url origin``) or ``"plain"`` (a bare ``git clone``, as in the
    earliest published datasets such as ``BurntSushi__ripgrep-3166``).
    ``baked_instruction`` is what the Dockerfile bakes as ``/verifier/instruction.md``
    when it differs from the visible ``instruction.md``. Files are written as
    bytes so an instruction with embedded ``\\r\\n`` round-trips exactly.
    """
    import base64

    import tomli_w

    def raw(value: str | bytes) -> bytes:
        return value if isinstance(value, bytes) else value.encode("utf-8")

    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "instruction.md").write_bytes(raw(instruction))
    (task_dir / "solution").mkdir(exist_ok=True)
    (task_dir / "solution" / "patch.diff").write_bytes(raw(oracle_diff))

    encoded_oracle = base64.b64encode(raw(oracle_diff)).decode("ascii")
    encoded_instruction = base64.b64encode(
        raw(instruction if baked_instruction is None else baked_instruction)
    ).decode("ascii")
    if clone_layout == "plain":
        clone = f"RUN git clone --filter=blob:none {repo_url} /workspace\n"
    else:
        clone = (
            f"RUN git clone --filter=blob:none {repo_url} /workspace \\\n"
            f" && git -C /workspace remote set-url origin {repo_url}\n"
        )
    env_dir = task_dir / "environment"
    env_dir.mkdir(exist_ok=True)
    (env_dir / "Dockerfile").write_bytes(
        (
            "FROM python:3.12-slim\n" + clone + f"RUN git reset --hard {base_commit}\n"
            "RUN mkdir -p /verifier\n"
            f'RUN echo "{encoded_oracle}" | base64 -d > /verifier/oracle.patch\n'
            f'RUN echo "{encoded_instruction}" | base64 -d > /verifier/instruction.md\n'
        ).encode("utf-8")
    )
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test.sh").write_text(
        "#!/bin/bash\npython3 /verifier/verifier.py /verifier/oracle.patch "
        "/tmp/predicted.patch /verifier/instruction.md\n",
        encoding="utf-8",
    )

    resolved_hash = content_hash or _harbor_content_hash(instruction, oracle_diff)
    payload = {
        "version": "1.0",
        "task": {"name": "test/task", "description": "x"},
        "metadata": {
            "difficulty": "medium",
            "category": "bugfix",
            "keywords": [],
            "repo2env": {
                "pipeline": "pr_diff",
                "ref": base_commit,
                "content_hash": resolved_hash,
                "reward_kinds": ["test_execution", "diff_similarity"],
            },
        },
        "agent": {"timeout_sec": 1800.0},
        "verifier": {"timeout_sec": 300.0},
    }
    (task_dir / "task.toml").write_bytes(tomli_w.dumps(payload).encode("utf-8"))


def test_migrate_detects_and_repairs_baked_oracle(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(
        task_dir,
        repo_url="https://github.com/x/y.git",
        base_commit="deadbeef1234",
        oracle_diff="diff --git a/x b/x\n+fix\n",
        instruction="# Issue\ndo it",
    )

    result = migrate_pr_diff_task(task_dir)

    assert result == {"task": "x__y-1", "action": "migrated", "detail": ""}
    dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "base64 -d" not in dockerfile
    assert "/verifier/" not in dockerfile
    assert "git clone --filter=blob:none https://github.com/x/y.git /workspace" in dockerfile
    assert "git reset --hard deadbeef1234" in dockerfile

    test_sh = (task_dir / "tests" / "test.sh").read_text(encoding="utf-8")
    assert '"$SCRIPT_DIR/oracle.patch"' in test_sh
    assert "/verifier/verifier.py" not in test_sh

    aux = _pr_diff_aux_files(oracle_diff="diff --git a/x b/x\n+fix\n", instruction="# Issue\ndo it")
    for relative, content in aux.items():
        assert (task_dir / relative).read_text(encoding="utf-8") == content

    # The oracle itself and the instruction are untouched by the migration.
    assert (task_dir / "instruction.md").read_text(encoding="utf-8") == "# Issue\ndo it"
    assert (task_dir / "solution" / "patch.diff").read_text(
        encoding="utf-8"
    ) == "diff --git a/x b/x\n+fix\n"


@pytest.mark.parametrize("previously_migrated", [False, True])
def test_migrate_refreshes_recorded_inline_recipe(tmp_path: Path, previously_migrated: bool):
    import hashlib
    import tomllib

    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    recipe = task / "environment/Dockerfile"
    manifest = task / "task.toml"
    old = recipe.read_bytes()
    if previously_migrated:
        # Older releases kept the original Dockerfile metadata after rewriting it.
        assert migrate_pr_diff_task(task)["action"] == "migrated"
    original = (
        manifest.read_bytes()
        + (
            "\n[metadata.repo2env.reproducibility]\n"
            'mode = "inline_dockerfile"\n'
            f'inline_recipe_sha256 = "sha256:{hashlib.sha256(old).hexdigest()}"\n'
            f"inline_recipe_lines = {len(old.splitlines())}\n"
            'pushed_by = "original-owner"\n'
        ).encode()
    )
    manifest.write_bytes(original)
    manifest.chmod(0o600)
    original_mode = manifest.stat().st_mode
    before = recipe.read_bytes()
    assert migrate_pr_diff_task(task, dry_run=True)["action"] == "would_migrate"
    assert manifest.read_bytes() == original
    assert recipe.read_bytes() == before

    assert migrate_pr_diff_task(task)["action"] == "migrated"
    final = recipe.read_bytes()
    assert final != old
    expected = tomllib.loads(original.decode())
    expected["metadata"]["repo2env"]["reproducibility"].update(
        inline_recipe_sha256="sha256:" + hashlib.sha256(final).hexdigest(),
        inline_recipe_lines=len(final.splitlines()),
    )
    assert tomllib.loads(manifest.read_text()) == expected
    assert manifest.stat().st_mode == original_mode
    assert migrate_pr_diff_task(task)["action"] == "already_safe"


def test_migrate_does_not_restamp_custom_recipe(tmp_path: Path):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    migrate_pr_diff_task(task)
    recipe = task / "environment/Dockerfile"
    recipe.write_bytes(recipe.read_bytes() + b"RUN echo custom\n")
    manifest = task / "task.toml"
    original = manifest.read_bytes() + (
        b'\n[metadata.repo2env.reproducibility]\nmode = "inline_dockerfile"\n'
        b"inline_recipe_lines = 12\n"
    )
    manifest.write_bytes(original)
    (task / "tests/test.sh").unlink()
    assert migrate_pr_diff_task(task)["action"] == "migrated"
    assert manifest.read_bytes() == original


def test_migrate_preserves_content_hash(tmp_path: Path) -> None:
    """content_hash only ever covers instruction.md + solution/patch.diff — since
    the migration never touches either, a migrated task keeps its identity."""
    task_dir = tmp_path / "x__y-1"
    oracle = "diff --git a/x b/x\n+fix\n"
    instruction = "# Issue\ndo it"
    _write_old_style_pr_diff_task(task_dir, oracle_diff=oracle, instruction=instruction)
    before = _harbor_content_hash(instruction, oracle)

    migrate_pr_diff_task(task_dir)

    after = _harbor_content_hash(
        (task_dir / "instruction.md").read_text(encoding="utf-8"),
        (task_dir / "solution" / "patch.diff").read_text(encoding="utf-8"),
    )
    assert before == after


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    migrate_pr_diff_task(task_dir)

    second = migrate_pr_diff_task(task_dir)

    assert second == {"task": "x__y-1", "action": "already_safe", "detail": ""}


def test_migrate_dry_run_does_not_write(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    original_dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")

    result = migrate_pr_diff_task(task_dir, dry_run=True)

    assert result == {"task": "x__y-1", "action": "would_migrate", "detail": ""}
    assert (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8") == (
        original_dockerfile
    )
    assert not (task_dir / "tests" / "oracle.patch").exists()


def test_migrate_skips_non_pr_diff_task(tmp_path: Path) -> None:
    import tomli_w

    task_dir = tmp_path / "other-task"
    task_dir.mkdir()
    payload = {
        "version": "1.0",
        "task": {"name": "test/other", "description": "x"},
        "metadata": {"repo2env": {"pipeline": "pr_runtime"}},
    }
    (task_dir / "task.toml").write_bytes(tomli_w.dumps(payload).encode("utf-8"))

    result = migrate_pr_diff_task(task_dir)

    assert result == {"task": "other-task", "action": "skipped", "detail": "not a pr_diff task"}


def test_migrate_already_safe_task_is_a_noop(tmp_path: Path) -> None:
    """A task already emitted by the fixed generator has no baked-oracle marker
    in its Dockerfile and ships every grading asset — migrate must recognize
    that and touch nothing."""
    task_dir = tmp_path / "x__y-1"
    task_dir.mkdir()
    (task_dir / "instruction.md").write_bytes(b"i")
    (task_dir / "solution").mkdir()
    (task_dir / "solution/patch.diff").write_bytes(b"d\n")
    env_dir = task_dir / "environment"
    env_dir.mkdir()
    (env_dir / "Dockerfile").write_text(
        build_pr_diff_environment_dockerfile(
            repo_url="https://github.com/x/y.git", base_commit="deadbeef"
        ),
        encoding="utf-8",
    )
    (task_dir / "tests").mkdir()
    (task_dir / "tests" / "test.sh").write_text(
        build_pr_diff_eval_script(base_commit="deadbeef"), encoding="utf-8"
    )
    for relative, content in _pr_diff_aux_files(oracle_diff="d\n", instruction="i").items():
        (task_dir / relative).write_text(content, encoding="utf-8")

    import tomli_w

    payload = {
        "version": "1.0",
        "task": {"name": "test/task", "description": "x"},
        "metadata": {"repo2env": {"pipeline": "pr_diff", "ref": "deadbeef"}},
    }
    (task_dir / "task.toml").write_bytes(tomli_w.dumps(payload).encode("utf-8"))

    result = migrate_pr_diff_task(task_dir)

    assert result == {"task": "x__y-1", "action": "already_safe", "detail": ""}


def test_migrate_flags_content_hash_mismatch_instead_of_silently_rewriting(
    tmp_path: Path,
) -> None:
    """If instruction.md/solution/patch.diff on disk don't hash to the
    content_hash task.toml claims, something is inconsistent — refuse to
    auto-migrate rather than paper over it."""
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir, content_hash="sha256:" + "0" * 64)
    original_dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "error"
    assert "content_hash mismatch" in result["detail"]
    assert (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8") == (
        original_dockerfile
    )


def test_migrate_reports_error_for_missing_task_toml(tmp_path: Path) -> None:
    task_dir = tmp_path / "empty"
    task_dir.mkdir()

    result = migrate_pr_diff_task(task_dir)

    assert result == {"task": "empty", "action": "error", "detail": "no task.toml"}


# -- review regressions on #157 ---------------------------------------------


def test_migrate_recovers_repo_url_from_plain_git_clone_layout(tmp_path: Path) -> None:
    """The earliest published datasets (e.g. BurntSushi__ripgrep-3166) clone with a
    bare ``git clone`` and never run ``remote set-url`` — the URL must still be
    recovered from the clone line."""
    task_dir = tmp_path / "BurntSushi__ripgrep-3166"
    _write_old_style_pr_diff_task(
        task_dir, repo_url="https://github.com/BurntSushi/ripgrep.git", clone_layout="plain"
    )

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "migrated", result
    dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert (
        "git clone --filter=blob:none https://github.com/BurntSushi/ripgrep.git /workspace"
        in dockerfile
    )
    assert "/verifier/" not in dockerfile


def test_migrate_keeps_crlf_instruction_byte_exact(tmp_path: Path) -> None:
    """Real instructions embed ``\\r\\n``. A universal-newline read rewrites them, which
    fails the content_hash check on a healthy task and would corrupt the copy the
    verifier reads. Everything is read and written as bytes."""
    task_dir = tmp_path / "x__y-1"
    instruction = b"# Issue\n\nThis finishes what I started in commit\r\na6e0be3c.\n"
    _write_old_style_pr_diff_task(task_dir, instruction=instruction)

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "migrated", result
    assert (task_dir / "tests" / "instruction.md").read_bytes() == instruction
    assert (task_dir / "instruction.md").read_bytes() == instruction


def test_migrate_reports_baked_vs_visible_instruction_mismatch(tmp_path: Path) -> None:
    """When task.toml's hash matches the instruction baked into the image but not
    the visible instruction.md, say so explicitly — and keep refusing to migrate."""
    task_dir = tmp_path / "x__y-1"
    oracle = "diff --git a/x b/x\n+fix\n"
    _write_old_style_pr_diff_task(
        task_dir,
        oracle_diff=oracle,
        instruction="# Issue\nnewer visible text",
        baked_instruction="# Issue\nolder baked text",
        content_hash=_harbor_content_hash("# Issue\nolder baked text", oracle),
    )
    original = (task_dir / "environment" / "Dockerfile").read_bytes()

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "error"
    assert "content_hash mismatch" in result["detail"]
    assert "baked into environment/Dockerfile" in result["detail"]
    assert (task_dir / "environment" / "Dockerfile").read_bytes() == original


def test_migrate_failed_write_leaves_task_unrepaired_and_retry_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write failing after the Dockerfile was rewritten used to leave a task that
    a retry called ``already_safe`` with grading assets missing. The repair is now
    staged and the Dockerfile swapped last, so a failure leaves it unrepaired."""
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    original = (task_dir / "environment" / "Dockerfile").read_bytes()
    real_chmod = Path.chmod

    def flaky_chmod(self: Path, mode: int) -> None:
        if self.name.startswith(".verifier.py."):
            raise OSError("staging failed")
        real_chmod(self, mode)

    monkeypatch.setattr(Path, "chmod", flaky_chmod)
    failed = migrate_pr_diff_task(task_dir)
    monkeypatch.undo()

    assert failed["action"] == "error"
    assert "staging failed" in failed["detail"]
    assert (task_dir / "environment" / "Dockerfile").read_bytes() == original
    assert not list(task_dir.rglob("*.migrate-tmp"))

    retry = migrate_pr_diff_task(task_dir)

    assert retry["action"] == "migrated", retry
    assert (task_dir / "tests" / "verifier.py").is_file()


def test_migrate_rebuilds_missing_assets_behind_an_already_safe_dockerfile(
    tmp_path: Path,
) -> None:
    """A safe Dockerfile is not enough: tasks a previous run left half-repaired
    (Dockerfile rewritten, ``tests/`` incomplete) must be finished, not skipped."""
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    migrate_pr_diff_task(task_dir)
    safe_dockerfile = (task_dir / "environment" / "Dockerfile").read_bytes()
    (task_dir / "tests" / "verifier.py").unlink()

    dry = migrate_pr_diff_task(task_dir, dry_run=True)
    result = migrate_pr_diff_task(task_dir)

    assert dry["action"] == "would_migrate"
    assert result["action"] == "migrated"
    assert (task_dir / "tests" / "verifier.py").is_file()
    assert (task_dir / "environment" / "Dockerfile").read_bytes() == safe_dockerfile


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/user")


def test_migrate_ignores_preplanted_temporary_symlink(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    sentinel = tmp_path / "outside.txt"
    sentinel.write_bytes(b"keep me")
    planted = task_dir / "tests" / "verifier.py.migrate-tmp"
    _symlink_or_skip(planted, sentinel)

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "migrated", result
    assert sentinel.read_bytes() == b"keep me"
    assert planted.is_symlink()
    assert not (task_dir / "tests" / "verifier.py").is_symlink()
    assert list(task_dir.rglob("*.migrate-tmp")) == [planted]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs only")
def test_migrate_never_opens_preplanted_temporary_fifo(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    planted = task_dir / "tests" / "verifier.py.migrate-tmp"
    os.mkfifo(planted)

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "migrated", result
    assert planted.is_fifo()
    assert (task_dir / "tests" / "verifier.py").is_file()
    assert list(task_dir.rglob("*.migrate-tmp")) == [planted]


def test_migrate_rejects_symlinked_tests_dir_without_writing_outside(tmp_path: Path) -> None:
    task_dir = tmp_path / "x__y-1"
    _write_old_style_pr_diff_task(task_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (task_dir / "tests" / "test.sh").unlink()
    (task_dir / "tests").rmdir()
    _symlink_or_skip(task_dir / "tests", outside)
    original = (task_dir / "environment" / "Dockerfile").read_bytes()

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "error"
    assert "symlink" in result["detail"]
    assert list(outside.iterdir()) == []
    assert (task_dir / "environment" / "Dockerfile").read_bytes() == original


def test_migrate_rejects_symlinked_task_toml_and_instruction(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("do not read", encoding="utf-8")

    linked_instruction = tmp_path / "a__b-1"
    _write_old_style_pr_diff_task(linked_instruction)
    (linked_instruction / "instruction.md").unlink()
    _symlink_or_skip(linked_instruction / "instruction.md", secret)
    result = migrate_pr_diff_task(linked_instruction)
    assert result["action"] == "error"
    assert "instruction.md is a symlink" in result["detail"]

    linked_toml = tmp_path / "c__d-1"
    linked_toml.mkdir()
    _symlink_or_skip(linked_toml / "task.toml", secret)
    result = migrate_pr_diff_task(linked_toml)
    assert result["action"] == "error"
    assert "task.toml is a symlink" in result["detail"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs only")
def test_migrate_rejects_non_regular_task_toml_without_opening_it(tmp_path: Path) -> None:
    """Opening a FIFO blocks forever; the type check has to precede any read."""
    task_dir = tmp_path / "x__y-1"
    task_dir.mkdir()
    os.mkfifo(task_dir / "task.toml")

    result = migrate_pr_diff_task(task_dir)

    assert result["action"] == "error"
    assert "not a regular file" in result["detail"]


@pytest.mark.skipif(os.name == "nt", reason="The emitted verifier runs in a Linux sandbox")
def test_capture_failure_the_agent_caused_is_a_graded_zero(tmp_path: Path):
    """Deleting the Git object store breaks capture. The agent can do that, so
    the run is a graded 0 rather than an ungraded run RL would drop."""
    workspace = tmp_path / "repo"
    workspace.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True, check=True
        ).stdout

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (workspace / "answer.py").write_text("answer = 1\n", encoding="utf-8")
    git("add", "answer.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    shutil.rmtree(workspace / ".git" / "objects")

    rewards = tmp_path / "rewards"
    rewards.mkdir()
    oracle = "diff --git a/answer.py b/answer.py\n"
    for name, content in _pr_diff_aux_files(oracle_diff=oracle, instruction="Fix answer").items():
        target = tmp_path / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(content.replace("/logs/verifier", str(rewards)), encoding="utf-8")
    script = build_pr_diff_eval_script(base_commit=base)
    for original, relocated in (
        ("/workspace", workspace),
        ("/logs/verifier", rewards),
        ("/tmp/predicted.patch", tmp_path / "predicted.patch"),
    ):
        script = script.replace(original, shlex.quote(str(relocated)))
    script_path = tmp_path / "tests/test.sh"
    script_path.write_text(script, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("R2E_")}
    env.update(ANTHROPIC_API_KEY="", GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))
    result = subprocess.run(
        ["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert float((rewards / "reward.txt").read_text()) == 0.0
    details = json.loads((rewards / "reward-details.json").read_text(encoding="utf-8"))
    assert details["capture_status"] == "error"
    assert details["evaluation_status"] == "graded"


@pytest.mark.skipif(os.name == "nt", reason="The emitted verifier runs in a Linux sandbox")
def test_verifier_crash_is_ungraded_with_a_sidecar(tmp_path: Path):
    """A crashed verifier has no verdict: no reward file (even a partial one),
    and reward-details.json says why."""
    workspace = tmp_path / "repo"
    workspace.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True, check=True
        ).stdout

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (workspace / "answer.py").write_text("answer = 1\n", encoding="utf-8")
    git("add", "answer.py")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (workspace / "answer.py").write_text("answer = 2\n", encoding="utf-8")

    rewards = tmp_path / "rewards"
    rewards.mkdir()
    oracle = "diff --git a/answer.py b/answer.py\n"
    for name, content in _pr_diff_aux_files(oracle_diff=oracle, instruction="Fix answer").items():
        target = tmp_path / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(content.replace("/logs/verifier", str(rewards)), encoding="utf-8")
    # Writes a partial reward, then crashes.
    (tmp_path / "tests/verifier.py").write_text(
        f"open({str(rewards / 'reward.txt')!r}, 'w').write('1.0')\nraise SystemExit(3)\n",
        encoding="utf-8",
    )
    script = build_pr_diff_eval_script(base_commit=base)
    for original, relocated in (("/workspace", workspace), ("/logs/verifier", rewards)):
        script = script.replace(original, shlex.quote(str(relocated)))
    script_path = tmp_path / "tests/test.sh"
    script_path.write_text(script, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("R2E_")}
    env.update(GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))
    result = subprocess.run(
        ["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (rewards / "reward.txt").exists()
    assert not (rewards / "reward.json").exists()
    details = json.loads((rewards / "reward-details.json").read_text(encoding="utf-8"))
    assert details == {
        "final_reward": None,
        "reward": None,
        "evaluation_status": "ungraded",
        "eval_trustworthy": False,
        "verifier_status": "error",
    }


@pytest.mark.parametrize(
    "asset",
    [
        "tests/test.sh",
        "tests/verifier.py",
        "tests/capture.py",
        "tests/oracle.patch",
        "tests/instruction.md",
    ],
)
def test_migrate_refreshes_stale_assets_even_when_every_file_exists(tmp_path: Path, asset: str):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task, instruction=b"# Issue\r\ndo it\r\n")
    migrate_pr_diff_task(task)
    expected = (task / asset).read_bytes()
    (task / asset).write_bytes(b"old grading asset\n")
    before = {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()}

    assert migrate_pr_diff_task(task, dry_run=True)["action"] == "would_migrate"
    assert {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()} == before
    assert migrate_pr_diff_task(task)["action"] == "migrated"
    assert (task / asset).read_bytes() == expected
    for relative in [
        "instruction.md",
        "solution/patch.diff",
        "task.toml",
        "environment/Dockerfile",
    ]:
        assert (task / relative).read_bytes() == before[Path(relative)]
    assert migrate_pr_diff_task(task)["action"] == "already_safe"


def test_migrate_checks_identity_before_reporting_already_safe(tmp_path: Path):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    migrate_pr_diff_task(task)
    (task / "instruction.md").write_bytes(b"changed task\n")
    before = {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()}
    for dry_run in (True, False):
        result = migrate_pr_diff_task(task, dry_run=dry_run)
        assert result["action"] == "error"
        assert "content_hash mismatch" in result["detail"]
    assert {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()} == before


def test_migrate_dry_run_rejects_undecodable_input_like_apply(tmp_path: Path):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task, instruction=b"\xff")
    dry = migrate_pr_diff_task(task, dry_run=True)
    applied = migrate_pr_diff_task(task)
    assert dry == applied
    assert dry["action"] == "error"
    assert "cannot decode" in dry["detail"]


def test_migrate_refresh_retries_a_partly_committed_asset_update(tmp_path: Path, monkeypatch):
    import os

    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    migrate_pr_diff_task(task)
    for relative in ("tests/test.sh", "tests/verifier.py"):
        (task / relative).write_bytes(b"old grader\n")
    replace = os.replace

    def fail_verifier(source, destination):
        if Path(destination).name == "verifier.py":
            raise OSError("swap failed")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_verifier)
        assert migrate_pr_diff_task(task)["action"] == "error"
    assert not list(task.rglob("*.migrate-tmp"))
    assert (task / "tests/verifier.py").read_bytes() == b"old grader\n"
    assert migrate_pr_diff_task(task)["action"] == "migrated"
    assert migrate_pr_diff_task(task)["action"] == "already_safe"


@pytest.mark.parametrize(
    "relative",
    ["task.toml", "environment/Dockerfile", "instruction.md", "tests/test.sh"],
)
def test_migrate_unreadable_file_is_reported_without_writes(tmp_path, monkeypatch, relative):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    migrate_pr_diff_task(task)
    before = {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()}
    read_bytes, read_text = Path.read_bytes, Path.read_text

    def deny_read_bytes(path):
        if path == task / relative:
            raise PermissionError("unreadable fixture")
        return read_bytes(path)

    def deny_read_text(path, *args, **kwargs):
        if path == task / relative:
            raise PermissionError("unreadable fixture")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_read_bytes)
        patch.setattr(Path, "read_text", deny_read_text)
        for dry_run in (True, False):
            result = migrate_pr_diff_task(task, dry_run=dry_run)
            assert result["action"] == "error"
            assert "unreadable fixture" in result["detail"]
    assert {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "config",
    [
        'metadata = "invalid"\n',
        "[metadata]\nrepo2env = []\n",
        '[metadata.repo2env]\npipeline = "pr_diff"\nref = 42\n',
    ],
)
def test_migrate_reports_invalid_metadata_types(tmp_path, config):
    task = tmp_path / "task"
    _write_old_style_pr_diff_task(task)
    (task / "task.toml").write_text(config)
    before = {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()}
    for dry_run in (True, False):
        assert migrate_pr_diff_task(task, dry_run=dry_run)["action"] == "error"
    assert {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()} == before


def test_migrate_cli_continues_after_an_unreadable_task(tmp_path, monkeypatch):
    from argparse import Namespace

    from repo2rlenv.cli import cmd_migrate

    broken, good = tmp_path / "a-broken", tmp_path / "b-good"
    for task in (broken, good):
        _write_old_style_pr_diff_task(task)
        migrate_pr_diff_task(task)
        (task / "tests/verifier.py").write_text("stale verifier\n")
    read_bytes = Path.read_bytes

    def deny(path):
        if path == broken / "tests/verifier.py":
            raise PermissionError("unreadable fixture")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", deny)
    assert cmd_migrate(Namespace(path=str(tmp_path), apply=True)) == 1
    assert migrate_pr_diff_task(good)["action"] == "already_safe"
    assert read_bytes(broken / "tests/verifier.py") == b"stale verifier\n"
