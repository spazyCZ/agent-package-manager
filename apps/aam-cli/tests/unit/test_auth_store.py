"""Credential store behind ``aam login`` (mode, per-registry keys, masking)."""

import stat
from pathlib import Path

import pytest
from click.testing import CliRunner

from aam_cli.commands.auth import get_auth_file, get_token, mask_token, remove_token, set_token
from aam_cli.main import cli


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_file_is_0600_and_keyed_per_registry() -> None:
    set_token("https://a.example/", "tok-a-0123456789")
    set_token("https://b.example", "tok-b-0123456789")
    assert stat.S_IMODE(get_auth_file().stat().st_mode) == 0o600
    assert get_token("https://a.example") == "tok-a-0123456789"
    assert get_token("https://b.example/") == "tok-b-0123456789"
    assert get_token("https://c.example") is None


def test_no_world_readable_temp_file_is_left() -> None:
    set_token("https://a.example", "x")
    assert [p.name for p in get_auth_file().parent.iterdir()] == ["auth.json"]


def test_remove() -> None:
    set_token("https://a.example", "x")
    assert remove_token("https://a.example") is True
    assert remove_token("https://a.example") is False


def test_mask_never_shows_whole_token() -> None:
    assert "0123456789" not in mask_token("tok-a-0123456789")
    assert mask_token("short") == "****"


def test_login_from_env_then_whoami_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T", "aam_abcdefghijklmnop")
    runner = CliRunner()
    r = runner.invoke(cli, ["login", "--registry", "https://r.example", "--token-env", "T"])
    assert r.exit_code == 0, r.output
    assert "abcdefghijklmnop" not in r.output
    r = runner.invoke(cli, ["whoami", "--registry", "https://r.example"])
    assert "abcdefghijklmnop" not in r.output and "aam_" not in r.output
    r = runner.invoke(cli, ["logout", "--registry", "https://r.example"])
    assert get_token("https://r.example") is None
