"""Atomic replacement keeps (or tightens) the permissions of secret-bearing files."""

import os
import stat
from pathlib import Path

import pytest
import yaml

from aam_cli.core.config import AamConfig, RegistrySource, save_global_config
from aam_cli.utils.yaml_utils import dump_yaml, write_text_atomic


@pytest.fixture
def umask022() -> object:
    old = os.umask(0o022)
    yield None
    os.umask(old)


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_replacing_a_0600_file_keeps_0600_under_a_permissive_umask(tmp_path: Path, umask022: object) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("a: 1\n")
    f.chmod(0o600)
    write_text_atomic(f, "a: 2\n")
    assert mode(f) == 0o600 and f.read_text() == "a: 2\n"


def test_replacing_keeps_a_group_readable_mode_too(tmp_path: Path, umask022: object) -> None:
    f = tmp_path / "x.yaml"
    f.write_text("a: 1\n")
    f.chmod(0o640)
    dump_yaml({"a": 2}, f)
    assert mode(f) == 0o640


def test_temp_file_is_never_wider_than_the_destination(tmp_path: Path, umask022: object, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("a: 1\n")
    f.chmod(0o600)
    seen: list[int] = []
    real = os.replace

    def spy(src: object, dst: object) -> None:
        seen.append(mode(Path(str(src))))
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy)
    write_text_atomic(f, "a: 2\n")
    assert seen == [0o600]


def test_a_new_file_follows_the_umask_unless_a_mode_is_given(tmp_path: Path, umask022: object) -> None:
    plain, secret = tmp_path / "plain.yaml", tmp_path / "secret.yaml"
    write_text_atomic(plain, "a: 1\n")
    write_text_atomic(secret, "a: 1\n", mode=0o600)
    assert mode(plain) == 0o644
    assert mode(secret) == 0o600


def test_saving_a_config_with_a_token_creates_it_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask022: object) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg = AamConfig(registries=[RegistrySource(name="r", url="https://r.example", type="http", token="SYNTHETIC-TOKEN-123456")])
    save_global_config(cfg)
    path = tmp_path / ".aam" / "config.yaml"
    assert mode(path) == 0o600
    assert yaml.safe_load(path.read_text())["registries"][0]["token"] == "SYNTHETIC-TOKEN-123456"


def test_saving_over_an_existing_private_config_keeps_it_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask022: object) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".aam" / "config.yaml"
    path.parent.mkdir()
    path.write_text("default_platform: cursor\n")
    path.chmod(0o600)
    save_global_config(AamConfig())
    assert mode(path) == 0o600
