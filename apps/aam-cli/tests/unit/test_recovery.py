# ruff: noqa: F811
"""If rolling back fails too, the surviving old package is kept and the user is told where it is."""

from collections.abc import Callable
from pathlib import Path

import pytest

from aam_cli.core.transaction import Transaction
from aam_cli.core.workspace import read_lock_file
from tests.registry_stub import StubRegistry
from tests.unit.test_update_command import (  # noqa: F401  (fixtures)
    NAME,
    SKILL_CLAUDE,
    aam,
    project,
    stub,
)


def break_renames_to(monkeypatch: pytest.MonkeyPatch, name: str) -> Callable[[], None]:
    """Make renames onto *name* fail; the returned function puts the real rename back."""
    real = Path.rename

    def flaky(self: Path, target: Path) -> Path:
        if Path(target).name == name:
            raise OSError("busy")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", flaky)
    return lambda: monkeypatch.setattr(Path, "rename", real)


def old_package_copies(project: Path) -> list[Path]:
    return [p for p in (project / ".aam" / "packages").rglob("aam.yaml") if "1.0.0" in p.read_text()]


def test_transaction_reports_incomplete_recovery(tmp_path: Path) -> None:
    tx = Transaction()
    tx.on_rollback(lambda: (_ for _ in ()).throw(OSError("busy")))
    tx.on_rollback(lambda: None)
    tx.rollback()
    assert tx.incomplete is True
    assert tx.failures and "busy" in tx.failures[0]


def test_a_clean_rollback_is_not_incomplete() -> None:
    tx = Transaction()
    tx.on_rollback(lambda: None)
    tx.rollback()
    assert tx.incomplete is False


def test_update_keeps_the_old_package_when_the_restore_fails_too(
    project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert aam("install", NAME, "--platform", "claude")[0] == 0
    stub.add(NAME, "1.1.0")
    lock_before = (project / ".aam" / "aam-lock.yaml").read_bytes()
    break_renames_to(monkeypatch, "acme--hello")
    code, out = aam("update")
    monkeypatch.undo()
    assert code != 0
    assert "recover" in out.lower()
    assert old_package_copies(project), "the old package tree must survive"
    assert str(project / ".aam" / "packages") in out.replace("\n", "")
    assert (project / ".aam" / "aam-lock.yaml").read_bytes() == lock_before
    assert "1.0.0" in (project / SKILL_CLAUDE).read_text()


def test_install_keeps_the_old_package_when_the_restore_fails_too(
    project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert aam("install", NAME, "--platform", "claude")[0] == 0
    stub.add(NAME, "1.1.0")
    break_renames_to(monkeypatch, "acme--hello")
    code, out = aam("install", NAME, "--platform", "claude", "--force")
    monkeypatch.undo()
    assert code != 0
    assert "recover" in out.lower()
    assert old_package_copies(project)
    assert read_lock_file(project).packages[NAME].version == "1.0.0"


def test_a_later_run_refuses_to_start_while_recovery_material_exists(
    project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert aam("install", NAME, "--platform", "claude")[0] == 0
    stub.add(NAME, "1.1.0")
    heal = break_renames_to(monkeypatch, "acme--hello")
    assert aam("update")[0] != 0
    heal()
    for args in (["update"], ["install", NAME, "--platform", "claude", "--force"], ["outdated"]):
        code, out = aam(*args)
        if args[0] != "outdated":
            assert code != 0 and "recover" in out.lower()
        assert old_package_copies(project), args
