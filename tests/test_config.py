"""Config file loading and recursive override merging."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo2rlenv.config import load_config_file, merge


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("run.YAML", "pipeline:\n  name: pr_diff\n"),
        ("run.YML", "pipeline:\n  name: pr_diff\n"),
        ("run.TOML", '[pipeline]\nname = "pr_diff"\n'),
        ("run.JSON", '{"pipeline": {"name": "pr_diff"}}'),
    ],
)
def test_load_config_file_handles_uppercase_extensions(
    tmp_path: Path, filename: str, content: str
) -> None:
    cfg = tmp_path / filename
    cfg.write_text(content, encoding="utf-8")
    assert load_config_file(cfg) == {"pipeline": {"name": "pr_diff"}}


def test_load_config_file_empty_yaml_returns_empty_dict(tmp_path: Path) -> None:
    cfg = tmp_path / "empty.yaml"
    cfg.write_text("# comment only\n", encoding="utf-8")
    assert load_config_file(cfg) == {}


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("list.yaml", "- a\n- b\n"),
        ("scalar.yaml", "just-a-string\n"),
        ("array.json", "[1, 2, 3]"),
        ("null.json", "null"),
    ],
)
def test_load_config_file_rejects_non_mapping_top_level(
    tmp_path: Path, filename: str, content: str
) -> None:
    cfg = tmp_path / filename
    cfg.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a mapping"):
        load_config_file(cfg)


def test_merge_does_not_alias_nested_dicts() -> None:
    base = {"llm": {"provider": "openai", "nested": {"a": 1}}}
    override = {"output": {"org": "myorg"}, "llm": {"model": "gpt-4o"}}

    merged = merge(base, override)
    merged["llm"]["nested"]["a"] = 99
    merged["output"]["org"] = "changed"

    assert base["llm"]["nested"]["a"] == 1
    assert override["output"]["org"] == "myorg"


def test_cli_generate_renders_non_mapping_config_as_json_value_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from repo2rlenv.cli import main

    monkeypatch.setattr("repo2rlenv.cli._load_dotenv_if_present", lambda: None)
    cfg = tmp_path / "list.YAML"
    cfg.write_text("- item-1\n- item-2\n", encoding="utf-8")

    assert main(["generate", "--config", str(cfg), "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["error"] == "ValueError"
    assert "must contain a mapping" in payload["message"]
    assert "Traceback" not in captured.err
