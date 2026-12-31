"""Node test commands are frozen against base at generation."""

from __future__ import annotations

import json

from repo2rlenv.pipelines._node_runner import freeze_node_commands


def _reader(files: dict[str, str]):
    return lambda path: files.get(path)


def _package(**fields) -> str:
    return json.dumps({"name": "pkg", **fields})


def test_npm_test_becomes_the_base_script_with_pre_and_post_and_jest_flags():
    files = {
        "package.json": _package(
            scripts={"pretest": "node build.js", "test": "jest --runInBand", "posttest": "echo ok"},
            jest={"testEnvironment": "node"},
        )
    }
    [cmd] = freeze_node_commands(["npm test -- src/a.test.js"], _reader(files))
    assert cmd == (
        'export PATH="$PWD/node_modules/.bin:$PATH" && ( node build.js ) && '
        "( jest --config package.json --ci --verbose --runInBand src/a.test.js ) && ( echo ok )"
    )


def test_jest_config_file_wins_and_npx_calls_are_flagged():
    files = {"package.json": _package(), "jest.config.js": "module.exports = {}"}
    [cmd] = freeze_node_commands(["npx jest src"], _reader(files))
    assert "npx jest --config jest.config.js --ci --verbose src" in cmd


def test_nested_npm_run_is_resolved():
    files = {"package.json": _package(scripts={"test": "npm run unit", "unit": "jest"})}
    [cmd] = freeze_node_commands(["npm test"], _reader(files))
    assert "npm run" not in cmd and "jest --ci --verbose" in cmd


def test_mocha_drops_config_only_when_base_has_none():
    bare = {"package.json": _package(scripts={"test": "mocha test/"})}
    [cmd] = freeze_node_commands(["npm test"], _reader(bare))
    assert "mocha --no-config --no-package --reporter spec test/" in cmd
    configured = {**bare, ".mocharc.yml": "require: ts-node/register\n"}
    [cmd] = freeze_node_commands(["npm test"], _reader(configured))
    assert "--no-config" not in cmd and "mocha --reporter spec test/" in cmd


def test_vitest_gets_the_base_config_file():
    files = {"package.json": _package(scripts={"test": "vitest run"}), "vite.config.ts": "x"}
    [cmd] = freeze_node_commands(["yarn test"], _reader(files))
    assert "vitest --config vite.config.ts --reporter=verbose run" in cmd


def test_non_node_and_unknown_scripts_are_left_alone():
    assert freeze_node_commands(["pytest -q"], _reader({})) == ["pytest -q"]
    files = {"package.json": _package(scripts={})}
    [cmd] = freeze_node_commands(["yarn install && npm run missing"], _reader(files))
    assert "yarn install" in cmd and "npm run missing" in cmd


def test_config_flags_are_skipped_after_a_directory_change():
    files = {"package.json": _package(jest={})}
    [cmd] = freeze_node_commands(["cd web && npx jest"], _reader(files))
    assert "--config" not in cmd and "--ci" in cmd


def test_wrapped_vitest_gets_verbose_reporter_and_drops_unsupported_flags():
    files = {"package.json": _package(scripts={"test": "vitest run"})}
    [cmd] = freeze_node_commands(["npm test"], _reader(files))
    assert "vitest --reporter=verbose run" in cmd

    [from_verbose] = freeze_node_commands(["npm test -- --verbose"], _reader(files))
    assert "vitest --reporter=verbose run" in from_verbose
    assert "--verbose" not in from_verbose.replace("--reporter=verbose", "")

    # Vitest's --silent [value] only suppresses console.* output, not --reporter=verbose.
    silent_pkg = {"package.json": _package(scripts={"test": "vitest run --silent passed-only"})}
    [silent_cmd] = freeze_node_commands(["npm test"], _reader(silent_pkg))
    assert "vitest --reporter=verbose run --silent passed-only" in silent_cmd

    # Already-normalized or explicit reporter commands stay single-flagged.
    [already] = freeze_node_commands(["npx vitest run --reporter=verbose"], _reader(files))
    assert already.count("--reporter") == 1
    custom = {"package.json": _package(scripts={"test": "vitest run --reporter=junit"})}
    [kept] = freeze_node_commands(["pnpm test"], _reader(custom))
    assert "--reporter=junit" in kept and "--reporter=verbose" not in kept


def test_wrapped_jest_gets_verbose_and_drops_silent_from_package_script():
    files = {"package.json": _package(scripts={"test": "jest --silent --runInBand"})}
    [cmd] = freeze_node_commands(["npm test"], _reader(files))
    assert "--verbose" in cmd and "--ci" in cmd and "--silent" not in cmd

    negated = {
        "package.json": _package(
            scripts={"test": "jest --silent=true --no-verbose --verbose=false src"}
        )
    }
    [neg_cmd] = freeze_node_commands(["npm test"], _reader(negated))
    assert "jest --ci --verbose src" in neg_cmd
    assert "--silent" not in neg_cmd
    assert "--no-verbose" not in neg_cmd
    assert "--verbose=false" not in neg_cmd

    # Already-normalized or explicit reporter commands stay untouched.
    [already] = freeze_node_commands(["npx jest --verbose src"], _reader(files))
    assert already.count("--verbose") == 1
    custom = {"package.json": _package(scripts={"test": "jest --reporters=jest-junit"})}
    [kept] = freeze_node_commands(["npm test"], _reader(custom))
    assert "--reporters=jest-junit" in kept and "--verbose" not in kept


def test_wrapped_mocha_gets_spec_reporter_even_with_config_file():
    files = {
        "package.json": _package(scripts={"test": "mocha -r ts-node/register test/"}),
        ".mocharc.yml": "reporter: dot\n",
    }
    [cmd] = freeze_node_commands(["npm test"], _reader(files))
    assert "mocha --reporter spec -r ts-node/register test/" in cmd
    assert "--no-config" not in cmd

    [from_verbose] = freeze_node_commands(["npm test -- --verbose --silent"], _reader(files))
    assert "--reporter spec" in from_verbose
    assert "--verbose" not in from_verbose and "--silent" not in from_verbose

    # Explicit -R / --reporter is respected.
    explicit = {"package.json": _package(scripts={"test": "mocha -R dot test/"})}
    [kept] = freeze_node_commands(["npm test"], _reader(explicit))
    assert "-R dot" in kept and "--reporter spec" not in kept


def test_per_segment_flags_do_not_bleed_across_hooks_quotes_or_multiple_runs():
    files = {
        "package.json": _package(
            scripts={
                "pretest": "node build.js --verbose --silent",
                "test": 'jest --verbose a.test.js && jest -t "handles --verbose --silent" b.test.js',
                "posttest": "echo --reporter=dot",
            }
        )
    }
    [cmd] = freeze_node_commands(["npm test"], _reader(files))
    assert "( node build.js --verbose --silent )" in cmd
    assert "( echo --reporter=dot )" in cmd
    assert "jest --ci --verbose a.test.js" in cmd
    assert 'jest --ci --verbose -t "handles --verbose --silent" b.test.js' in cmd


def test_runner_detection_ignores_later_runner_names_and_double_dash_args():
    mocha_files = {"package.json": _package(scripts={"test": "mocha --grep jest test/"})}
    [mocha_cmd] = freeze_node_commands(["npm test"], _reader(mocha_files))
    assert "mocha --no-config --no-package --reporter spec --grep jest test/" in mocha_cmd
    assert "--ci" not in mocha_cmd

    vitest_files = {
        "package.json": _package(scripts={"test": "vitest -c custom.ts run -- --verbose"}),
        "vite.config.ts": "x",
    }
    [vitest_cmd] = freeze_node_commands(["npm test"], _reader(vitest_files))
    assert "vitest --reporter=verbose -c custom.ts run -- --verbose" in vitest_cmd
    assert "--config" not in vitest_cmd


def test_non_runner_commands_mentioning_runner_names_are_not_rewritten():
    files = {
        "package.json": _package(
            scripts={
                "filter_vitest": "pnpm --filter vitest test",
                "npx_pkg": "npx -p vitest vitest run",
                "custom_script": "node scripts/run-tests.js vitest --verbose",
                "cleanup_then_test": "rm -rf jest && vitest run",
            }
        ),
        ".mocharc.yml": "reporter: dot\n",
    }
    [cd_mocha] = freeze_node_commands(["cd web && npm run mocha"], _reader(files))
    assert cd_mocha.endswith("cd web  &&  npm run mocha") or cd_mocha.endswith(
        "cd web && npm run mocha"
    )
    assert "--reporter" not in cd_mocha

    [cd_vitest] = freeze_node_commands(["cd web && npm run vitest"], _reader(files))
    assert "--reporter" not in cd_vitest

    [filter_cmd] = freeze_node_commands(["npm run filter_vitest"], _reader(files))
    assert "( pnpm --filter vitest test )" in filter_cmd

    [npx_pkg] = freeze_node_commands(["npm run npx_pkg"], _reader(files))
    assert "( npx -p vitest vitest run )" in npx_pkg

    [custom_cmd] = freeze_node_commands(["npm run custom_script"], _reader(files))
    assert "( node scripts/run-tests.js vitest --verbose )" in custom_cmd

    [cleanup_cmd] = freeze_node_commands(["npm run cleanup_then_test"], _reader(files))
    assert "rm -rf jest  &&  vitest --reporter=verbose run" in cleanup_cmd
    assert "--ci" not in cleanup_cmd


def test_env_prefixes_short_equals_flags_and_line_continuations():
    files = {
        "package.json": _package(
            scripts={
                "env_vitest": "cross-env NODE_ENV=test vitest run",
                "env_jest": "NODE_ENV=test ./node_modules/.bin/jest -c=custom.js",
                "exec_mocha": "pnpm exec mocha -R=dot --no-config=true test/",
                "multiline_vitest": "vitest run \\\n  --reporter=junit",
            }
        ),
        "jest.config.js": "module.exports = {}",
        "vite.config.ts": "x",
    }
    [env_vitest] = freeze_node_commands(["npm run env_vitest"], _reader(files))
    assert "cross-env NODE_ENV=test vitest --config vite.config.ts --reporter=verbose run" in (
        env_vitest
    )

    [env_jest] = freeze_node_commands(["npm run env_jest"], _reader(files))
    assert "NODE_ENV=test ./node_modules/.bin/jest --ci --verbose -c=custom.js" in env_jest
    assert "--config" not in env_jest

    [exec_mocha] = freeze_node_commands(["npm run exec_mocha"], _reader(files))
    assert "( pnpm exec mocha -R=dot --no-config=true test/ )" in exec_mocha

    [multiline] = freeze_node_commands(["npm run multiline_vitest"], _reader(files))
    assert "--reporter=junit" in multiline and "--reporter=verbose" not in multiline


def test_npm_test_vitest_validation_emits_parseable_verbose_command(monkeypatch):
    from types import SimpleNamespace

    from repo2rlenv.bootstrap.docker import ExecResult
    from repo2rlenv.pipelines import pr_runtime_validate as validate
    from repo2rlenv.pipelines.pr_runtime import (
        normalize_test_cmds_for_runtime,
        targeted_test_cmds_for_pr,
    )

    # Mirrors the real pr_runtime pipeline: normalize & target leave `npm test`
    # untouched, then `validate_pr` freezes it against base's `package.json`.
    cmds = targeted_test_cmds_for_pr(
        normalize_test_cmds_for_runtime(["npm test"]), ["math.test.ts"]
    )
    assert cmds == ["npm test"]

    seen_scripts: list[str] = []
    pre_verbose = (
        " RUN  v5.0.1 /repo\n"
        " ✓ math.test.ts > math > adds 1ms\n"
        " × math.test.ts > math > divides 2ms\n"
        " Test Files  1 failed (1)\n"
    )
    post_verbose = (
        " RUN  v5.0.1 /repo\n"
        " ✓ math.test.ts > math > adds 1ms\n"
        " ✓ math.test.ts > math > divides 1ms\n"
        " Test Files  1 passed (1)\n"
    )
    # Vitest's default reporter omits per-test lines on passing files and is
    # intentionally ignored by `parse_jest`.
    default_out = " RUN  v5.0.1 /repo\n ✓ math.test.ts (2 tests) 3ms\n Test Files  1 passed (1)\n"

    monkeypatch.setattr(validate, "_fetch_base_commit", lambda *a, **k: True)
    monkeypatch.setattr(validate, "_ensure_python", lambda *a: True)
    monkeypatch.setattr(validate, "_stage", lambda *a, **k: None)
    monkeypatch.setattr(validate, "_validate_mutants", lambda **k: None)

    calls = 0

    def fake_run(self, sandbox, script, timeout):
        nonlocal calls
        calls += 1
        seen_scripts.append(script)
        has_verbose = "--reporter=verbose" in script
        body = (pre_verbose if calls == 1 else post_verbose) if has_verbose else default_out
        return ExecResult(
            0,
            "R2E_REBUILD_STATUS=ok\nR2E_START_TEST_OUTPUT\n" + body + "R2E_END_TEST_OUTPUT\n",
            "",
            0.1,
        )

    monkeypatch.setattr(validate._Stopwatch, "run", fake_run)

    pkg = _package(scripts={"test": "vitest run"})

    def fake_exec(cmd, **kwargs):
        if "package.json" in cmd:
            return ExecResult(0, pkg, "", 0.01)
        return ExecResult(1, "", "", 0.01)

    sandbox = SimpleNamespace(exec=fake_exec)
    outcome = validate.validate_pr(
        sandbox=sandbox,
        base_commit="a" * 40,
        patch="",
        test_patch="",
        test_cmds=cmds,
        language="node",
    )
    assert outcome.status == "verified"
    assert outcome.fail_to_pass == ["math.test.ts > math > divides"]
    assert outcome.pass_to_pass == ["math.test.ts > math > adds"]
    assert any("--reporter=verbose" in cmd for cmd in outcome.test_cmds)
    assert all("--reporter=verbose" in script for script in seen_scripts)


def test_quoted_and_separators_and_script_names_are_preserved():
    files = {
        "package.json": _package(
            scripts={"test": "jest", "quoted_filter": 'jest -t "foo && bar"'},
            jest={},
        )
    }
    [npm_cmd] = freeze_node_commands(['npm test -- -t "a && b"'], _reader(files))
    assert npm_cmd == (
        'export PATH="$PWD/node_modules/.bin:$PATH" && '
        '( jest --config package.json --ci --verbose -t "a && b" )'
    )

    [compact_cmd] = freeze_node_commands(['npx jest -t "a&&b"'], _reader(files))
    assert compact_cmd == (
        'export PATH="$PWD/node_modules/.bin:$PATH" && '
        'npx jest --config package.json --ci --verbose -t "a&&b"'
    )

    [script_quote_cmd] = freeze_node_commands(['npx jest -t "a && yarn test "'], _reader(files))
    assert script_quote_cmd == (
        'export PATH="$PWD/node_modules/.bin:$PATH" && '
        'npx jest --config package.json --ci --verbose -t "a && yarn test "'
    )

    [body_quote_cmd] = freeze_node_commands(["npm run quoted_filter"], _reader(files))
    assert body_quote_cmd == (
        'export PATH="$PWD/node_modules/.bin:$PATH" && '
        '( jest --config package.json --ci --verbose -t "foo && bar" )'
    )


def test_quoted_cd_argument_does_not_disable_config_pinning():
    files = {
        "package.json": _package(scripts={"test": "vitest run"}, jest={}),
        "vite.config.ts": "export default {}",
    }
    [jest_cmd] = freeze_node_commands(['npx jest -t "fix cd bug"'], _reader(files))
    assert "--config package.json" in jest_cmd
    assert '-t "fix cd bug"' in jest_cmd

    [vitest_cmd] = freeze_node_commands(['npx vitest -t "avoid cd path"'], _reader(files))
    assert "--config vite.config.ts" in vitest_cmd
    assert '-t "avoid cd path"' in vitest_cmd
