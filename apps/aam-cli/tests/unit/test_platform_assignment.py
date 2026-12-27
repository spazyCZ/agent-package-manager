"""The alias `claude` is normalised wherever a platform name is assigned (AC-8)."""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from aam_cli.commands import init_package
from aam_cli.core.config import AamConfig
from aam_cli.core.platforms import PLATFORMS
from aam_cli.main import cli
from aam_cli.services.config_service import set_config


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def saved(home: Path) -> dict:
    return yaml.safe_load((home / ".aam" / "config.yaml").read_text())


def test_config_set_command_writes_the_canonical_name(home: Path) -> None:
    r = CliRunner().invoke(cli, ["config", "set", "default_platform", "claude"])
    assert r.exit_code == 0, r.output
    assert saved(home)["default_platform"] == "claude-code"


def test_config_set_service_writes_the_canonical_name(home: Path) -> None:
    set_config("default_platform", "Claude")
    assert saved(home)["default_platform"] == "claude-code"


def test_assignment_on_the_model_normalises() -> None:
    cfg = AamConfig()
    cfg.default_platform = "claude"
    cfg.active_platforms = ["cursor", "claude"]
    assert cfg.default_platform == "claude-code"
    assert cfg.active_platforms == ["cursor", "claude-code"]


def test_init_prompt_list_is_derived_from_the_shared_list() -> None:
    assert list(init_package.PLATFORM_NAMES) == list(PLATFORMS)
