"""One list of harness names, one normalize function (AC-8)."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from aam_cli.adapters.factory import SUPPORTED_PLATFORMS, create_adapter
from aam_cli.core.config import AamConfig, load_config, save_global_config
from aam_cli.core.manifest import PackageManifest
from aam_cli.core.platforms import PLATFORM_ALIASES, PLATFORMS, normalize_platform
from aam_cli.core.workspace import LockFile, read_lock_file, write_lock_file
from aam_cli.main import cli

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "contract" / "harness-names.json").read_text()
)


def test_list_and_alias_match_the_shared_fixture() -> None:
    assert list(PLATFORMS) == FIXTURE["canonical"]
    assert FIXTURE["aliases"] == PLATFORM_ALIASES
    assert tuple(SUPPORTED_PLATFORMS) == PLATFORMS


@pytest.mark.parametrize("alias,canonical", list(FIXTURE["aliases"].items()))
def test_alias_normalizes(alias: str, canonical: str) -> None:
    assert normalize_platform(alias) == canonical
    assert normalize_platform(alias.upper()) == canonical
    assert normalize_platform(canonical) == canonical


def test_unknown_name() -> None:
    with pytest.raises(ValueError):
        normalize_platform("windsurf")
    assert normalize_platform("windsurf", strict=False) == "windsurf"


@pytest.mark.parametrize("name", ["claude", "claude-code"])
def test_adapter_for_alias_and_canonical_is_the_same(name: str, tmp_path: Path) -> None:
    assert create_adapter(name, tmp_path).name == "claude-code"


def test_old_config_with_claude_loads_and_is_written_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".aam").mkdir(parents=True)
    (home / ".aam" / "config.yaml").write_text(
        "default_platform: claude\nactive_platforms: [cursor, claude]\n"
        "registries:\n- {name: r, url: 'https://r.example', type: http, default: false}\n"
    )
    monkeypatch.setattr(Path, "home", lambda: home)
    cfg = load_config(tmp_path / "proj")
    assert cfg.default_platform == "claude-code"
    assert cfg.active_platforms == ["cursor", "claude-code"]
    assert cfg.registries[0].type == "http"
    save_global_config(cfg)
    text = (home / ".aam" / "config.yaml").read_text()
    assert "claude-code" in text and "claude\n" not in text.replace("claude-code", "")


def test_old_lock_file_loads_unchanged(tmp_path: Path) -> None:
    ws = tmp_path / ".aam"
    ws.mkdir()
    (ws / "aam-lock.yaml").write_text(
        "lockfile_version: 1\nresolved_at: ''\npackages:\n  pkg:\n    version: 1.0.0\n"
        "    source: local\n    checksum: 'sha256:abc'\n    dependencies: {}\n"
    )
    lock = read_lock_file(tmp_path)
    assert lock.packages["pkg"].version == "1.0.0"
    write_lock_file(lock, tmp_path)
    assert read_lock_file(tmp_path).packages["pkg"].version == "1.0.0"


def test_manifest_platform_alias() -> None:
    m = PackageManifest(
        name="p", version="1.0.0", description="d",
        artifacts={"skills": [{"name": "s", "path": "skills/s/", "description": "d"}]},
        platforms={"claude": {"merge_instructions": True}},
    )
    assert list(m.platforms) == ["claude-code"]


@pytest.mark.parametrize("flag", ["claude", "claude-code"])
def test_convert_flag_alias_gives_same_result(flag: str, tmp_path: Path) -> None:
    (tmp_path / ".cursor" / "rules").mkdir(parents=True)
    (tmp_path / ".cursor" / "rules" / "style.mdc").write_text("---\ndescription: s\n---\nbe nice\n")
    runner = CliRunner()
    import os

    old = os.getcwd()
    os.chdir(tmp_path)
    try:
        r = runner.invoke(cli, ["convert", "-s", "cursor", "-t", flag, "--dry-run"])
    finally:
        os.chdir(old)
    assert r.exit_code == 0, r.output
    assert "claude-code" in r.output.lower()


def test_flag_rejects_unknown_platform(tmp_path: Path) -> None:
    r = CliRunner().invoke(cli, ["convert", "-s", "cursor", "-t", "windsurf"])
    assert r.exit_code != 0


def test_empty_lockfile_model() -> None:
    assert LockFile().packages == {}
    assert AamConfig().default_platform == "cursor"
