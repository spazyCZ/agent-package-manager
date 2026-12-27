"""A token that sits in a configuration file never reaches user-visible output."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from aam_cli.core.config import AamConfig, RegistrySource, load_config, save_global_config
from aam_cli.main import cli
from aam_cli.registry.factory import create_registry, resolve_token
from aam_cli.registry.http import HttpRegistry

SECRET = "SYNTHETIC-TOKEN-0123456789-abcdef"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".aam").mkdir(parents=True)
    (h / ".aam" / "config.yaml").write_text(yaml.safe_dump({
        "registries": [{"name": "corp", "url": "https://registry.example.com",
                        "type": "http", "token": SECRET}],
    }))
    monkeypatch.setattr(Path, "home", lambda: h)
    monkeypatch.chdir(tmp_path)
    return h


def test_model_views_do_not_show_the_token() -> None:
    src = RegistrySource(name="corp", url="https://r.example", type="http", token=SECRET)
    cfg = AamConfig(registries=[src])
    for view in (repr(src), str(src), repr(cfg), str(cfg), json.dumps(src.model_dump(mode="json")),
                 repr(src.model_dump()), src.model_dump_json(), cfg.model_dump_json()):
        assert SECRET not in view


def test_validation_errors_do_not_echo_the_input() -> None:
    with pytest.raises(ValidationError) as info:
        RegistrySource.model_validate({"token": SECRET})  # name and url missing
    assert SECRET not in str(info.value)
    with pytest.raises(ValidationError) as info:
        AamConfig.model_validate({"registries": [{"token": SECRET}]})
    assert SECRET not in str(info.value)


@pytest.mark.parametrize("args", [
    ["config", "get", "registries"], ["config", "list"], ["registry", "list"],
])
def test_commands_do_not_print_the_token(home: Path, args: list[str]) -> None:
    r = CliRunner().invoke(cli, args)
    assert r.exit_code == 0, r.output
    assert SECRET not in r.output


def test_service_views_do_not_contain_the_token(home: Path) -> None:
    from aam_cli.services.config_service import get_config

    assert SECRET not in json.dumps(get_config(None), default=str)
    assert SECRET not in json.dumps(get_config("registries"), default=str)


def test_saving_keeps_the_real_token_in_the_file(home: Path) -> None:
    cfg = load_config(home)
    save_global_config(cfg)
    saved = yaml.safe_load((home / ".aam" / "config.yaml").read_text())
    assert saved["registries"][0]["token"] == SECRET


def test_token_is_unwrapped_only_at_the_auth_boundary(home: Path) -> None:
    src = load_config(home).registries[0]
    assert resolve_token(src) == SECRET
    reg = create_registry(src)
    assert isinstance(reg, HttpRegistry)
    assert SECRET not in repr(reg) and SECRET not in str(reg)
    assert SECRET not in repr(vars(reg).get("_client", ""))


def test_invalid_config_file_error_hides_the_token(home: Path) -> None:
    (home / ".aam" / "config.yaml").write_text(yaml.safe_dump({
        "registries": [{"token": SECRET}],  # name and url missing
    }))
    with pytest.raises(ValidationError) as info:
        load_config(home)
    assert SECRET not in str(info.value)
